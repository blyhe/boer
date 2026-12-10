import argparse
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

URL_REF = re.compile(r"url\(\s*['\"]?#([^)'\"\s]+)['\"]?\s*\)")
LENGTH = re.compile(r"^([0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?)\s*([a-z%]*)$")
UNIT_TO_PT = {"px": 0.75, "pt": 1.0, "pc": 12.0, "mm": 72 / 25.4, "cm": 72 / 2.54, "in": 72.0}
PHYSICAL_UNITS = {"pt", "pc", "mm", "cm", "in"}
PDF_CHECK = "pdf_open_and_font_inventory"
PDF_PROFILE_SCHEMA = {
    "min_font_size_pt": "number >= 0",
    "min_line_width_pt": "number >= 0",
    "max_line_width_pt": "number >= 0",
    "disable_type3": "boolean",
    "require_font_embedding": "boolean",
}


def load_pymupdf():
    try:
        import pymupdf
        return pymupdf
    except ImportError:
        try:
            import fitz
            return fitz
        except ImportError:
            return None


def local_name(element):
    return element.tag.rsplit("}", 1)[-1]


def to_points(value):
    if value is None:
        return None
    match = LENGTH.match(value.strip())
    if not match:
        return None
    unit = match.group(2) or "px"
    factor = UNIT_TO_PT.get(unit)
    return None if factor is None else float(match.group(1)) * factor


def length_unit(value):
    match = LENGTH.match(value.strip()) if value else None
    return (match.group(2) or "px") if match else None


def canvas_points(root):
    raw_width, raw_height = root.get("width"), root.get("height")
    if raw_width is not None and raw_height is not None:
        width, height = to_points(raw_width), to_points(raw_height)
        if width is None or height is None:
            return None
        physical = all(length_unit(value) in PHYSICAL_UNITS for value in (raw_width, raw_height))
        return {"width_pt": width, "height_pt": height, "source": "width/height", "unit": "physical" if physical else "user_unit"}
    if raw_width is not None or raw_height is not None:
        return None
    view_box = root.get("viewBox")
    if not view_box:
        return None
    parts = re.split(r"[\s,]+", view_box.strip())
    if len(parts) != 4:
        return None
    try:
        return {"width_pt": float(parts[2]) * 0.75, "height_pt": float(parts[3]) * 0.75, "source": "viewBox", "unit": "user_unit"}
    except ValueError:
        return None


def expected_sizes(canvas, dpi):
    if canvas["unit"] == "physical":
        return {"physical": [round(canvas["width_pt"] / 72 * dpi), round(canvas["height_pt"] / 72 * dpi)]}
    return {
        "css_px": [round(canvas["width_pt"] / 72 * dpi), round(canvas["height_pt"] / 72 * dpi)],
        "user_unit_as_pt": [round(canvas["width_pt"] / 0.75 / 72 * dpi), round(canvas["height_pt"] / 0.75 / 72 * dpi)],
    }


def svg_checks(svg_path, expect_ids):
    checks = []
    canvas = None
    try:
        root = ET.parse(svg_path).getroot()
        checks.append({"check": "svg_root", "passed": root.tag == "{http://www.w3.org/2000/svg}svg", "tag": root.tag})
        elements = list(root.iter())
        ids = [element.get("id") for element in elements if element.get("id")]
        id_set = set(ids)
        checks.append({"check": "svg_parse", "passed": True})
        duplicates = sorted({item for item in ids if ids.count(item) > 1})
        checks.append({"check": "duplicate_ids", "passed": not duplicates, "duplicates": duplicates})
        missing = [item for item in expect_ids if item not in id_set]
        checks.append({"check": "expected_ids", "passed": not missing, "missing": missing})
        text_count = sum(1 for element in elements if local_name(element) == "text")
        checks.append({"check": "editable_text", "passed": text_count > 0, "text_elements": text_count})
        refs = set()
        for element in elements:
            for attribute, value in element.attrib.items():
                refs.update(URL_REF.findall(value))
                if attribute.rsplit("}", 1)[-1] == "href" and value.startswith("#"):
                    refs.add(value[1:])
            if local_name(element) == "style" and element.text:
                refs.update(URL_REF.findall(element.text))
        missing_refs = sorted(refs - id_set)
        checks.append({"check": "internal_references", "passed": not missing_refs, "missing": missing_refs})
        view_box = root.get("viewBox")
        checks.append({"check": "canvas_viewbox", "passed": bool(view_box), "viewBox": view_box, "width": root.get("width"), "height": root.get("height")})
        canvas = canvas_points(root)
    except Exception as exc:
        checks.append({"check": "svg_parse", "passed": False, "error": str(exc)})
    return checks, canvas


def page_thumbnail(page, size, pymupdf):
    from PIL import Image
    scale = pymupdf.Matrix(size[0] / page.rect.width, size[1] / page.rect.height)
    pix = page.get_pixmap(matrix=scale, colorspace=pymupdf.csRGB, alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples).resize(size, Image.Resampling.LANCZOS)


def compare_render(reference, actual, label):
    from PIL import Image, ImageChops, ImageFilter, ImageStat
    if reference is None:
        return {"check": label, "passed": False, "error": "no usable SVG reference render"}
    # 分别比较白底墨量和局部反差，避免留白、纯色背景稀释稀疏标记；模糊用于容忍抗锯齿差异。
    white = Image.new("RGB", reference.size, "white")
    def features(image):
        image = image.filter(ImageFilter.GaussianBlur(1.2))
        return (ImageChops.difference(white, image),
                ImageChops.difference(image, image.filter(ImageFilter.GaussianBlur(5))))
    ratios = []
    for a, b in zip(features(reference), features(actual)):
        energy = max(sum(ImageStat.Stat(a).sum), sum(ImageStat.Stat(b).sum))
        if energy < 255:
            return {"check": label, "passed": False, "error": "insufficient visible detail for comparison"}
        ratios.append(sum(ImageStat.Stat(ImageChops.difference(a, b)).sum) / energy)
    return {"check": label, "passed": ratios[0] <= 0.55 and ratios[1] <= 0.65,
            "relative_ink_difference": round(ratios[0], 4), "relative_detail_difference": round(ratios[1], 4),
            "thumbnail_px": list(actual.size)}


def png_checks(png_path, dpi, canvas, pymupdf, reference):
    if pymupdf is None:
        return [{"check": "png_dimensions_and_dpi", "passed": False, "error": "PyMuPDF is not installed; PNG dimensions and density were not checked"}]
    try:
        from PIL import Image
        with Image.open(png_path) as image:
            if image.format != "PNG":
                return [{"check": "png_dimensions_and_dpi", "passed": False, "error": "file is not a PNG"}]
            image.load()
            xres, yres = image.info.get("dpi", (None, None))
            image = image.convert("RGBA")
        density_ok = xres is not None and yres is not None and xres > 0 and yres > 0
        if density_ok:
            density_ok = abs(xres - yres) <= 2 if dpi is None else (abs(xres - dpi) <= 2 and abs(yres - dpi) <= 2)
        checks = [{"check": "png_dimensions_and_dpi", "passed": density_ok, "width_px": image.width, "height_px": image.height, "xres": xres, "yres": yres, "note": "Density must be declared in PNG metadata."}]
        if reference is not None:
            white = Image.new("RGB", image.size, "white")
            white.paste(image, mask=image.getchannel("A"))
            thumbnail = white.resize(reference.size, Image.Resampling.LANCZOS)
        else:
            thumbnail = None
        checks.append(compare_render(reference, thumbnail, "png_matches_svg_render"))
        used_dpi = dpi if dpi else xres
        if canvas is None or not used_dpi:
            checks.append({"check": "png_matches_canvas", "passed": False, "reason": "canvas size or export density could not be converted"})
            return checks
        candidates = expected_sizes(canvas, used_dpi)
        actual = list(image.size)
        matched = None
        for name, size in candidates.items():
            tolerance = [max(2.0, size[0] * 0.01), max(2.0, size[1] * 0.01)]
            if abs(actual[0] - size[0]) <= tolerance[0] and abs(actual[1] - size[1]) <= tolerance[1]:
                matched = name
                break
        checks.append({"check": "png_matches_canvas", "passed": matched is not None, "expected_px": candidates, "actual_px": actual, "matched_convention": matched, "dpi_used": used_dpi, "canvas_source": canvas["source"], "canvas_unit": canvas["unit"], "note": "unitless or px canvases depend on the renderer convention; declare physical units when the target fixes the figure size"})
        return checks
    except Exception as exc:
        return [{"check": "png_dimensions_and_dpi", "passed": False, "error": str(exc)}]


def measurement(values, error=None):
    # 保留未舍入的数值用于核对，避免把临界值四舍五入成达标。
    numbers = sorted(set(values))
    return {"count": len(values), "values_pt": numbers, "min_pt": min(numbers, default=None),
            "max_pt": max(numbers, default=None), "error": error}


def pdf_text_sizes(page):
    values = []
    try:
        # 从最终 PDF 的文本跨度取有效字号，不读取 SVG 样式或估计字形外框高度。
        for block in page.get_text("dict", flags=0)["blocks"]:
            for line in block.get("lines", []):
                for span in line["spans"]:
                    if span["text"].strip():
                        size = span["size"]
                        if not math.isfinite(size) or size <= 0:
                            raise ValueError("未取得有效的文本跨度字号")
                        values.append(size)
        return measurement(values)
    except Exception as exc:
        return measurement(values, str(exc))


def pdf_line_widths(page):
    values = []
    try:
        # MuPDF 的 SVG 设备把画笔宽度与变换矩阵分别输出。二者须合并，填充轮廓不算描边。
        paths = [d for d in page.get_drawings() if d["type"] in ("s", "fs")]
        count = len(paths)
        if count:
            root = ET.fromstring(page.get_svg_image(text_as_path=False))
            def visit(node, scale):
                # 定义区的路径可能多次复用且各次缩放不同，不能直接算作页面描边。
                if local_name(node) in ("defs", "clipPath", "mask", "pattern", "symbol"):
                    return
                transform = node.get("transform")
                if transform and scale is not None:
                    match = re.fullmatch(r"matrix\(([^()]+)\)", transform.strip())
                    if match:
                        a, b, c, d, _, _ = map(float, re.split(r"[\s,]+", match[1].strip()))
                        sx, sy = math.hypot(a, b), math.hypot(c, d)
                        if math.isclose(sx, sy, rel_tol=1e-6) and abs(a*c+b*d) <= 1e-6*sx*sy:
                            scale *= sx
                        else:
                            scale = None
                    else:
                        scale = None
                if local_name(node) == "path" and node.get("stroke", "none") != "none":
                    if scale is None:
                        raise ValueError("非等比或未知变换，不能用单个 pt 值描述描边")
                    width = float(node.get("stroke-width", "1")) * scale
                    if not math.isfinite(width) or width < 0:
                        raise ValueError("未取得有效描边宽度")
                    values.append(width)
                for child in node:
                    visit(child, scale)
            visit(root, 1.0)
        if len(values) != count:
            raise ValueError("无法逐一对应 PDF 的矢量描边与画笔宽度")
        # 设备可能把 PDF 零宽发丝线展开以便显示，仍应报告其标称宽度为 0 pt。
        for index, path in enumerate(paths):
            if path.get("width") == 0:
                values[index] = 0.0
        return measurement(values)
    except Exception as exc:
        return measurement(values, str(exc))


def pdf_boxes(doc, page):
    # 使用原始 PDF 左下角坐标系；继承页树的页面框，但 UserUnit 是页自身的属性。
    try:
        kind, unit = doc.xref_get_key(page.xref, "UserUnit")
        factor = 1.0 if kind == "null" else float(unit)
        if not math.isfinite(factor) or factor <= 0:
            raise ValueError("无效的 UserUnit")
        boxes = {}
        seen = set()
        xref = page.xref
        while xref not in seen:
            seen.add(xref)
            for key in ("MediaBox", "CropBox"):
                if key in boxes:
                    continue
                kind, value = doc.xref_get_key(xref, key)
                if kind == "null":
                    continue
                if kind == "xref":
                    value = doc.xref_object(int(value.split()[0]))
                coords = [float(v)*factor for v in value.strip().strip("[]").split()]
                if len(coords) != 4 or not all(map(math.isfinite, coords)):
                    raise ValueError("无效的 " + key)
                boxes[key] = coords
            kind, parent = doc.xref_get_key(xref, "Parent")
            if kind != "xref" or len(boxes) == 2:
                break
            xref = int(parent.split()[0])
        return {"media_box_pt": boxes["MediaBox"], "crop_box_pt": boxes.get("CropBox", boxes["MediaBox"])}
    except Exception as exc:
        return {"media_box_pt": None, "crop_box_pt": None, "box_error": str(exc)}


def font_stream_embedding(doc, xref, subtype):
    # 提取器可能不支持某种字体程序；用描述符中的 FontFile 流判定这种情况。
    if subtype == "Type0":
        kind, descendants = doc.xref_get_key(xref, "DescendantFonts")
        if kind == "xref":
            descendants = doc.xref_object(int(descendants.split()[0]))
        match = re.fullmatch(r"\s*\[\s*(\d+)\s+\d+\s+R\s*\]\s*", descendants)
        if not match:
            return None
        xref = int(match[1])
    elif subtype not in ("Type1", "MMType1", "TrueType", "CIDFontType0", "CIDFontType2"):
        return None
    kind, descriptor = doc.xref_get_key(xref, "FontDescriptor")
    if kind == "null":
        return False
    if kind not in ("dict", "xref"):
        return None
    prefix = "FontDescriptor/" if kind == "dict" else ""
    if kind == "xref":
        xref = int(descriptor.split()[0])
    for key in ("FontFile", "FontFile2", "FontFile3"):
        kind, value = doc.xref_get_key(xref, prefix + key)
        if kind == "xref" and doc.xref_is_stream(int(value.split()[0])):
            return True
        if kind != "null":
            return None
    return False


def pdf_checks(pdf_path, pymupdf, canvas, reference):
    if pymupdf is None:
        return [{"check": PDF_CHECK, "passed": False, "error": "PyMuPDF is not installed; PDF was not inspected"}]
    try:
        pages = []
        with pymupdf.open(str(pdf_path)) as doc:
            if not doc.is_pdf:
                return [{"check": PDF_CHECK, "passed": False, "error": "file is not a PDF"}]
            checks = [{"check": "pdf_page_count", "passed": len(doc) == 1, "pages": len(doc), "expected": 1}]
            for page in doc:
                actual = [page.rect.width, page.rect.height]
                expected = {} if canvas is None else {"css_points": [canvas["width_pt"], canvas["height_pt"]]}
                if canvas and canvas["unit"] == "user_unit":
                    expected["user_unit_as_pt"] = [v / 0.75 for v in expected["css_points"]]
                match = next((name for name, size in expected.items() if all(abs(a-b) <= max(0.5, b*0.005) for a,b in zip(actual,size))), None)
                checks.append({"check": "pdf_matches_canvas", "page": page.number + 1, "passed": match is not None,
                               "actual_pt": actual, "expected_pt": expected, "matched_convention": match})
                thumbnail = page_thumbnail(page, reference.size, pymupdf) if reference is not None else None
                checks.append(dict(compare_render(reference, thumbnail, "pdf_matches_svg_render"), page=page.number + 1))
                fonts = []
                for xref, _, kind, name, *_ in page.get_fonts(full=True):
                    # PDF 字典的 /Subtype 与可提取的字体程序格式是两回事；Type42 不是 PDF subtype。
                    font = {"name": name, "xref": xref, "pdf_subtype": None, "embedded": None, "embedded_format": None}
                    try:
                        if xref:
                            key_type, subtype = doc.xref_get_key(xref, "Subtype")
                            if key_type == "name":
                                font["pdf_subtype"] = subtype.lstrip("/")
                            if kind != "Type3" and font["pdf_subtype"] != "Type3":
                                _, ext, _, data = doc.extract_font(xref)
                                font["embedded"] = True if data else font_stream_embedding(doc, xref, font["pdf_subtype"])
                                if data and ext not in ("", "n/a"):
                                    font["embedded_format"] = ext
                            else:
                                font["note"] = "Type3 字形由 PDF 绘图程序定义，不凭此推断外部字体文件嵌入。"
                    except Exception as exc:
                        font["error"] = str(exc)
                    fonts.append(font)
                pages.append({"page": page.number + 1, "width_pt": round(page.rect.width, 2), "height_pt": round(page.rect.height, 2),
                              **pdf_boxes(doc, page), "font_count": len(fonts), "fonts": fonts,
                              "font_size_pt": pdf_text_sizes(page), "line_width_pt": pdf_line_widths(page)})
        return checks + [{"check": PDF_CHECK, "passed": bool(pages), "pages": pages, "note": "font_count of zero means text may be outlined or rasterized; judge against the target specification"}]
    except Exception as exc:
        return [{"check": PDF_CHECK, "passed": False, "error": str(exc)}]


def read_profile(path):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"重复参数：{key}")
            result[key] = value
        return result

    profile = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys)
    if not isinstance(profile, dict):
        raise ValueError("profile 必须为 JSON 对象")
    for key, value in profile.items():
        if key not in PDF_PROFILE_SCHEMA:
            raise ValueError(f"未知参数：{key}")
        if PDF_PROFILE_SCHEMA[key] == "boolean":
            if not isinstance(value, bool):
                raise ValueError(f"{key} 必须为布尔值")
        elif type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{key} 必须为非负有限数值，单位 pt")
    if profile.get("min_line_width_pt", 0) > profile.get("max_line_width_pt", math.inf):
        raise ValueError("最小线宽不能大于最大线宽")
    return profile


def profile_checks(profile, checks):
    pages = next((item.get("pages", []) for item in checks if item["check"] == PDF_CHECK and item["passed"]), [])
    results = []
    for key, limit in profile.items():
        if limit is False:
            continue
        rows = []
        for page in pages:
            if PDF_PROFILE_SCHEMA[key] == "boolean":
                field = "embedded" if key == "require_font_embedding" else "pdf_subtype"
                values = [font[field] for font in page["fonts"]]
                known = bool(values) and all(v is not None for v in values)
                violates = (False in values) if field == "embedded" else ("Type3" in values)
                actual = values
            else:
                metric = page["font_size_pt" if key == "min_font_size_pt" else "line_width_pt"]
                minimum = key.startswith("min_")
                actual = metric["min_pt" if minimum else "max_pt"]
                known = actual is not None and metric["error"] is None
                violates = known and (actual < limit if minimum else actual > limit)
            status = "fail" if violates else "pass" if known else "unverified"
            rows.append({"page": page["page"], "actual": actual, "status": status})
        # 无 PDF、无样本、证据不全均不是真通过；逐条区分未验证与已知违规。
        status = ("fail" if any(r["status"] == "fail" for r in rows) else
                  "pass" if rows and all(r["status"] == "pass" for r in rows) else "unverified")
        results.append({"check": "pdf_profile_" + key, "expected": limit, "status": status,
                        "passed": status == "pass", "pages": rows})
    return results


def main():
    parser = argparse.ArgumentParser(description="离线检查科研图稿及导出文件")
    parser.add_argument("svg", type=Path)
    parser.add_argument("--png", type=Path)
    parser.add_argument("--pdf", type=Path)
    parser.add_argument("--expect-id", action="append", default=[])
    parser.add_argument("--dpi", type=int)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--profile", type=Path, metavar="PATH", help="可选的 PDF 核对 JSON，仅检查其中启用的条件：" + ", ".join(PDF_PROFILE_SCHEMA))
    args = parser.parse_args()
    profile = None
    if args.profile is not None:
        try:
            profile = read_profile(args.profile)
        except (OSError, ValueError, OverflowError) as exc:
            parser.error(f"--profile: {exc}")

    checks, canvas = svg_checks(args.svg, args.expect_id)
    pymupdf = load_pymupdf() if (args.png or args.pdf) else None
    reference = None
    if args.png or args.pdf:
        try:
            if not canvas or not all(math.isfinite(v) and v > 0 for v in (canvas["width_pt"], canvas["height_pt"])):
                raise ValueError("SVG canvas has no definite positive size")
            if pymupdf is None:
                raise RuntimeError("PyMuPDF is required for export comparison")
            with pymupdf.open(stream=args.svg.read_bytes(), filetype="svg") as doc:
                page = doc[0]
                scale = 512 / max(page.rect.width, page.rect.height)
                size = tuple(max(1, round(v * scale)) for v in (page.rect.width, page.rect.height))
                reference = page_thumbnail(page, size, pymupdf)
            checks.append({"check": "svg_reference_render", "passed": True})
        except Exception as exc:
            checks.append({"check": "svg_reference_render", "passed": False, "error": str(exc)})
    if args.png:
        checks.extend(png_checks(args.png, args.dpi, canvas, pymupdf, reference))
    if args.pdf:
        checks.extend(pdf_checks(args.pdf, pymupdf, canvas, reference))

    if profile is not None:
        checks.extend(profile_checks(profile, checks))
    report = {
        "scope": "结构、尺寸与缩略渲染一致性检查。非科学判断，不能验证数据、文字或科学结论。",
        "files": {"svg": str(args.svg), "png": str(args.png) if args.png else None, "pdf": str(args.pdf) if args.pdf else None},
        "checks": checks,
        "skipped_checks": [item["check"] for item in checks if item.get("skipped")],
        "passed": all(item["passed"] for item in checks if not item.get("skipped")),
    }
    if args.report:
        from os.path import relpath
        try:
            report["files"] = {key: Path(relpath(Path(path).resolve(), args.report.resolve().parent)).as_posix() if path else None for key, path in report["files"].items()}
        except ValueError:
            parser.error("检查报告与图稿须位于可用相对路径关联的位置")
        report["path_base"] = "report_directory"
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

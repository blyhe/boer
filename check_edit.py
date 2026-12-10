"""Offline static SVG edit audit. Usage: python check_edit.py BEFORE.svg AFTER.svg PLAN.json

Plan example: {"allowed_ids":["label"],"resolution":[800,600],"units":"px",
"regions":[[10,20,210,100]]}. Rectangles are [left,top,right,bottom), in output
pixels or normalized fractions (units="normalized"). Only whole pixels contained
in a rectangle are authorized. Supply a trusted plan fixed before editing.

Static vector shapes, groups, inline presentation and text only. Uses lxml,
PyMuPDF and Pillow; compares this renderer's premultiplied RGBA samples at one
resolution, not browser equivalence or all SVG features. Local fonts matter.
"""
import hashlib
import json
import re
import sys
from decimal import Decimal
from fractions import Fraction
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f'duplicate JSON key: {key}')
        result[key] = value
    return result


def read_plan(raw):
    plan = json.loads(raw, parse_float=Decimal, object_pairs_hook=unique)
    require(isinstance(plan, dict) and set(plan) == {'allowed_ids', 'resolution', 'units', 'regions'}, 'invalid plan fields')
    ids = plan['allowed_ids']
    require(isinstance(ids, list) and ids and all(isinstance(i, str) and i.strip() for i in ids) and len(set(ids)) == len(ids), 'invalid allowed_ids')
    size = plan['resolution']
    require(isinstance(size, list) and len(size) == 2 and all(type(i) is int and 0 < i <= 8192 for i in size) and size[0]*size[1] <= 16000000, 'invalid resolution')
    unit = plan['units']
    require(unit in ('px', 'normalized'), 'unknown coordinate units')
    regions = plan['regions']
    require(isinstance(regions, list) and regions, 'empty regions')
    boxes = []
    for rect in regions:
        require(isinstance(rect, list) and len(rect) == 4 and all(type(n) in (int, Decimal) and 0 <= n <= 8192 for n in rect), 'invalid rectangle coordinates')
        if unit == 'normalized':
            require(all(n <= 1 for n in rect), 'normalized coordinate outside [0,1]')
        else:
            require(all(type(n) is int for n in rect), 'pixel coordinates must be integers')
        left, top, right, bottom = [Fraction(n) * (size[i % 2] if unit == 'normalized' else 1) for i, n in enumerate(rect)]
        box = (-(-left // 1), -(-top // 1), right // 1, bottom // 1)
        require(0 <= box[0] < box[2] <= size[0] and 0 <= box[1] < box[3] <= size[1], 'empty or out-of-bounds rectangle')
        boxes.append(box)
    return set(ids), tuple(size), boxes


def parse_svg(raw):
    from lxml import etree as xml
    parser = xml.XMLParser(resolve_entities=False, load_dtd=False, no_network=True)
    root = xml.fromstring(raw, parser)
    require(not root.getroottree().docinfo.doctype and not root.xpath('//processing-instruction()'), 'DTD and processing instructions unsupported')
    ns = '{http://www.w3.org/2000/svg}'
    require(root.tag == ns+'svg', 'expected SVG root')
    tags = 'g path line rect circle ellipse polygon polyline text tspan title desc defs linearGradient radialGradient stop clipPath'.split()
    ids = {}
    for node in root.iter():
        if node.tag is xml.Comment:
            continue
        require(node is root or node.tag in {ns+t for t in tags}, f'unsupported element: {node.tag}')
        for key, value in node.attrib.items():
            name = xml.QName(key).localname.lower()
            require(name not in ('href', 'base', 'src') and not name.startswith('on'), f'unsupported attribute: {key}')
            if name == 'style' or 'url' in value.lower():
                stripped = re.sub(r'url\(\s*#[\w.:-]+\s*\)', '', value, flags=re.I)
                require(not re.search(r'url|@|\\|/\*', stripped, re.I), 'external or unsupported style reference')
        if 'id' in node.attrib:
            ident = node.get('id')
            require(ident.strip() and ident not in ids, f'empty or duplicate SVG id: {ident}')
            ids[ident] = node
    return root, ids


def signature(node, targets):
    # A child's tail belongs to its parent, including when the child is editable.
    if node.get('id') in targets:
        return ('target', node.get('id'), node.tag)
    return (node.tag, sorted(node.attrib.items()), node.text,
            tuple((signature(child, targets), child.tail) for child in node))


def raster(raw, size):
    import pymupdf
    from PIL import Image
    with pymupdf.open(stream=raw, filetype='svg') as doc:
        page = doc[0]
        rect = page.rect
        require(rect.width > 0 and rect.height > 0, 'empty canvas')
        matrix = pymupdf.Matrix(size[0]/rect.width, size[1]/rect.height)
        pix = page.get_pixmap(matrix=matrix, colorspace=pymupdf.csRGB, alpha=True)
        require((pix.width, pix.height) == size and pix.n == 4, 'renderer did not return declared pixel grid')
        return Image.frombytes('RGBA', size, pix.samples)


def audit(argv):
    require(len(argv) == 3, __doc__.splitlines()[0])
    before, after, plan = [Path(name).read_bytes() for name in argv]
    targets, size, boxes = read_plan(plan)
    a, old = parse_svg(before)
    b, new = parse_svg(after)
    require(not targets.difference(old) and not targets.difference(new), 'target ID missing from before or after')
    require(a.get('id') not in targets and b.get('id') not in targets, 'SVG root cannot be editable')
    require(not old.keys()-new.keys(), 'existing ID removed')
    require(signature(a, targets) == signature(b, targets), 'canvas or protected structure changed')
    structure_changed = signature(a, set()) != signature(b, set())
    import pymupdf
    from PIL import Image, ImageChops, ImageDraw
    diff = ImageChops.difference(raster(before, size), raster(after, size))
    channels = diff.split()
    changed = channels[0]
    for channel in channels[1:]:
        changed = ImageChops.lighter(changed, channel)
    mask = Image.new('L', size)
    draw = ImageDraw.Draw(mask)
    for x0,y0,x1,y1 in boxes:
        draw.rectangle((x0,y0,x1-1,y1-1), fill=255)
    total = size[0]*size[1]-changed.histogram()[0]
    histogram = changed.histogram(mask=mask)
    inside = sum(histogram[1:])
    outside = total-inside
    ok = structure_changed and inside > 0 and outside == 0
    result = {'ok': ok, 'renderer': 'MuPDF '+str(pymupdf.VersionFitz), 'binding': 'PyMuPDF '+str(pymupdf.VersionBind), 'resolution':size,
              'boxes_px':boxes,'pixels':{'changed':total,'inside':inside,'outside':outside,'authorized':sum(histogram)},
              'sha256':{k:hashlib.sha256(v).hexdigest() for k,v in zip(('before','after','plan'),(before,after,plan))}}
    if not ok:
        result['error'] = 'changed pixels outside allowed regions' if outside else 'no visible local edit'
    return result


if __name__ == '__main__':
    try:
        result = audit(sys.argv[1:])
    except Exception as exc:
        result = {'ok':False, 'error':str(exc)}
    print(json.dumps(result, ensure_ascii=True))
    sys.exit(0 if result['ok'] else 1)

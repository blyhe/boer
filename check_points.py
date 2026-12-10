"""离线核对 CSV 与 SVG 散点，运行 python check_points.py --help 查看格式。"""

import argparse
import csv
import json
import math
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


EXAMPLE = {
    'key': 'sample', 'group': 'kind', 'point_group': 'points', 'id_prefix': 'p-',
    'tolerance': 0.01,
    'axes': {
        'x': {'column': 't', 'domain': [0, 10], 'pixels': [10, 110],
              'label_id': 'xt', 'label': 'Time', 'unit': 's'},
        'y': {'column': 'v', 'domain': [0, 10], 'pixels': [110, 10],
              'label_id': 'yt', 'label': 'Speed', 'unit': 'm/s'},
    },
    'categories': {'cold': {'color': '#0000ff', 'swatch_id': 'lc', 'text_id': 'tc', 'label': 'Cold'},
                   'hot': {'color': '#ff0000', 'swatch_id': 'lh', 'text_id': 'th', 'label': 'Hot'}},
}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f'重复 JSON 键：{key}')
        result[key] = value
    return result


def fields(obj, keys):
    require(isinstance(obj, dict) and set(obj) == set(keys.split()), f'必需且仅允许字段：{keys}')


def string(value):
    require(isinstance(value, str) and value.strip(), f'需要非空字符串：{value!r}')
    return value


def num(value):
    if isinstance(value, str):
        require(re.fullmatch(r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?', value.strip()),
                f'不是无单位十进制数：{value!r}')
    else:
        require(type(value) in (int, float), f'不是数值：{value!r}')
    value = float(value)
    require(math.isfinite(value), '数值必须有限')
    return value


def color(value):
    require(isinstance(value, str) and re.fullmatch(r'#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})', value),
            f'只支持不透明十六进制颜色：{value!r}')
    digits = value[1:].lower()
    return ''.join(c * 2 for c in digits) if len(digits) == 3 else digits


class StaticTree(ET.TreeBuilder):
    # 不允许外部样式、实体或其他能改变解释方式的 XML 指令。
    def pi(self, target, text):
        raise ValueError(f'不支持 XML 处理指令：{target}')

    def doctype(self, name, pubid, system):
        raise ValueError('不支持文档类型或实体声明')


def check(csv_path, svg_path, mapping_path):
    m = json.loads(mapping_path.read_text(encoding='utf-8-sig'), object_pairs_hook=unique)
    fields(m, 'key group point_group id_prefix tolerance axes categories')
    key, group = string(m['key']), string(m['group'])
    prefix = m['id_prefix']
    require(isinstance(prefix, str), 'id_prefix 必须是字符串，可为空')
    tol = num(m['tolerance'])
    require(tol >= 0, '坐标绝对容差不能为负')
    fields(m['axes'], 'x y')
    cats = m['categories']
    require(isinstance(cats, dict) and cats, 'categories 不能为空')

    ns = '{http://www.w3.org/2000/svg}'
    root = ET.parse(svg_path, parser=ET.XMLParser(target=StaticTree())).getroot()
    require(root.tag == ns+'svg', '需要带标准命名空间的 SVG')
    # 使用允许列表，不尝试猜测 CSS、变换、裁剪、动画、引用或嵌套视口的效果。
    attrs = {'svg': 'viewBox width height', 'g': '', 'text': 'x y fill font-size text-anchor',
             'circle': 'cx cy r fill', 'rect': 'x y width height fill',
             'line': 'x1 y1 x2 y2 stroke stroke-width', 'title': '', 'desc': ''}
    ids = {}
    for e in root.iter():
        tag = e.tag[len(ns):] if e.tag.startswith(ns) else ''
        require(tag in attrs and (tag != 'svg' or e is root), f'不支持 SVG 元素：{e.tag}')
        require(not len(e) or tag in ('svg', 'g'), f'不支持嵌套的 {tag}')
        unknown = set(e.attrib) - {'id'} - set(attrs[tag].split())
        unknown = {k for k in unknown if not k.startswith('data-')}
        require(not unknown, f'{tag} 有不支持的属性：{sorted(unknown)}')
        if 'id' in e.attrib:
            ident = string(e.get('id'))
            require(not any(c.isspace() for c in ident) and ident not in ids, f'无效或重复 SVG ID：{ident}')
            ids[ident] = e
        for k in e.attrib.keys() & {'x','y','cx','cy','r','width','height','x1','x2','y1','y2','font-size','stroke-width'}:
            v = num(e.get(k))
            if k in ('width','height','r','font-size','stroke-width'):
                require(v > 0, f'{tag} 的 {k} 必须为正')
        for k in e.attrib.keys() & {'fill','stroke'}:
            color(e.get(k))
        if 'text-anchor' in e.attrib:
            require(e.get('text-anchor') in ('start','middle','end'), '不支持的 text-anchor')
    box = [num(v) for v in re.split(r'[ \t\r\n]*,[ \t\r\n]*|[ \t\r\n]+', root.get('viewBox','').strip())]
    require(len(box)==4 and min(box[2:])>0, '需要有效的四数 viewBox')

    used = set()
    def take(ident, *tags):
        string(ident)
        e = ids.get(ident)
        require(e is not None and e.tag[len(ns):] in tags, f'缺失或类型不符：{ident} ({tags})')
        require(ident not in used, f'元素被多个角色复用：{ident}')
        used.add(ident)
        return e

    def in_box(x, y):
        require(box[0] <= x <= box[0]+box[2] and box[1] <= y <= box[1]+box[3], '元素位置在 viewBox 外')

    def label(ident, expected):
        e = take(ident, 'text')
        in_box(num(e.get('x', '0')), num(e.get('y', '0')))
        require(' '.join((e.text or '').split()) == ' '.join(expected.split()), f'文字不符：{ident}，预期 {expected!r}')

    axes = []
    for i, axis in enumerate(('x','y')):
        a = m['axes'][axis]
        fields(a, 'column domain pixels label_id label unit')
        for k in ('domain','pixels'):
            require(isinstance(a[k], list) and len(a[k])==2, f'{axis}.{k} 需要两个端点')
        lo, hi = map(num, a['domain']); p, q = map(num, a['pixels'])
        require(lo < hi and math.isfinite(hi-lo) and p != q and math.isfinite(q-p), f'{axis} 范围退化或无效')
        require(box[i] <= min(p,q) and max(p,q) <= box[i]+box[i+2], f'{axis} 端点在 viewBox 外')
        unit = a['unit']; require(isinstance(unit,str), 'unit 必须为字符串，无量纲填空串')
        label(a['label_id'], string(a['label']) + (f' ({unit})' if unit else ''))
        axes.append((string(a['column']),lo,hi,p,q))

    colors = {}; swatches = set(); labels = set()
    for cat, c in cats.items():
        string(cat); fields(c, 'color swatch_id text_id label')
        shade = color(c['color']); text = string(c['label'])
        norm = ' '.join(text.split())
        require(shade not in colors.values() and norm not in labels, f'图例分类不唯一：{cat}')
        colors[cat] = shade; labels.add(norm)
        label(c['text_id'], text)
        e = take(c['swatch_id'], 'circle', 'rect'); swatches.add(e)
        require(color(e.get('fill')) == shade, f'图例颜色不符：{cat}')
        if e.tag == ns+'circle':
            num(e.get('r')); in_box(num(e.get('cx')), num(e.get('cy')))
        else:
            w, h = num(e.get('width')), num(e.get('height'))
            in_box(num(e.get('x','0')) + w/2, num(e.get('y','0')) + h/2)

    layer = take(m['point_group'], 'g')
    points = {}; set_points = set(layer)
    for e in layer:
        ident = e.get('id','')
        require(e.tag == ns+'circle' and e not in swatches and ident.startswith(prefix) and ident[len(prefix):],
                f'散点组只接受带指定 ID 的直接 circle 子元素：{ident}')
        num(e.get('r')); x,y = num(e.get('cx')),num(e.get('cy')); in_box(x,y)
        points[ident[len(prefix):]] = (x,y,color(e.get('fill')))
    for e in root.iter():
        if e.tag in (ns+'circle', ns+'rect'):
            require(e in swatches or e in set_points, '未声明的 circle/rect')

    seen = {}; errors = []
    with csv_path.open(encoding='utf-8-sig', newline='') as handle:
        rows = csv.reader(handle, strict=True); header = next(rows, [])
        require(len(header)==len(set(header)), 'CSV 表头重复')
        required = [key,group,axes[0][0],axes[1][0]]
        require(set(required) <= set(header), f'CSV 缺列：{set(required)-set(header)}')
        for row in rows:
            require(len(row)==len(header), f'CSV 第 {rows.line_num} 行字段数不符')
            d = dict(zip(header,row)); k = string(d[key]); cat = d[group]
            if k in seen:
                errors.append(f'{k!r}：' + ('重复主键' if seen[k]==row else '矛盾主键'))
                continue
            seen[k] = row
            require(cat in colors, f'{k!r} 分类未映射：{cat!r}')
            xy = []
            for col,lo,hi,p,q in axes:
                v = num(d[col]); require(lo <= v <= hi, f'{k!r} 的 {col} 超出范围')
                xy.append(p + ((v-lo)/(hi-lo))*(q-p))
            if k not in points:
                errors.append(f'{k!r}：漏画')
            else:
                x,y,c = points[k]
                if abs(x-xy[0])>tol or abs(y-xy[1])>tol:
                    errors.append(f'{k!r}：坐标不符，实际 {(x,y)}，预期 {tuple(xy)}')
                if c != colors[cat]:
                    errors.append(f'{k!r}：点色与分类 {cat!r} 不符')
    require(seen, '原始 CSV 没有数据行')
    errors.extend(f'{k!r}：多画' for k in sorted(points.keys()-seen.keys()))
    require(not errors, '\n'.join(errors)); return len(points)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog='CSV 使用 UTF-8、逗号和唯一表头；散点 ID = id_prefix + 原始主键。pixels 是 viewBox 用户坐标，按 domain 两端依序指定。轴题须为 label (unit)，无单位时仅 label。仅支持无 CSS/变换的静态 SVG 子集；不核验字形、文字遮挡或刻度线。')
    parser.add_argument('--example-mapping', action='store_true', help='输出可编辑的 JSON 示例')
    for name in ('csv','svg','mapping'):
        parser.add_argument(name, nargs='?', type=Path)
    args = parser.parse_args()
    if args.example_mapping:
        print(json.dumps(EXAMPLE, ensure_ascii=False, indent=2)); return
    if not all((args.csv,args.svg,args.mapping)):
        parser.error('需要 CSV SVG MAPPING 三个位置参数')
    print(f'核验通过：{check(args.csv,args.svg,args.mapping)} 个散点')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, ET.ParseError, csv.Error, OverflowError, LookupError, RecursionError) as exc:
        sys.exit(f'核验失败：{exc}')
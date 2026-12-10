#!/usr/bin/env python3
"""无坐标 JSON → 可编辑 SVG。仅支持有限的分层 DAG 和整数坐标 SVG 子集。"""
import json
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
from collections import defaultdict, deque
from itertools import combinations
from pathlib import Path

NS = 'http://www.w3.org/2000/svg'
TYPES = ('positive influence', 'inhibition', 'flow', 'association')
KINDS = ('groups', 'nodes', 'edges')
INK = '#374151'


class Problem(ValueError):
    def __init__(self, message, *ids):
        super().__init__(message)
        self.ids = ids


def need(condition, message, *ids):
    if not condition:
        raise Problem(message, *ids)


def unique(pairs):
    obj = {}
    for k, v in pairs:
        need(k not in obj, 'JSON 字段重复', k)
        obj[k] = v
    return obj


def ranks(s):
    # Kahn 拓扑排序；队列耗尽仍有入度时明确拒绝，不反复提升层级。
    degree = {n['id']: 0 for n in s['nodes']}
    rank = dict(degree)
    adj = defaultdict(list)
    for e in s['edges']:
        adj[e['source']].append(e['target'])
        degree[e['target']] += 1
    q = deque(v for v in degree if not degree[v])
    while q:
        a = q.popleft()
        for b in adj[a]:
            rank[b] = max(rank[b], rank[a] + 1)
            degree[b] -= 1
            if not degree[b]:
                q.append(b)
    need(not any(degree.values()), '存在回路（列出未能排序的节点）', *(v for v in degree if degree[v]))
    return rank


def load(path):
    s = json.loads(Path(path).read_text('utf-8-sig'), object_pairs_hook=unique)
    need(isinstance(s, dict) and {'nodes', 'edges'} <= s.keys() <= set(KINDS), '根字段应为 nodes、edges 和可选 groups')
    s.setdefault('groups', [])
    ids, members = set(), set()
    extra = {'nodes': set(), 'edges': {'source', 'target', 'type'}, 'groups': {'members'}}
    for k in KINDS:
        need(isinstance(s[k], list) and len(s[k]) <= 128, '各数组最多 128 项', k)
        for item in s[k]:
            i = item.get('id') if isinstance(item, dict) else None
            need(isinstance(i, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', i), '无效 ID', k)
            need(i not in ids, '规格 ID 重复', i)
            ids.add(i)
            need(set(item) == {'id', 'label', 'evidence'} | extra[k], '缺失或不支持的规格字段', i)
            for field in ('label', 'evidence'):
                val = item[field]
                need(isinstance(val, str) and val.strip() and len(val) <= 4096 and
                     all(c == '\n' or c.isprintable() for c in val), '需要非空可打印文本: ' + field, i)
            if k == 'groups':
                need('\n' not in item['label'], '组标题仅支持单行', i)
    nodes = {n['id'] for n in s['nodes']}
    need(nodes, '至少需要一个节点')
    for g in s['groups']:
        m = g['members']
        need(isinstance(m, list) and m and all(isinstance(v, str) and v in nodes for v in m), '无效分组成员', g['id'])
        need(len(m) == len(set(m)) and members.isdisjoint(m), '重复成员或嵌套分组', g['id'])
        members.update(m)
    for e in s['edges']:
        need(all(isinstance(e[k], str) and e[k] in nodes for k in ('source', 'target')), '边端点不存在', e['id'])
        need(e['type'] in TYPES, '不支持的关系类型', e['id'])
    ranks(s)
    return s


def text_width(line):
    return sum(18 if unicodedata.east_asian_width(c) in 'WFA' else 12 for c in line)


def layout(s):
    # 每组独占水平带，各列按最宽框递增；跨层边用虚拟行穿过中间列。
    rank = ranks(s)
    bands = {v: i for i, g in enumerate(s['groups']) for v in g['members']}
    cells, size = defaultdict(list), {}
    incoming, outgoing = defaultdict(list), defaultdict(list)
    for e in s['edges']:
        incoming[e['target']].append(e)
        outgoing[e['source']].append(e)
    for n in s['nodes']:
        v = n['id']; lines = n['label'].split('\n')
        band = bands.setdefault(v, len(s['groups']))
        cells[rank[v], band].append(v)
        size[v] = (max(100, max(map(text_width, lines)) + 32),
                   max(60, 20 * len(lines) + 24, 20 * (1 + max(len(incoming[v]), len(outgoing[v])))))
    chains = {}
    for e in s['edges']:
        a, b = e['source'], e['target']; chain = [a]
        for r in range(rank[a] + 1, rank[b]):
            key = (e['id'], r)
            cells[r, bands[a]].append(key); size[key] = (0, 20); chain.append(key)
        chains[e['id']] = chain + [b]
    tops = {}; y = 48
    for band in sorted(set(bands.values())):
        tops[band] = y
        y += max(sum(size[v][1] + 32 for v in vs) for (r, B), vs in cells.items() if band == B) + 64
    columns = {}; boxes = {}; x = 48
    for r in range(max(rank.values()) + 1):
        width = max(size[v][0] for (R, band), vs in cells.items() if R == r for v in vs)
        columns[r] = (x, x + width)
        for (R, band), vs in cells.items():
            if R != r: continue
            yy = tops[band]
            for v in vs:
                w, h = size[v]; boxes[v] = (x, yy, x + w, yy + h); yy += h + 32
        count = sum(rank[e['source']] <= r < rank[e['target']] for e in s['edges'])
        x += width + 56 + 16 * count
    # 先按对端高度排序，再为同侧的每条边分配独立端口。
    ports = {}
    for key, side, other in ((incoming, 0, 'source'), (outgoing, 2, 'target')):
        for v, edges in key.items():
            box = boxes[v]
            for j, e in enumerate(sorted(edges, key=lambda t: (boxes[t[other]][1], t['id']))):
                ports[v, e['id']] = (box[side], (box[1] + box[3]) // 2 + 18*j - 9*(len(edges)-1))
    gaps = defaultdict(list); routes = defaultdict(list)
    for i, chain in chains.items():
        for r, (a, b) in enumerate(zip(chain, chain[1:]), rank[chain[0]]):
            def point(v, side):
                return ports[v, i] if isinstance(v, str) else (columns[v[1]][side], boxes[v][1] + 10)
            gaps[r].append((i, point(a, 1), point(b, 0)))
    for r, jumps in sorted(gaps.items()):
        # 上行从上往下分配通道，下行从下往上，减少扇入扇出交叉。
        jumps.sort(key=lambda t: (t[2][1] >= t[1][1], t[1][1] if t[2][1] < t[1][1] else -t[1][1], t[0]))
        for j, (i, a, b) in enumerate(jumps):
            mid = columns[r][1] + 24 + 16*j
            for p in (a, (mid, a[1]), (mid, b[1]), b):
                pts = routes[i]
                if pts and pts[-1] == p: continue
                if len(pts) >= 2 and any(pts[-2][k] == pts[-1][k] == p[k] for k in (0, 1)): pts.pop()
                pts.append(p)
    return {v: boxes[v] for v in rank}, routes


def element(parent, tag, **attrs):
    return ET.SubElement(parent, tag, {k: str(v) for k, v in attrs.items()})


def render(s):
    boxes, routes = layout(s)
    containers = {}
    for g in s['groups']:
        m = [boxes[v] for v in g['members']]; l = min(b[0] for b in m)-16
        containers[g['id']] = (l, min(b[1] for b in m)-34,
                               max(max(b[2] for b in m)+16, l+text_width(g['label'])+20), max(b[3] for b in m)+16)
    all_boxes = list(boxes.values()) + list(containers.values())
    w = max(b[2] for b in all_boxes)+40; h = max(b[3] for b in all_boxes)+40
    for pts in routes.values(): h = max(h, max(y for x, y in pts)+40)
    root = ET.Element('svg', xmlns=NS, width=str(w), height=str(h), viewBox=f'0 0 {w} {h}')
    # 先画容器、节点，再画连线及终端，目标边框不会盖住 T。
    for kind in KINDS:
        for item in s[kind]:
            i = item['id']; g = element(root, 'g', id=kind[:-1]+'-'+i)
            element(g, 'title').text = item['label']; element(g, 'desc').text = item['evidence']
            if kind != 'edges':
                group = kind == 'groups'; l,t,r,b = (containers if group else boxes)[i]
                element(g, 'rect', x=l, y=t, width=r-l, height=b-t, fill='none' if group else '#f8fafc', stroke=INK)
                for j,line in enumerate(item['label'].split('\n')):
                    element(g,'text', x=l+8 if group else (l+r)//2, y=t+22+j*20,
                            **{'text-anchor':'start' if group else 'middle','font-size':16}).text=line
                continue
            pts = routes[i]; x,y = pts[-1]; typ = item['type']; g.set('data-type', typ)
            element(g, 'polyline', points=' '.join(f'{a},{b}' for a,b in pts), fill='none', stroke=INK)
            if typ == 'association': continue
            d = f'M {x} {y-7} L {x} {y+7}' if typ == 'inhibition' else f'M {x-9} {y-6} L {x} {y} L {x-9} {y+6}'
            element(g,'path',d=d+(' Z' if typ=='flow' else ''), fill=INK if typ=='flow' else 'none', stroke=INK)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


# 以下检查器不调用布局或渲染函数。严格白名单避免漏算变换、样式或额外绘制内容。
def tag(el):
    return el.tag.removeprefix('{'+NS+'}') if el.tag.startswith('{'+NS+'}') else ''


def attrs(el, fields, i):
    need(set(el.attrib)==set(fields.split()), '缺少属性或出现不支持的 SVG 属性: '+tag(el), i)


def num(text, i):
    need(isinstance(text,str) and re.fullmatch(r'-?\d{1,9}',text,re.ASCII), '坐标必须为有限范围整数', i)
    return int(text)


def bounds(p,q):
    return min(p[0],q[0]), min(p[1],q[1]), max(p[0],q[0]), max(p[1],q[1])


def intersect(a,b):
    l,t,r,d = max(a[0],b[0]), max(a[1],b[1]), min(a[2],b[2]), min(a[3],b[3])
    return (l,t,r,d) if l<=r and t<=d else None


def terminal(el, typ, p, q, i):
    attrs(el,'d fill stroke',i)
    need(el.get('stroke')==INK and el.get('fill')==(INK if typ=='flow' else 'none'), '终端填充或描边不符',i)
    raw=el.get('d').replace(',',' ').split()
    codes = ['M','L'] if typ=='inhibition' else ['M','L','L']
    need(len(raw)==3*len(codes)+(typ=='flow') and (typ!='flow' or raw[-1]=='Z'), '终端路径类型不符',i)
    pts=[]
    for j,code in enumerate(codes):
        need(raw[3*j]==code,'终端仅支持显式绝对 M/L',i)
        pts.append(tuple(num(v,i) for v in raw[3*j+1:3*j+3]))
    # 在真实末段方向的局部坐标中，前向为正，法向为侧向。
    dx=(q[0]>p[0])-(q[0]<p[0]); dy=(q[1]>p[1])-(q[1]<p[1])
    local=[((x-q[0])*dx+(y-q[1])*dy, (y-q[1])*dx-(x-q[0])*dy) for x,y in pts]
    a,b=local[0],local[-1]
    need(a[0]==b[0] and a[1]==-b[1] and 3<=abs(a[1])<=12, '终端翼或横杠不对称、退化或偏离目标',i)
    if typ=='inhibition': need(a[0]==0,'T 横杠未垂直居中于目标锚点',i)
    else: need(local[1]==(0,0) and -16<=a[0]<=-3,'箭尖未在目标或指向错误',i)
    return (min(x for x,y in pts),min(y for x,y in pts),max(x for x,y in pts),max(y for x,y in pts))


def inspect_svg(s, data):
    # 不展开 DTD，不接受外部样式表处理指令。仅支持独立 UTF-8 SVG。
    text=data.decode('utf-8-sig'); text=re.sub(r'^<\?xml\s+[^?]*\?>','',text,count=1)
    need('<!' not in text and '<?' not in text,'不支持 DTD、处理指令或其他声明')
    root=ET.fromstring(text); need(tag(root)=='svg','根不是 SVG'); attrs(root,'width height viewBox','svg')
    w,h=(num(root.get(k),'svg') for k in ('width','height')); canvas=(0,0,w,h)
    need(w>0 and h>0 and root.get('viewBox').split()==['0','0',str(w),str(h)],'画布尺寸与 viewBox 不一致','svg')
    ids=set()
    for el in root.iter():
        if 'id' in el.attrib:
            i=el.get('id'); need(i not in ids,'SVG ID 重复',i); ids.add(i)
    expected={kind[:-1]+'-'+item['id']:(k,kind,item) for k,kind in enumerate(KINDS) for item in s[kind]}
    boxes,containers,routes,heads={},{},{},{}; layer=-1
    for g in root:
        key=g.get('id'); need(tag(g)=='g' and key in expected,'未知 SVG 图元或分组',key)
        k,kind,item=expected.pop(key); i=item['id']; edge=kind=='edges'; group=kind=='groups'
        need(k>=layer,'绘制次序可能遮盖图元',i); layer=k
        attrs(g,'id data-type' if edge else 'id',i)
        shapes=list(g); labels=item['label'].split('\n'); typ=item.get('type')
        tags=(['polyline']+([] if typ=='association' else ['path'])) if edge else ['rect']+['text']*len(labels)
        need([tag(el) for el in shapes]==['title','desc']+tags and all(len(el)==0 for el in shapes), '图元缺失、多余或类型错误',i)
        for el,field in zip(shapes,('label','evidence')):
            attrs(el,'',i); need(el.text==item[field],field+' 与规格不符',i)
        shape=shapes[2]
        if not edge:
            attrs(shape,'x y width height fill stroke',i)
            x,y,bw,bh=(num(shape.get(a),i) for a in ('x','y','width','height')); box=(x,y,x+bw,y+bh)
            need(bw>0 and bh>0 and intersect(box,canvas)==box,'框越界或退化',i)
            need(shape.get('stroke')==INK and shape.get('fill')==('none' if group else '#f8fafc'),'不支持的框样式',i)
            (containers if group else boxes)[i]=box
            last_y=None
            for el,line in zip(shapes[3:],labels):
                attrs(el,'x y text-anchor font-size',i); tx,ty=(num(el.get(a),i) for a in ('x','y'))
                need((el.text or '')==line and el.get('text-anchor')==('start' if group else 'middle') and el.get('font-size')=='16','标签不符',i)
                tw=text_width(line); left=tx if group else tx-tw/2
                need(x<=left and left+tw<=x+bw and y+16<=ty<=y+(24 if group else bh) and (last_y is None or ty-last_y>=16),'标签越框或重叠',i); last_y=ty
            continue
        need(g.get('data-type')==typ,'边类型不符',i); attrs(shape,'points fill stroke',i)
        need(shape.get('fill')=='none' and shape.get('stroke')==INK,'连线不可见或不支持',i)
        pts=[]
        for pair in shape.get('points').split():
            xy=pair.split(','); need(len(xy)==2,'折点应为 x,y',i); p=tuple(num(v,i) for v in xy)
            need(0<=p[0]<=w and 0<=p[1]<=h,'折点越界',i); pts.append(p)
        need(2<=len(pts)<=512,'折点数量不支持',i)
        for p,q in zip(pts,pts[1:]): need((p[0]==q[0]) != (p[1]==q[1]),'非正交或零长度线段',i)
        routes[i]=pts
        if typ!='association': heads[i]=terminal(shapes[3],typ,pts[-2],pts[-1],i)
    need(not expected,'SVG 缺失对象',*expected)
    for (a,A),(b,B) in combinations(boxes.items(),2): need(not intersect(A,B),'节点重叠或接触',a,b)
    for g in s['groups']:
        i=g['id']; G=containers[i]
        for n,B in boxes.items():
            if n in g['members']: need(G[0]<B[0] and G[1]+24<=B[1] and G[2]>B[2] and G[3]>B[3],'未完整包围成员或侵入标题栏',i,n)
            else: need(not intersect(G,B),'分组包含或侵入非成员',i,n)
    for (a,A),(b,B) in combinations(containers.items(),2): need(not intersect(A,B),'分组相交',a,b)
    segments=[]
    for e in s['edges']:
        i=e['id']; a,b=e['source'],e['target']; pts=routes[i]; A,B=boxes[a],boxes[b]
        need(pts[0][0]==A[2] and A[1]<pts[0][1]<A[3] and pts[1][0]>A[2],'源锚点须从右侧向外',i,a)
        end=pts[-1]; need(end[0]==B[0] and B[1]<end[1]<B[3] and pts[-2][0]<B[0],'目标锚点须从外部进入左侧',i,b)
        for j,(p,q) in enumerate(zip(pts,pts[1:])):
            S=bounds(p,q)
            for n,N in boxes.items():
                hit=intersect(S,N)
                if not hit: continue
                need((j==0 and n==a and hit==p+p) or (j==len(pts)-2 and n==b and hit==q+q),'连线穿过或触碰节点',i,n)
            for other,idx,O in segments:
                hit=intersect(S,O)
                if not hit or (other==i and idx==j-1 and hit==p+p): continue
                raise Problem('连线交叉、接触或共线重叠',i,other)
            segments.append((i,j,S))
        if i in heads:
            H=heads[i]; need(intersect(H,canvas)==H and B[1]<H[1]<=H[3]<B[3],'终端越过目标侧边或画布',i,b)
            for n,N in boxes.items():
                if n!=b: need(not intersect(H,N),'终端碰到其他节点',i,n)
    for i,H in heads.items():
        for other,j,S in segments:
            if other!=i or j!=len(routes[i])-2: need(not intersect(H,S),'终端与其他线段相交',i,other)
    for (i,H),(j,J) in combinations(heads.items(),2): need(not intersect(H,J),'终端重叠',i,j)
    return {'ok':True,'nodes':len(boxes),'edges':len(routes),'groups':len(containers)}


def main():
    mode=sys.argv[1:2]
    try:
        need(len(sys.argv)==4 and mode in (['compile'],['check']),'用法: diagram.py compile SPEC SVG | check SPEC SVG')
        src,dst=map(Path,sys.argv[2:]); need(src.resolve()!=dst.resolve(),'规格与 SVG 不得同一路径')
        s=load(src); compiling=mode==['compile']
        data=render(s) if compiling else dst.read_bytes()
        result=inspect_svg(s,data)
        if compiling: dst.write_bytes(data)
        result['svg']=str(dst)
    except (OSError,ValueError,ET.ParseError,RecursionError) as exc:
        result={'ok':False,'error':str(exc),'ids':getattr(exc,'ids',())}
        if mode==['compile']: result['hint']='请核对输入和路径；布线失败时请修正规格（可调整同层节点顺序或拆图）后重新编译。'
    print(json.dumps(result,ensure_ascii=True))
    return 0 if result['ok'] else 1


if __name__=='__main__': sys.exit(main())

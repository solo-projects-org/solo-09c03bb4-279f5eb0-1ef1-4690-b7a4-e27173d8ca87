"""图构建与查询：同义链并查集归并、成环检测、真实闭环取证、下位层 BFS。

环的判定口径（与退回诊断一致）：

* 上下位记录按 CSV 列序 ``broader -> narrower`` 是有向的“向下”关系；
  同义对照两端等价、可双向走。
* 可退回的环是混合图上的一条真实闭合走法，且至少含一步上下位；
  其中所有上下位步必须**统一向上**（逆着 CSV 方向，下位→上位）或
  **统一向下**（顺着 CSV 方向，上位→下位），同义步不限方向。
* 仅由同义边围成的圈（例如三条同义对照首尾相接）只做归并，不成环退回。

算法全部为线性量级：

1. 并查集按同义链归组（O(V+S)）；
2. 组间上下位有向图用迭代 Kosaraju 求 SCC，一次性判定是否有环
   （O(G+E)，不使用递归，数千层链不会爆栈）；
3. 取“编号最小且落在环上”的上下位记录作为锚边，一次 BFS 取回
   组图上的剩余环弧（O(G+E)）；
4. 同义图一次性建生成森林，环内各组的同义衔接沿树路径还原
   （O(S + 输出步数)）。

不再为每条上下位关系各跑一次全图 BFS。
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from .domain import CycleStep, Edge, SynLink, library_of


class CycleError(Exception):
    """候选词表出现上下位环（含上位与下位被同义链归到同组的情况）。"""

    def __init__(self, message: str, steps: list[CycleStep],
                 *, direction: str = "up", meta: dict | None = None):
        super().__init__(message)
        self.steps = steps
        # 证据中上下位步的统一方向："up"（本实现固定按向上口径输出）。
        self.direction = direction
        self.meta = meta or {}


class _DSU:
    def __init__(self, items: set[str]):
        self.parent = {x: x for x in items}

    def find(self, x: str) -> str:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _syn_step(link: SynLink, from_code: str, to_code: str) -> CycleStep:
    return CycleStep(
        kind="synonym", source=link.source, line=link.line,
        from_code=from_code, to_code=to_code, direction="synonym",
        detail=f"同义对照（{link.source} 第{link.line}行）：{link.code_a} ≡ {link.code_b}",
    )


def _hier_step(edge: Edge, from_code: str, to_code: str, direction: str) -> CycleStep:
    relation = "下位→上位" if direction == "up" else "上位→下位"
    return CycleStep(
        kind="hierarchy", source=edge.source, line=edge.line,
        from_code=from_code, to_code=to_code, direction=direction,
        detail=(f"上下位（{edge.source} 第{edge.line}行，{relation}）："
                f"{edge.narrower} 的上位是 {edge.broader}"),
    )


# ---------------------------------------------------------------------------
# 证据核对：服务端与网页历史标记共用同一套不变量
# ---------------------------------------------------------------------------

def _step_field(step, name: str, default=None):
    if isinstance(step, CycleStep):
        return getattr(step, name, default)
    if isinstance(step, dict):
        return step.get(name, default)
    return getattr(step, name, default)


def verify_cycle_steps(steps) -> dict:
    """核对一条环路证据是否可据以更正 CSV。

    可核对要求：非空；每步有起止码；相邻步首尾相接；末步回到首步起点；
    至少含一步上下位；所有上下位步方向统一（全 ``up`` 或全 ``down``）。
    旧版证据若上下位混向或未闭合，这里会给出具体原因，网页据此标
    “不可核对”，但原始记录仍保留展示。
    """
    result = {
        "verifiable": False,
        "reasons": [],
        "hierarchy_direction": None,
        "step_count": 0,
        "start": None,
        "end": None,
    }
    if not steps:
        result["reasons"].append("没有环路步骤记录")
        return result

    norm = list(steps)
    result["step_count"] = len(norm)
    first_from = _step_field(norm[0], "from_code")
    last_to = _step_field(norm[-1], "to_code")
    result["start"] = first_from
    result["end"] = last_to

    for i, st in enumerate(norm):
        frm = _step_field(st, "from_code")
        to = _step_field(st, "to_code")
        if not frm or not to:
            result["reasons"].append(f"第 {i + 1} 步缺少起止主题码")
        if i > 0:
            prev_to = _step_field(norm[i - 1], "to_code")
            if prev_to != frm:
                result["reasons"].append(
                    f"第 {i} 步与第 {i + 1} 步首尾不接："
                    f"{prev_to} ≠ {frm}")

    if last_to != first_from:
        result["reasons"].append(
            f"证据未闭合：起点 {first_from}，末步终点 {last_to}，"
            "没有回到起点")

    hier_dirs = {
        _step_field(st, "direction")
        for st in norm
        if _step_field(st, "kind") == "hierarchy"
    }
    hier_dirs.discard(None)
    if not hier_dirs:
        result["reasons"].append("证据中没有上下位关系步骤，仅同义成圈不应退回")
    elif len(hier_dirs) > 1:
        result["reasons"].append(
            f"上下位方向混向（{sorted(hier_dirs)}）：闭环内各上下位步必须统一向上或统一向下")
    else:
        result["hierarchy_direction"] = next(iter(hier_dirs))

    result["verifiable"] = not result["reasons"]
    return result


# ---------------------------------------------------------------------------
# 组间有向图：迭代 Kosaraju 求 SCC + 锚边回环
# ---------------------------------------------------------------------------

def _group_graph(edges: tuple[Edge, ...], code_to_group: dict[str, int]):
    """构建组间有向邻接（按 edge id 递增，确定性）与反向邻接。"""
    gids = sorted(set(code_to_group.values()))
    adj: dict[int, list[tuple[int, int]]] = {g: [] for g in gids}
    radj: dict[int, list[tuple[int, int]]] = {g: [] for g in gids}
    for e in edges:  # edges 已按 id 顺序排列
        gb = code_to_group[e.broader]
        gn = code_to_group[e.narrower]
        adj[gb].append((gn, e.id))
        radj[gn].append((gb, e.id))
    return adj, radj


def _cyclic_components(
    adj: dict[int, list[tuple[int, int]]],
    radj: dict[int, list[tuple[int, int]]],
    edges: tuple[Edge, ...],
    code_to_group: dict[str, int],
) -> tuple[dict[int, int], set[int]]:
    """迭代 Kosaraju：返回 (组->SCC id, 含环的 SCC id 集合)。

    SCC 规模 >1，或单点存在组内自环（一条上下位的两端被同义归到同组），
    都算含环。全程显式栈，数千层链也不会递归爆栈。
    """
    # 第一遍：按完成顺序记录节点。
    seen: set[int] = set()
    order: list[int] = []
    for root in adj:  # adj 的键已排序
        if root in seen:
            continue
        seen.add(root)
        stack: list[tuple[int, int]] = [(root, 0)]
        while stack:
            v, idx = stack[-1]
            nbrs = adj.get(v, ())
            if idx < len(nbrs):
                to, _eid = nbrs[idx]
                stack[-1] = (v, idx + 1)
                if to not in seen:
                    seen.add(to)
                    stack.append((to, 0))
            else:
                order.append(v)
                stack.pop()

    # 第二遍：在反向图上按完成逆序分配 SCC。
    comp: dict[int, int] = {}
    cid = 0
    for root in reversed(order):
        if root in comp:
            continue
        comp[root] = cid
        stack = [root]
        while stack:
            v = stack.pop()
            for to, _eid in radj.get(v, ()):
                if to not in comp:
                    comp[to] = cid
                    stack.append(to)
        cid += 1

    sizes: dict[int, int] = {}
    for g, c in comp.items():
        sizes[c] = sizes.get(c, 0) + 1
    cyclic = {c for c, n in sizes.items() if n > 1}
    for e in edges:
        gb = code_to_group[e.broader]
        gn = code_to_group[e.narrower]
        if gb == gn:  # 上下位两端落在同一同义组 -> 组图自环
            cyclic.add(comp[gb])
    return comp, cyclic


def _group_path_edge_ids(
    adj: dict[int, list[tuple[int, int]]], start: int, target: int,
) -> list[int] | None:
    """在组图上 BFS 求 start -> target 的一条确定性路径，返回 edge id 序列。

    start == target（锚边本身是自环）时返回空列表。
    """
    if start == target:
        return []
    parent: dict[int, tuple[int, int]] = {start: (-1, -1)}
    queue: deque[int] = deque([start])
    while queue:
        v = queue.popleft()
        if v == target:
            break
        for to, eid in adj.get(v, ()):
            if to not in parent:
                parent[to] = (v, eid)
                queue.append(to)
    if target not in parent:
        return None
    ids: list[int] = []
    cur = target
    while cur != start:
        prev, eid = parent[cur]
        ids.append(eid)
        cur = prev
    ids.reverse()
    return ids


# ---------------------------------------------------------------------------
# 同义生成森林：一次性建图，环内衔接路径沿树还原
# ---------------------------------------------------------------------------

def _synonym_forest(links: tuple[SynLink, ...]):
    """对同义边做一次迭代 BFS 建生成森林。

    返回 (syn_parent, syn_depth, syn_adj)：
    syn_parent[code] = (父码, 使用的 SynLink id)；根节点不在表中。
    """
    syn_adj: dict[str, list[tuple[str, int]]] = {}
    for s in links:  # 按 id 顺序加入，邻接顺序确定
        syn_adj.setdefault(s.code_a, []).append((s.code_b, s.id))
        syn_adj.setdefault(s.code_b, []).append((s.code_a, s.id))

    parent: dict[str, tuple[str, int]] = {}
    depth: dict[str, int] = {}
    for root in sorted(syn_adj):
        if root in depth:
            continue
        depth[root] = 0
        queue: deque[str] = deque([root])
        while queue:
            cur = queue.popleft()
            for nxt, lid in syn_adj.get(cur, ()):
                if nxt in depth:
                    continue
                depth[nxt] = depth[cur] + 1
                parent[nxt] = (cur, lid)
                queue.append(nxt)
    return parent, depth


def _synonym_path_legs(
    u: str, v: str,
    syn_parent: dict[str, tuple[str, int]],
    syn_depth: dict[str, int],
) -> list[tuple[str, str, int]]:
    """沿同义生成树还原 u -> v 的有序走法，元素为 (from_code, to_code, link_id)。

    u、v 必须属于同一同义组（调用方按组图环保证）。路径长度即证据步数，
    复杂度 O(路径长度)。
    """
    if u == v:
        return []
    legs: list[tuple[str, str, int]] = []
    a, b = u, v

    while syn_depth[a] > syn_depth[b]:
        p, lid = syn_parent[a]
        legs.append((a, p, lid))
        a = p

    b_up: list[tuple[str, str, int]] = []
    while syn_depth[b] > syn_depth[a]:
        p, lid = syn_parent[b]
        b_up.append((b, p, lid))
        b = p

    while a != b:
        pa, la = syn_parent[a]
        legs.append((a, pa, la))
        a = pa
        pb, lb = syn_parent[b]
        b_up.append((b, pb, lb))
        b = pb

    # b 一侧记录的是“向祖先爬”的方向，还原成 LCA -> v 的下行顺序。
    for child, par, lid in reversed(b_up):
        legs.append((par, child, lid))
    return legs


# ---------------------------------------------------------------------------
# 真实闭环取证
# ---------------------------------------------------------------------------

# 内部走法腿：(kind "h"/"s", 记录 id, from_code, to_code, direction)
_Leg = tuple[str, int, str, str, str]


def _render_leg(leg: _Leg, edge_by_id: dict[int, Edge],
                link_by_id: dict[int, SynLink]) -> CycleStep:
    kind, rid, frm, to, direction = leg
    if kind == "h":
        return _hier_step(edge_by_id[rid], frm, to, direction)
    return _syn_step(link_by_id[rid], frm, to)


def _flip_leg(leg: _Leg) -> _Leg:
    """把一步反方向走一遍：上下位 up<->down，同义仍为 synonym。"""
    kind, rid, frm, to, direction = leg
    if kind == "h":
        return (kind, rid, to, frm, "up" if direction == "down" else "down")
    return (kind, rid, to, frm, "synonym")


def find_real_cycle(
    edges: tuple[Edge, ...],
    links: tuple[SynLink, ...],
    code_to_group: dict[str, int],
) -> CycleError | None:
    """在候选词表中找一条真实闭环并构造退回诊断。

    找不到任何组间环时返回 None（调用方据此发布；纯同义圈不会走到这里）。
    找到时返回带 ``CycleStep`` 证据的 :class:`CycleError`；证据固定按
    “上下位统一向上”的口径输出，且每步首尾相接、回到起点。
    """
    adj, radj = _group_graph(edges, code_to_group)
    comp, cyclic_comps = _cyclic_components(adj, radj, edges, code_to_group)
    if not cyclic_comps:
        return None

    # 落在环上的上下位边：两端同属一个含环 SCC（自环也包含）。
    cycle_edge_ids = {
        e.id for e in edges
        if comp[code_to_group[e.broader]] == comp[code_to_group[e.narrower]]
        and comp[code_to_group[e.broader]] in cyclic_comps
    }
    if not cycle_edge_ids:  # 理论兜底，cyclic_comps 非空时必有自环或 SCC 内边
        return None

    # 确定性锚边：候选记录顺序中编号最小的环上上下位记录。
    anchor = next(e for e in edges if e.id in cycle_edge_ids)
    gb_anchor = code_to_group[anchor.broader]
    gn_anchor = code_to_group[anchor.narrower]

    path_ids = _group_path_edge_ids(adj, gn_anchor, gb_anchor)
    if path_ids is None:  # 不应发生：锚边在含环 SCC 内
        return None
    edge_by_id = {e.id: e for e in edges}
    arc_edges: list[Edge] = [anchor] + [edge_by_id[eid] for eid in path_ids]

    syn_parent, syn_depth = _synonym_forest(links)
    link_by_id = {s.id: s for s in links}

    # 先构造“上下位统一向下”的闭合走法 W：每条环弧顺 CSV 方向走，
    # 弧与弧之间在同一同义组内沿同义树路径衔接。
    down_legs: list[_Leg] = []
    synonym_leg_count = 0
    for i, e in enumerate(arc_edges):
        down_legs.append(("h", e.id, e.broader, e.narrower, "down"))
        nxt = arc_edges[(i + 1) % len(arc_edges)]
        for u, v, lid in _synonym_path_legs(
            e.narrower, nxt.broader, syn_parent, syn_depth,
        ):
            down_legs.append(("s", lid, u, v, "synonym"))
            synonym_leg_count += 1

    # 转换成统一向上的展示口径：锚边反向步打头（与编目习惯的
    # “下位→上位”追溯一致），其余步按 W 的逆序逐条反向。
    up_legs: list[_Leg] = [_flip_leg(down_legs[0])]
    up_legs.extend(_flip_leg(leg) for leg in reversed(down_legs[1:]))
    steps = [_render_leg(leg, edge_by_id, link_by_id) for leg in up_legs]

    check = verify_cycle_steps(steps)
    # 构造逻辑保证可核对；若核对失败属于实现缺陷，仍抛出但附带核对原因，
    # 便于上层日志/测试暴露问题。
    meta = {
        "verifiable": check["verifiable"],
        "verify_reasons": check["reasons"],
        "hierarchy_direction": "up",
        "step_count": len(steps),
        "hierarchy_step_count": sum(1 for s in steps if s.kind == "hierarchy"),
        "synonym_step_count": sum(1 for s in steps if s.kind == "synonym"),
        "arc_count": len(arc_edges),
        "anchor_source": anchor.source,
        "anchor_line": anchor.line,
        "start_code": steps[0].from_code if steps else None,
        "return_code": steps[-1].to_code if steps else None,
    }
    start = steps[0].from_code if steps else anchor.narrower
    end = steps[-1].to_code if steps else start
    message = (
        "换报被退回：候选词表的上下位关系成环，已从本次候选词表定位一条"
        f"真实闭环（{meta['hierarchy_step_count']} 步上下位统一向上"
        + (f"、{meta['synonym_step_count']} 步同义衔接" if synonym_leg_count else "")
        + f"）：从 {start} 出发，逐步经源文件行号可核对，最终回到 {end}。"
        "请按下列步骤逐条更正 CSV 后重新换报。"
    )
    return CycleError(message, steps, direction="up", meta=meta)


@dataclass(frozen=True)
class Graph:
    """一次成功换报后发布的不可变词表快照。"""

    edges: tuple[Edge, ...]
    links: tuple[SynLink, ...]
    code_to_group: dict[str, int]
    group_members: dict[int, tuple[str, ...]]
    known_codes: frozenset[str]
    libraries: tuple[str, ...]
    group_adj: dict[int, frozenset[int]] = field(default_factory=dict)


def build_graph(edges: list[Edge], links: list[SynLink]) -> Graph:
    """重排记录 id、做同义归并并检测成环；有环抛 CycleError。"""
    edges = [Edge(id=i, **{k: getattr(e, k) for k in ("broader", "narrower", "source", "line")})
             for i, e in enumerate(edges)]
    links = [SynLink(id=i, **{k: getattr(s, k) for k in ("code_a", "code_b", "source", "line")})
             for i, s in enumerate(links)]

    codes: set[str] = set()
    for e in edges:
        codes.add(e.broader)
        codes.add(e.narrower)
    for s in links:
        codes.add(s.code_a)
        codes.add(s.code_b)

    # 1) 沿同义链并查集归为一个主题组。
    dsu = _DSU(codes)
    for s in links:
        dsu.union(s.code_a, s.code_b)
    roots = {c: dsu.find(c) for c in codes}
    root_to_gid: dict[str, int] = {}
    code_to_group: dict[str, int] = {}
    for c in sorted(codes):
        r = roots[c]
        if r not in root_to_gid:
            root_to_gid[r] = len(root_to_gid)
        code_to_group[c] = root_to_gid[r]
    members: dict[int, list[str]] = {}
    for c, gid in code_to_group.items():
        members.setdefault(gid, []).append(c)
    group_members = {gid: tuple(sorted(v)) for gid, v in sorted(members.items())}

    # 2) 一次性判环 + 取证：组图 SCC 判定，锚边 BFS 取真实闭环，
    #    并沿同义森林补齐组内衔接，输出首尾闭合、方向统一的逐步证据。
    cycle = find_real_cycle(tuple(edges), tuple(links), code_to_group)
    if cycle is not None:
        raise cycle

    # 3) 无环：构建组间邻接供查词 BFS。
    group_adj: dict[int, set[int]] = {gid: set() for gid in group_members}
    for e in edges:
        gb = code_to_group[e.broader]
        gn = code_to_group[e.narrower]
        if gb != gn:
            group_adj[gb].add(gn)
            group_adj.setdefault(gn, set())

    libraries = tuple(sorted({library_of(c) for c in codes}))
    return Graph(
        edges=tuple(edges),
        links=tuple(links),
        code_to_group=code_to_group,
        group_members=group_members,
        known_codes=frozenset(codes),
        libraries=libraries,
        group_adj={g: frozenset(ns) for g, ns in group_adj.items()},
    )


def query_subject(graph: Graph, code: str) -> dict:
    """输入一个在用主题码，按馆列出同组代码与各层下位码，每个码只列一次。"""
    if code not in graph.known_codes:
        raise KeyError(code)
    g0 = graph.code_to_group[code]

    # 组图 BFS：层次即隔了多少层上下位关系。
    level = {g0: 0}
    queue = [g0]
    head = 0
    while head < len(queue):
        cur = queue[head]
        head += 1
        for nxt in graph.group_adj.get(cur, frozenset()):
            if nxt not in level:
                level[nxt] = level[cur] + 1
                queue.append(nxt)

    code_level = {c: level[gid] for c, gid in graph.code_to_group.items() if gid in level}
    same_group = sorted(graph.group_members[g0])

    by_library: dict[str, dict] = {}
    for lib in graph.libraries:
        by_library[lib] = {"same_group": [], "narrower": []}
    for c in same_group:
        by_library[library_of(c)]["same_group"].append(c)

    max_level = max(level.values(), default=0)
    level_rows: list[dict] = []
    for lv in range(1, max_level + 1):
        codes_at = sorted(c for c, g in code_level.items() if g == lv)
        if not codes_at:
            continue
        level_rows.append({"level": lv, "codes": codes_at})
        for c in codes_at:
            by_library[library_of(c)]["narrower"].append({"level": lv, "code": c})

    return {
        "query": code,
        "group_id": g0,
        "group_codes": same_group,
        "narrower_levels": level_rows,
        "by_library": by_library,
    }

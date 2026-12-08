"""图构建与查询：同义链并查集归并、成环检测、下位层 BFS。"""
from __future__ import annotations

from dataclasses import dataclass, field

from .domain import CycleStep, Edge, SynLink, library_of


class CycleError(Exception):
    """换报后归并图出现上下位环（含上位与下位落进同一同义组的情况）。"""

    def __init__(self, message: str, steps: list[CycleStep]):
        super().__init__(message)
        self.steps = steps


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


def _tarjan_cyclic_groups(pairs: set[tuple[int, int]]) -> set[int]:
    """对组间有向图跑 Tarjan，返回处在环中的组 id（含自环）。"""
    adj: dict[int, list[int]] = {}
    for a, b in pairs:
        adj.setdefault(a, []).append(b)
        adj.setdefault(b, [])
    index: dict[int, int] = {}
    lowlink: dict[int, int] = {}
    stack: list[int] = []
    on_stack: set[int] = set()
    counter = 0
    cyclic: set[int] = set()

    def strongconnect(v: int) -> None:
        nonlocal counter
        index[v] = lowlink[v] = counter
        counter += 1
        stack.append(v)
        on_stack.add(v)
        for w in adj[v]:
            if w not in index:
                strongconnect(w)
                lowlink[v] = min(lowlink[v], lowlink[w])
            elif w in on_stack:
                lowlink[v] = min(lowlink[v], index[w])
        if lowlink[v] == index[v]:
            component = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                component.append(w)
                if w == v:
                    break
            if len(component) > 1 or (v, v) in pairs:
                cyclic.update(component)

    for node in list(adj):
        if node not in index:
            strongconnect(node)
    return cyclic


def _build_undirected_adjacency(
    edges: tuple[Edge, ...], links: tuple[SynLink, ...],
) -> dict[str, list[tuple[str, tuple[str, int], str]]]:
    """无向邻接：上下位两个方向都收（标注 up/down），同义两边互通。"""
    adj: dict[str, list[tuple[str, tuple[str, int], str]]] = {}
    for e in edges:
        adj.setdefault(e.narrower, []).append((e.broader, ("h", e.id), "up"))
        adj.setdefault(e.broader, []).append((e.narrower, ("h", e.id), "down"))
    for s in links:
        adj.setdefault(s.code_a, []).append((s.code_b, ("s", s.id), "synonym"))
        adj.setdefault(s.code_b, []).append((s.code_a, ("s", s.id), "synonym"))
    return adj


def _bfs_undirected(
    start: str, target: str, skip_edge_id: int,
    adj: dict[str, list[tuple[str, tuple[str, int], str]]],
    edge_by_id: dict[int, Edge], link_by_id: dict[int, SynLink],
) -> list[CycleStep] | None:
    """无向 BFS：从 start 走到 target，只是不沿 id 为 skip_edge_id 的那条边扩展。"""
    parent: dict[str, tuple[str, tuple[str, int], str]] = {}
    visited = {start}
    queue = [start]
    head = 0
    reached = False
    while head < len(queue):
        cur = queue[head]
        head += 1
        if cur == target:
            reached = True
            break
        for nxt, ref, direction in adj.get(cur, []):
            if (ref[0] == "h" and ref[1] == skip_edge_id) or nxt in visited:
                continue
            visited.add(nxt)
            parent[nxt] = (cur, ref, direction)
            queue.append(nxt)
    if not reached:
        return None

    back: list[tuple[str, tuple[str, int], str]] = []
    cur = target
    while cur != start:
        prev, ref, direction = parent[cur]
        back.append((cur, ref, direction))
        cur = prev
    back.reverse()

    steps: list[CycleStep] = []
    cur = start
    for arrival, ref, direction in back:
        kind, rid = ref
        if kind == "h":
            steps.append(_hier_step(edge_by_id[rid], cur, arrival, direction))
        else:
            steps.append(_syn_step(link_by_id[rid], cur, arrival))
        cur = arrival
    return steps


def _find_directed_cycle(
    edges: tuple[Edge, ...], links: tuple[SynLink, ...],
    code_to_group: dict[str, int],
) -> tuple[Edge, list[CycleStep]]:
    """找一条真正落在环上的上下位边作为闭环边，并给出绕回原主题的有序路径。

    在把上下位与同义都视作无向边的图上，对每条上下位边判定：跳过该边后，
    仍能从它的下位走到它的上位，即说明它在一个环上。找到后把该边本身
    （下位→上位）作为末步补上，路径首尾都是闭环边的下位码，即“绕回原主题”。
    """
    edge_by_id = {e.id: e for e in edges}
    link_by_id = {s.id: s for s in links}
    adj = _build_undirected_adjacency(edges, links)

    # 自环优先：上位与下位被同义归到同一组，单条记录即构成环。
    self_loops = sorted(
        (e for e in edges if code_to_group[e.broader] == code_to_group[e.narrower]),
        key=lambda e: e.id,
    )
    if self_loops:
        e = self_loops[0]
        return e, [_hier_step(e, e.narrower, e.broader, "up")]

    # 其余按边 id 顺序：跳过自身后仍能从其上位无向走回下位，它就是闭环边。
    # 路径 = 闭环边（下位→上位）+ 绕行（上位→…→下位），末步绕回原主题（下位码）。
    for e in sorted(edges, key=lambda x: x.id):
        detour = _bfs_undirected(e.broader, e.narrower, e.id, adj, edge_by_id, link_by_id)
        if detour is not None:
            path = [_hier_step(e, e.narrower, e.broader, "up")] + detour
            return e, path

    # 理论兜底（Tarjan 已确认有环，正常不会走到）。
    e = edges[0]
    return e, [_hier_step(e, e.narrower, e.broader, "up")]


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

    # 2) 组间有向图，Tarjan 找含环的组（含上位/下位归到同组的自环）。
    group_pairs: set[tuple[int, int]] = set()
    for e in edges:
        gb = code_to_group[e.broader]
        gn = code_to_group[e.narrower]
        group_pairs.add((gb, gn))
    cyclic_groups = _tarjan_cyclic_groups(group_pairs)

    if cyclic_groups:
        closing, path = _find_directed_cycle(tuple(edges), tuple(links), code_to_group)
        gids = sorted({code_to_group[closing.broader], code_to_group[closing.narrower]})
        raise CycleError(
            "换报被退回：归并后的上下位关系成环"
            f"（主题组 {gids[0]}"
            + (f"、{gids[1]}" if len(gids) > 1 else "")
            + f"，绕回原主题 {closing.narrower}）",
            path,
        )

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

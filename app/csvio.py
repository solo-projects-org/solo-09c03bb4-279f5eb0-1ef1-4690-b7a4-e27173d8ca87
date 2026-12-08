"""CSV 解析。

上下位 CSV（按馆换报，两列，可带可选第三列备注）::

    broader,narrower
    LIBA:100,LIBA:101

同义对照 CSV（跨馆，两列，可带可选第三列备注）::

    code_a,code_b
    LIBA:101,LIBB:201
"""
from __future__ import annotations

import csv
import io

from .domain import Edge, SynLink, ValidationError, library_of, split_code

HIER_HEADERS = ({"broader", "narrower"}, {"上位", "下位"})
SYN_HEADERS = ({"code_a", "code_b"}, {"同义码a", "同义码b"}, {"code1", "code2"})


def _read_rows(text: str) -> tuple[list[str], list[tuple[int, list[str]]]]:
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        raise ValidationError("CSV 为空，连表头都没有")
    header = [h.strip() for h in rows[0][:2]]
    body = [(idx + 1, row) for idx, row in enumerate(rows[1:], start=1)
            if row and any(cell.strip() for cell in row)]
    return header, body


def _match_header(header: list[str], candidates: tuple[set[str], ...], kind: str) -> None:
    head = set(header)
    if not any(head == cand for cand in candidates):
        raise ValidationError(
            f"{kind} CSV 表头应为 {sorted(candidates[0])}，实际为 {header!r}"
        )


def _two_cells(row: list[str], line: int, kind: str) -> tuple[str, str]:
    cells = [c.strip() for c in row]
    if len(cells) < 2 or not cells[0] or not cells[1]:
        raise ValidationError(f"第 {line} 行：{kind}记录需要两列非空值，实际为 {row!r}")
    return cells[0], cells[1]


def parse_hierarchy(text: str, source: str, expected_library: str) -> list[Edge]:
    """解析某馆的上下位 CSV，并强制两码都属于该馆。"""
    header, body = _read_rows(text)
    _match_header(header, HIER_HEADERS, "上下位")
    edges: list[Edge] = []
    seen: set[tuple[str, str]] = set()
    for line, row in body:
        broader, narrower = _two_cells(row, line, "上下位")
        split_code(broader)
        split_code(narrower)
        for code in (broader, narrower):
            if library_of(code) != expected_library:
                raise ValidationError(
                    f"第 {line} 行：主题码 {code} 不属于馆 {expected_library}，"
                    "某馆换报的上下位关系只能包含本馆代码"
                )
        if broader == narrower:
            raise ValidationError(f"第 {line} 行：{broader} 不能把自己设为自己的上位")
        key = (broader, narrower)
        if key in seen:
            raise ValidationError(f"第 {line} 行：重复的上下位关系 {broader} -> {narrower}")
        seen.add(key)
        edges.append(Edge(id=0, broader=broader, narrower=narrower, source=source, line=line))
    if not edges:
        raise ValidationError("上下位 CSV 没有任何数据行")
    return edges


def parse_synonyms(text: str, source: str) -> list[SynLink]:
    """解析跨馆同义对照 CSV；同义两端必须来自不同馆。"""
    header, body = _read_rows(text)
    _match_header(header, SYN_HEADERS, "同义对照")
    links: list[SynLink] = []
    seen: set[frozenset[str]] = set()
    for line, row in body:
        a, b = _two_cells(row, line, "同义")
        split_code(a)
        split_code(b)
        if a == b:
            raise ValidationError(f"第 {line} 行：{a} 不能与自身建立同义对照")
        if library_of(a) == library_of(b):
            raise ValidationError(
                f"第 {line} 行：{a} 与 {b} 同属馆 {library_of(a)}，"
                "同义对照仅用于跨馆；同馆等价请直接使用同一个馆内编号"
            )
        key = frozenset((a, b))
        if key in seen:
            raise ValidationError(f"第 {line} 行：重复的同义对照 {a} <-> {b}")
        seen.add(key)
        links.append(SynLink(id=0, code_a=a, code_b=b, source=source, line=line))
    if not links:
        raise ValidationError("同义对照 CSV 没有任何数据行")
    return links

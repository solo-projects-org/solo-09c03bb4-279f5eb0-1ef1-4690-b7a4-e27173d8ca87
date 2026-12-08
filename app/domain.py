"""领域模型与校验：主题码、上下位记录、同义对照记录。

主题码由馆名和馆内编号组成，形如 ``LIBA:101``。馆名与编号都用冒号
``:`` 分隔，因此 CSV 中不需要单独的馆名列。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# 馆名：字母/下划线开头，只含字母数字下划线，避免与冒号冲突。
_LIB_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# 馆内编号：可见字符，不含逗号/冒号/空白之外的常见分隔；允许点和短横。
_NUM_RE = re.compile(r"^[^\s,:][^\s,:]*[^\s,:]$|^[^\s,:]$")


class ValidationError(ValueError):
    """单条 CSV 记录或整批换报数据不合法。"""


def split_code(code: str) -> tuple[str, str]:
    """把主题码拆成 (馆名, 馆内编号)。"""
    code = (code or "").strip()
    if ":" not in code:
        raise ValidationError(f"主题码 {code!r} 缺少馆名分隔符 ':'（应为 馆名:馆内编号）")
    lib, num = code.split(":", 1)
    lib, num = lib.strip(), num.strip()
    if not _LIB_RE.match(lib):
        raise ValidationError(f"主题码 {code!r} 的馆名 {lib!r} 不合法（字母/数字/下划线，字母或下划线开头）")
    if not num or not _NUM_RE.match(num):
        raise ValidationError(f"主题码 {code!r} 的馆内编号 {num!r} 不合法（不能为空，且不能含空白/逗号/冒号）")
    return lib, num


def library_of(code: str) -> str:
    return split_code(code)[0]


@dataclass(frozen=True)
class Edge:
    """一条上下位关系记录：broader 是 narrower 的上位。"""

    id: int
    broader: str
    narrower: str
    source: str          # 来源文件名
    line: int            # CSV 行号（含表头，首条数据为 2）


@dataclass(frozen=True)
class SynLink:
    """一条跨馆同义对照记录。"""

    id: int
    code_a: str
    code_b: str
    source: str
    line: int


@dataclass(frozen=True)
class CycleStep:
    """绕环路径上的一步，对应一条源记录。"""

    kind: str            # "hierarchy" | "synonym"
    source: str
    line: int
    from_code: str
    to_code: str
    direction: str       # hierarchy: "up"（下位→上位）/ "down"；synonym 固定 "synonym"
    detail: str          # 人类可读的源记录描述

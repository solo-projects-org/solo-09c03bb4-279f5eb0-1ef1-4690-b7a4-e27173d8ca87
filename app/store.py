"""已发布词表的内存状态 + JSON 快照持久化。

换报期间照常服务已发布词表：所有替换先基于候选数据构建并校验，
只有构建成功才原子切换状态；成环退回时旧快照原样保留，继续供数。
"""
from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .csvio import parse_hierarchy, parse_synonyms
from .domain import Edge, SynLink, ValidationError
from .graph import CycleError, Graph, build_graph, query_subject


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _records_from_dicts(raw_edges: list[dict], raw_links: list[dict]) -> tuple[list[Edge], list[SynLink]]:
    edges = [Edge(0, e["broader"], e["narrower"], e["source"], e["line"]) for e in raw_edges]
    links = [SynLink(0, s["code_a"], s["code_b"], s["source"], s["line"]) for s in raw_links]
    return edges, links


@dataclass
class HistoryEntry:
    seq: int
    time: str
    kind: str                 # hierarchy | synonym | bootstrap
    library: str | None
    filename: str
    status: str               # published | rejected
    detail: str
    cycle_steps: list[dict] = field(default_factory=list)
    # 新版环路证据的核对元信息（方向/步数/锚点等）；旧 state.json 无此键时取默认值。
    cycle_meta: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "seq": self.seq, "time": self.time, "kind": self.kind,
            "library": self.library, "filename": self.filename,
            "status": self.status, "detail": self.detail,
            "cycle_steps": self.cycle_steps,
            "cycle_meta": self.cycle_meta,
        }


class Store:
    MAX_HISTORY = 50

    def __init__(self, data_dir: str | os.PathLike = "data"):
        self._lock = threading.RLock()
        self._data_dir = Path(data_dir)
        self._snapshot = self._data_dir / "state.json"
        self._edges: list[Edge] = []
        self._links: list[SynLink] = []
        self._graph: Graph | None = None
        self._version = 0
        self._published_at: str | None = None
        self._history: list[HistoryEntry] = []
        self._seq = 0
        self._load()

    # ---------- 持久化 ----------
    def _load(self) -> None:
        if not self._snapshot.exists():
            return
        with self._snapshot.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        edges, links = _records_from_dicts(data.get("edges", []), data.get("synonyms", []))
        if not edges:
            return  # 空快照不恢复，等待样例或换报。
        self._edges, self._links = edges, links
        self._graph = build_graph(edges, links)
        self._version = data.get("version", 1)
        self._published_at = data.get("published_at", _now())
        self._seq = data.get("next_seq", 1)
        history_fields = set(HistoryEntry.__dataclass_fields__)
        for item in data.get("history", [])[-self.MAX_HISTORY:]:
            # 兼容原 state.json：旧记录没有 cycle_meta 等新字段时走默认值；
            # 忽略任何未知键，保证旧快照可启动、原记录保留。
            self._history.append(
                HistoryEntry(**{k: v for k, v in item.items() if k in history_fields})
            )

    def _save_locked(self) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self._version,
            "published_at": self._published_at,
            "next_seq": self._seq + 1,
            "edges": [
                {"broader": e.broader, "narrower": e.narrower,
                 "source": e.source, "line": e.line}
                for e in self._edges
            ],
            "synonyms": [
                {"code_a": s.code_a, "code_b": s.code_b,
                 "source": s.source, "line": s.line}
                for s in self._links
            ],
            "history": [h.as_dict() for h in self._history[-self.MAX_HISTORY:]],
        }
        tmp = self._snapshot.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self._snapshot)

    # ---------- 读操作（始终读已发布快照） ----------
    @property
    def lock(self) -> threading.RLock:
        return self._lock

    def snapshot(self) -> dict:
        with self._lock:
            g = self._graph
            return {
                "version": self._version,
                "published_at": self._published_at,
                "edge_count": len(self._edges),
                "synonym_count": len(self._links),
                "code_count": len(g.known_codes) if g else 0,
                "library_count": len(g.libraries) if g else 0,
                "libraries": list(g.libraries) if g else [],
                "group_count": len(g.group_members) if g else 0,
                "history": [h.as_dict() for h in reversed(self._history)],
            }

    def current_graph(self) -> Graph:
        with self._lock:
            if self._graph is None:
                raise ValidationError("当前还没有已发布词表，请先加载样例或提交换报 CSV")
            return self._graph

    def query(self, code: str) -> dict:
        return query_subject(self.current_graph(), code.strip())

    def hierarchy_csv(self) -> str:
        g = self.current_graph()
        lines = ["broader,narrower"]
        lines += [f"{e.broader},{e.narrower}" for e in sorted(g.edges, key=lambda e: (e.source, e.line))]
        return "\n".join(lines) + "\n"

    def synonym_csv(self) -> str:
        g = self.current_graph()
        lines = ["code_a,code_b"]
        lines += [f"{s.code_a},{s.code_b}" for s in sorted(g.links, key=lambda s: (s.source, s.line))]
        return "\n".join(lines) + "\n"

    # ---------- 写操作（整批替换 + 原子切换） ----------
    def _record_history_locked(self, **kw) -> HistoryEntry:
        self._seq += 1
        entry = HistoryEntry(seq=self._seq, time=_now(), **kw)
        self._history.append(entry)
        if len(self._history) > self.MAX_HISTORY:
            self._history = self._history[-self.MAX_HISTORY:]
        return entry

    def replace_hierarchy(self, text: str, library: str, filename: str) -> dict:
        """整批替换某馆上下位关系；失败退回，旧词表继续供数。"""
        with self._lock:
            old_graph = self._graph
            try:
                new_edges = parse_hierarchy(text, filename, library)
            except ValidationError as exc:
                entry = self._record_history_locked(
                    kind="hierarchy", library=library, filename=filename,
                    status="rejected", detail=str(exc))
                self._save_locked()
                return {"status": "rejected", "reason": str(exc), "seq": entry.seq,
                        "published_version": self._version}

            kept = [e for e in self._edges if not _edge_belongs(e, library)]
            candidate_edges = kept + new_edges
            try:
                graph = build_graph(candidate_edges, self._links)
            except CycleError as exc:
                steps = [vars(s) for s in exc.steps]
                entry = self._record_history_locked(
                    kind="hierarchy", library=library, filename=filename,
                    status="rejected", detail=str(exc),
                    cycle_steps=steps, cycle_meta=dict(exc.meta))
                self._save_locked()
                assert self._graph is old_graph
                return {"status": "rejected", "reason": str(exc),
                        "cycle_steps": steps, "cycle_meta": dict(exc.meta),
                        "seq": entry.seq, "published_version": self._version}

            self._edges = list(graph.edges)
            self._graph = graph
            self._publish_locked("hierarchy", library, filename,
                                 f"馆 {library} 整批换报 {len(new_edges)} 条上下位关系")
            return {"status": "published", "version": self._version,
                    "edge_count": len(self._edges), "synonym_count": len(self._links)}

    def replace_synonyms(self, text: str, filename: str) -> dict:
        """整份替换跨馆同义对照；撤掉旧对照后，主题组会按新对照重新归并/拆开。"""
        with self._lock:
            old_graph = self._graph
            if self._graph is None:
                raise ValidationError("当前还没有已发布词表，无法替换同义对照")
            try:
                new_links = parse_synonyms(text, filename)
            except ValidationError as exc:
                entry = self._record_history_locked(
                    kind="synonym", library=None, filename=filename,
                    status="rejected", detail=str(exc))
                self._save_locked()
                return {"status": "rejected", "reason": str(exc), "seq": entry.seq,
                        "published_version": self._version}

            try:
                graph = build_graph(self._edges, new_links)
            except CycleError as exc:
                steps = [vars(s) for s in exc.steps]
                entry = self._record_history_locked(
                    kind="synonym", library=None, filename=filename,
                    status="rejected", detail=str(exc),
                    cycle_steps=steps, cycle_meta=dict(exc.meta))
                self._save_locked()
                assert self._graph is old_graph
                return {"status": "rejected", "reason": str(exc),
                        "cycle_steps": steps, "cycle_meta": dict(exc.meta),
                        "seq": entry.seq, "published_version": self._version}

            self._links = list(graph.links)
            self._graph = graph
            self._publish_locked("synonym", None, filename,
                                 f"整份替换同义对照 {len(new_links)} 条")
            return {"status": "published", "version": self._version,
                    "edge_count": len(self._edges), "synonym_count": len(self._links)}

    def _publish_locked(self, kind: str, library: str | None, filename: str, detail: str) -> None:
        self._version += 1
        self._published_at = _now()
        self._record_history_locked(
            kind=kind, library=library, filename=filename,
            status="published", detail=detail)
        self._save_locked()

    def bootstrap_from_samples(self, hierarchy_files: dict[str, str], synonym_text: str | None) -> dict:
        """首次启动且无快照时，从样例 CSV 发布初始词表。"""
        with self._lock:
            if self._graph is not None:
                return {"status": "skipped", "reason": "已有已发布词表"}
            edges: list[Edge] = []
            for lib, (fname, text) in hierarchy_files.items():
                edges.extend(parse_hierarchy(text, fname, lib))
            links = parse_synonyms(synonym_text, "synonyms.csv") if synonym_text else []
            self._graph = build_graph(edges, links)
            self._edges = list(self._graph.edges)
            self._links = list(self._graph.links)
            self._publish_locked("bootstrap", None, "samples", "从样例 CSV 发布初始词表")
            return {"status": "published", "version": self._version,
                    "edge_count": len(self._edges), "synonym_count": len(self._links)}


def _edge_belongs(edge: Edge, library: str) -> bool:
    # 解析时已保证同一上下位文件两码同馆，这里检查 narrower 一侧即可。
    from .domain import library_of
    return library_of(edge.narrower) == library

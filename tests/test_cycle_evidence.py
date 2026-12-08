"""修复后的环路验环/取证契约测试。

覆盖任务要求：
- 真环与正常菱形同批时，证据必须指向真环且方向统一、首尾闭合；
- 上位/下位经同义链归同组时，证据要包含同义闭合路径（不再只报一条接不回的记录）；
- 仅同义成圈仍可归并发布；
- 数千层无环链可发布、长链+环取证为线性；
- 旧 state.json（混向/未闭合旧证据）可加载、原记录保留并被核对为不可核对；
- 新证据在重启后仍可查。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import csv_upload

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
ROOT = SAMPLES.parent


def verify_body(body: dict) -> dict:
    """用当前加载的 app.graph 核对响应里的证据。"""
    from app.graph import verify_cycle_steps
    return verify_cycle_steps(body.get("cycle_steps", []))


def assert_closed_uniform(steps: list[dict]) -> None:
    assert steps, "cycle_steps 不应为空"
    for a, b in zip(steps, steps[1:]):
        assert a["to_code"] == b["from_code"], (a, b)
    assert steps[-1]["to_code"] == steps[0]["from_code"]
    hier_dirs = {s["direction"] for s in steps if s["kind"] == "hierarchy"}
    assert hier_dirs in ({"up"}, {"down"}), hier_dirs
    assert any(s["kind"] == "hierarchy" for s in steps)
    for s in steps:
        assert s["source"] and s["line"] >= 1


DIAMOND_PLUS_CYCLE = (
    "broader,narrower\n"
    # 正常菱形 D0 -> D1/D2 -> D3：有向无环，旧算法可能误指此处
    "LIBA:D0,LIBA:D1\n"
    "LIBA:D0,LIBA:D2\n"
    "LIBA:D1,LIBA:D3\n"
    "LIBA:D2,LIBA:D3\n"
    # 另一处真正的有向闭环
    "LIBA:C1,LIBA:C2\n"
    "LIBA:C2,LIBA:C3\n"
    "LIBA:C3,LIBA:C1\n"
)


def test_diamond_branch_does_not_hijack_real_cycle_evidence(client):
    c, _ = client
    r = c.post("/api/replace/hierarchy", data={"library": "LIBA"},
               files={"file": ("diamond_plus_cycle.csv", DIAMOND_PLUS_CYCLE, "text/csv")})
    body = r.json()
    assert body["status"] == "rejected"
    assert "成环" in body["reason"]
    steps = body["cycle_steps"]
    assert_closed_uniform(steps)

    check = verify_body(body)
    assert check["verifiable"] is True, check["reasons"]
    assert check["hierarchy_direction"] == "up"
    assert body["cycle_meta"]["verifiable"] is True

    # 证据必须落在真正的 C 环分支上，不得引用菱形 D 分支的任何码。
    touched = {code for s in steps for code in (s["from_code"], s["to_code"])}
    assert touched <= {"LIBA:C1", "LIBA:C2", "LIBA:C3"}, touched
    assert all(s["source"] == "diamond_plus_cycle.csv" for s in steps)
    assert {s["line"] for s in steps} == {6, 7, 8}

    # 退回后旧词表照常供数，版本不变。
    s = c.get("/api/status").json()
    assert s["version"] == 1
    assert c.get("/api/query/LIBA:100").status_code == 200


def test_standard_hierarchy_cycle_evidence_is_verifiable(client):
    c, _ = client
    r = c.post("/api/replace/hierarchy", data={"library": "LIBA"},
               files=csv_upload(SAMPLES / "reject_hierarchy_LIBA_cycle.csv"))
    body = r.json()
    assert body["status"] == "rejected"
    steps = body["cycle_steps"]
    assert_closed_uniform(steps)
    check = verify_body(body)
    assert check["verifiable"] is True, check["reasons"]
    # 保持既有追溯口径：首步为锚边反向 101->100（向上），末步回到 101。
    assert steps[0]["from_code"] == "LIBA:101" and steps[0]["direction"] == "up"
    assert steps[-1]["to_code"] == "LIBA:101"
    assert len(steps) == 4


def test_synonym_induced_cycle_evidence_is_verifiable_with_provenance(client):
    c, _ = client
    r = c.post("/api/replace/synonyms",
               files=csv_upload(SAMPLES / "reject_synonyms_cycle.csv"))
    body = r.json()
    assert body["status"] == "rejected"
    steps = body["cycle_steps"]
    assert_closed_uniform(steps)
    check = verify_body(body)
    assert check["verifiable"] is True, check["reasons"]
    kinds = [s["kind"] for s in steps]
    assert "synonym" in kinds and "hierarchy" in kinds
    syn_lines = {(s["source"], s["line"]) for s in steps if s["kind"] == "synonym"}
    assert (str(SAMPLES / "reject_synonyms_cycle.csv").split("/")[-1], 2) in syn_lines or \
           any(src.endswith("reject_synonyms_cycle.csv") and line == 2 for src, line in syn_lines)
    assert any(src.endswith("reject_synonyms_cycle.csv") and line == 4
               for src, line in syn_lines)
    # 旧同义表仍在服务。
    d = c.get("/api/query/LIBA:101").json()
    assert set(d["group_codes"]) == {"LIBA:101", "LIBB:201"}


def test_synonym_chain_self_loop_evidence_includes_closure_path(client):
    """上位/下位沿同义链归到同组：证据必须含同义闭合路径，而不是一条接不回的记录。"""
    c, _ = client
    syn_csv = (
        "code_a,code_b\n"
        "LIBA:100,LIBB:200\n"
        "LIBB:200,LIBA:101\n"
    )
    r = c.post("/api/replace/synonyms",
               files={"file": ("selfloop_chain.csv", syn_csv, "text/csv")})
    body = r.json()
    assert body["status"] == "rejected"
    steps = body["cycle_steps"]
    assert_closed_uniform(steps)
    check = verify_body(body)
    assert check["verifiable"] is True, check["reasons"]

    # 第一步仍是那条上下位记录的反向（下位 101 -> 上位 100，统一向上）。
    assert steps[0]["kind"] == "hierarchy"
    assert steps[0]["from_code"] == "LIBA:101"
    assert steps[0]["to_code"] == "LIBA:100"
    assert steps[0]["source"] == "hierarchy_LIBA.csv" and steps[0]["line"] == 2

    # 随后两条同义记录沿上传文件的链把 100 接回 101，首尾闭合。
    syn_steps = [s for s in steps if s["kind"] == "synonym"]
    assert len(syn_steps) == 2
    assert {(s["from_code"], s["to_code"], s["line"]) for s in syn_steps} == {
        ("LIBA:100", "LIBB:200", 2),
        ("LIBB:200", "LIBA:101", 3),
    }
    assert steps[-1]["to_code"] == "LIBA:101"
    # 旧词表不受影响。
    assert c.get("/api/query/LIBA:100").status_code == 200


def test_synonym_only_cycle_still_merges_and_publishes(client):
    """三条同义对照自成一圈、且不涉及任何上下位环：只归并，不退回。"""
    c, _ = client
    syn_cycle = (
        "code_a,code_b\n"
        "LIBA:X1,LIBB:Y1\n"
        "LIBB:Y1,LIBC:Z1\n"
        "LIBC:Z1,LIBA:X1\n"
    )
    r = c.post("/api/replace/synonyms",
               files={"file": ("syn_only_cycle.csv", syn_cycle, "text/csv")})
    body = r.json()
    assert body["status"] == "published", body
    assert body["version"] == 2
    d = c.get("/api/query/LIBA:X1").json()
    assert set(d["group_codes"]) == {"LIBA:X1", "LIBB:Y1", "LIBC:Z1"}
    # 原有上下位链仍可查（新同义表撤掉了样例同义，但 LIBA 链本身完整）。
    assert c.get("/api/query/LIBA:103").status_code == 200


def test_thousands_layer_acyclic_chain_publishes(client):
    c, _ = client
    n = 5000
    csv_text = "broader,narrower\n" + "".join(
        f"LIBA:L{i},LIBA:L{i + 1}\n" for i in range(n))
    t0 = time.perf_counter()
    r = c.post("/api/replace/hierarchy", data={"library": "LIBA"},
               files={"file": ("long_chain.csv", csv_text, "text/csv")})
    elapsed = time.perf_counter() - t0
    body = r.json()
    assert body["status"] == "published", body
    assert elapsed < 20, f"五千层链发布耗时过长: {elapsed:.2f}s"
    # 链底码可达，且层次正确。
    d = c.get("/api/query/LIBA:L0").json()
    assert d["narrower_levels"][-1]["level"] == n
    assert "LIBA:L5000" in d["narrower_levels"][-1]["codes"]


def test_long_chain_plus_cycle_evidence_is_linear_and_real(client):
    """数千条桥边 + 末尾真环：取证不得对每条边遍历全图，且证据只含真环。"""
    c, _ = client
    n = 3000
    lines = ["broader,narrower"]
    lines += [f"LIBA:P{i},LIBA:P{i + 1}" for i in range(n)]
    lines += ["LIBA:Q1,LIBA:Q2", "LIBA:Q2,LIBA:Q3", "LIBA:Q3,LIBA:Q1"]
    t0 = time.perf_counter()
    r = c.post("/api/replace/hierarchy", data={"library": "LIBA"},
               files={"file": ("long_chain_cycle.csv", "\n".join(lines) + "\n",
                               "text/csv")})
    elapsed = time.perf_counter() - t0
    body = r.json()
    assert body["status"] == "rejected", body
    assert elapsed < 20, f"长链+环取证耗时过长: {elapsed:.2f}s"
    steps = body["cycle_steps"]
    assert_closed_uniform(steps)
    touched = {code for s in steps for code in (s["from_code"], s["to_code"])}
    assert touched <= {"LIBA:Q1", "LIBA:Q2", "LIBA:Q3"}, touched
    assert verify_body(body)["verifiable"] is True


# ---------------------------------------------------------------------------
# 旧 state.json 兼容：混向/未闭合的旧证据保留并标为不可核对
# ---------------------------------------------------------------------------

LEGACY_STATE = {
    "version": 1,
    "published_at": "2026-01-01T00:00:00+00:00",
    "next_seq": 4,
    "edges": [
        {"broader": "LIBA:100", "narrower": "LIBA:101", "source": "hierarchy_LIBA.csv", "line": 2},
        {"broader": "LIBA:101", "narrower": "LIBA:102", "source": "hierarchy_LIBA.csv", "line": 3},
        {"broader": "LIBA:102", "narrower": "LIBA:103", "source": "hierarchy_LIBA.csv", "line": 4},
        {"broader": "LIBB:200", "narrower": "LIBB:201", "source": "hierarchy_LIBB.csv", "line": 2},
        {"broader": "LIBB:201", "narrower": "LIBB:202", "source": "hierarchy_LIBB.csv", "line": 3},
        {"broader": "LIBB:210", "narrower": "LIBB:211", "source": "hierarchy_LIBB.csv", "line": 4},
        {"broader": "LIBC:300", "narrower": "LIBC:301", "source": "hierarchy_LIBC.csv", "line": 2},
        {"broader": "LIBC:301", "narrower": "LIBC:302", "source": "hierarchy_LIBC.csv", "line": 3},
    ],
    "synonyms": [
        {"code_a": "LIBA:101", "code_b": "LIBB:201", "source": "synonyms.csv", "line": 2},
        {"code_a": "LIBB:202", "code_b": "LIBC:301", "source": "synonyms.csv", "line": 3},
    ],
    "history": [
        {
            "seq": 1, "time": "2026-01-01T00:00:01+00:00", "kind": "bootstrap",
            "library": None, "filename": "samples", "status": "published",
            "detail": "从样例 CSV 发布初始词表", "cycle_steps": [],
        },
        {
            # 旧算法误报的菱形证据：方向混向（up/down/down/up）。
            "seq": 2, "time": "2026-01-01T00:00:02+00:00", "kind": "hierarchy",
            "library": "LIBA", "filename": "diamond_plus_cycle.csv", "status": "rejected",
            "detail": "换报被退回：归并后的上下位关系成环（主题组 4、5，绕回原主题 LIBA:D1）",
            "cycle_steps": [
                {"kind": "hierarchy", "source": "diamond_plus_cycle.csv", "line": 2,
                 "from_code": "LIBA:D1", "to_code": "LIBA:D0", "direction": "up",
                 "detail": "旧证据 1"},
                {"kind": "hierarchy", "source": "diamond_plus_cycle.csv", "line": 3,
                 "from_code": "LIBA:D0", "to_code": "LIBA:D2", "direction": "down",
                 "detail": "旧证据 2"},
                {"kind": "hierarchy", "source": "diamond_plus_cycle.csv", "line": 5,
                 "from_code": "LIBA:D2", "to_code": "LIBA:D3", "direction": "down",
                 "detail": "旧证据 3"},
                {"kind": "hierarchy", "source": "diamond_plus_cycle.csv", "line": 4,
                 "from_code": "LIBA:D3", "to_code": "LIBA:D1", "direction": "up",
                 "detail": "旧证据 4"},
            ],
        },
        {
            # 旧自环证据：只有一条上下位，101 -> 100 接不回起点 101（未闭合）。
            "seq": 3, "time": "2026-01-01T00:00:03+00:00", "kind": "synonym",
            "library": None, "filename": "selfloop_chain.csv", "status": "rejected",
            "detail": "换报被退回：归并后的上下位关系成环（绕回原主题 LIBA:101）",
            "cycle_steps": [
                {"kind": "hierarchy", "source": "hierarchy_LIBA.csv", "line": 2,
                 "from_code": "LIBA:101", "to_code": "LIBA:100", "direction": "up",
                 "detail": "上下位（hierarchy_LIBA.csv 第2行，下位→上位）：LIBA:101 的上位是 LIBA:100"},
            ],
        },
    ],
}


def _boot_with_data_dir(data_dir: Path):
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    import app.main as main
    return main, TestClient(main.app)


def test_legacy_state_json_loads_and_marks_old_evidence_unverifiable(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "state.json").write_text(
        json.dumps(LEGACY_STATE, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setenv("SUBJECT_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SUBJECT_SAMPLES_DIR", str(SAMPLES))

    main_mod, c = _boot_with_data_dir(data_dir)
    with c:
        s = c.get("/api/status").json()
        assert s["version"] == 1
        assert s["edge_count"] == 8 and s["synonym_count"] == 2
        # 原记录保留：三条历史（含两条退回证据）都在。
        by_seq = {h["seq"]: h for h in s["history"]}
        assert set(by_seq) == {1, 2, 3}
        legacy_mixed = by_seq[2]["cycle_steps"]
        legacy_unclosed = by_seq[3]["cycle_steps"]
        assert len(legacy_mixed) == 4 and legacy_mixed[0]["line"] == 2
        assert len(legacy_unclosed) == 1
        # 旧词表照常供数。
        assert c.get("/api/query/LIBA:101").status_code == 200

        from app.graph import verify_cycle_steps
        check_mixed = verify_cycle_steps(legacy_mixed)
        assert check_mixed["verifiable"] is False
        assert any("混向" in r for r in check_mixed["reasons"])
        check_closed = verify_cycle_steps(legacy_unclosed)
        assert check_closed["verifiable"] is False
        assert any("未闭合" in r for r in check_closed["reasons"])

    # 重新落盘后再启动一次，新字段 cycle_meta 与旧步骤共存不报错。
    main_mod.store._save_locked()
    main_mod2, c2 = _boot_with_data_dir(data_dir)
    with c2:
        s2 = c2.get("/api/status").json()
        assert {h["seq"] for h in s2["history"]} == {1, 2, 3}
        assert len(next(h for h in s2["history"] if h["seq"] == 3)["cycle_steps"]) == 1


def test_new_cycle_evidence_survives_restart(client, tmp_path, monkeypatch):
    c, _store = client
    syn_csv = (
        "code_a,code_b\n"
        "LIBA:100,LIBB:200\n"
        "LIBB:200,LIBA:101\n"
    )
    r = c.post("/api/replace/synonyms",
               files={"file": ("selfloop_chain.csv", syn_csv, "text/csv")})
    body = r.json()
    assert body["status"] == "rejected"
    seq = body["seq"]
    assert verify_body(body)["verifiable"] is True

    # 模拟进程重启：同一数据目录重新加载 app。
    import importlib
    import app.main as main
    monkeypatch.setenv("SUBJECT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SUBJECT_SAMPLES_DIR", str(SAMPLES))
    importlib.reload(main)
    with TestClient(main.app) as c2:
        s = c2.get("/api/status").json()
        entry = next(h for h in s["history"] if h["seq"] == seq)
        assert entry["status"] == "rejected"
        steps = entry["cycle_steps"]
        assert_closed_uniform(steps)
        from app.graph import verify_cycle_steps
        assert verify_cycle_steps(steps)["verifiable"] is True
        # 重启后旧词表仍在服务（退回从未切换快照）。
        d = c2.get("/api/query/LIBA:101").json()
        assert set(d["group_codes"]) == {"LIBA:101", "LIBB:201"}

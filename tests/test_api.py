"""关键操作自测：发布、查词、换报、成环退回、撤同义拆组、持久化。"""
from pathlib import Path

from conftest import csv_upload

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


def test_bootstrap_sample_published(client):
    c, _ = client
    s = c.get("/api/status").json()
    assert s["version"] == 1
    assert s["edge_count"] == 8          # 3 + 3 + 2
    assert s["synonym_count"] == 2
    assert set(s["libraries"]) == {"LIBA", "LIBB", "LIBC"}


def test_query_merges_synonyms_and_lists_levels_once_each(client):
    c, _ = client
    d = c.get("/api/query/LIBA:101").json()
    # 同义链归并：LIBA:101 ≡ LIBB:201。
    assert set(d["group_codes"]) == {"LIBA:101", "LIBB:201"}
    assert d["by_library"]["LIBA"]["same_group"] == ["LIBA:101"]
    assert d["by_library"]["LIBB"]["same_group"] == ["LIBB:201"]
    # 组图 BFS：第1层 LIBA:102、LIBB:202（=LIBC:301 同组）。
    lvl1 = next(r for r in d["narrower_levels"] if r["level"] == 1)["codes"]
    assert set(lvl1) == {"LIBA:102", "LIBB:202", "LIBC:301"}
    lvl2 = next(r for r in d["narrower_levels"] if r["level"] == 2)["codes"]
    assert set(lvl2) == {"LIBA:103", "LIBC:302"}
    # LIBB:210/211 是与查询起点不通的独立分支，不应出现（每个码只列一次，且只列可达码）。
    reachable = {x for rr in d["narrower_levels"] for x in rr["codes"]}
    assert "LIBB:210" not in reachable and "LIBB:211" not in reachable
    # 每个码在整个响应里只出现一次。
    all_codes = d["group_codes"] + [x["code"] for lib in d["by_library"].values()
                                    for x in lib["narrower"]]
    assert len(all_codes) == len(set(all_codes))


def test_query_unknown_code_404(client):
    c, _ = client
    r = c.get("/api/query/NOPE:999")
    assert r.status_code == 404


def test_hierarchy_replace_published_then_query_reflects_it(client):
    c, store = client
    new_csv = "broader,narrower\nLIBA:101,LIBA:102\nLIBA:102,LIBA:109\n"
    r = c.post("/api/replace/hierarchy",
               data={"library": "LIBA"},
               files={"file": ("new.csv", new_csv, "text/csv")})
    body = r.json()
    assert body["status"] == "published"
    assert body["version"] == 2
    # 旧的 LIBA:100 / LIBA:103 已随整批换报消失。
    d = c.get("/api/query/LIBA:101").json()
    lvl1 = next(rr for rr in d["narrower_levels"] if rr["level"] == 1)["codes"]
    assert "LIBA:102" in lvl1
    assert "LIBA:103" not in [x for rr in d["narrower_levels"] for x in rr["codes"]]
    assert c.get("/api/query/LIBA:100").status_code == 404
    # 其他馆数据保留。
    assert c.get("/api/query/LIBB:200").status_code == 200


def test_hierarchy_cycle_is_rejected_and_old_vocab_kept(client):
    c, _ = client
    before = c.get("/api/status").json()
    r = c.post("/api/replace/hierarchy", data={"library": "LIBA"},
               files=csv_upload(SAMPLES / "reject_hierarchy_LIBA_cycle.csv"))
    body = r.json()
    assert body["status"] == "rejected"
    assert "成环" in body["reason"]
    # 闭环边作为首步（下位→上位），绕行后末步绕回原主题（闭环边的下位码）。
    steps = body["cycle_steps"]
    assert len(steps) == 4
    assert steps[0]["from_code"] == "LIBA:101" and steps[0]["direction"] == "up"
    assert steps[-1]["to_code"] == "LIBA:101"
    assert steps[0]["from_code"] == steps[-1]["to_code"]
    for a, b in zip(steps, steps[1:]):
        assert a["to_code"] == b["from_code"]
    assert all(s["kind"] == "hierarchy" for s in steps)
    # 退回后原词表继续供数：版本号与查询结果不变。
    after = c.get("/api/status").json()
    assert after["version"] == before["version"]
    assert c.get("/api/query/LIBA:100").status_code == 200


def test_synonym_induced_cycle_rejected_with_provenance(client):
    c, _ = client
    r = c.post("/api/replace/synonyms",
               files=csv_upload(SAMPLES / "reject_synonyms_cycle.csv"))
    body = r.json()
    assert body["status"] == "rejected"
    kinds = [s["kind"] for s in body["cycle_steps"]]
    assert "synonym" in kinds and "hierarchy" in kinds
    # 同义源记录需可定位到文件行号。
    syn_step = next(s for s in body["cycle_steps"] if s["kind"] == "synonym")
    assert syn_step["source"].endswith("reject_synonyms_cycle.csv")
    assert syn_step["line"] >= 2
    # 旧同义表仍在服务。
    d = c.get("/api/query/LIBA:101").json()
    assert set(d["group_codes"]) == {"LIBA:101", "LIBB:201"}


def test_synonym_collapses_broader_narrower_into_self_loop(client):
    # 跨馆同义链把一条上下位的上位与下位归到同一组 -> 自环，整批退回。
    c, _ = client
    syn = ("code_a,code_b\n"
           "LIBA:100,LIBB:200\n"
           "LIBB:200,LIBA:101\n")
    r = c.post("/api/replace/synonyms", files={"file": ("selfloop.csv", syn, "text/csv")})
    body = r.json()
    assert body["status"] == "rejected"
    assert "成环" in body["reason"]
    # 自环：单条上下位记录即闭环，首步即末步且上下位同组。
    step = body["cycle_steps"][0]
    assert step["kind"] == "hierarchy"
    assert step["from_code"] == "LIBA:101" and step["to_code"] == "LIBA:100"
    # 旧词表不受影响。
    assert c.get("/api/query/LIBA:100").status_code == 200


def test_withdraw_synonym_splits_groups(client):
    c, _ = client
    # 换报前 LIBB:202 与 LIBC:301 同组。
    before = c.get("/api/query/LIBB:202").json()
    assert "LIBC:301" in before["group_codes"]
    r = c.post("/api/replace/synonyms", files=csv_upload(SAMPLES / "synonyms_split.csv"))
    assert r.json()["status"] == "published"
    # 撤掉 LIBB:202≡LIBC:301 后，两组拆开。
    after = c.get("/api/query/LIBB:202").json()
    assert after["group_codes"] == ["LIBB:202"]
    libc = c.get("/api/query/LIBC:301").json()
    assert libc["group_codes"] == ["LIBC:301"]
    # 保留的另一条同义仍然生效。
    d = c.get("/api/query/LIBA:101").json()
    assert set(d["group_codes"]) == {"LIBA:101", "LIBB:201"}


def test_cross_library_hierarchy_rejected(client):
    c, _ = client
    bad = "broader,narrower\nLIBA:100,LIBB:200\n"
    r = c.post("/api/replace/hierarchy", data={"library": "LIBA"},
               files={"file": ("bad.csv", bad, "text/csv")})
    body = r.json()
    assert body["status"] == "rejected"
    assert "不属于馆 LIBA" in body["reason"]


def test_state_persists_across_restart(client, tmp_path, monkeypatch):
    c, main_mod = client
    new_csv = "broader,narrower\nLIBA:101,LIBA:102\nLIBA:102,LIBA:109\n"
    c.post("/api/replace/hierarchy", data={"library": "LIBA"},
           files={"file": ("new.csv", new_csv, "text/csv")})

    # 重新加载模块模拟进程重启（同一数据目录）。
    import importlib
    import app.main as main
    monkeypatch.setenv("SUBJECT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SUBJECT_SAMPLES_DIR", str(SAMPLES.parent / "samples"))
    importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c2:  # lifespan 检测到已有快照，跳过样例引导
        s = c2.get("/api/status").json()
        assert s["version"] == 2
        d = c2.get("/api/query/LIBA:109").json()
        assert d["query"] == "LIBA:109"
        # 历史记录也从快照恢复。
        assert any(h["status"] == "published" for h in s["history"])

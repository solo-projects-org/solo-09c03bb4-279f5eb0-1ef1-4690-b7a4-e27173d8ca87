"""pytest 夹具：每个测试用独立数据目录，启动时从 samples/ 引导。"""
import importlib
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SUBJECT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SUBJECT_SAMPLES_DIR", str(ROOT / "samples"))
    # 确保拿到全新的 app/store 实例。
    for name in list(sys.modules):
        if name.startswith("app."):
            del sys.modules[name]
    import app.main as main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:  # 进入上下文即触发 lifespan，从 samples 引导
        yield c, main.store


def csv_upload(path: Path):
    return {"file": (path.name, path.read_text(encoding="utf-8"), "text/csv")}

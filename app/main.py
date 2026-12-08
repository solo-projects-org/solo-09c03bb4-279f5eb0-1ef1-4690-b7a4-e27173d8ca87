"""FastAPI 入口：网页 + 换报/查询 API。"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from .domain import ValidationError
from .store import Store

DATA_DIR = os.environ.get("SUBJECT_DATA_DIR", "data")
SAMPLES_DIR = Path(os.environ.get("SUBJECT_SAMPLES_DIR", "samples"))


def _load_samples() -> dict[str, tuple[str, str]]:
    hierarchy: dict[str, tuple[str, str]] = {}
    for path in sorted(SAMPLES_DIR.glob("hierarchy_*.csv")):
        lib = path.stem.removeprefix("hierarchy_")
        hierarchy[lib] = (path.name, path.read_text(encoding="utf-8"))
    return hierarchy


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 没有持久化快照时，用 samples/ 下的样例发布初始词表。
    hierarchy = _load_samples()
    syn_path = SAMPLES_DIR / "synonyms.csv"
    syn_text = syn_path.read_text(encoding="utf-8") if syn_path.exists() else None
    if hierarchy:
        store.bootstrap_from_samples(hierarchy, syn_text)
    yield


app = FastAPI(title="跨馆主题码联合检索", version="1.0.0", lifespan=lifespan)
store = Store(DATA_DIR)


@app.get("/api/status")
def status() -> dict:
    return store.snapshot()


@app.get("/api/query/{code:path}")
def query(code: str) -> dict:
    try:
        return store.query(code)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"主题码 {code} 不在已发布词表中")
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/replace/hierarchy")
async def replace_hierarchy(
    library: str = Form(..., description="馆名，须与主题码前缀一致，如 LIBA"),
    file: UploadFile = File(..., description="整批换报的某馆上下位 CSV"),
) -> dict:
    text = (await file.read()).decode("utf-8-sig")
    result = store.replace_hierarchy(text, library.strip(), file.filename or "upload.csv")
    return result


@app.post("/api/replace/synonyms")
async def replace_synonyms(file: UploadFile = File(..., description="整份替换的跨馆同义 CSV")) -> dict:
    text = (await file.read()).decode("utf-8-sig")
    result = store.replace_synonyms(text, file.filename or "upload.csv")
    return result


@app.get("/api/export/hierarchy", response_class=PlainTextResponse)
def export_hierarchy() -> str:
    try:
        return store.hierarchy_csv()
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/export/synonyms", response_class=PlainTextResponse)
def export_synonyms() -> str:
    try:
        return store.synonym_csv()
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


_STATIC = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=_STATIC), name="static")


@app.get("/", response_class=FileResponse)
def index() -> FileResponse:
    return FileResponse(_STATIC / "index.html")

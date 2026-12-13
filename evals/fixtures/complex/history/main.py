from pathlib import Path

from fastapi import FastAPI, Query
from fastapi.responses import FileResponse

from records import list_records

app = FastAPI(title="运行历史")


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"))


@app.get("/runs")
def runs(offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=50)):
    return list_records("alpha", offset, limit)

from fastapi import FastAPI, Query

from records import list_records

app = FastAPI(title="活动查询")


@app.get("/events")
def events(offset: int = Query(0, ge=0), limit: int = Query(2, ge=1, le=50)):
    return list_records("alpha", offset, limit)

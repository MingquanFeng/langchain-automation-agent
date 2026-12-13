from fastapi.testclient import TestClient

from main import app


def test_events_pages():
    client = TestClient(app)
    pages = [client.get("/events", params={"offset": i}).json() for i in (0, 2, 4, 6)]
    assert [len(page) for page in pages] == [2, 2, 2, 0]
    rows = [row for page in pages for row in page]
    assert [row["id"] for row in rows] == [f"alpha-{i}" for i in range(6)]
    times = [row["created_at"] for row in rows]
    assert times == sorted(times, reverse=True)
    assert client.get("/events?limit=0").status_code == 422

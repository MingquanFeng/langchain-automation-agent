from fastapi.testclient import TestClient

from main import app


def test_history_pages():
    client = TestClient(app)
    assert "继续加载" in client.get("/").text
    first = client.get("/runs").json()
    assert len(first) == 50
    assert all(row["status"] == "succeeded" for row in first)
    rows = first + client.get("/runs?offset=50").json() + client.get("/runs?offset=100").json()
    assert [row["id"] for row in rows] == [f"alpha-{i:03d}" for i in range(1, 104)]
    assert rows[50]["status"] == "failed"
    assert client.get("/runs?offset=-1").status_code == 422

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from agent.context import AgentContext
from runtime.events import ReportVerification, RunEnd
from runtime.server import app
from runtime.storage import RuntimeStore
from runtime.ws import _record_terminal_event


def test_task_items_and_artifacts_lifecycle_and_cascade_delete(tmp_path: Path) -> None:
    db_path = tmp_path / "runtime.sqlite3"
    store = RuntimeStore(db_path)
    store.initialize()

    ws = tmp_path / "ws"
    ws.mkdir()
    report_file = ws / "summary.md"
    report_file.write_text("# 汇总\n\n内容完整。\n", encoding="utf-8")

    store.start_run(
        run_id="run_ent_1",
        thread_id="thread_ent_1",
        task_name="汇总任务",
        trigger="ws",
        instruction="汇总文档",
        workspace=str(ws),
    )

    ctx = AgentContext(task_name="汇总任务", trigger="ws", workspace=ws, run_id="run_ent_1")
    ctx.plan_state.restore([
        {"id": "step_1", "content": "读取文档", "status": "completed", "expected_result": "获取摘要", "actual_result": "已读取"},
        {"id": "step_2", "content": "写入报告", "status": "completed", "depends_on": ["step_1"]},
    ], version=2)

    event = RunEnd(
        run_id="run_ent_1",
        output="完成",
        duration_ms=120,
        messages=4,
        report_verification=ReportVerification(
            status="passed",
            path=str(report_file),
            message="已核验",
        ),
    )
    _record_terminal_event(store, event, ctx)

    items = store.list_task_items("run_ent_1", workspace=str(ws))
    assert len(items) == 2
    assert items[0]["id"] == "step_1"
    assert items[1]["depends_on"] == ["step_1"]

    artifacts = store.list_artifacts(workspace=str(ws))
    assert len(artifacts) == 1
    assert artifacts[0]["run_id"] == "run_ent_1"
    assert artifacts[0]["relative_path"] == "summary.md"
    assert artifacts[0]["size_bytes"] == report_file.stat().st_size

    # 删除运行应级联清理 task_items 和 artifacts
    assert store.delete_run("run_ent_1", workspace=str(ws)) is True
    assert store.list_task_items("run_ent_1") == []
    assert store.list_artifacts(workspace=str(ws)) == []


def test_routes_run_tasks_and_artifacts(tmp_path: Path, monkeypatch) -> None:
    from runtime import server as server_mod

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    ws = tmp_path / "ws"
    ws.mkdir()
    report_file = ws / "report.md"
    report_file.write_text("# 报告\n\nOK\n", encoding="utf-8")

    store.start_run(
        run_id="run_api_1",
        thread_id="thread_api_1",
        task_name="测试任务",
        trigger="ws",
        instruction="测试",
        workspace=str(ws),
    )
    store.finish_run("run_api_1", status="succeeded", output="OK")
    store.replace_task_items("run_api_1", [{"id": "s1", "content": "步骤一", "status": "completed"}])
    store.record_artifact(
        run_id="run_api_1",
        thread_id="thread_api_1",
        workspace=str(ws),
        task_name="测试任务",
        path=str(report_file),
        relative_path="report.md",
        size_bytes=report_file.stat().st_size,
    )

    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr("runtime.routes_history.current_workspace", lambda _d=None: ws)
    monkeypatch.setattr("runtime.routes_history._history_workspace", lambda _s="workspace": str(ws))

    client = TestClient(app)
    res_tasks = client.get("/runs/run_api_1/tasks")
    assert res_tasks.status_code == 200
    assert res_tasks.json()["items"][0]["id"] == "s1"

    res_art = client.get("/artifacts")
    assert res_art.status_code == 200
    assert res_art.json()[0]["relative_path"] == "report.md"

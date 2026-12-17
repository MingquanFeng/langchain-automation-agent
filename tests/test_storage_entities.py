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


def test_thread_history_restores_latest_plan_snapshot(tmp_path: Path, monkeypatch) -> None:
    """历史会话打开后应恢复最新计划与权限预览，旧会话则平滑返回空计划。"""
    from runtime import routes_history, server as server_mod

    workspace = str(tmp_path / "ws")
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(
        run_id="run-history-plan", thread_id="thread-history-plan", task_name="验证计划",
        trigger="ws", instruction="生成计划", workspace=workspace,
    )
    store.record_plan_version(
        run_id="run-history-plan", thread_id="thread-history-plan", workspace=workspace,
        plan_version=1, scope_version=1, actor="model", action="write_todos",
        todos=[{"id": "check", "content": "检查", "status": "pending"}],
        permission_preview={"scope_version": 1, "write_paths": ["app.py"]},
    )
    store.record_plan_version(
        run_id="run-history-plan", thread_id="thread-history-plan", workspace=workspace,
        plan_version=2, scope_version=1, actor="model", action="write_todos",
        todos=[{"id": "check", "content": "检查", "status": "completed"}],
        permission_preview={"scope_version": 1, "write_paths": ["app.py"]},
    )
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(routes_history, "_check_thread_scope", lambda *_: None)
    monkeypatch.setattr(routes_history, "_history_workspace", lambda *_: workspace)
    monkeypatch.setattr(
        routes_history, "_serialize_checkpoint_messages",
        lambda thread_id: {"thread_id": thread_id, "messages": []},
    )

    snapshot = routes_history.get_thread_messages("thread-history-plan")
    assert snapshot["plan"]["plan_version"] == 2
    assert snapshot["plan"]["scope_version"] == 1
    assert snapshot["plan"]["todos"][0]["status"] == "completed"
    assert snapshot["plan"]["permission_preview"]["write_paths"] == ["app.py"]
    assert len(snapshot["plans"]) == 1
    assert snapshot["plans"][0]["run_id"] == "run-history-plan"
    assert routes_history.get_thread_messages("thread-old")["plan"] is None
    assert routes_history.get_thread_messages("thread-old")["plans"] == []


def test_thread_history_restores_multi_turn_plan_snapshots(tmp_path: Path, monkeypatch) -> None:
    """同一会话多轮任务各自生成的计划版本应按轮次顺序完整返回，不互相覆盖。"""
    from runtime import routes_history, server as server_mod

    workspace = str(tmp_path / "ws")
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(
        run_id="run-turn-1", thread_id="thread-multi", task_name="第一轮",
        trigger="ws", instruction="搭建后端", workspace=workspace,
    )
    store.record_plan_version(
        run_id="run-turn-1", thread_id="thread-multi", workspace=workspace,
        plan_version=1, scope_version=1, actor="model", action="write_todos",
        todos=[{"id": "s1", "content": "写后端", "status": "completed"}],
    )
    store.start_run(
        run_id="run-turn-2", thread_id="thread-multi", task_name="第二轮",
        trigger="ws", instruction="补充前端", workspace=workspace,
    )
    store.record_plan_version(
        run_id="run-turn-2", thread_id="thread-multi", workspace=workspace,
        plan_version=2, scope_version=1, actor="model", action="write_todos",
        todos=[{"id": "s2", "content": "写前端", "status": "completed"}],
    )
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(routes_history, "_check_thread_scope", lambda *_: None)
    monkeypatch.setattr(routes_history, "_history_workspace", lambda *_: workspace)
    monkeypatch.setattr(
        routes_history, "_serialize_checkpoint_messages",
        lambda thread_id: {"thread_id": thread_id, "messages": []},
    )

    snapshot = routes_history.get_thread_messages("thread-multi")
    assert [p["run_id"] for p in snapshot["plans"]] == ["run-turn-1", "run-turn-2"]
    assert [p["run_instruction"] for p in snapshot["plans"]] == ["搭建后端", "补充前端"]
    assert snapshot["plans"][0]["todos"][0]["id"] == "s1"
    assert snapshot["plans"][1]["todos"][0]["id"] == "s2"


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


def test_legacy_runtime_db_incremental_upgrade_and_plan_version_persistence(tmp_path: Path) -> None:
    """旧库增量升级后，旧会话与旧 task_items 仍可读；新任务分开持久化 plan_version 与 scope_version。"""
    import sqlite3

    db_path = tmp_path / "legacy_runtime.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE runtime_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE scheduled_tasks (
            name TEXT PRIMARY KEY, cron TEXT NOT NULL, instruction TEXT NOT NULL,
            allow_write INTEGER NOT NULL, enabled INTEGER NOT NULL
        );
        CREATE TABLE agent_runs (
            run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, task_name TEXT NOT NULL,
            trigger_source TEXT NOT NULL, instruction TEXT NOT NULL, status TEXT NOT NULL,
            output TEXT NOT NULL DEFAULT '', error TEXT, started_at REAL NOT NULL,
            finished_at REAL, duration_ms INTEGER
        );
        CREATE TABLE task_items (
            run_id TEXT NOT NULL, item_id TEXT NOT NULL, position INTEGER NOT NULL,
            content TEXT NOT NULL, status TEXT NOT NULL, depends_on_json TEXT NOT NULL DEFAULT '[]',
            expected_result TEXT, actual_result TEXT, reason TEXT, updated_at REAL NOT NULL,
            PRIMARY KEY (run_id, item_id)
        );
        INSERT INTO agent_runs(run_id, thread_id, task_name, trigger_source, instruction, status, output, started_at)
        VALUES ('run-legacy-1', 'thread-legacy-1', '旧任务', 'api', '旧指令', 'succeeded', '旧结果', 1700000000.0);
        INSERT INTO task_items(run_id, item_id, position, content, status, depends_on_json, updated_at)
        VALUES ('run-legacy-1', 's1', 0, '旧步骤', 'completed', '[]', 1700000001.0);
        """
    )
    conn.commit()
    conn.close()

    store = RuntimeStore(db_path)
    store.initialize()

    # 1. 旧运行与旧步骤完全可读
    legacy_run = store.get_run("run-legacy-1")
    assert legacy_run is not None
    assert legacy_run["output"] == "旧结果"
    assert legacy_run["dev_task_id"] is None
    legacy_items = store.list_task_items("run-legacy-1")
    assert len(legacy_items) == 1
    assert legacy_items[0]["id"] == "s1"
    assert legacy_items[0]["acceptance_items"] == []
    assert store.get_dev_task_for_run("run-legacy-1") is None

    # 2. 新运行持久化 dev_tasks 与多个 plan_version，严格区分 plan_version 与 scope_version
    ws = str(tmp_path / "ws")
    store.start_run(
        run_id="run-p24-1",
        thread_id="thread-p24-1",
        task_name="复杂开发任务",
        trigger="api",
        instruction="实现筛选功能",
        workspace=ws,
    )
    todos_v1 = [{
        "id": "s1",
        "content": "实现后端筛选",
        "status": "in_progress",
        "candidate_files": ["app/history.py"],
        "acceptance_items": [{
            "id": "H01",
            "precondition": "存在失败记录",
            "action": "筛选失败",
            "expected": "仅返回失败记录",
            "required": True,
        }],
    }]
    task_id = store.record_plan_version(
        run_id="run-p24-1",
        thread_id="thread-p24-1",
        workspace=ws,
        title="复杂开发任务",
        plan_version=1,
        scope_version=1,
        actor="model",
        action="write_todos",
        summary="初始计划",
        todos=todos_v1,
        authorized_scope_version=1,
        authorized_scope={"write_paths": ["app/history.py"], "required_commands": [], "acceptance_targets": []},
    )
    # 仅进度变化：plan_version 变为 2，scope_version 保持 1
    todos_v2 = [{**todos_v1[0], "status": "completed", "actual_result": "已完成"}]
    task_id_2 = store.record_plan_version(
        task_id=task_id,
        run_id="run-p24-1",
        thread_id="thread-p24-1",
        workspace=ws,
        title="复杂开发任务",
        plan_version=2,
        scope_version=1,
        actor="model",
        action="write_todos",
        summary="进度更新",
        todos=todos_v2,
    )
    assert task_id_2 == task_id
    store.replace_task_items("run-p24-1", todos_v2)

    dev_task = store.get_dev_task_for_run("run-p24-1", workspace=ws)
    assert dev_task is not None
    assert dev_task["plan_version"] == 2
    assert dev_task["scope_version"] == 1
    assert dev_task["authorized_scope"]["write_paths"] == ["app/history.py"]
    versions = store.list_plan_versions(run_id="run-p24-1", workspace=ws)
    assert [(v["plan_version"], v["scope_version"]) for v in versions] == [(1, 1), (2, 1)]
    items = store.list_task_items("run-p24-1", workspace=ws)
    assert items[0]["candidate_files"] == ["app/history.py"]
    assert items[0]["acceptance_items"][0]["id"] == "H01"

    # 3. 级联删除运行记录应同步清理 plan_versions 与无引用的 dev_tasks
    store.finish_run("run-p24-1", status="succeeded", output="ok")
    assert store.delete_run("run-p24-1", workspace=ws) is True
    assert store.list_plan_versions(task_id=task_id, workspace=ws) == []
    assert store.get_dev_task(task_id, workspace=ws) is None

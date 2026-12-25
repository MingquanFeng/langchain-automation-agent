"""运行时 SQLite 持久化的单元与集成测试。

本模块验证：
1. 默认任务只在新数据库中种入一次，动态改动跨 RuntimeStore 实例保留。
2. Agent run 的成功、失败、取消和进程中断状态能正确写入并分页读取。
3. 同步 runner 与 WebSocket 服务都使用运行时存储记录实际执行结果。
4. 工作台历史分页、消息恢复和运行记录/会话删除语义保持一致。

所有数据库写入都使用 pytest 临时目录；WebSocket 集成测试使用假模型，不调用真实模型 API。
"""

from __future__ import annotations

# sys / pathlib：把项目源码目录和测试替身目录加入模块搜索路径。
import sys
import time
import hashlib
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT))
sys.path.insert(0, str(TESTS_DIR))

# pytest：提供临时目录、monkeypatch 和异常断言。
import pytest

# TestClient：通过真实 HTTP 与 WebSocket 生命周期验证服务端接线。
from fastapi.testclient import TestClient

# AIMessage：构造不依赖网络的模型结果。
from langchain_core.messages import AIMessage, HumanMessage

# InMemorySaver：集成测试中的会话状态只放内存，不触碰真实记忆库。
from langgraph.checkpoint.memory import InMemorySaver

# FakeModel：支持 agent.stream() 的假模型，适用于 WebSocket 流式路径。
from fakes import FakeModel

# RuntimeStore：本模块要验证的 SQLite 运行时数据访问层。
from runtime.storage import RuntimeStore, ThreadWorkspaceConflict


def test_checkpoint_history_replaces_tool_call_commentary():
    """重开会话时，工具调用前的模型叙述不应重新显示。"""
    from runtime.server import _serialize_checkpoint_message_list

    messages = _serialize_checkpoint_message_list([
        HumanMessage(content="查找折扣函数"),
        AIMessage(content="I'll inspect the files.", tool_calls=[{
            "name": "read_file", "args": {"path": "app/pricing.py", "max_depth": 2}, "id": "c1",
        }, {
            "name": "list_files", "args": {"pattern": "*.py"}, "id": "c2",
        }]),
        AIMessage(content="函数在 app/pricing.py。"),
    ])
    assert [item["content"] for item in messages] == [
        "查找折扣函数",
        "调用工具：`read_file({'path': 'app/pricing.py', 'max_depth': 2})`、`list_files({'pattern': '*.py'})`",
        "函数在 app/pricing.py。",
    ]


def test_repair_change_group_survives_restart_and_partial_progress(tmp_path):
    """写前整组记录、备份 ID 和逐文件进度在重建存储对象后仍可读取。"""
    database = tmp_path / "runtime.sqlite3"
    workspace = str(tmp_path / "project")
    store = RuntimeStore(database)
    store.start_run(run_id="source", thread_id="thread", task_name="check", trigger="api",
                    instruction="check", workspace=workspace)
    check_id = store.start_command_execution(
        run_id="source", call_id="call", category="python_test", argv='["python3"]',
        cwd=".", timeout_seconds=30, workspace=workspace,
    )
    store.finish_command_execution(check_id, status="failed", exit_code=1, output_summary="failed")
    store.finish_run("source", status="failed")
    store.start_run(run_id="repair", thread_id="thread", task_name="repair", trigger="api",
                    instruction="repair", workspace=workspace,
                    repair_source_run_id="source", repair_source_call_id="call")
    before = "old\n"
    after = "new\n"
    files = [{"path": "src/a.py", "before_content": before,
              "before_sha256": hashlib.sha256(before.encode()).hexdigest(),
              "after_sha256": hashlib.sha256(after.encode()).hexdigest()},
             {"path": "src/b.py", "before_content": before,
              "before_sha256": hashlib.sha256(before.encode()).hexdigest(),
              "after_sha256": hashlib.sha256(after.encode()).hexdigest()}]
    store.create_repair_change_group("group", "repair", 1, workspace, files)
    with pytest.raises(sqlite3.IntegrityError):
        store.create_repair_change_group("duplicate", "repair", 1, workspace, files)
    store.update_repair_change_file("group", "src/a.py", status="backed_up", backup_id="backup-1")
    store.update_repair_change_file("group", "src/a.py", status="written")
    store.update_repair_change_group("group", status="applying")

    restored = RuntimeStore(database)
    group = restored.get_repair_change_group("group", workspace=workspace)
    assert [item["status"] for item in group["files"]] == ["written", "pending"]
    assert group["files"][0]["backup_id"] == "backup-1"
    assert group["files"][0]["before_content"] == before
    assert restored.protected_repair_backup_ids(workspace) == {"backup-1"}
    assert restored.unfinished_repair_change_groups(workspace) == ["group"]
    assert restored.get_repair_change_group("group", workspace=str(tmp_path / "other")) is None
    restored.mark_interrupted_runs()
    assert restored.get_repair_change_group("group", workspace=workspace)["status"] == "applying"
    assert restored.get_run_checks("source", workspace=workspace)[0]["repair_sessions"][0]["status"] == "interrupted"

    # 模拟写前记录已提交、文件已写而进度状态尚未更新的退出时刻。
    restored.update_repair_change_file("group", "src/b.py", status="backed_up", backup_id="backup-2")
    target = tmp_path / "project" / "src" / "b.py"
    target.parent.mkdir(parents=True)
    target.write_text(after, encoding="utf-8")
    recovered = RuntimeStore(database).get_repair_change_group("group", workspace=workspace)
    assert recovered["files"][1]["status"] == "backed_up"
    assert hashlib.sha256(target.read_bytes()).hexdigest() == recovered["files"][1]["after_sha256"]


def test_checked_repair_group_stops_protecting_backups(tmp_path):
    """复验结果落库后整组退出待恢复集合，备份仍可从历史读取。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    workspace = str(tmp_path / "workspace")
    store.start_run(run_id="source", thread_id="thread", task_name="check", trigger="api",
                    instruction="check", workspace=workspace)
    check_id = store.start_command_execution(
        run_id="source", call_id="failed", category="python_test", argv='["python3"]',
        cwd=".", timeout_seconds=30, workspace=workspace,
    )
    store.finish_command_execution(check_id, status="failed", exit_code=1, output_summary="failed")
    store.finish_run("source", status="failed")
    store.start_run(run_id="repair", thread_id="thread", task_name="repair", trigger="api",
                    instruction="repair", workspace=workspace,
                    repair_source_run_id="source", repair_source_call_id="failed")
    before = "old\n"
    store.create_repair_change_group("group", "repair", 1, workspace, [{
        "path": "src/a.py", "before_content": before,
        "before_sha256": hashlib.sha256(before.encode()).hexdigest(),
        "after_sha256": hashlib.sha256(b"new\n").hexdigest(),
    }])
    store.update_repair_change_file("group", "src/a.py", status="written", backup_id="backup-1")
    store.update_repair_change_group("group", status="applied")
    store.mark_repair_change_group_checked("repair", 1)
    assert store.get_repair_change_group("group", workspace=workspace)["status"] == "verified"
    assert store.unfinished_repair_change_groups(workspace) == []
    assert store.protected_repair_backup_ids(workspace) == set()


def test_desktop_recovery_is_workspace_scoped_idempotent_and_skips_live_groups(
    isolated_server_store, tmp_path, monkeypatch,
):
    """冷启动先进入 B 不触碰 A；切回 A 安全撤回部分写入，保留完整修改和外部内容。"""
    import runtime.server as server
    import runtime.workspaces as workspaces

    project_a, project_b = tmp_path / "project-a", tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    app_home = tmp_path / "desktop-home"
    app_home.mkdir()
    (app_home / "working-directory.txt").write_text(f"{project_a}\n{project_b}\n", encoding="utf-8")
    monkeypatch.setattr(workspaces, "APP_HOME", app_home)
    access = server.DesktopAccess("a" * 64, "b" * 64)
    monkeypatch.setattr(server.app.state, "desktop_access", access, raising=False)

    def seed(group_id, project, entries, *, applied=False):
        workspace = str(project)
        source, repair = f"source-{group_id}", f"repair-{group_id}"
        isolated_server_store.start_run(
            run_id=source, thread_id=f"thread-{group_id}", task_name="check",
            trigger="api", instruction="check", workspace=workspace,
        )
        check_id = isolated_server_store.start_command_execution(
            run_id=source, call_id="failed", category="python_test", argv='["python3"]',
            cwd=".", timeout_seconds=30, workspace=workspace,
        )
        isolated_server_store.finish_command_execution(
            check_id, status="failed", exit_code=1, output_summary="failed",
        )
        isolated_server_store.finish_run(source, status="failed")
        isolated_server_store.start_run(
            run_id=repair, thread_id=f"thread-{group_id}", task_name="repair",
            trigger="api", instruction="repair", workspace=workspace,
            repair_source_run_id=source, repair_source_call_id="failed",
        )
        files = []
        for name, content, status in entries:
            target = project / name
            target.write_text(content, encoding="utf-8")
            files.append({"path": name, "before_content": "old\n",
                          "before_sha256": hashlib.sha256(b"old\n").hexdigest(),
                          "after_sha256": hashlib.sha256(b"new\n").hexdigest()})
        isolated_server_store.create_repair_change_group(group_id, repair, 1, workspace, files)
        for name, _, status in entries:
            if status != "pending":
                isolated_server_store.update_repair_change_file(group_id, name, status=status)
        isolated_server_store.update_repair_change_group(group_id, status="applied" if applied else "applying")
        return repair

    seed("b", project_b, [("b.py", "new\n", "backed_up")])
    seed("partial", project_a, [
        ("revert.py", "new\n", "backed_up"),
        ("external.py", "user change\n", "written"),
        ("untouched.py", "old\n", "pending"),
        ("unrecorded.py", "new\n", "pending"),
    ])
    seed("complete", project_a, [("complete.py", "new\n", "written")], applied=True)

    headers = {"Authorization": f"Bearer {access.token}"}
    with TestClient(server.app) as client:
        def recover(project):
            return client.post("/repair/recover", headers={**headers, "X-Agent-Workspace": str(project)})

        assert client.post("/repair/recover", headers={"X-Agent-Workspace": str(project_b)}).status_code == 401
        assert recover(project_b).json()["groups"][0]["status"] == "rolled_back"
        assert (project_b / "b.py").read_text() == "old\n"
        assert (project_a / "revert.py").read_text() == "new\n"

        active = seed("active", project_a, [("active.py", "new\n", "written")])
        first = recover(project_a).json()["groups"]
        assert {item["group_id"]: item["status"] for item in first} == {
            "partial": "conflict", "complete": "pending_check",
        }
        assert [(item["path"], item["status"]) for item in first[0]["files"]] == [
            ("revert.py", "已撤回"), ("external.py", "外部内容已保留"),
            ("untouched.py", "未写入或已撤回"), ("unrecorded.py", "外部内容已保留"),
        ]
        assert (project_a / "revert.py").read_text() == "old\n"
        assert (project_a / "external.py").read_text() == "user change\n"
        assert (project_a / "unrecorded.py").read_text() == "new\n"
        assert (project_a / "complete.py").read_text() == "new\n"
        assert (project_a / "active.py").read_text() == "new\n"
        assert recover(project_a).json() == {"groups": []}

        isolated_server_store.finish_run(active, status="failed")
        assert recover(project_a).json()["groups"][0]["group_id"] == "active"
        assert (project_a / "active.py").read_text() == "old\n"
        assert recover(project_a).json() == {"groups": []}


# ============================================================
# 1. 任务注册表持久化
# ============================================================

def _default_tasks() -> list[dict]:
    """返回一组隔离测试用的默认任务定义。"""
    return [
        {
            "name": "每日汇总",
            "cron": "0 9 * * *",
            "instruction": "整理每日摘要",
            "allow_write": False,
            "allow_external_read": False,
            "enabled": True,
        },
        {
            "name": "目录巡检",
            "cron": "0 18 * * *",
            "instruction": "检查工作目录",
            "allow_write": True,
            "allow_external_read": False,
            "enabled": False,
        },
    ]


def test_default_tasks_are_seeded_once_and_survive_store_recreation(tmp_path):
    """默认项首次写入；之后更新和删除都不会被下次启动重新覆盖。"""
    database = tmp_path / "runtime.sqlite3"
    defaults = _default_tasks()
    first_store = RuntimeStore(database)

    assert first_store.load_or_seed_tasks(defaults) == defaults

    # 同名任务执行 upsert；删除默认任务后保留初始化标记，不能再次被种回去。
    updated = {**defaults[0], "cron": "30 9 * * *", "instruction": "更新后的摘要"}
    first_store.save_task(updated)
    first_store.delete_task("目录巡检")

    restored = RuntimeStore(database).load_or_seed_tasks(defaults)
    assert restored == [updated]


def test_task_module_restores_dynamic_changes_from_sqlite(tmp_path, monkeypatch):
    """tasks.py 启动恢复、动态新增与删除都会同步到 SQLite。"""
    import runtime.tasks as tasks_mod

    # configure_persistence 会替换模块级注册表；测试结束后恢复全局状态。
    monkeypatch.setattr(tasks_mod, "_registry", tasks_mod._registry.copy())
    monkeypatch.setattr(tasks_mod, "_store", None)

    database = tmp_path / "runtime.sqlite3"
    tasks_mod.configure_persistence(RuntimeStore(database))
    tasks_mod.add_task(tasks_mod.ScheduledTask(
        name="临时巡检",
        cron="15 10 * * *",
        instruction="检查临时工作区",
        allow_write=False,
    ))
    assert tasks_mod.remove_task("每日待办汇总") is True

    # 新实例模拟一次服务重启：动态项保留，已删除默认项不会复活。
    tasks_mod.configure_persistence(RuntimeStore(database))
    restored = {task.name: task for task in tasks_mod.all_tasks()}
    assert set(restored) == {"数据目录巡检", "临时巡检"}
    assert restored["临时巡检"].cron == "15 10 * * *"


# ============================================================
# 2. Agent run 状态、结果与分页
# ============================================================

def _start_record(
    store: RuntimeStore,
    run_id: str,
    *,
    started_at: float,
    trigger: str = "api",
) -> None:
    """用固定时间戳创建一条测试运行，便于稳定断言分页顺序。"""
    store.start_run(
        run_id=run_id,
        thread_id=f"thread-{run_id}",
        task_name=f"任务-{run_id}",
        trigger=trigger,
        instruction=f"处理 {run_id}",
        started_at=started_at,
    )


def test_run_records_store_terminal_fields_and_page_newest_first(tmp_path):
    """终态字段持久化，分页按开始时间倒序，时间输出含 UTC 时区。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    _start_record(store, "run-old", started_at=100.0, trigger="schedule")
    store.finish_run(
        "run-old",
        status="succeeded",
        output="任务完成",
        duration_ms=321,
        message_count=4,
        finished_at=101.0,
    )
    _start_record(store, "run-new", started_at=200.0)
    store.finish_run(
        "run-new",
        status="failed",
        error="RuntimeError: provider unavailable",
        duration_ms=50,
        finished_at=201.0,
    )

    newest = store.list_runs(limit=1, offset=0)
    older = store.list_runs(limit=1, offset=1)

    assert newest[0]["run_id"] == "run-new"
    assert newest[0]["status"] == "failed"
    assert newest[0]["error"] == "RuntimeError: provider unavailable"
    assert newest[0]["trigger"] == "api"
    assert older[0]["run_id"] == "run-old"
    assert older[0]["status"] == "succeeded"
    assert older[0]["output"] == "任务完成"
    assert older[0]["trigger"] == "schedule"
    assert older[0]["duration_ms"] == 321
    assert older[0]["message_count"] == 4
    assert older[0]["started_at"].endswith("+00:00")
    assert older[0]["finished_at"].endswith("+00:00")


def test_existing_run_database_adds_verified_report_column(tmp_path):
    """旧运行库升级后仍能读取历史，并能登记新核验报告。"""
    path = tmp_path / "runtime.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE agent_runs (run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, "
            "task_name TEXT NOT NULL, trigger_source TEXT NOT NULL, instruction TEXT NOT NULL, "
            "status TEXT NOT NULL, output TEXT NOT NULL DEFAULT '', error TEXT, "
            "started_at REAL NOT NULL, finished_at REAL, duration_ms INTEGER, "
            "message_count INTEGER, resume_source_run_id TEXT)"
        )
    store = RuntimeStore(path)
    workspace = str((tmp_path / "project").resolve())
    store.start_run(run_id="new-report", thread_id="new-thread", task_name="报告",
                    trigger="api", instruction="生成报告", workspace=workspace)
    assert store.finish_run("new-report", status="succeeded",
                            verified_report_path=f"{workspace}/summary.md")
    assert store.list_verified_reports(workspace=workspace)[0]["verified_report_path"] == f"{workspace}/summary.md"


def test_run_metrics_migrate_and_aggregate_by_workspace_thread_and_time(tmp_path):
    """旧库可升级；单次记录和会话、时间汇总均不跨工作区。"""
    database = tmp_path / "runtime.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE agent_runs (run_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, "
            "task_name TEXT NOT NULL, trigger_source TEXT NOT NULL, instruction TEXT NOT NULL, "
            "status TEXT NOT NULL, output TEXT NOT NULL DEFAULT '', error TEXT, "
            "started_at REAL NOT NULL, finished_at REAL, duration_ms INTEGER, "
            "message_count INTEGER, resume_source_run_id TEXT)"
        )
    store = RuntimeStore(database)
    first = str(tmp_path / "first")
    other = str(tmp_path / "other")
    for run_id, thread, workspace, started in (
        ("one", "same", first, 100.0),
        ("two", "same", first, 200.0),
        ("outside", "different", other, 150.0),
    ):
        store.start_run(run_id=run_id, thread_id=thread, task_name="metric",
                        trigger="api", instruction="check", workspace=workspace, started_at=started)
        store.finish_run(run_id, status="succeeded", duration_ms=10,
                         metrics={"model_calls": 1, "model_errors": 0, "model_duration_ms": 7,
                                  "input_tokens": 2, "output_tokens": 3, "total_tokens": 5,
                                  "tool_calls": 1, "tool_errors": 0, "tool_duration_ms": 2})
    assert store.get_run("one", workspace=first)["total_tokens"] == 5
    summary = store.summarize_runs(workspace=first, thread_id="same")
    assert summary["runs"] == 2
    assert summary["total_tokens"] == 10
    assert summary["tool_calls"] == 2
    assert summary["estimated_cost"] is None
    assert store.get_run("one", workspace=first)["estimated_cost"] is None
    assert store.summarize_runs(workspace=first, started_after=150, started_before=250)["runs"] == 1
    assert store.summarize_runs(workspace=other)["runs"] == 1

    store.start_run(run_id="unknown", thread_id="same", task_name="old",
                    trigger="api", instruction="check", workspace=first, started_at=300)
    store.finish_run("unknown", status="failed", duration_ms=5)
    mixed = store.summarize_runs(workspace=first, thread_id="same")
    assert mixed["runs"] == 3 and mixed["failed"] == 1
    assert mixed["duration_ms"] == 25
    assert mixed["total_tokens"] is None
    assert mixed["model_calls"] is None

    store.start_run(run_id="failed-timing", thread_id="timing", task_name="失败耗时",
                    trigger="api", instruction="check", workspace=first, started_at=400)
    store.finish_run("failed-timing", status="failed", finished_at=400.25)
    assert store.get_run("failed-timing", workspace=first)["duration_ms"] == 250


def test_run_call_history_is_scoped_and_cleared_with_run(tmp_path):
    """旧库兼容新增轨迹；只有所属目录可读，删除运行时清理调用。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    workspace = str(tmp_path / "project")
    store.start_run(run_id="trace", thread_id="trace-thread", task_name="核对",
                    trigger="api", instruction="核对", workspace=workspace,
                    model_provider="minimax", model_name="MiniMax-M3")
    store.record_run_call({"run_id": "trace", "call_id": "model-one", "kind": "model",
                           "name": "", "status": "failed", "duration_ms": 40,
                           "error_type": "TimeoutError"})
    assert store.get_run("trace", workspace=workspace)["model_name"] == "MiniMax-M3"
    calls = RuntimeStore(store.path).get_run_calls("trace", workspace=workspace)
    assert calls[0]["error_type"] == "TimeoutError"
    assert calls[0]["total_tokens"] is None
    assert "instruction" not in calls[0]
    assert store.get_run_calls("trace", workspace=str(tmp_path / "elsewhere")) is None
    store.finish_run("trace", status="failed")
    assert store.delete_run("trace", workspace=workspace)
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM run_call_records").fetchone()[0] == 0
    for run_id, thread_id in (("second", "second-thread"), ("third", "third-thread")):
        store.start_run(run_id=run_id, thread_id=thread_id, task_name="核对",
                        trigger="api", instruction="核对", workspace=workspace)
        store.record_run_call({"run_id": run_id, "call_id": "model-one", "kind": "model",
                               "name": "", "status": "succeeded", "duration_ms": 1})
        store.finish_run(run_id, status="succeeded")
    assert store.delete_runs_for_thread("second-thread") == 1
    assert store.clear_runs(workspace=workspace) == 1
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM run_call_records").fetchone()[0] == 0


def test_legacy_call_trace_migration_preserves_rows_and_accepts_retry(tmp_path):
    """旧唯一键移除后，原记录与同 call_id 的新尝试都可追溯。"""
    database = tmp_path / "runtime.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            """CREATE TABLE run_call_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL, call_id TEXT NOT NULL, kind TEXT NOT NULL,
                name TEXT NOT NULL, status TEXT NOT NULL, duration_ms INTEGER NOT NULL,
                error_type TEXT, input_tokens INTEGER, output_tokens INTEGER,
                total_tokens INTEGER, finished_at REAL NOT NULL,
                UNIQUE (run_id, kind, call_id)
            )"""
        )
        connection.execute(
            "INSERT INTO run_call_records "
            "(id, run_id, call_id, kind, name, status, duration_ms, finished_at) "
            "VALUES (9, 'legacy', 'read-1', 'tool', 'list_files', 'failed', 3, 100)"
        )
    store = RuntimeStore(database)
    store.initialize()
    store.start_run(run_id="legacy", thread_id="legacy", task_name="旧任务",
                    trigger="lab", instruction="列文件", workspace=str(tmp_path))
    store.record_run_call({"run_id": "legacy", "call_id": "read-1", "kind": "tool",
                           "name": "list_files", "status": "succeeded", "duration_ms": 4})
    RuntimeStore(database).initialize()  # 重启后迁移不能再次重建或丢记录。
    calls = store.get_run_calls("legacy", workspace=str(tmp_path))
    assert [(call["call_id"], call["status"]) for call in calls] == [
        ("read-1", "failed"), ("read-1", "succeeded"),
    ]
    with store._connect() as connection:
        ids = [row[0] for row in connection.execute(
            "SELECT id FROM run_call_records WHERE run_id = 'legacy' ORDER BY id"
        )]
    assert ids[0] == 9 and ids[1] > 9


def test_service_restart_marks_only_running_records_interrupted(tmp_path):
    """服务启动恢复只关闭未完成 run，不覆盖已成功的历史记录。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    _start_record(store, "run-running", started_at=100.0)
    _start_record(store, "run-finished", started_at=200.0)
    store.finish_run("run-finished", status="succeeded", output="done")

    assert store.mark_interrupted_runs() == 1
    rows = {row["run_id"]: row for row in store.list_runs()}
    assert rows["run-running"]["status"] == "interrupted"
    assert rows["run-running"]["error"] == "服务重启时任务仍在运行"
    assert rows["run-running"]["finished_at"] is not None
    assert rows["run-finished"]["status"] == "succeeded"


def test_first_terminal_state_wins_over_a_late_terminal_event(tmp_path):
    """取消、错误等迟到终态不能覆盖已经写入的最终结果。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    _start_record(store, "run-final-once", started_at=100.0)

    assert store.finish_run(
        "run-final-once", status="cancelled", error="用户取消", finished_at=101.0
    ) is True
    assert store.finish_run(
        "run-final-once", status="failed", error="迟到的工作线程错误", finished_at=102.0
    ) is False

    row = store.list_runs(limit=1)[0]
    assert row["status"] == "cancelled"
    assert row["error"] == "用户取消"


def test_run_records_redact_credentials_but_keep_diagnostic_context(tmp_path):
    """历史记录不可保存凭据，但仍保留错误类型和可操作的上下文。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    argv_secret = "sk-" + "dummy-argv-1234567890ab"
    store.start_run(
        run_id="run-redaction",
        thread_id="thread-redaction",
        task_name="task LLM_API_KEY=sk-dummy-task-1234567890ab",
        trigger="test",
        instruction='检查 api_key=sk-secret-value 和 {"access_token": "tok-json-secret"} 是否可用',
    )
    exec_id = store.start_command_execution(
        run_id="run-redaction",
        call_id="call-cmd-redact",
        category="python_test",
        argv=f'["pytest", "LLM_API_KEY={argv_secret}"]',
        cwd="sub",
        timeout_seconds=60,
    )
    store.finish_command_execution(
        exec_id,
        status="failed",
        exit_code=2,
        output_summary="AssertionError: Authorization: Bearer cmd-bearer-secret https://bob:urlpass@example.test/api",
    )
    store.finish_run(
        "run-redaction",
        status="failed",
        output="Authorization: Bearer token-secret-value",
        error="ProviderError: password=hunter2 sk-standalone-secret-1234567890 请求失败",
    )

    row = store.list_runs(limit=1)[0]
    serialized = "\n".join(str(row[key]) for key in ("task_name", "instruction", "output", "error"))
    for secret in (
        "sk-dummy-task-1234567890ab",
        "sk-secret-value",
        "tok-json-secret",
        "token-secret-value",
        "hunter2",
        "sk-standalone-secret-1234567890",
    ):
        assert secret not in serialized
    assert row["run_id"] == "run-redaction"
    assert row["status"] == "failed"
    assert "ProviderError" in row["error"]
    assert "[已隐藏]" in serialized

    checks = store.get_run_checks("run-redaction")
    assert len(checks) == 1
    check = checks[0]
    check_text = f"{check['argv']} {check['output_summary']}"
    for secret in (argv_secret, "cmd-bearer-secret", "urlpass"):
        assert secret not in check_text
    assert check["call_id"] == "call-cmd-redact"
    assert check["category"] == "python_test"
    assert check["cwd"] == "sub"
    assert check["status"] == "failed"
    assert check["exit_code"] == 2
    assert "AssertionError" in check["output_summary"]
    assert "[已隐藏]" in check_text


def test_database_file_is_private_on_posix(tmp_path):
    """POSIX 环境下运行记录数据库权限限制为当前用户读写。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()

    if store.path.stat().st_mode & 0o777 != 0o600:
        pytest.skip("当前文件系统不支持 POSIX 权限模式")
    assert store.path.stat().st_mode & 0o777 == 0o600


def test_command_audit_records_only_the_first_terminal_state(tmp_path):
    """开发命令审计关联 run/call，且终态不能被迟到更新覆盖。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    execution_id = store.start_command_execution(
        run_id="run-command", call_id="call-command", category="python_test",
        argv='["python", "-m", "pytest"]', cwd=".", timeout_seconds=60,
        started_at=1.0,
    )
    store.finish_command_execution(
        execution_id, status="succeeded", exit_code=0, output_summary="ok", finished_at=2.0,
    )
    store.finish_command_execution(
        execution_id, status="failed", exit_code=1, output_summary="late", finished_at=3.0,
    )

    with store._connect() as connection:
        row = connection.execute(
            "SELECT run_id, call_id, status, exit_code, output_summary, finished_at "
            "FROM command_executions WHERE id = ?", (execution_id,),
        ).fetchone()
    assert dict(row) == {
        "run_id": "run-command", "call_id": "call-command", "status": "succeeded",
        "exit_code": 0, "output_summary": "ok", "finished_at": 2.0,
    }


def test_command_audit_migrates_and_repair_history_cascades(tmp_path):
    """旧审计表可迁移；修复轮次、备份和删除级联能跨实例读取。"""
    import sqlite3

    path = tmp_path / "runtime.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE command_executions (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, call_id TEXT NOT NULL, category TEXT NOT NULL, argv TEXT NOT NULL, cwd TEXT NOT NULL, timeout_seconds INTEGER NOT NULL, status TEXT NOT NULL, exit_code INTEGER, output_summary TEXT NOT NULL DEFAULT '', started_at REAL NOT NULL, finished_at REAL)")
    connection.commit()
    connection.close()

    store = RuntimeStore(path)
    store.initialize()
    with store._connect() as migrated:
        assert migrated.execute("SELECT name FROM sqlite_master WHERE name = 'approval_decisions'").fetchone()
    workspace = str(tmp_path / "project")
    store.start_run(run_id="source", thread_id="thread", task_name="check", trigger="api", instruction="run", workspace=workspace)
    execution_id = store.start_command_execution(
        run_id="source", call_id="call", category="python_test", argv='["python3", "-I", "-m", "pytest"]',
        cwd=".", timeout_seconds=30, workspace=workspace,
    )
    store.finish_command_execution(execution_id, status="failed", exit_code=1, output_summary="failed")
    store.finish_run("source", status="failed")
    assert store.get_failed_command_for_thread(
        run_id="source", call_id="call", thread_id="thread", workspace=workspace,
    ) is not None
    assert store.get_failed_command_for_thread(
        run_id="source", call_id="call", thread_id="thread", workspace=str(tmp_path / "other"),
    ) is None

    store.start_run(
        run_id="repair", thread_id="thread", task_name="repair", trigger="api", instruction="repair",
        workspace=workspace, repair_source_run_id="source", repair_source_call_id="call",
    )
    repair_check_id = store.start_command_execution(
        run_id="repair", call_id="verify", category="python_test", argv='["python3", "-I", "-m", "pytest"]',
        cwd=".", timeout_seconds=30, workspace=workspace, repair_run_id="repair",
        repair_source_run_id="source", repair_source_call_id="call", repair_round=1,
    )
    store.finish_command_execution(repair_check_id, status="succeeded", exit_code=0, output_summary="ok")
    store.update_repair_session("repair", status="succeeded", attempts=1, backup_id="20261127T120000Z-abcdef123456")
    store.finish_run("repair", status="succeeded")
    checks = RuntimeStore(path).get_run_checks("repair", workspace=workspace)
    assert checks[0]["repair_round"] == 1
    assert checks[0]["repair_rounds"] == 1
    assert checks[0]["repair_status"] == "succeeded"
    assert checks[0]["repair_attempts"] == 1
    assert checks[0]["repair_sessions"] == [{
        "status": "succeeded", "attempts": 1,
        "backup_ids": ["20261127T120000Z-abcdef123456"],
    }]
    assert checks[0]["repair_backup_ids"] == ["20261127T120000Z-abcdef123456"]

    assert store.delete_run("source", workspace=workspace) is True
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM command_executions").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM repair_sessions").fetchone()[0] == 0


def test_approval_history_scoping_command_result_and_deletion(tmp_path):
    """审批和命令结果按调用关联；跨工作区不可读，三种删除路径清理关联。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    workspace = str(tmp_path / "project")
    for run_id, thread_id in (("one", "first"), ("two", "second"), ("three", "third")):
        store.start_run(run_id=run_id, thread_id=thread_id, task_name="操作", trigger="api",
                        instruction="操作", workspace=workspace)
        store.record_approval(run_id, "call", "run_command", "workspace_command", "approved", 1.0)
    store.record_approved_tool_result("one", "call", status="running")
    command_id = store.start_command_execution(
        run_id="one", call_id="call", category="python_test", argv='["python3"]',
        cwd=".", timeout_seconds=30, workspace=workspace,
    )
    store.finish_command_execution(command_id, status="failed", exit_code=1, output_summary="failed")
    store.record_approved_tool_result("one", "call", status="failed", duration_ms=25)
    record = RuntimeStore(store.path).get_run_approvals("one", workspace=workspace)[0]
    assert record["outcome"] == "approved"
    assert record["execution_status"] == "failed"
    assert record["command_status"] == "failed"
    assert record["exit_code"] == 1
    assert record["execution_duration_ms"] == 25
    assert "argv" not in record
    assert store.get_run_approvals("one", workspace=str(tmp_path / "other")) is None
    with pytest.raises(sqlite3.IntegrityError):
        store.record_approval("one", "call", "run_command", "workspace_command", "rejected", 2.0)
    for run_id in ("one", "two", "three"):
        store.finish_run(run_id, status="succeeded")
    assert store.delete_run("one", workspace=workspace)
    assert store.get_run_approvals("one", workspace=workspace) is None
    assert store.delete_runs_for_thread("second") == 1
    assert store.clear_runs(workspace=workspace) == 1
    with store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) FROM approval_decisions").fetchone()[0] == 0


# ============================================================
# 3. 同步 runner 持久化
# ============================================================

def test_run_task_persists_success_and_returns_run_id(tmp_path, monkeypatch):
    """同步入口将最终回答写入历史，并向调用方返回可查询的 run_id。"""
    import runtime.runner as runner_mod

    store = RuntimeStore(tmp_path / "runtime.sqlite3")

    class FakeAgent:
        def invoke(self, *_args, **_kwargs):
            return {"messages": [AIMessage(content="同步任务完成")]}

    monkeypatch.setattr(runner_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(runner_mod, "get_agent", lambda: FakeAgent())

    result = runner_mod.run_task(
        instruction="运行同步持久化检查",
        task_name="同步检查",
        trigger="schedule",
        thread_id="cron-storage-check",
    )

    record = store.list_runs(limit=1)[0]
    assert result["run_id"] == record["run_id"]
    assert result["output"] == "同步任务完成"
    assert record["thread_id"] == "cron-storage-check"
    assert record["trigger"] == "schedule"
    assert record["status"] == "succeeded"
    assert record["output"] == "同步任务完成"
    assert record["message_count"] == 1


def test_run_task_persists_agent_failure(tmp_path, monkeypatch):
    """Agent 初始化或 invoke 失败时，同步入口记录失败后仍抛出原异常。"""
    import runtime.runner as runner_mod

    store = RuntimeStore(tmp_path / "runtime.sqlite3")

    class FailingAgent:
        def invoke(self, *_args, **_kwargs):
            raise RuntimeError("provider unavailable")

    monkeypatch.setattr(runner_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(runner_mod, "get_agent", lambda: FailingAgent())

    with pytest.raises(RuntimeError, match="provider unavailable"):
        runner_mod.run_task(instruction="运行失败路径检查")

    record = store.list_runs(limit=1)[0]
    assert record["status"] == "failed"
    assert record["error"] == "RuntimeError: provider unavailable"
    assert record["finished_at"] is not None


# ============================================================
# 4. WebSocket run 与 `/runs` 接口持久化
# ============================================================

@pytest.fixture
def isolated_server_store(tmp_path, monkeypatch):
    """把服务 lifespan、任务表和调度器隔离到临时 SQLite 数据库。"""
    import runtime.server as server_mod
    import runtime.tasks as tasks_mod

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *args, **kwargs: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda: None)

    # Lifespan 会调用 configure_persistence 重新绑定这两个全局值，测试后恢复原状态。
    monkeypatch.setattr(tasks_mod, "_registry", tasks_mod._registry.copy())
    monkeypatch.setattr(tasks_mod, "_store", tasks_mod._store)
    return store


def _receive_until_terminal(websocket, terminal_types: set[str]) -> list[dict]:
    """接收 WebSocket 事件直到出现终态，防止测试漏掉持久化完成时机。"""
    events = []
    for _ in range(30):
        event = websocket.receive_json()
        events.append(event)
        if event["type"] in terminal_types:
            return events
    raise AssertionError(f"未收到终态事件：{[event['type'] for event in events]}")


def _checkpoint_before_tools(agent, thread_id: str, tool_name: str, args: dict) -> None:
    """模拟服务退出时已保存模型决策、但尚未执行工具的检查点。"""
    config = {"configurable": {"thread_id": thread_id}}
    agent.update_state(config, {"messages": [
        HumanMessage(content="只读任务"),
        AIMessage(content="", tool_calls=[{
            "name": tool_name, "args": args, "id": "pending-tool", "type": "tool_call",
        }]),
    ]}, as_node="model")
    # create_agent 的 after_model 中间件仍需依次通过；不执行 tools 节点。
    for _ in range(20):
        snapshot = agent.get_state(config)
        if snapshot.next == ("tools",):
            return
        assert len(snapshot.next) == 1
        agent.update_state(config, {}, as_node=snapshot.next[0])
    raise AssertionError("未到达待执行工具检查点")


def test_interrupted_read_only_step_resumes_once_without_replaying_input(
    isolated_server_store, monkeypatch
):
    """显式续跑只执行待处理的只读工具，并留下来源记录。"""
    import runtime.server as server_mod
    from agent.graph import build_agent

    thread_id = "thread-safe-resume"
    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="目录读取完成")])),
        checkpointer=InMemorySaver(),
    )
    _checkpoint_before_tools(agent, thread_id, "list_files", {})
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    isolated_server_store.start_run(
        run_id="source-read", thread_id=thread_id, task_name="只读任务",
        trigger="api", instruction="只读任务",
    )

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.resume", "source_run_id": "source-read", "thread_id": thread_id,
            })
            events = _receive_until_terminal(websocket, {"run.end", "run.error"})
        assert events[0]["type"] == "run.start"
        assert events[-1]["type"] == "run.end"
        assert any(event["type"] == "tool.end" and event["name"] == "list_files" for event in events)
        resumed = isolated_server_store.get_run(events[0]["run_id"])
        assert resumed["resume_source_run_id"] == "source-read"
        assert resumed["status"] == "succeeded"
        assert sum(isinstance(message, HumanMessage) for message in agent.get_state({
            "configurable": {"thread_id": thread_id},
        }).values["messages"]) == 1

        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.resume", "source_run_id": "source-read", "thread_id": thread_id,
            })
            refused = websocket.receive_json()
        assert refused["type"] == "run.error"


@pytest.mark.parametrize("tool_name,args", [
    ("write_file", {"path": "must-not-exist.txt", "content": "x"}),
    ("notify", {"message": "must-not-send"}),
])
def test_interrupted_effect_step_cannot_be_replayed(
    isolated_server_store, monkeypatch, tool_name, args
):
    """写入和外部通知的待执行调用不能由旧检查点自动重放。"""
    import runtime.server as server_mod
    from agent.graph import build_agent

    thread_id = f"thread-refuse-{tool_name}"
    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="不应调用模型")])),
        checkpointer=InMemorySaver(),
    )
    _checkpoint_before_tools(agent, thread_id, tool_name, args)
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    isolated_server_store.start_run(
        run_id=f"source-{tool_name}", thread_id=thread_id, task_name="高风险任务",
        trigger="api", instruction="高风险任务",
    )
    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.resume", "source_run_id": f"source-{tool_name}",
                "thread_id": thread_id,
            })
            event = websocket.receive_json()
        assert event["type"] == "run.error"
        assert "不能自动重放" in event["message"]
        assert [run["run_id"] for run in client.get("/runs").json()] == [f"source-{tool_name}"]


def test_resumed_read_step_needs_fresh_approval_before_later_write(
    isolated_server_store, monkeypatch, tmp_path
):
    """旧运行的授权不会传入新 Context；后续写工具仍逐次审批。"""
    import runtime.server as server_mod
    from agent.graph import build_agent
    from agent.tools import files as files_mod

    target = tmp_path / "must-not-exist.txt"
    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path)
    thread_id = "thread-resume-approval"
    write = AIMessage(content="", tool_calls=[{
        "name": "write_file", "args": {"path": target.name, "content": "x"},
        "id": "new-write", "type": "tool_call",
    }])
    agent = build_agent(
        model=FakeModel(messages=iter([write, AIMessage(content="用户拒绝，文件未写入")])),
        checkpointer=InMemorySaver(),
    )
    _checkpoint_before_tools(agent, thread_id, "list_files", {})
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    isolated_server_store.start_run(
        run_id="source-approval", thread_id=thread_id, task_name="先读后写",
        trigger="api", instruction="先读后写",
    )

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.resume", "source_run_id": "source-approval", "thread_id": thread_id,
            })
            events = []
            for _ in range(30):
                event = websocket.receive_json()
                events.append(event)
                if event["type"] == "approval.request":
                    websocket.send_json({
                        "type": "approval.respond", "run_id": event["run_id"],
                        "call_id": event["call_id"], "approved": False,
                    })
                if event["type"] in {"run.end", "run.error"}:
                    break
        assert any(event["type"] == "approval.request" and event["name"] == "write_file" for event in events)
        assert events[-1]["type"] == "run.end"
        assert not target.exists()


def test_resume_source_requires_same_workspace_and_latest_run(tmp_path):
    """登记新运行时再次核对目录与来源，防止预检查之后发生竞争。"""
    store = RuntimeStore(tmp_path / "runs.sqlite3")
    workspace = str((tmp_path / "project").resolve())
    store.start_run(
        run_id="source", thread_id="thread", task_name="原任务", trigger="api",
        instruction="只读任务", workspace=workspace,
    )
    store.finish_run("source", status="interrupted")
    with pytest.raises(ThreadWorkspaceConflict):
        store.start_run(
            run_id="wrong-workspace", thread_id="thread", task_name="续跑", trigger="api",
            instruction="只读任务", workspace=str((tmp_path / "other").resolve()),
            resume_source_run_id="source",
        )
    store.start_run(
        run_id="later", thread_id="thread", task_name="后续任务", trigger="api",
        instruction="新问题", workspace=workspace,
    )
    store.finish_run("later", status="succeeded")
    with pytest.raises(ThreadWorkspaceConflict):
        store.start_run(
            run_id="stale-source", thread_id="thread", task_name="续跑", trigger="api",
            instruction="只读任务", workspace=workspace, resume_source_run_id="source",
        )


def test_resume_rejects_checkpoint_created_after_source_interruption(
    isolated_server_store, monkeypatch
):
    """即使后续运行记录被删除，也不能把它的检查点归给旧中断任务。"""
    import runtime.server as server_mod
    from agent.graph import build_agent

    thread_id = "thread-stale-checkpoint"
    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="不应调用模型")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    isolated_server_store.start_run(
        run_id="old-source", thread_id=thread_id, task_name="旧任务",
        trigger="api", instruction="旧任务",
    )
    isolated_server_store.finish_run(
        "old-source", status="interrupted", finished_at=time.time() - 60,
    )
    _checkpoint_before_tools(agent, thread_id, "list_files", {})

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.resume", "source_run_id": "old-source", "thread_id": thread_id,
            })
            event = websocket.receive_json()
        assert event["type"] == "run.error"
        assert "检查点晚于中断记录" in event["message"]
        assert [run["run_id"] for run in client.get("/runs").json()] == ["old-source"]


def test_websocket_success_is_queryable_from_runs_endpoint(
    isolated_server_store, monkeypatch
):
    """真实 WebSocket 生命周期结束后，`GET /runs` 能读到对应记录。"""
    import runtime.server as server_mod

    # 不读取真实单例；下面显式注入一次性假模型 Agent。
    from agent.graph import build_agent

    test_agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="流式任务完成")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: test_agent)

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.start",
                "instruction": "运行 WebSocket 持久化检查",
                "task_name": "流式检查",
                "thread_id": "thread-storage-ws",
            })
            events = _receive_until_terminal(websocket, {"run.end", "run.error"})

        assert events[0]["type"] == "run.start"
        assert events[-1]["type"] == "run.end"
        assert events[-1]["output"] == "流式任务完成"

        response = client.get("/runs?limit=10&offset=0")
        assert response.status_code == 200
        assert client.get("/runs?limit=101").status_code == 422
        records = response.json()

    assert len(records) == 1
    assert records[0]["run_id"] == events[0]["run_id"]
    assert records[0]["thread_id"] == "thread-storage-ws"
    assert records[0]["status"] == "succeeded"
    assert records[0]["output"] == "流式任务完成"


def test_run_checks_endpoint_is_workspace_scoped_and_revalidates_repairability(
    isolated_server_store, tmp_path, monkeypatch,
):
    """检查历史仅在所属工作目录可见，并按当前命令白名单计算可修复状态。"""
    import runtime.server as server_mod
    import runtime.workspaces as workspaces_mod

    project = tmp_path / "project"
    other_project = tmp_path / "other-project"
    project.mkdir()
    other_project.mkdir()
    workspace = str(project)
    app_home = tmp_path / "desktop-home"
    app_home.mkdir()
    (app_home / "working-directory.txt").write_text(
        f"{project}\n{other_project}\n", encoding="utf-8",
    )
    monkeypatch.setattr(workspaces_mod, "APP_HOME", app_home)
    access = server_mod.DesktopAccess("c" * 64, "d" * 64)
    monkeypatch.setattr(server_mod.app.state, "desktop_access", access, raising=False)
    isolated_server_store.start_run(
        run_id="checks-source", thread_id="checks-thread", task_name="check", trigger="api",
        instruction="check", workspace=workspace,
    )
    audit_id = isolated_server_store.start_command_execution(
        run_id="checks-source", call_id="check-call", category="git_check",
        argv='["git", "status", "--short"]', cwd=".", timeout_seconds=30, workspace=workspace,
    )
    isolated_server_store.finish_command_execution(audit_id, status="failed", exit_code=1, output_summary="failed")
    isolated_server_store.finish_run("checks-source", status="failed")

    headers = {"Authorization": f"Bearer {access.token}", "X-Agent-Workspace": workspace}
    with TestClient(server_mod.app, headers=headers) as client:
        response = client.get("/runs/checks-source/checks")
        assert response.status_code == 200
        assert response.json()[0]["repairable"] is True
        assert client.get(
            "/runs/checks-source/checks",
            headers={**headers, "X-Agent-Workspace": str(other_project)},
        ).status_code == 404
def test_websocket_cancel_is_persisted_as_cancelled(isolated_server_store, monkeypatch):
    """WebSocket 取消终态与持久化状态一致。"""
    import runtime.server as server_mod

    class SlowAgent:
        def stream(self, *_args, **_kwargs):
            # 第一帧让 run 进入消费循环；延迟第二帧给 WebSocket 发出 cancel 的机会。
            yield "values", {"messages": []}
            time.sleep(0.2)
            yield "values", {"messages": []}

    monkeypatch.setattr(server_mod, "get_agent", lambda: SlowAgent())

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.start",
                "instruction": "运行 WebSocket 取消持久化检查",
                "thread_id": "thread-storage-cancel",
            })
            start_events = _receive_until_terminal(websocket, {"run.start", "run.error"})
            assert start_events[-1]["type"] == "run.start"
            websocket.send_json({"type": "cancel"})
            terminal_events = _receive_until_terminal(
                websocket, {"run.cancelled", "run.end", "run.error"}
            )

        assert terminal_events[-1]["type"] == "run.cancelled"
        records = client.get("/runs?limit=10&offset=0").json()

    assert len(records) == 1
    assert records[0]["run_id"] == start_events[0]["run_id"]
    assert records[0]["status"] == "cancelled"


def test_websocket_does_not_start_when_run_record_cannot_be_written(
    isolated_server_store, monkeypatch
):
    """运行记录起始行无法写入时，端点返回错误并清理 run，不调用 Agent。"""
    import runtime.server as server_mod

    class AgentMustNotRun:
        def stream(self, *_args, **_kwargs):
            raise AssertionError("记录写入失败后不应启动 Agent")

    def fail_start(**_kwargs):
        raise OSError("runtime database is unavailable")

    monkeypatch.setattr(server_mod, "get_agent", lambda: AgentMustNotRun())
    monkeypatch.setattr(isolated_server_store, "start_run", fail_start)

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({
                "type": "run.start",
                "instruction": "运行持久化失败边界检查",
            })
            events = _receive_until_terminal(websocket, {"run.error"})
        assert "无法保存运行记录" in events[-1]["message"]
        assert client.app.state.run_manager.active() == []

    assert isolated_server_store.list_runs() == []


def test_checkpoint_thread_history_lists_sessions_without_run_rows(
    isolated_server_store, monkeypatch
):
    """历史会话直接从 Checkpointer 列出，不依赖新版运行记录表。"""
    import runtime.server as server_mod

    from agent.graph import build_agent

    memory = InMemorySaver()
    test_agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="第一段回答"),
            AIMessage(content="第二段回答"),
        ])),
        checkpointer=memory,
    )
    for thread_id, question in (
        ("thread-history-old", "第一段历史提问"),
        ("thread-history-new", "第二段历史提问"),
    ):
        test_agent.invoke(
            {"messages": [HumanMessage(content=question)]},
            {"configurable": {"thread_id": thread_id}},
        )
    monkeypatch.setattr(server_mod, "get_agent", lambda: test_agent)

    with TestClient(server_mod.app) as client:
        first_page = client.get("/threads?limit=1&offset=0")
        second_page = client.get("/threads?limit=1&offset=1")

    assert first_page.status_code == 200
    assert second_page.status_code == 200
    first_payload = first_page.json()
    second_payload = second_page.json()
    assert first_payload["has_more"] is True
    assert second_payload["has_more"] is False
    sessions = first_payload["threads"] + second_payload["threads"]
    assert {session["thread_id"] for session in sessions} == {
        "thread-history-old",
        "thread-history-new",
    }
    assert {session["title"] for session in sessions} == {
        "第一段历史提问",
        "第二段历史提问",
    }
    assert {session["preview"] for session in sessions} == {
        "第一段回答",
        "第二段回答",
    }
    assert isolated_server_store.list_runs() == []


def _seed_finished_run(
    store: RuntimeStore,
    run_id: str,
    thread_id: str,
    *,
    started_at: float,
) -> None:
    """为历史删除语义测试创建一条已完成运行记录。"""
    store.start_run(
        run_id=run_id,
        thread_id=thread_id,
        task_name=f"任务-{run_id}",
        trigger="api",
        instruction=f"处理 {run_id}",
        started_at=started_at,
    )
    store.finish_run(
        run_id,
        status="succeeded",
        output=f"完成 {run_id}",
        finished_at=started_at + 1,
    )


def test_desktop_history_follows_workspace_and_preserves_unfiled_threads(
    isolated_server_store, tmp_path, monkeypatch
):
    """两个同名目录分别恢复历史；清空运行记录不会抹掉归属；旧会话续聊时才归档。"""
    import runtime.server as server
    import runtime.workspaces as workspaces_mod
    from agent.graph import build_agent
    from urllib.parse import quote

    agent = build_agent(
        model=FakeModel(messages=iter(AIMessage(content="已记录") for _ in range(5))),
        checkpointer=InMemorySaver(),
    )
    agent.invoke({"messages": [HumanMessage(content="旧版对话")]}, {"configurable": {"thread_id": "old"}})
    monkeypatch.setattr(server, "get_agent", lambda: agent)
    access = server.DesktopAccess("a" * 64, "b" * 64)
    monkeypatch.setattr(server.app.state, "desktop_access", access, raising=False)
    project_a, project_b = tmp_path / "甲" / "项目", tmp_path / "乙" / "项目"
    project_a.mkdir(parents=True)
    project_b.mkdir(parents=True)
    app_home = tmp_path / "desktop-home"
    app_home.mkdir()
    (app_home / "working-directory.txt").write_text(
        f"{project_a}\n{project_b}\n", encoding="utf-8",
    )
    monkeypatch.setattr(workspaces_mod, "APP_HOME", app_home)
    headers = {"Authorization": f"Bearer {access.token}"}
    protocols = [server.DESKTOP_WS_PROTOCOL, f"bearer.{access.token}"]

    with TestClient(server.app, headers=headers) as client:
        def run(workspace, instruction, thread_id=None):
            with client.websocket_connect("/ws", subprotocols=protocols) as websocket:
                websocket.send_json({
                    "type": "run.start", "instruction": instruction,
                    "thread_id": thread_id, "workspace": str(workspace),
                })
                return _receive_until_terminal(websocket, {"run.end", "run.error"})

        def scoped_headers(workspace):
            return {
                **headers,
                "X-Agent-Workspace": quote(str(workspace), safe="/:@-_.!~*'()"),
            }

        def titles(workspace, scope="current", **params):
            page = client.get(
                "/threads", params={"scope": scope, **params}, headers=scoped_headers(workspace),
            ).json()
            return [item["title"] for item in page["threads"]]

        events_a = run(project_a, "甲的对话")
        assert events_a[-1]["type"] == "run.end"
        thread_a, run_a = events_a[0]["thread_id"], events_a[0]["run_id"]
        assert titles(project_a) == ["甲的对话"]
        assert titles(project_a, "legacy") == ["旧版对话"]

        assert titles(project_b) == []
        assert client.get("/runs", headers=scoped_headers(project_b)).json() == []
        assert client.get(
            "/threads/messages", params={"thread_id": thread_a}, headers=scoped_headers(project_b),
        ).status_code == 404
        assert client.delete(
            "/threads", params={"thread_id": thread_a}, headers=scoped_headers(project_b),
        ).status_code == 404
        assert client.delete(f"/runs/{run_a}", headers=scoped_headers(project_b)).json()["deleted"] is False
        assert run(project_b, "错误目录续聊", thread_a)[-1]["type"] == "run.error"
        assert run(project_b, "乙的对话")[-1]["type"] == "run.end"
        assert titles(project_b) == ["乙的对话"]
        assert client.delete("/runs", headers=scoped_headers(project_b)).json() == {"deleted": 1}
        assert titles(project_b) == ["乙的对话"]

        assert [row["run_id"] for row in client.get("/runs", headers=scoped_headers(project_a)).json()] == [run_a]
        previous = client.get(
            "/threads/messages", params={"thread_id": thread_a}, headers=scoped_headers(project_a),
        ).json()
        assert previous["messages"][0]["content"] == "甲的对话"
        assert run(project_a, "继续旧版对话", "old")[-1]["type"] == "run.end"
        assert titles(project_a, "legacy") == []
        assert titles(project_a, limit=1, offset=1) == ["甲的对话"]
        assert client.delete(
            "/threads", params={"thread_id": "old"}, headers=scoped_headers(project_a),
        ).json()["deleted_runs"] == 1
        assert "old" not in RuntimeStore(isolated_server_store.path).thread_workspaces()


def test_thread_messages_restore_and_continue_the_same_thread(
    isolated_server_store, monkeypatch
):
    """消息接口过滤内部提示，恢复后的下一轮沿用原 thread_id 和完整记忆。"""
    import runtime.server as server_mod

    from agent.graph import build_agent

    thread_id = "thread-history-resume"
    test_agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="第一轮回答"),
            AIMessage(content="第二轮回答"),
        ])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: test_agent)

    with TestClient(server_mod.app) as client:
        for instruction, expected_output in (
            ("第一轮问题", "第一轮回答"),
            ("继续这个会话", "第二轮回答"),
        ):
            with client.websocket_connect("/ws") as websocket:
                websocket.send_json({
                    "type": "run.start",
                    "instruction": instruction,
                    "thread_id": thread_id,
                })
                events = _receive_until_terminal(websocket, {"run.end", "run.error"})
            assert events[-1]["type"] == "run.end"
            assert events[-1]["output"] == expected_output

        response = client.get("/threads/messages", params={"thread_id": thread_id})
        session = client.get("/threads?limit=10&offset=0").json()["threads"][0]

    assert response.status_code == 200
    payload = response.json()
    assert payload["thread_id"] == thread_id
    assert payload["truncated"] is False
    assert [(item["role"], item["content"]) for item in payload["messages"]] == [
        ("user", "第一轮问题"),
        ("assistant", "第一轮回答"),
        ("user", "继续这个会话"),
        ("assistant", "第二轮回答"),
    ]
    assert session["thread_id"] == thread_id
    assert session["title"] == "第一轮问题"
    assert session["preview"] == "第二轮回答"
    assert session["message_count"] == 4


def test_deleting_runs_and_clearing_history_preserve_checkpoint(
    isolated_server_store, monkeypatch
):
    """删除单条或清空运行记录都不能删除对应的会话记忆。"""
    import runtime.server as server_mod

    from agent.context import AgentContext
    from agent.graph import build_agent

    thread_id = "thread-history-keep"
    test_agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="会话记忆仍在")])),
        checkpointer=InMemorySaver(),
    )
    test_agent.invoke(
        {"messages": [HumanMessage(content="需要保留的提问")]},
        {"configurable": {"thread_id": thread_id}},
        context=AgentContext(allow_write=True),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: test_agent)
    _seed_finished_run(isolated_server_store, "run-delete-one", thread_id, started_at=10)
    _seed_finished_run(isolated_server_store, "run-clear-rest", thread_id, started_at=20)

    with TestClient(server_mod.app) as client:
        deleted = client.delete("/runs/run-delete-one")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert [row["run_id"] for row in client.get("/runs").json()] == ["run-clear-rest"]
        assert client.get("/threads/messages", params={"thread_id": thread_id}).json()[
            "message_count"
        ] == 2

        cleared = client.delete("/runs")
        assert cleared.status_code == 200
        assert cleared.json()["deleted"] == 1
        assert client.get("/runs").json() == []
        messages = client.get("/threads/messages", params={"thread_id": thread_id}).json()
        threads = client.get("/threads").json()["threads"]

    assert messages["message_count"] == 2
    assert any(item["thread_id"] == thread_id for item in threads)


def test_running_history_cannot_be_deleted_or_cleared(
    isolated_server_store, monkeypatch
):
    """仍在运行的记录不能单独删除，也不能通过清空历史绕过保护。"""
    import runtime.server as server_mod

    from agent.graph import build_agent

    test_agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="不会实际调用")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: test_agent)

    with TestClient(server_mod.app) as client:
        # lifespan 会把启动前遗留的 running 标记为 interrupted，所以必须在服务
        # 启动后创建当前进程内的运行记录，才能验证在线保护语义。
        isolated_server_store.start_run(
            run_id="run-live",
            thread_id="thread-live",
            task_name="当前运行任务",
            trigger="api",
            instruction="不能删除",
            started_at=20,
        )
        assert client.delete("/runs/run-live").status_code == 409
        assert client.delete("/runs").status_code == 409

        isolated_server_store.finish_run("run-live", status="cancelled")
        assert client.delete("/runs/run-live").status_code == 200


def test_deleting_thread_removes_checkpoint_and_only_its_runs(
    isolated_server_store, monkeypatch
):
    """删除整个会话清理其 Checkpointer 和关联记录，但不影响其他会话。"""
    import runtime.server as server_mod

    from agent.context import AgentContext
    from agent.graph import build_agent

    target_thread = "thread-history-delete"
    other_thread = "thread-history-other"
    test_agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="待删除回答"),
            AIMessage(content="保留回答"),
        ])),
        checkpointer=InMemorySaver(),
    )
    for thread_id, question in (
        (target_thread, "待删除问题"),
        (other_thread, "保留问题"),
    ):
        test_agent.invoke(
            {"messages": [HumanMessage(content=question)]},
            {"configurable": {"thread_id": thread_id}},
            context=AgentContext(allow_write=True),
        )
    monkeypatch.setattr(server_mod, "get_agent", lambda: test_agent)
    _seed_finished_run(isolated_server_store, "run-target-1", target_thread, started_at=10)
    _seed_finished_run(isolated_server_store, "run-target-2", target_thread, started_at=20)
    _seed_finished_run(isolated_server_store, "run-other", other_thread, started_at=30)

    with TestClient(server_mod.app) as client:
        deleted = client.delete("/threads", params={"thread_id": target_thread})
        assert deleted.status_code == 200
        assert deleted.json() == {"thread_id": target_thread, "deleted_runs": 2}

        target_messages = client.get(
            "/threads/messages", params={"thread_id": target_thread}
        ).json()
        other_messages = client.get(
            "/threads/messages", params={"thread_id": other_thread}
        ).json()
        threads = client.get("/threads").json()["threads"]
        runs = client.get("/runs").json()

    assert target_messages["message_count"] == 0
    assert other_messages["message_count"] == 2
    assert {item["thread_id"] for item in threads} == {other_thread}
    assert [row["run_id"] for row in runs] == ["run-other"]


def test_clear_runs_preserves_active_repair_source_and_batches_large_deletes(tmp_path):
    """clear_runs 不得删掉活跃修复引用的来源记录，且支持超过 400 条的分批删除。"""
    workspace = str((tmp_path / "proj").resolve())
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(run_id="src-run", thread_id="t1", task_name="check", trigger="api", instruction="pytest", workspace=workspace)
    check_id = store.start_command_execution(
        run_id="src-run", call_id="c1", category="python_test", argv='["pytest"]', cwd=".", timeout_seconds=60, workspace=workspace,
    )
    store.finish_command_execution(check_id, status="failed", exit_code=1, output_summary="failed")
    store.finish_run("src-run", status="failed", error="failed")
    store.start_run(
        run_id="repair-run", thread_id="t1", task_name="repair", trigger="api", instruction="fix",
        workspace=workspace, repair_source_run_id="src-run", repair_source_call_id="c1",
    )
    for i in range(420):
        rid = f"old-{i}"
        store.start_run(run_id=rid, thread_id="t1", task_name="old", trigger="api", instruction="ok", workspace=workspace)
        store.finish_run(rid, status="succeeded", output="ok")

    deleted = store.clear_runs(workspace=workspace)
    assert deleted == 420
    remaining = {row["run_id"] for row in store.list_runs(limit=100, workspace=workspace)}
    assert remaining == {"src-run", "repair-run"}


def test_estimated_cost_uses_configured_pricing_and_keeps_unknown_none(tmp_path, monkeypatch):
    """配置 MODEL_PRICING_JSON 且用量完整时计算估算费用；缺失价格或用量时保持 None。"""
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    ws = str((tmp_path / "proj").resolve())

    def _seed(run_id: str, provider: str, model: str, in_tok: int | None, out_tok: int | None, started: float) -> None:
        store.start_run(
            run_id=run_id, thread_id="t-cost", task_name="cost", trigger="api",
            instruction="hi", workspace=ws, model_provider=provider, model_name=model, started_at=started,
        )
        metrics = None if in_tok is None or out_tok is None else {
            "model_calls": 1, "model_errors": 0, "model_duration_ms": 100,
            "input_tokens": in_tok, "output_tokens": out_tok, "total_tokens": in_tok + out_tok,
            "tool_calls": 0, "tool_errors": 0, "tool_duration_ms": 0,
        }
        store.finish_run(run_id, status="succeeded", output="ok", metrics=metrics)

    _seed("r-known", "deepseek", "deepseek-chat", 100_000, 50_000, 10.0)
    _seed("r-unknown-model", "openai", "unlisted-model", 10_000, 10_000, 20.0)

    # 1. 未配置价格表时全部保持 None
    monkeypatch.delenv("__CLI_MODEL_PRICING_JSON__", raising=False)
    monkeypatch.delenv("MODEL_PRICING_JSON", raising=False)
    assert store.get_run("r-known", workspace=ws)["estimated_cost"] is None
    assert store.summarize_runs(workspace=ws)["estimated_cost"] is None

    # 2. 配置价格表后：已知模型算精确费用，未登记模型仍为 None，混合汇总保持 None
    monkeypatch.setenv(
        "MODEL_PRICING_JSON",
        '{"deepseek/deepseek-chat": {"input_per_1m": 2.0, "output_per_1m": 8.0}}',
    )
    known = store.get_run("r-known", workspace=ws)
    assert known["estimated_cost"] == pytest.approx(0.6)
    assert store.get_run("r-unknown-model", workspace=ws)["estimated_cost"] is None
    assert store.summarize_runs(workspace=ws)["estimated_cost"] is None
    assert store.summarize_runs(workspace=ws, started_after=5.0, started_before=15.0)["estimated_cost"] == pytest.approx(0.6)

    # 3. 非法价格表不崩溃且回退为 None
    monkeypatch.setenv("MODEL_PRICING_JSON", "{invalid")
    assert store.get_run("r-known", workspace=ws)["estimated_cost"] is None


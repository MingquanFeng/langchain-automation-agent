from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import httpx

from agent.preview_manager import PREVIEW_MANAGER, PreviewServiceManager
from agent.task_delivery import sync_task_to_source
from agent.tools import ALL_TOOLS
from agent.tools.risk import ALWAYS_PER_CALL_APPROVAL_TOOLS, TOOL_RISK_LEVELS
from runtime.server import app


def _write_sample_app(project_dir: Path) -> None:
    (project_dir / "main.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "@app.get('/')\n"
        "def root():\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )


def test_preview_tools_registered_with_per_call_approval() -> None:
    names = {t.name for t in ALL_TOOLS}
    assert "start_local_preview" in names
    assert "stop_local_preview" in names
    assert TOOL_RISK_LEVELS["start_local_preview"] == "workspace_command"
    assert TOOL_RISK_LEVELS["stop_local_preview"] == "workspace_command"
    assert "start_local_preview" in ALWAYS_PER_CALL_APPROVAL_TOOLS
    assert "stop_local_preview" in ALWAYS_PER_CALL_APPROVAL_TOOLS


def test_preview_manager_lifecycle_persists_until_stopped(tmp_path: Path) -> None:
    project_dir = tmp_path / "demo_app"
    project_dir.mkdir()
    _write_sample_app(project_dir)

    mgr = PreviewServiceManager()
    try:
        started = mgr.start_preview(project_dir, port=0, startup_timeout_seconds=10.0)
        assert started["alive"] is True
        assert started["already_running"] is False
        assert started["host"] == "127.0.0.1"
        assert started["port"] >= 1024

        # 验证服务在返回后依然常驻可访问
        with httpx.Client(timeout=2.0, trust_env=False) as client:
            resp = client.get(started["url"])
            assert resp.status_code == 200
            assert resp.json() == {"ok": True}

        # 重复启动同一工作区应复用现有实例
        again = mgr.start_preview(project_dir, port=0, startup_timeout_seconds=10.0)
        assert again["already_running"] is True
        assert again["service_id"] == started["service_id"]

        items = mgr.list_previews(workspace=project_dir)
        assert len(items) == 1
        assert items[0]["service_id"] == started["service_id"]

        stopped = mgr.stop_preview(workspace=project_dir)
        assert stopped["stopped"] is True
        assert stopped["process_exited"] is True
        assert stopped["port_released"] is True
        assert mgr.list_previews(workspace=project_dir) == []
    finally:
        mgr.stop_all_previews()


def test_preview_manager_rejects_isolated_copy(tmp_path: Path) -> None:
    copy_dir = tmp_path / "copy_ws"
    copy_dir.mkdir()
    _write_sample_app(copy_dir)

    mgr = PreviewServiceManager()
    ctx = SimpleNamespace(isolated_copy=SimpleNamespace(copy_root=copy_dir))
    try:
        try:
            mgr.start_preview(copy_dir, context=ctx)  # type: ignore[arg-type]
        except ValueError as exc:
            assert "隔离副本" in str(exc)
        else:
            raise AssertionError("Expected ValueError for isolated copy directory")
    finally:
        mgr.stop_all_previews()


def test_preview_routes_and_sync_guard(tmp_path: Path, monkeypatch) -> None:
    project_dir = tmp_path / "route_app"
    project_dir.mkdir()
    _write_sample_app(project_dir)

    try:
        started = PREVIEW_MANAGER.start_preview(project_dir, port=0, startup_timeout_seconds=10.0)
        client = TestClient(app)
        list_resp = client.get("/previews", params={"workspace": str(project_dir)})
        assert list_resp.status_code == 200
        items = list_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["service_id"] == started["service_id"]

        # 存在活跃预览时，应阻止同步回原目录
        copy_dir = tmp_path / "copy_dir"
        copy_dir.mkdir()
        fake_store = SimpleNamespace(
            path=str(tmp_path / "runtime.sqlite3"),
            get_dev_task=lambda task_id, workspace=None: {
                "task_id": task_id,
                "title": "测试任务",
                "workspace": str(project_dir),
                "thread_id": "t1",
                "plan_version": 1,
                "scope_version": 1,
                "authorized_scope_version": 1,
                "status": "succeeded",
                "delivery_blocked": False,
                "latest_run_id": "",
            },
            get_latest_plan_authorization=lambda task_id, workspace=None: {
                "status": "active",
                "scope_version": 1,
                "copy_root": str(copy_dir),
            },
            list_acceptance_checks=lambda task_id, workspace=None: [],
            list_task_screenshots=lambda task_id, workspace=None: [],
            list_dev_file_changes=lambda task_id: [],
            list_commands_for_task=lambda task_id: [],
            list_task_issues=lambda task_id, workspace=None: [],
            list_sync_batches=lambda task_id=None, workspace=None: [],
            get_latest_plan_version=lambda task_id=None, workspace=None: {"todos": []},
            upsert_task_report=lambda **kwargs: kwargs,
            get_task_report=lambda task_id, workspace=None: None,
        )
        sync_res = sync_task_to_source(
            fake_store,
            task_id="task-1",
            workspace=str(project_dir),
            user_confirmed_sync=True,
        )
        assert sync_res["ok"] is False
        assert sync_res["sync_state"] == "sync_blocked"
        assert "常驻预览服务" in sync_res["reason"]

        stop_resp = client.post("/previews/stop", json={"workspace": str(project_dir)})
        assert stop_resp.status_code == 200
        assert stop_resp.json()["stopped"] is True
        assert PREVIEW_MANAGER.list_previews(workspace=project_dir) == []

        bad_open = client.post("/previews/open", json={"url": "javascript:alert(1)"})
        assert bad_open.status_code == 400
    finally:
        PREVIEW_MANAGER.stop_all_previews()

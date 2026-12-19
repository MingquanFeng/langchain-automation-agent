"""Phase 5：后台长任务托管与重连恢复单元测试。"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient

from runtime.runs import RunHandle, RunManager
from runtime.ws import WS_COMMAND_TYPES, AttachCommand


def _make_handle(
    manager: RunManager,
    run_id: str,
    owner: str,
    *,
    authorized: bool = False,
    workspace: str = "",
) -> RunHandle:
    auth = (
        SimpleNamespace(revoked=False, authorization_id="auth-1", revoke=lambda r: setattr(auth, "revoked", True))
        if authorized
        else None
    )
    ctx = SimpleNamespace(
        plan_authorization=auth,
        workspace=workspace,
        abort_active=lambda: None,
        write_blocked_reason="",
        runtime_store=None,
    )
    consumer = SimpleNamespace(closed=False)
    consumer.close = lambda: setattr(consumer, "closed", True)
    handle = RunHandle(
        run_id=run_id,
        owner=owner,
        thread_id=f"thread-{run_id}",
        instruction="开发任务",
        task_name="开发任务",
        cancel_event=threading.Event(),
        started_at=time.time(),
        consumer=consumer,
        ctx=ctx,
    )
    with manager._lock:
        manager._runs[run_id] = handle
        manager._consumers.setdefault(owner, set())  # type: ignore[arg-type]
    return handle


def test_disconnect_cancels_unauthorized_interactive_run():
    manager = RunManager()
    handle = _make_handle(manager, "run-interactive", "conn-1", authorized=False)

    detached = manager.disconnect("conn-1")

    assert detached == []
    assert handle.cancel_event.is_set() is True
    assert handle.disconnect_event.is_set() is True
    assert handle.detached is False


def test_disconnect_detaches_authorized_dev_run_and_allows_reattach():
    manager = RunManager()
    handle = _make_handle(manager, "run-dev", "conn-1", authorized=True)

    detached = manager.disconnect("conn-1")

    assert len(detached) == 1
    assert detached[0].run_id == "run-dev"
    assert handle.cancel_event.is_set() is False
    assert handle.disconnect_event.is_set() is False
    assert handle.ctx.plan_authorization.revoked is False
    assert handle.detached is True
    assert [h.run_id for h in manager.detached_runs()] == ["run-dev"]

    async def sender(payload):
        return None

    attached = manager.attach("run-dev", "conn-2", live_sender=sender)
    assert attached is handle
    assert handle.owner == "conn-2"
    assert handle.detached is False
    assert handle.live_sender is sender

    # 已由 conn-2 接管后，conn-3 不得劫持。
    assert manager.attach("run-dev", "conn-3") is None

    # 显式取消仍然生效并撤销授权。
    assert manager.cancel("run-dev") is True
    assert handle.cancel_event.is_set() is True
    assert handle.ctx.plan_authorization.revoked is True


def test_attach_command_registered_and_strict():
    assert WS_COMMAND_TYPES["run.attach"] is AttachCommand
    cmd = AttachCommand.model_validate({"type": "run.attach", "run_id": "run-abc"})
    assert cmd.run_id == "run-abc"


def test_get_active_runs_lists_detached_background_run():
    from runtime import server as server_mod

    orig_manager = getattr(server_mod.app.state, "run_manager", None)
    orig_access = getattr(server_mod.app.state, "desktop_access", None)
    manager = RunManager()
    handle = _make_handle(manager, "run-bg-1", "conn-a", authorized=True)
    manager.disconnect("conn-a")
    server_mod.app.state.run_manager = manager
    server_mod.app.state.desktop_access = None
    try:
        client = TestClient(server_mod.app)
        resp = client.get("/runs/active")
        assert resp.status_code == 200
        runs = resp.json()["runs"]
        assert any(r["run_id"] == "run-bg-1" and r["detached"] is True and r["plan_authorized"] is True for r in runs)
    finally:
        server_mod.app.state.run_manager = orig_manager
        server_mod.app.state.desktop_access = orig_access
        handle.worker_finished.set()
        manager.finish("run-bg-1")

"""
WebSocket 事件流端点的测试。

主要职责：
1. 守住协议 —— 命令的形状、事件的顺序。
2. 守住「异常路径必须闭合」—— 客户端断开、命令非法、run 被占用，
   每一种都要有一条结束事件或明确的错误，客户端不能一直转圈。
3. 守住「单连接单任务」—— 第二次 run.start 要被拒绝，
   而不是静默取消上一轮。

注意：
用 FastAPI 的 TestClient 跑真实的 WebSocket 握手，
不是 mock —— 端点的价值全在「连接生命周期」上，mock 掉就测不到东西了。
"""

from __future__ import annotations

# 标准库：sys / pathlib。
import sys
import time
import uuid
from pathlib import Path

# 把项目根目录与 tests/ 插到 sys.path 最前面。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# pytest：测试框架与 fixture。
import pytest

# fastapi.testclient：跑真实的 WebSocket 握手。
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

# 项目内部。
import runtime.server as server_mod


# ---------- fixtures ----------


@pytest.fixture(autouse=True)
def _no_scheduler(monkeypatch):
    """测试期间不要真启动调度器。

    调度器会到点触发真实的定时任务（打真实 API），
    测试里既慢又不确定。
    """
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)


@pytest.fixture
def fake_agent(monkeypatch):
    """让端点用假模型。

    端点内部调 `get_agent()` 拿进程内的 Agent 单例 ——
    不替换的话测试会**真的调模型 API**（花钱、还不确定、模型可能一直说话）。

    端点模块里的 `get_agent` 是名字绑定，
    所以要 patch `runtime.server.get_agent` 而不是 `runtime.runner.get_agent`。
    """
    from agent.graph import build_agent
    from fakes import FakeModel
    from langchain_core.messages import AIMessage
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "list_files", "args": {}, "id": "c1", "type": "tool_call"}],
    )
    agent = build_agent(
        model=FakeModel(messages=iter([tool_call, AIMessage(content="有 3 个文件")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    return agent


@pytest.fixture
def client(fake_agent):
    """一个 TestClient（已注入假模型）。"""
    with TestClient(server_mod.app) as c:
        yield c


def _drain_until(ws, stop_types, limit=30):
    """收事件直到遇到指定类型之一。

    返回收到的事件列表。
    """
    events = []
    for _ in range(limit):
        data = ws.receive_json()
        events.append(data)
        if data.get("type") in stop_types:
            return events
    raise AssertionError(f"没等到 {stop_types}，收到的是 {[e.get('type') for e in events]}")


def _install_write_agent(monkeypatch, *, call_id="write-1"):
    """让 WebSocket run 请求写入一个唯一的沙箱文件，并返回目标路径。"""
    from agent.graph import build_agent
    from agent.tools.files import SANDBOX
    from fakes import FakeModel
    from langchain_core.messages import AIMessage
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    relative = f"approval-test-{uuid.uuid4().hex}.txt"
    target = SANDBOX / relative
    tool_call = AIMessage(
        content="",
        tool_calls=[{
            "name": "write_file",
            "args": {"path": relative, "content": "approved"},
            "id": call_id,
            "type": "tool_call",
        }],
    )
    agent = build_agent(
        model=FakeModel(messages=iter([tool_call, AIMessage(content="完成")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    return target


def _install_edit_agent(monkeypatch, tmp_path, *, call_id="edit-1"):
    """让 WebSocket run 编辑临时工作区文件，并把备份也隔离到临时目录。"""
    from agent.graph import build_agent
    from agent.tools import edits as edits_mod
    from agent.tools import files as files_mod
    from fakes import FakeModel
    from langchain_core.messages import AIMessage
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    workspace = tmp_path / "edit-workspace"
    backups = tmp_path / "edit-backups"
    workspace.mkdir()
    target = workspace / "settings.txt"
    target.write_text("mode=old\n", encoding="utf-8")
    monkeypatch.setattr(files_mod, "SANDBOX", workspace.resolve())
    monkeypatch.setattr(edits_mod, "BACKUP_DIR", backups.resolve())
    tool_call = AIMessage(
        content="",
        tool_calls=[{
            "name": "edit_file",
            "args": {
                "path": "settings.txt",
                "old_text": "mode=old",
                "new_text": "mode=new",
            },
            "id": call_id,
            "type": "tool_call",
        }],
    )
    agent = build_agent(
        model=FakeModel(messages=iter([tool_call, AIMessage(content="完成")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    return target, backups


# ---------- 正常流程 ----------


def test_run_start_produces_events(client):
    """run.start 之后应该依次收到 run.start 与 run.end。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start", "instruction": "用一句话介绍你自己"})
        events = _drain_until(ws, {"run.end", "run.cancelled", "run.error"})

    types = [e["type"] for e in events]
    assert types[0] == "run.start"
    assert "model.text" in types
    assert types[-1] == "run.end"


def test_every_event_has_the_common_fields(client):
    """每条事件都要带 version / run_id / timestamp / type。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start", "instruction": "用一句话介绍你自己"})
        events = _drain_until(ws, {"run.end", "run.cancelled", "run.error"})

    for event in events:
        assert event["version"] == 1
        assert event["run_id"]
        assert isinstance(event["timestamp"], float)
        assert event["type"]

    # 同一批事件共享一个 run_id。
    assert len({e["run_id"] for e in events}) == 1


def test_run_start_echoes_the_run_metadata(client):
    """run.start 事件要带回 run_id / task_name / thread_id / instruction。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({
            "type": "run.start",
            "instruction": "列出数据目录下的文件",
            "task_name": "列文件",
            "thread_id": "my-chat",
        })
        events = _drain_until(ws, {"run.end", "run.cancelled", "run.error"})

    start = events[0]
    assert start["type"] == "run.start"
    assert start["task_name"] == "列文件"
    assert start["thread_id"] == "my-chat"
    assert start["instruction"] == "列出数据目录下的文件"
    recorded = server_mod.app.state.runtime_store.get_run(start["run_id"])
    assert recorded["model_calls"] >= 1
    assert recorded["tool_calls"] >= 1
    assert recorded["total_tokens"] is None  # 假模型没有提供用量，不能写 0。
    calls = client.get(f"/runs/{start['run_id']}/calls").json()
    assert len([call for call in calls if call["kind"] == "model"]) == recorded["model_calls"]
    assert len([call for call in calls if call["kind"] == "tool"]) == recorded["tool_calls"]
    assert all(call["total_tokens"] is None for call in calls if call["kind"] == "model")
    trace = client.get(f"/runs/{start['run_id']}/trace").json()
    assert trace["run"]["run_id"] == start["run_id"]
    assert trace["calls"] == calls
    assert trace["approvals"] == []


def test_artifacts_use_verified_record_and_current_disk_metadata(client, monkeypatch, tmp_path):
    """成果只来自通过系统核验的当前目录运行，元数据实时取磁盘。"""
    from datetime import datetime
    from runtime.events import ReportVerification, RunEnd

    current = tmp_path / "current"
    other = tmp_path / "other"
    current.mkdir()
    other.mkdir()
    report = current / "summary.md"
    report.write_text("# 已核验报告\n", encoding="utf-8")
    escaped = other / "outside.md"
    escaped.write_text("# 其他目录\n", encoding="utf-8")
    (current / "escape.md").symlink_to(escaped)
    monkeypatch.setattr(server_mod, "DATA_DIR", current)
    store = server_mod.app.state.runtime_store

    for run_id, workspace, path in (
        ("valid", current, report),
        ("other", other, escaped),
        ("escape", current, current / "escape.md"),
        ("missing", current, current / "missing.md"),
    ):
        store.start_run(run_id=run_id, thread_id=f"artifact-{run_id}", task_name="报告任务",
                        trigger="api", instruction="生成报告", workspace=str(workspace))
        server_mod._record_terminal_event(store, RunEnd(
            run_id=run_id, output="完成", report_verification=ReportVerification(
                status="passed", path=str(path), message="报告已核验",
            ),
        ))
    store.start_run(run_id="unverified", thread_id="artifact-unverified", task_name="普通任务",
                    trigger="api", instruction="回答问题", workspace=str(current))
    store.finish_run("unverified", status="succeeded", output="模型提到 summary.md")

    artifacts = client.get("/artifacts").json()
    assert len(artifacts) == 1
    artifact = artifacts[0]
    stat = report.stat()
    assert artifact["run_id"] == "valid"
    assert artifact["name"] == report.name
    assert artifact["path"] == str(report.resolve())
    assert artifact["relative_path"] == "summary.md"
    assert artifact["size_bytes"] == stat.st_size
    assert datetime.fromisoformat(artifact["modified_at"]).timestamp() == pytest.approx(stat.st_mtime)

    report.write_text("# 更新后的报告\n", encoding="utf-8")
    refreshed = client.get("/artifacts").json()[0]
    assert refreshed["size_bytes"] == report.stat().st_size
    report.unlink()
    assert client.get("/artifacts").json() == []


# ---------- 长期记忆管理 API ----------

def test_memory_api_supports_explicit_crud(client):
    """管理入口可以查看、新建、修改和删除一条明确的长期记忆。"""
    created_response = client.post("/memories", json={
        "scope": "project",
        "memory_type": "preference",
        "content": "默认使用简体中文",
    })
    assert created_response.status_code == 201
    created = created_response.json()
    assert created["id"].startswith("mem_")
    assert created["content"] == "默认使用简体中文"
    assert created["created_source"] == "settings"
    assert created["revision"] == 1
    assert created["expiration_policy"] == "never"

    listed = client.get("/memories?scope=project").json()
    assert listed["items"] == [created]

    updated_response = client.put(f"/memories/{created['id']}", json={
        "scope": "project",
        "memory_type": "fact",
        "content": "当前项目使用 SQLite",
        "expiration_policy": "30_days",
        "expected_revision": created["revision"],
    })
    assert updated_response.status_code == 200
    updated = updated_response.json()
    assert updated["memory_type"] == "fact"
    assert updated["content"] == "当前项目使用 SQLite"
    assert updated["revision"] == 2
    assert updated["updated_source"] == "settings"
    assert updated["expires_at"] is not None

    deleted = client.delete(
        f"/memories/{created['id']}?scope=project&expected_revision={updated['revision']}"
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True
    assert client.get("/memories?scope=project").json()["items"] == []


def test_memory_api_rejects_invalid_or_missing_records(client):
    """非法类别、伪造来源、空内容、错误 ID 和不存在更新都被拒绝。"""
    invalid_kind = client.post("/memories", json={
        "scope": "project",
        "memory_type": "conversation",
        "content": "不要保存整段对话",
    })
    assert invalid_kind.status_code == 422

    # 来源只能由服务端根据可信入口填写，客户端不能把设置页写入伪装成 Agent。
    spoofed_source = client.post("/memories", json={
        "scope": "project",
        "memory_type": "fact",
        "content": "尝试伪造来源",
        "created_source": "agent",
    })
    assert spoofed_source.status_code == 422

    invalid_expiration = client.post("/memories", json={
        "scope": "project",
        "memory_type": "fact",
        "content": "任意过期策略",
        "expiration_policy": "tomorrow",
    })
    assert invalid_expiration.status_code == 422

    empty_content = client.post("/memories", json={
        "scope": "project",
        "memory_type": "fact",
        "content": "   ",
    })
    assert empty_content.status_code == 422

    invalid_id = client.delete("/memories/not-a-memory?scope=project")
    assert invalid_id.status_code == 422

    missing_id = "mem_00000000000000000000000000000000"
    missing = client.put(f"/memories/{missing_id}", json={
        "scope": "project",
        "memory_type": "fact",
        "content": "不存在",
        "expected_revision": 1,
    })
    assert missing.status_code == 404


def test_memory_api_rejects_duplicate_and_stale_revision(client):
    """HTTP 管理入口用 409 区分重复内容和过期编辑表单。"""
    payload = {
        "scope": "project",
        "memory_type": "preference",
        "content": "默认输出简体中文",
    }
    created = client.post("/memories", json=payload).json()
    duplicate = client.post("/memories", json=payload)
    assert duplicate.status_code == 409

    updated = client.put(f"/memories/{created['id']}", json={
        **payload,
        "content": "默认输出中英双语",
        "expected_revision": created["revision"],
    })
    assert updated.status_code == 200
    assert updated.json()["revision"] == 2

    stale_update = client.put(f"/memories/{created['id']}", json={
        **payload,
        "content": "旧表单内容",
        "expected_revision": created["revision"],
    })
    assert stale_update.status_code == 409

    stale_delete = client.delete(
        f"/memories/{created['id']}?scope=project&expected_revision={created['revision']}"
    )
    assert stale_delete.status_code == 409


# ---------- 取消 ----------


def test_cancel_produces_cancelled_event(client):
    """取消后应该收到 run.cancelled（不是 run.end）。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start", "instruction": "用一句话介绍你自己"})
        events = _drain_until(ws, {"run.start"})
        ws.send_json({"type": "cancel"})
        events = _drain_until(ws, {"run.cancelled", "run.end", "run.error"})

    types = [e["type"] for e in events]
    assert "run.cancelled" in types
    assert "run.end" not in types


# ---------- 拒绝与错误 ----------


def test_second_run_on_same_connection_is_rejected(client):
    """Phase 9.2：同一连接同一 thread_id 已有活跃 run 时要被拒绝（不同会话允许并行）。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start", "instruction": "用一句话介绍你自己", "thread_id": "same-conn-thread"})
        _drain_until(ws, {"run.start"})
        ws.send_json({"type": "run.start", "instruction": "再来一次", "thread_id": "same-conn-thread"})
        events = _drain_until(ws, {"run.error", "run.end", "run.cancelled"})

    errors = [e for e in events if e["type"] == "run.error"]
    assert errors, f"应该收到 run.error，实际 {[e['type'] for e in events]}"
    assert "上一轮还在运行" in errors[0]["message"]


def test_unknown_command_gets_run_error(client):
    """未知命令要回一条 run.error，不能静默忽略。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "noop"})
        events = _drain_until(ws, {"run.error"})

    assert "未知命令" in events[0]["message"]


def test_invalid_json_gets_run_error(client):
    """不是合法 JSON 要回一条 run.error。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_text("这不是 JSON")
        events = _drain_until(ws, {"run.error"})

    assert "JSON" in events[0]["message"]


def test_missing_instruction_gets_run_error(client):
    """缺 instruction 要回一条 run.error。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start"})
        events = _drain_until(ws, {"run.error"})

    assert "instruction" in events[0]["message"]


def test_cancel_without_active_run_gets_run_error(client):
    """没有活跃 run 时取消，要回一条 run.error。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "cancel"})
        events = _drain_until(ws, {"run.error"})

    assert "没有正在运行" in events[0]["message"]


def test_write_tool_waits_for_matching_approval(client, monkeypatch):
    """写工具在匹配的 approval.respond 前不能执行，批准后才继续。"""
    # 用随机文件名隔离并行或重复测试，避免覆盖数据目录里的现有文件。
    target = _install_write_agent(monkeypatch)

    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "写入文件"})
            approval = _drain_until(ws, {"approval.request"})[-1]
            assert approval["call_id"] == "write-1"
            assert approval["name"] == "write_file"
            assert not target.exists()
            ws.send_json({"type": "approval.respond", "run_id": approval["run_id"], "call_id": "wrong", "approved": True})
            error = _drain_until(ws, {"run.error"})[-1]
            assert error["recoverable"] is True
            assert not target.exists()
            ws.send_json({"type": "approval.respond", "run_id": approval["run_id"], "call_id": "write-1", "approved": True})
            # run.error 可能是重复应答的可恢复错误；继续读取直到整轮任务结束。
            events = _drain_until(ws, {"run.end", "run.cancelled"})
        assert target.read_text() == "approved"
        assert any(event["type"] == "tool.start" and event["call_id"] == "write-1" for event in events)
        approvals = client.get(f"/runs/{approval['run_id']}/approvals").json()
        assert len(approvals) == 1
        assert approvals[0]["call_id"] == "write-1"
        assert approvals[0]["outcome"] == "approved"
        assert approvals[0]["execution_status"] == "succeeded"
        assert approvals[0]["backup_ids"] == []
        assert "args" not in approvals[0]
    finally:
        target.unlink(missing_ok=True)


def test_edit_approval_exposes_diff_then_writes_and_backs_up(client, monkeypatch, tmp_path):
    """编辑审批只传安全 diff；批准后才写入，并保留可恢复备份。"""
    target, backups = _install_edit_agent(monkeypatch, tmp_path)

    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start", "instruction": "修改设置"})
        approval = _drain_until(ws, {"approval.request"})[-1]
        assert approval["name"] == "edit_file"
        assert approval["args"]["path"] == "settings.txt"
        assert "-mode=old" in approval["args"]["diff"]
        assert "+mode=new" in approval["args"]["diff"]
        assert "old_text" not in approval["args"]
        assert "new_text" not in approval["args"]
        assert target.read_text(encoding="utf-8") == "mode=old\n"
        assert not backups.exists()

        ws.send_json({
            "type": "approval.respond",
            "run_id": approval["run_id"],
            "call_id": approval["call_id"],
            "approved": True,
        })
        events = _drain_until(ws, {"run.end", "run.cancelled", "run.error"})

    assert events[-1]["type"] == "run.end"
    assert target.read_text(encoding="utf-8") == "mode=new\n"
    assert len(list(backups.glob("*.json"))) == 1
    approvals = client.get(f"/runs/{approval['run_id']}/approvals").json()
    assert approvals[0]["outcome"] == "approved"
    assert approvals[0]["execution_status"] == "succeeded"
    assert approvals[0]["backup_ids"] == [next(backups.glob("*.json")).stem]


def test_only_the_run_owner_can_approve_a_tool_call(client, monkeypatch):
    """其他 WebSocket 连接不能替 run 所属连接批准写操作。"""
    target = _install_write_agent(monkeypatch)
    try:
        with client.websocket_connect("/ws") as owner, client.websocket_connect("/ws") as other:
            owner.send_json({"type": "run.start", "instruction": "写入文件"})
            approval = _drain_until(owner, {"approval.request"})[-1]

            # 他人知道 run_id / call_id 也不够，服务端还要核对 WebSocket owner。
            other.send_json({
                "type": "approval.respond",
                "run_id": approval["run_id"],
                "call_id": approval["call_id"],
                "approved": True,
            })
            error = other.receive_json()
            assert error["type"] == "run.error"
            assert error["recoverable"] is True
            assert not target.exists()

            owner.send_json({
                "type": "approval.respond",
                "run_id": approval["run_id"],
                "call_id": approval["call_id"],
                "approved": True,
            })
            _drain_until(owner, {"run.end", "run.cancelled"})

        assert target.read_text() == "approved"
    finally:
        target.unlink(missing_ok=True)


def test_rejecting_approval_prevents_write_and_repeated_response(client, monkeypatch):
    """拒绝时不执行写入；同一 call_id 的第二次应答返回可恢复错误。"""
    target = _install_write_agent(monkeypatch)
    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "写入文件"})
            approval = _drain_until(ws, {"approval.request"})[-1]
            ws.send_json({
                "type": "approval.respond",
                "run_id": approval["run_id"],
                "call_id": approval["call_id"],
                "approved": False,
            })
            ws.send_json({
                "type": "approval.respond",
                "run_id": approval["run_id"],
                "call_id": approval["call_id"],
                "approved": True,
            })
            # run.error 可能是重复应答的可恢复错误；继续读取直到整轮任务结束。
            events = _drain_until(ws, {"run.end", "run.cancelled"})

        assert not target.exists()
        assert not any(event["type"] == "tool.start" for event in events)
        assert any(event["type"] == "tool.error" for event in events)
        assert any(event["type"] == "run.error" and event["recoverable"] for event in events)
        approvals = client.get(f"/runs/{approval['run_id']}/approvals").json()
        assert approvals[0]["outcome"] == "rejected"
        assert approvals[0]["execution_status"] is None
    finally:
        target.unlink(missing_ok=True)


def test_cancel_during_approval_prevents_write(client, monkeypatch):
    """等待授权时仍可处理 cancel，并且取消后写工具保持未执行。"""
    target = _install_write_agent(monkeypatch)
    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "写入文件"})
            approval = _drain_until(ws, {"approval.request"})[-1]
            ws.send_json({"type": "cancel"})
            events = _drain_until(ws, {"run.cancelled", "run.end", "run.error"})

        assert events[-1]["type"] == "run.cancelled"
        assert any(event["type"] == "run.progress" for event in events)
        assert not target.exists()
        assert not any(event["type"] == "tool.start" for event in events)
        approvals = client.get(f"/runs/{approval['run_id']}/approvals").json()
        assert approvals[0]["outcome"] == "cancelled"
        assert approvals[0]["execution_status"] is None
    finally:
        target.unlink(missing_ok=True)


def test_disconnect_during_approval_cleans_pending_request(client, monkeypatch):
    """WebSocket 断开会取消等待中的授权，并清理 run 与 pending 记录。"""
    target = _install_write_agent(monkeypatch)
    manager = server_mod.app.state.run_manager
    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "写入文件"})
            approval = _drain_until(ws, {"approval.request"})[-1]
            handle = manager.get(approval["run_id"])
            assert handle is not None
            assert "write-1" in handle.approval_broker._pending

        # 退出 websocket 上下文会触发服务端断连清理；等待工作线程结束后检查状态。
        for _ in range(50):
            if manager.get(approval["run_id"]) is None:
                break
            time.sleep(0.05)

        assert manager.get(approval["run_id"]) is None
        assert handle.approval_broker._pending == {}
        assert not target.exists()
        record = client.get(f"/runs/{approval['run_id']}").json()
        assert record["status"] == "cancelled"
        assert "连接断开" in record["error"]
    finally:
        target.unlink(missing_ok=True)


def test_disconnect_preserves_approved_write_and_cancels_next_approval(client, monkeypatch):
    """断线只能取消尚未执行的步骤，已批准并完成的文件写入必须如实保留。"""
    from agent.graph import build_agent
    from agent.tools.files import SANDBOX
    from fakes import FakeModel
    from langchain_core.messages import AIMessage
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver

    first = f"disconnect-first-{uuid.uuid4().hex}.txt"
    second = f"disconnect-second-{uuid.uuid4().hex}.txt"
    paths = (SANDBOX / first, SANDBOX / second)
    calls = [AIMessage(content="", tool_calls=[{
        "name": "write_file", "args": {"path": name, "content": "已执行"},
        "id": f"write-{index}", "type": "tool_call",
    }]) for index, name in enumerate((first, second), start=1)]
    agent = build_agent(
        model=FakeModel(messages=iter([*calls, AIMessage(content="完成")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    manager = server_mod.app.state.run_manager
    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "连续写两个文件"})
            first_approval = _drain_until(ws, {"approval.request"})[-1]
            ws.send_json({
                "type": "approval.respond", "run_id": first_approval["run_id"],
                "call_id": first_approval["call_id"], "approved": True,
            })
            second_approval = _drain_until(ws, {"approval.request"})[-1]
            assert second_approval["call_id"] != first_approval["call_id"]
            assert paths[0].read_text(encoding="utf-8") == "已执行"
            assert not paths[1].exists()

        for _ in range(50):
            if manager.get(first_approval["run_id"]) is None:
                break
            time.sleep(0.05)
        record = client.get(f"/runs/{first_approval['run_id']}").json()
        assert record["status"] == "cancelled"
        assert "不会回滚" in record["error"]
        assert paths[0].read_text(encoding="utf-8") == "已执行"
        assert not paths[1].exists()
    finally:
        for path in paths:
            path.unlink(missing_ok=True)


def test_malformed_approval_response_is_recoverable(client):
    """approved 不是布尔值时返回可恢复错误，不中断 WebSocket。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "approval.respond", "run_id": "r", "call_id": "c", "approved": "yes"})
        event = ws.receive_json()
    assert event["type"] == "run.error"
    assert event["recoverable"] is True


# ---------- 桌面托管连接与逐次审批 ----------


@pytest.fixture
def desktop_access(monkeypatch, tmp_path):
    """为当前测试启用桌面托管模式，使用可控的测试凭证。"""
    from agent.tools.files import SANDBOX
    import runtime.workspaces as workspaces_mod

    access = server_mod.DesktopAccess("a" * 64, "b" * 64)
    app_home = tmp_path / "desktop-home"
    app_home.mkdir()
    (app_home / "working-directory.txt").write_text(f"{SANDBOX.resolve()}\n", encoding="utf-8")
    monkeypatch.setattr(workspaces_mod, "APP_HOME", app_home)
    # Starlette State 将业务属性保存在内部映射中；上一次 monkeypatch
    # 回收后该动态属性可能不存在，因此允许在这里重新创建。
    monkeypatch.setattr(server_mod.app.state, "desktop_access", access, raising=False)
    return access


def test_desktop_http_requires_token_but_allows_health_and_preflight(client, desktop_access):
    """HTTP 越权请求在路由执行之前被拒绝，WebView 预检可以通过。"""
    origin = "tauri://localhost"
    assert client.get("/health").json() == {
        "status": "ok", "scheduler": False, "readiness": desktop_access.readiness,
    }
    for method, path in (
        ("GET", "/runs"),
        ("GET", "/metrics"),
        ("GET", "/artifacts"),
        ("GET", "/runs/nonexistent"),
        ("GET", "/threads"),
        ("GET", "/memories"),
        ("POST", "/memories"),
        ("POST", "/model/check"),
        ("DELETE", "/runs"),
        ("DELETE", "/threads"),
    ):
        response = client.request(method, path, headers={"Origin": origin})
        assert response.status_code == 401
        assert response.headers["access-control-allow-origin"] == origin
    assert client.get("/runs", headers={"Authorization": "Bearer wrong"}).status_code == 401
    preflight = client.options("/runs", headers={
        "Origin": origin,
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    })
    assert preflight.status_code == 200

    headers = {"Authorization": f"Bearer {desktop_access.token}"}
    response = client.get("/runs", headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/runs", headers={**headers, "X-Agent-Workspace": str(Path(__file__).parent)}).status_code == 400
    assert client.delete("/tasks/example", headers=headers).status_code == 403


def test_metrics_endpoint_uses_current_workspace_and_time_filter(client, desktop_access):
    """汇总接口复用桌面认证与工作区边界。"""
    from agent.tools.files import SANDBOX

    store = server_mod.app.state.runtime_store
    workspace = str(SANDBOX.resolve())
    run_id = f"metric-{uuid.uuid4().hex}"
    store.start_run(run_id=run_id, thread_id=f"metric-thread-{run_id}", task_name="指标",
                    trigger="api", instruction="只读", workspace=workspace, started_at=100)
    store.finish_run(run_id, status="succeeded", duration_ms=50,
                     metrics={"model_calls": 1, "model_errors": 0, "model_duration_ms": 40,
                              "input_tokens": None, "output_tokens": None, "total_tokens": None,
                              "tool_calls": 1, "tool_errors": 0, "tool_duration_ms": 5})
    headers = {"Authorization": f"Bearer {desktop_access.token}"}
    result = client.get("/metrics", params={"thread_id": f"metric-thread-{run_id}",
                                            "started_after": 50, "started_before": 150},
                        headers=headers)
    assert result.status_code == 200
    assert result.json()["runs"] == 1
    assert result.json()["total_tokens"] is None
    assert client.get("/metrics", params={"started_after": 150, "started_before": 50},
                      headers=headers).status_code == 422


def test_run_status_lookup_is_exact_and_workspace_scoped(client, desktop_access):
    """断线查询用 run_id 精确定位，托管模式仍按工作区和凭证隔离。"""
    from agent.tools.files import SANDBOX

    run_id = f"run-{uuid.uuid4().hex[:8]}"
    store = server_mod.app.state.runtime_store
    store.start_run(
        run_id=run_id, thread_id=f"thread-{uuid.uuid4().hex}", task_name="断线核对",
        trigger="desktop", instruction="检查状态", workspace=str(SANDBOX.resolve()),
    )
    headers = {"Authorization": f"Bearer {desktop_access.token}"}
    path = f"/runs/{run_id}"
    assert client.get(path, headers=headers).json()["status"] == "running"
    assert client.get(path, params={"scope": "legacy"}, headers=headers).status_code == 404
    assert client.get("/runs/nonexistent", headers=headers).status_code == 404
    store.finish_run(run_id, status="cancelled", error="连接断开，已完成操作不会回滚。")
    result = client.get(path, headers=headers).json()
    assert result["status"] == "cancelled"
    assert "不会回滚" in result["error"]


def test_model_probe_http_reports_only_safe_result(client, desktop_access, monkeypatch):
    """托管服务测试入口需认证，且不返回凭据或供应商异常正文。"""
    from types import SimpleNamespace

    monkeypatch.setattr(server_mod, "MODEL", SimpleNamespace(probe=lambda: {
        "connection": "failed", "tools": "unknown", "message": "API Key 无效或没有访问当前模型的权限。",
    }))
    response = client.post("/model/check", headers={
        "Authorization": f"Bearer {desktop_access.token}", "Origin": "tauri://localhost",
    })
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["connection"] == "failed"
    assert "api_key=" not in response.text


def test_desktop_websocket_requires_token_and_checks_origin(client, desktop_access):
    """握手缺凭证、凭证错误、重复凭证或网页来源不符时，均在接收命令前拒绝。"""
    protocol = server_mod.DESKTOP_WS_PROTOCOL
    credentials = f"bearer.{desktop_access.token}"
    for protocols, origin in (
        ([protocol], "tauri://localhost"),
        ([protocol, "bearer.wrong"], "tauri://localhost"),
        ([protocol, "bearer.wrong", credentials], "tauri://localhost"),
        ([protocol, credentials, "bearer.wrong"], "tauri://localhost"),
        ([protocol, credentials], "https://example.test"),
    ):
        with pytest.raises(WebSocketDisconnect) as error:
            with client.websocket_connect("/ws", subprotocols=protocols, headers={"Origin": origin}):
                pytest.fail("拒绝的握手不应进入 WebSocket 会话")
        assert error.value.code == 1008


def test_desktop_credential_rotation_rejects_old_http_and_ws_tokens(client, desktop_access):
    """服务重启轮换凭证后，旧凭证请求在 HTTP 与 WebSocket 均被拒绝，新凭证可用。"""
    old_token = desktop_access.token
    old_readiness = desktop_access.readiness
    rotated = server_mod.DesktopAccess("c" * 64, "d" * 64)
    server_mod.app.state.desktop_access = rotated

    health = client.get("/health").json()
    assert health == {"status": "ok", "scheduler": False, "readiness": rotated.readiness}
    assert old_readiness != rotated.readiness
    assert rotated.token not in str(health)

    for headers in (
        {},
        {"Authorization": f"Basic {rotated.token}"},
        {"Authorization": f"Bearer {old_token}"},
    ):
        resp = client.get("/runs", headers=headers)
        assert resp.status_code == 401
        assert resp.headers["www-authenticate"] == "Bearer"
        assert resp.headers["cache-control"] == "no-store"

    protocol = server_mod.DESKTOP_WS_PROTOCOL
    with pytest.raises(WebSocketDisconnect) as error:
        with client.websocket_connect("/ws", subprotocols=[protocol, f"bearer.{old_token}"], headers={"Origin": "tauri://localhost"}):
            pytest.fail("旧凭证不应通过 WebSocket 握手")
    assert error.value.code == 1008

    assert client.get("/runs", headers={"Authorization": f"Bearer {rotated.token}"}).status_code == 200
    with client.websocket_connect("/ws", subprotocols=[protocol, f"bearer.{rotated.token}"], headers={"Origin": "tauri://localhost"}) as ws:
        assert ws.accepted_subprotocol == protocol


def test_fictitious_credentials_redacted_across_logs_approvals_and_history(client, desktop_access, monkeypatch, tmp_path):
    """虚构凭据不会进入日志、审批事件和运行历史，同时仍可定位失败操作。"""
    import io
    import logging
    from langchain_core.messages import AIMessage
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from agent.graph import build_agent
    from fakes import FakeModel
    from runtime.redaction import RedactingFormatter
    import runtime.workspaces as workspaces_mod

    dummy_secrets = [
        "sk-dummy-secret-1234567890abcdef",
        "tok-dummy-bearer-998877",
        "dummy-url-pass-4455",
        "dummy-json-secret-6677",
    ]
    project_root = Path(__file__).resolve().parent.parent
    (workspaces_mod.APP_HOME / "working-directory.txt").write_text(f"{project_root}\n", encoding="utf-8")
    note_path = Path("tests") / f"_redact_probe_{uuid.uuid4().hex[:8]}.txt"
    note_abs = (project_root / note_path).resolve()

    log_stream = io.StringIO()
    log_handler = logging.StreamHandler(log_stream)
    log_handler.setFormatter(RedactingFormatter(fmt="%(levelname)s %(name)s: %(message)s"))
    root_logger = logging.getLogger()
    old_level = root_logger.level
    root_logger.setLevel(logging.INFO)
    root_logger.addHandler(log_handler)

    try:
        # 构造写文件审批 + 失败命令审计：均携带虚构凭据。
        write_call = AIMessage(
            content="",
            tool_calls=[{
                "name": "write_file",
                "args": {
                    "path": str(note_path),
                    "content": f"LLM_API_KEY={dummy_secrets[0]} password={dummy_secrets[3]}",
                },
                "id": "call-write-secret",
                "type": "tool_call",
            }],
        )
        # 使用白名单内命令取得第二次审批，拒绝后模拟含凭据的模型错误。
        cmd_call = AIMessage(
            content="",
            tool_calls=[{
                "name": "run_command",
                "args": {
                    "argv": ["python3", "-m", "pytest", "--version"],
                    "cwd": ".",
                    "timeout_seconds": 30,
                },
                "id": "call-cmd-secret",
                "type": "tool_call",
            }],
        )

        class FailingAfterToolModel(FakeModel):
            def _stream(self, messages, stop=None, run_manager=None, **kwargs):
                try:
                    yield from super()._stream(messages, stop=stop, run_manager=run_manager, **kwargs)
                except RuntimeError as exc:
                    if "generator raised StopIteration" not in str(exc):
                        raise
                    raise RuntimeError(
                        f"UpstreamError: Authorization: Bearer {dummy_secrets[1]} "
                        f"https://alice:{dummy_secrets[2]}@api.example.test/v1"
                    )

        test_agent = build_agent(
            model=FailingAfterToolModel(messages=iter([write_call, cmd_call])),
            checkpointer=InMemorySaver(),
        )
        monkeypatch.setattr(server_mod, "get_agent", lambda: test_agent)

        protocol = server_mod.DESKTOP_WS_PROTOCOL
        auth_headers = {
            "Authorization": f"Bearer {desktop_access.token}",
            "X-Agent-Workspace": str(project_root),
        }
        thread_id = f"thread-redact-{uuid.uuid4().hex[:8]}"

        with client.websocket_connect("/ws", subprotocols=[protocol, f"bearer.{desktop_access.token}"]) as ws:
            ws.send_json({
                "type": "run.start",
                "thread_id": thread_id,
                "workspace": str(project_root),
                "task_name": f"check api_key={dummy_secrets[0]}",
                "instruction": f"检测 LLM_API_KEY={dummy_secrets[0]} Bearer {dummy_secrets[1]}",
            })
            events = _drain_until(ws, {"approval.request"})
            write_approval = events[-1]
            assert write_approval["name"] == "write_file"
            # 审批事件本身不得暴露虚构凭据，但仍保留定位路径。
            assert write_approval["args"]["path"] == str(note_path)
            for secret in dummy_secrets:
                assert secret not in str(write_approval)

            # 拒绝写文件并让模型继续触发下一个带凭据参数的工具审批。
            ws.send_json({
                "type": "approval.respond",
                "run_id": write_approval["run_id"],
                "call_id": write_approval["call_id"],
                "approved": False,
            })
            events2 = _drain_until(ws, {"approval.request"})
            cmd_approval = events2[-1]
            assert cmd_approval["name"] == "run_command"
            assert cmd_approval["args"]["cwd"] == "."
            for secret in dummy_secrets:
                assert secret not in str(cmd_approval)

            # 拒绝命令审批，随后模型抛含凭据异常，触发 run.error 终态。
            ws.send_json({
                "type": "approval.respond",
                "run_id": cmd_approval["run_id"],
                "call_id": cmd_approval["call_id"],
                "approved": False,
            })
            tail_events = _drain_until(ws, {"run.error", "run.end"})
            assert tail_events[-1]["type"] == "run.error"
            assert "RuntimeError" in tail_events[-1]["message"]
            for event in [*events, *events2, *tail_events]:
                if event["type"] == "run.start":
                    continue
                for secret in dummy_secrets:
                    assert secret not in str(event)

        # 主动记录一次带凭据的异常堆栈，验证日志脱敏格式化器。
        try:
            raise ValueError(f"http://bob:{dummy_secrets[2]}@host.test api_key={dummy_secrets[0]}")
        except ValueError:
            logging.getLogger("runtime.test_audit").exception("模拟失败操作 run_id=%s", write_approval["run_id"])

        # 检查运行历史与会话历史接口。
        runs_resp = client.get("/runs", headers=auth_headers)
        assert runs_resp.status_code == 200
        run_record = next(r for r in runs_resp.json() if r["run_id"] == write_approval["run_id"])
        assert run_record["status"] == "failed"
        assert "RuntimeError" in run_record["error"]
        assert "[已隐藏]" in run_record["error"]
        for secret in dummy_secrets:
            assert secret not in str(run_record)

        msgs_resp = client.get("/threads/messages", params={"thread_id": thread_id}, headers=auth_headers)
        assert msgs_resp.status_code == 200
        for secret in dummy_secrets:
            assert secret not in msgs_resp.text

        logs_text = log_stream.getvalue()
        assert f"run_id={write_approval['run_id']}" in logs_text
        assert "call_id=call-write-secret" in logs_text
        assert "call_id=call-cmd-secret" in logs_text
        assert "outcome=rejected" in logs_text
        assert "ValueError" in logs_text
        for secret in dummy_secrets:
            assert secret not in logs_text
    finally:
        root_logger.removeHandler(log_handler)
        root_logger.setLevel(old_level)
        note_abs.unlink(missing_ok=True)


def test_desktop_websocket_validates_commands_and_requires_approval(client, desktop_access, monkeypatch):
    """托管连接认证成功后，客户端仍无法授予整轮写权限。"""
    target = _install_write_agent(monkeypatch)
    protocol = server_mod.DESKTOP_WS_PROTOCOL
    try:
        with client.websocket_connect("/ws", subprotocols=[protocol, f"bearer.{desktop_access.token}"]) as ws:
            assert ws.accepted_subprotocol == protocol
            for invalid_field in ({"instruction": 12}, {"thread_id": 123}, {"allow_write": "false"}, {"allow_write": True}):
                ws.send_json({"type": "run.start", "instruction": "写入文件", **invalid_field})
                assert ws.receive_json()["type"] == "run.error"
                assert not target.exists()

            ws.send_json({"type": "run.start", "instruction": "写入文件"})
            events = _drain_until(ws, {"approval.request", "run.error"})
            approval = events[-1]
            assert approval["type"] == "approval.request"
            assert not target.exists()
            ws.send_json({"type": "approval.respond", "run_id": approval["run_id"], "call_id": approval["call_id"], "approved": False})
            assert _drain_until(ws, {"run.end", "run.error"})[-1]["type"] == "run.end"
            assert not target.exists()
    finally:
        target.unlink(missing_ok=True)


# ---------- 连接生命周期 ----------


def test_two_connections_cannot_run_or_delete_same_thread(client, monkeypatch):
    """真实 WebSocket 连接共享互斥，重复命令不改变旧任务的状态。"""
    target = _install_write_agent(monkeypatch)
    thread_id = f"shared-{uuid.uuid4().hex}"
    try:
        with client.websocket_connect("/ws") as owner, client.websocket_connect("/ws") as other:
            owner.send_json({"type": "run.start", "instruction": "写文件", "thread_id": thread_id})
            approval = _drain_until(owner, {"approval.request"})[-1]
            other.send_json({"type": "run.start", "instruction": "重复", "thread_id": thread_id})
            error = other.receive_json()
            assert error["type"] == "run.error"
            assert "该会话" in error["message"]
            assert client.delete("/threads", params={"thread_id": thread_id}).status_code == 409
            owner.send_json({"type": "run.start", "instruction": "重复", "thread_id": thread_id})
            assert owner.receive_json()["recoverable"] is True
            owner.send_text("invalid json")
            assert owner.receive_json()["recoverable"] is True
            owner.send_json({"type": "cancel"})
            events = _drain_until(owner, {"run.cancelled", "run.error", "run.end"})
            assert events[-1]["type"] == "run.cancelled"
            records = client.get("/runs").json()
            record = next(r for r in records if r["run_id"] == approval["run_id"])
            assert record["status"] == "cancelled"
            assert not target.exists()
    finally:
        target.unlink(missing_ok=True)


def test_disconnect_cancels_the_run(client):
    """连接断开时，这个连接上的 run 要被取消并注销。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start", "instruction": "用一句话介绍你自己"})
        _drain_until(ws, {"run.start"})
        manager = server_mod.app.state.run_manager
        assert len(manager.active()) == 1

    # 退出 with 块 = 断开连接。
    # 断开后的清理是异步的，给它一点时间。
    import time

    for _ in range(50):
        if not manager.active():
            break
        time.sleep(0.05)

    assert manager.active() == [], "连接断开后 run 应该被取消并注销"


def test_run_start_precheck_failure_is_not_recoverable(client):
    """run.start 前置校验失败必须发 recoverable=False，避免界面永久锁在忙碌态。"""
    with client.websocket_connect("/ws") as ws:
        ws.send_json({
            "type": "run.start",
            "instruction": "修复检查",
            "repair_source_run_id": "missing-run",
        })
        error = ws.receive_json()
        assert error["type"] == "run.error"
        assert error["recoverable"] is False


def test_record_approved_tool_event_keeps_full_backup_ids_beyond_preview(tmp_path):
    """超过预览截断长度的多文件备份 ID 仍应完整写入审批审计。"""
    from runtime.events import ToolEnd
    from runtime.storage import RuntimeStore

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(run_id="r-many", thread_id="t-many", task_name="repair", trigger="api", instruction="fix")
    store.record_approval("r-many", "call-many", "edit_files", "workspace_write", "approved", 1.0)
    backup_ids = [f"20261207T110000Z-{i:012x}" for i in range(20)]
    server_mod._record_approved_tool_event(
        store,
        ToolEnd(
            run_id="r-many",
            name="edit_files",
            call_id="call-many",
            ok=True,
            duration_ms=12,
            result_preview="已编辑整组 20 个文件。" + "x" * 500,
            backup_ids=backup_ids,
        ),
    )
    approvals = store.get_run_approvals("r-many")
    assert approvals[0]["backup_ids"] == backup_ids


def test_ws_plan_adjust_updates_version_and_preserves_approval_gate(client, monkeypatch):
    """WebSocket 发送 plan.adjust 应在版本校验后推进计划版本并推送 plan.updated，且不绕过审批。"""
    from agent.graph import build_agent
    from agent.tools.files import SANDBOX
    from fakes import FakeModel
    from langchain_core.messages import AIMessage
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore

    relative = f"plan-adjust-{uuid.uuid4().hex[:8]}.txt"
    target = SANDBOX / relative
    target.unlink(missing_ok=True)
    responses = iter([
        AIMessage(content="", tool_calls=[{
            "name": "write_todos",
            "args": {"todos": [
                {"id": "s1", "content": "写入目标文件", "status": "in_progress"},
                {"id": "s2", "content": "补充校验", "status": "pending"},
            ]},
            "id": "todo-ws-1",
            "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_file",
            "args": {"path": relative, "content": "ok"},
            "id": "write-ws-1",
            "type": "tool_call",
        }]),
        AIMessage(content="已按调整后计划收尾"),
    ])
    fake_agent = build_agent(model=FakeModel(messages=responses), checkpointer=InMemorySaver(), store=InMemoryStore())
    monkeypatch.setattr(server_mod, "get_agent", lambda: fake_agent)

    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "执行两步计划"})
            before_approval = _drain_until(ws, {"approval.request", "run.end", "run.error"})
            assert before_approval[-1]["type"] == "approval.request", before_approval
            plan_v1 = next(e for e in before_approval if e["type"] == "plan.updated")
            assert plan_v1["plan_version"] == 1
            approval = before_approval[-1]

            # 等待审批时调整步骤会改变授权范围，旧请求不能批准新版计划。
            ws.send_json({
                "type": "plan.adjust",
                "run_id": approval["run_id"],
                "base_version": 1,
                "action": "edit_step",
                "step_id": "s2",
                "content": "改为只做只读复核",
            })
            after_adjust = _drain_until(ws, {"plan.updated", "run.error"})
            assert after_adjust[-1]["type"] == "plan.updated", after_adjust
            plan_v2 = after_adjust[-1]
            assert plan_v2["plan_version"] == 2
            assert plan_v2["scope_version"] > plan_v1["scope_version"]
            assert plan_v2["permission_preview"]["scope_version"] == plan_v2["scope_version"]
            assert plan_v2["actor"] == "user"
            assert plan_v2["todos"][1]["content"] == "改为只做只读复核"
            assert not target.exists()

            ws.send_json({"type": "approval.respond", "run_id": approval["run_id"], "call_id": approval["call_id"], "approved": True})
            _drain_until(ws, {"run.end", "run.error"})
        assert not target.exists()
    finally:
        target.unlink(missing_ok=True)


def test_ws_event_sequence_persistence_replay_and_capabilities(client, monkeypatch):
    """WS 事件分配单调 sequence 并持久化，支持 /runs/{id}/events 增量补发及 /capabilities、/jobs/missed 查询。"""
    import runtime.server as server_mod
    from agent.graph import build_agent
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore
    from tests.test_e2e import ToolCapableFakeModel

    fake_agent = build_agent(
        model=ToolCapableFakeModel(messages=iter([AIMessage(content="事件序号测试完成")])),
        checkpointer=InMemorySaver(),
        store=InMemoryStore(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: fake_agent)

    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "run.start", "instruction": "你好"})
        events = _drain_until(ws, {"run.end", "run.error"})

    sequences = [e["sequence"] for e in events]
    assert all(isinstance(seq, int) and seq >= 1 for seq in sequences)
    assert sequences == sorted(sequences) and len(sequences) == len(set(sequences))
    run_id = events[0]["run_id"]

    full = client.get(f"/runs/{run_id}/events")
    assert full.status_code == 200
    assert [e["sequence"] for e in full.json()["events"]] == [
        e["sequence"] for e in events if e["type"] != "model.text"
    ]

    delta = client.get(f"/runs/{run_id}/events", params={"after_sequence": 1})
    assert delta.status_code == 200
    assert all(e["sequence"] > 1 for e in delta.json()["events"])

    caps = client.get("/capabilities")
    assert caps.status_code == 200
    body = caps.json()
    tool_names = {t["name"] for t in body["tools"]}
    assert {"read_pdf", "read_docx", "read_xlsx", "copy_directory"}.issubset(tool_names)
    assert any(s["name"] == "csv_analysis" for s in body["skills"])
    assert any(m["name"] == "deepwiki" for m in body["mcp_servers"])

    missed = client.get("/jobs/missed")
    assert missed.status_code == 200
    assert isinstance(missed.json(), list)


def test_ws_skip_required_step_blocks_delivery_and_persists_plan_versions(client, monkeypatch):
    """WS 跳过必验步骤应持久化计划版本与阻塞状态，拒绝过期调整，并在需求重新确认前阻止交付。"""
    from agent.graph import build_agent
    from agent.tools.files import SANDBOX
    from fakes import FakeModel
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore

    relative = f"plan-p24-{uuid.uuid4().hex[:8]}.txt"
    target = SANDBOX / relative
    target.unlink(missing_ok=True)
    responses = iter([
        AIMessage(content="", tool_calls=[{
            "name": "write_todos",
            "args": {"todos": [
                {
                    "id": "s1",
                    "content": "写入草稿",
                    "status": "in_progress",
                    "candidate_files": [relative],
                    "acceptance_items": [{
                        "id": "H01",
                        "precondition": "含失败记录",
                        "action": "筛选失败记录",
                        "expected": "仅展示失败记录",
                        "required": True,
                    }],
                },
                {
                    "id": "s2",
                    "content": "执行必验校验",
                    "status": "pending",
                    "depends_on": ["s1"],
                    "acceptance_ids": ["H01"],
                },
            ]},
            "id": "todo-p24-1",
            "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_file",
            "args": {"path": relative, "content": "ok"},
            "id": "write-p24-1",
            "type": "tool_call",
        }]),
        AIMessage(content="本轮对话结束"),
    ])
    fake_agent = build_agent(model=FakeModel(messages=responses), checkpointer=InMemorySaver(), store=InMemoryStore())
    monkeypatch.setattr(server_mod, "get_agent", lambda: fake_agent)

    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "执行含必验步骤的计划"})
            before_approval = _drain_until(ws, {"approval.request", "run.end", "run.error"})
            assert before_approval[-1]["type"] == "approval.request"
            approval = before_approval[-1]
            run_id = approval["run_id"]

            # 跳过必验步骤 s2
            ws.send_json({
                "type": "plan.adjust",
                "run_id": run_id,
                "base_version": 1,
                "action": "skip_step",
                "step_id": "s2",
                "reason": "先跳过验收",
            })
            after_skip = _drain_until(ws, {"plan.updated", "run.error"})
            assert after_skip[-1]["type"] == "plan.updated"
            plan_v2 = after_skip[-1]
            assert plan_v2["plan_version"] == 2
            assert plan_v2["scope_version"] == 2
            assert plan_v2["delivery_blocked"] is True
            assert plan_v2["permission_preview"]["delivery_blocked"] is True
            assert plan_v2["skipped_required_steps"][0]["step_id"] == "s2"

            # 过期 base_version 调整被拒绝
            ws.send_json({
                "type": "plan.adjust",
                "run_id": run_id,
                "base_version": 1,
                "action": "edit_step",
                "step_id": "s2",
                "content": "过期编辑",
            })
            stale_resp = _drain_until(ws, {"run.error"})
            assert stale_resp[-1]["type"] == "run.error"
            assert "v2" in stale_resp[-1]["message"]

            # 拒绝旧审批并结束本轮，RunEnd 仍标示 delivery_blocked=True 且未写入文件
            ws.send_json({
                "type": "approval.respond",
                "run_id": run_id,
                "call_id": approval["call_id"],
                "approved": False,
            })
            tail = _drain_until(ws, {"run.end", "run.error"})
            assert tail[-1]["type"] == "run.end"
            assert tail[-1]["delivery_blocked"] is True
            assert not target.exists()

        tasks_resp = client.get(f"/runs/{run_id}/tasks", params={"scope": "all"})
        assert tasks_resp.status_code == 200
        body = tasks_resp.json()
        assert body["task_id"] is not None
        assert body["plan_version"] == 2
        assert body["scope_version"] == 2
        assert body["delivery_blocked"] is True
        assert body["skipped_required_steps"][0]["step_id"] == "s2"
        assert [(v["plan_version"], v["scope_version"]) for v in body["plan_versions"]] == [(1, 1), (2, 2)]
    finally:
        target.unlink(missing_ok=True)


def test_ws_plan_approve_authorizes_scope_and_rejects_stale_or_out_of_scope(client, monkeypatch):
    """P3.1：WS plan.approve 校验 scope_version、持久化授权，允许范围内写入并阻断范围外调用。"""
    from agent.graph import build_agent
    from agent.tools.files import SANDBOX
    from fakes import FakeModel
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore

    in_scope_rel = f"plan-p31-in-{uuid.uuid4().hex[:8]}.txt"
    oob_rel = f"plan-p31-oob-{uuid.uuid4().hex[:8]}.txt"
    in_scope_file = SANDBOX / in_scope_rel
    oob_file = SANDBOX / oob_rel
    in_scope_file.unlink(missing_ok=True)
    oob_file.unlink(missing_ok=True)

    responses = iter([
        AIMessage(content="", tool_calls=[{
            "name": "write_todos",
            "args": {"todos": [{
                "id": "s1",
                "content": "写入计划内文件",
                "status": "in_progress",
                "candidate_files": [in_scope_rel],
            }]},
            "id": "todo-p31-1",
            "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_file",
            "args": {"path": oob_rel, "content": "should-prompt"},
            "id": "write-p31-oob",
            "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_file",
            "args": {"path": in_scope_rel, "content": "authorized-by-plan"},
            "id": "write-p31-in",
            "type": "tool_call",
        }]),
        AIMessage(content="全部完成"),
    ])
    fake_agent = build_agent(model=FakeModel(messages=responses), checkpointer=InMemorySaver(), store=InMemoryStore())
    monkeypatch.setattr(server_mod, "get_agent", lambda: fake_agent)

    saved_copy_root = ""
    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "按计划写入文件"})
            before_approval = _drain_until(ws, {"approval.request", "run.end", "run.error"})
            assert before_approval[-1]["type"] == "approval.request"
            approval = before_approval[-1]
            # 有计划时禁止会话级放行
            assert approval["allow_session"] is False
            run_id = approval["run_id"]

            # 1. 错误的 scope_version 不能批准
            ws.send_json({"type": "plan.approve", "run_id": run_id, "scope_version": 99})
            err_ev = _drain_until(ws, {"run.error"})[-1]
            assert "不能批准旧范围" in err_ev["message"]

            # 2. 批准当前 scope_version=1 -> 推送已授权 plan.updated 并创建隔离副本
            ws.send_json({"type": "plan.approve", "run_id": run_id, "scope_version": 1})
            approved_ev = _drain_until(ws, {"plan.updated", "run.error"})[-1]
            assert approved_ev["type"] == "plan.updated"
            assert approved_ev["permission_preview"]["approved"] is True
            auth_id = approved_ev["permission_preview"]["authorization_id"]
            assert auth_id.startswith("auth-")
            saved_copy_root = approved_ev["permission_preview"].get("isolated_copy_root", "")
            assert saved_copy_root and Path(saved_copy_root).is_dir()

            # 3. 拒绝范围外的 write-p31-oob；随后的范围内 write-p31-in 应由计划授权自动放行并写入隔离副本
            ws.send_json({"type": "approval.respond", "run_id": run_id, "call_id": approval["call_id"], "approved": False})
            tail = _drain_until(ws, {"run.end", "run.error"})
            assert tail[-1]["type"] == "run.end"

        # 原工作目录保持未修改，写入全部落在隔离副本内
        assert not oob_file.exists()
        assert not in_scope_file.exists()
        assert (Path(saved_copy_root) / in_scope_rel).read_text(encoding="utf-8") == "authorized-by-plan"
        store = server_mod.app.state.runtime_store
        saved_auth = store.get_plan_authorization(auth_id)
        assert saved_auth is not None
        assert saved_auth["scope_version"] == 1
        assert saved_auth["copy_root"] == saved_copy_root
        assert in_scope_rel in saved_auth["write_paths"]
        approvals = store.get_run_approvals(run_id)
        in_scope_rec = next(a for a in approvals if a["call_id"] == "write-p31-in")
        assert in_scope_rec["outcome"] == "approved"
        assert in_scope_rec["approval_basis"] == f"plan_authorization:{auth_id}:scope_v1"
    finally:
        from agent.isolated_copy import cleanup_isolated_workspace_copy

        if saved_copy_root:
            cleanup_isolated_workspace_copy(saved_copy_root)
        in_scope_file.unlink(missing_ok=True)
        oob_file.unlink(missing_ok=True)


def test_ws_plan_revoke_stops_subsequent_writes_and_persists_revocation(client, monkeypatch, tmp_path):
    """P3.4：WebSocket 收到 plan.revoke 后立即撤销授权、推送已撤销 plan.updated、落库并阻止后续写入。"""
    from pathlib import Path
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.store.memory import InMemoryStore
    import agent.tools.files as files_mod
    from agent.graph import build_agent
    from agent.isolated_copy import cleanup_isolated_workspace_copy
    from fakes import FakeModel

    in_scope_rel = "out/p34_revoke_target.txt"
    in_scope_file = files_mod.SANDBOX / in_scope_rel
    in_scope_file.unlink(missing_ok=True)

    responses = iter([
        AIMessage(content="", tool_calls=[{
            "name": "write_todos",
            "args": {
                "todos": [{
                    "id": "s1",
                    "content": "写入目标文件",
                    "status": "in_progress",
                    "candidate_files": [in_scope_rel],
                }],
            },
            "id": "todo-p34",
            "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_file",
            "args": {"path": "out/p34_wait.txt", "content": "wait"},
            "id": "write-p34-wait",
            "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_file",
            "args": {"path": in_scope_rel, "content": "should-not-write"},
            "id": "write-p34-after-revoke",
            "type": "tool_call",
        }]),
        AIMessage(content="结束"),
    ])
    fake_agent = build_agent(model=FakeModel(messages=responses), checkpointer=InMemorySaver(), store=InMemoryStore())
    monkeypatch.setattr(server_mod, "get_agent", lambda: fake_agent)

    saved_copy_root = ""
    try:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({"type": "run.start", "instruction": "测试撤销计划授权"})
            before = _drain_until(ws, {"approval.request", "run.end", "run.error"})
            assert before[-1]["type"] == "approval.request"
            run_id = before[-1]["run_id"]

            # 1. 批准范围 v1
            ws.send_json({"type": "plan.approve", "run_id": run_id, "scope_version": 1})
            approved_ev = _drain_until(ws, {"plan.updated", "run.error"})[-1]
            assert approved_ev["type"] == "plan.updated"
            assert approved_ev["permission_preview"]["approved"] is True
            auth_id = approved_ev["permission_preview"]["authorization_id"]
            saved_copy_root = approved_ev["permission_preview"].get("isolated_copy_root", "")

            # 2. 撤销计划授权 -> 推送 revoked=True 的 plan.updated 并触发 run.paused
            ws.send_json({"type": "plan.revoke", "run_id": run_id, "reason": "工作台点击撤销"})
            after_revoke = _drain_until(ws, {"run.paused", "run.cancelled", "run.end", "run.error"})
            plan_ev = next(e for e in after_revoke if e["type"] == "plan.updated" and e.get("action") == "revoke_plan")
            assert plan_ev["permission_preview"]["approved"] is False
            assert plan_ev["permission_preview"]["revoked"] is True
            assert "工作台点击撤销" in plan_ev["permission_preview"]["revoke_reason"]
            assert after_revoke[-1]["type"] == "run.paused"
            assert "工作台点击撤销" in after_revoke[-1]["reason"]

        assert not in_scope_file.exists()
        if saved_copy_root:
            assert not (Path(saved_copy_root) / in_scope_rel).exists()
        store = server_mod.app.state.runtime_store
        saved_auth = store.get_plan_authorization(auth_id)
        assert saved_auth is not None
        assert saved_auth["status"] == "revoked"
        assert saved_auth["revoke_reason"] == "工作台点击撤销"
    finally:
        if saved_copy_root:
            cleanup_isolated_workspace_copy(saved_copy_root)
        in_scope_file.unlink(missing_ok=True)
        (files_mod.SANDBOX / "out/p34_wait.txt").unlink(missing_ok=True)


def test_new_message_restores_plan_without_reusing_execution_authorization(tmp_path, monkeypatch):
    """同一会话的新 run 保留计划和范围边界，但必须重新批准执行授权。"""
    import asyncio

    from runtime import ws as ws_mod
    from runtime.storage import RuntimeStore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(
        run_id="run-before", thread_id="thread-p3-continue", task_name="开发任务",
        trigger="api", instruction="制定计划", workspace=str(workspace),
    )
    task_id = store.record_plan_version(
        run_id="run-before", thread_id="thread-p3-continue", workspace=str(workspace),
        plan_version=2, scope_version=1, actor="model", action="write_todos",
        todos=[{"id": "fix", "content": "修复源码", "status": "pending", "candidate_files": ["app.py"]}],
        authorized_scope_version=1,
        authorized_scope={"write_paths": ["app.py"], "required_commands": [], "acceptance_targets": []},
    )
    captured = {}

    async def capture_launch(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod, "get_agent", lambda: object())
    monkeypatch.setattr(ws_mod, "resolve_workspace", lambda *_args, **_kwargs: workspace)
    monkeypatch.setattr(ws_mod, "_launch_ws_run", capture_launch)
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=asyncio.Queue(), conn_id="conn-new",
        command=ws_mod.StartCommand(
            type="run.start", instruction="继续修复", thread_id="thread-p3-continue",
            workspace=str(workspace),
        ),
        managed=True,
    ))

    assert captured["dev_task_id"] == task_id
    assert captured["plan_todos"][0]["id"] == "fix"
    assert (captured["plan_version"], captured["scope_version"]) == (2, 1)
    assert captured["authorized_scope"]["write_paths"] == ["app.py"]
    assert "plan_authorization" not in captured


def test_regenerate_of_validation_and_side_effect_notice(tmp_path, monkeypatch):
    """Phase 8.1：仅允许对当前会话最后一轮重新生成，运行中禁止并提示副作用。"""
    import asyncio
    from runtime import ws as ws_mod
    from runtime.storage import RuntimeStore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(run_id="r1", thread_id="t-regen", task_name="一", trigger="api", instruction="第一轮", workspace=str(workspace))
    store.finish_run("r1", status="succeeded", output="答复一")
    store.start_run(run_id="r2", thread_id="t-regen", task_name="二", trigger="api", instruction="第二轮", workspace=str(workspace))
    store.finish_run("r2", status="succeeded", output="答复二")

    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod, "get_agent", lambda: object())
    monkeypatch.setattr(ws_mod, "resolve_workspace", lambda *_args, **_kwargs: workspace)
    launched = {}

    async def capture_launch(**kwargs):
        launched.update(kwargs)

    monkeypatch.setattr(ws_mod, "_launch_ws_run", capture_launch)

    # 非最后一轮 r1 被拒绝
    q1 = asyncio.Queue()
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=q1, conn_id="c1",
        command=ws_mod.StartCommand(
            type="run.start", instruction="重做第一轮", thread_id="t-regen",
            workspace=str(workspace), regenerate_of="r1",
        ),
        managed=True,
    ))
    ev1 = q1.get_nowait()
    assert ev1.type == "run.error"
    assert "最后一轮" in ev1.message

    # 最后一轮 r2 允许并下发“不会撤销上一轮已发生的副作用”提示
    q2 = asyncio.Queue()
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=q2, conn_id="c2",
        command=ws_mod.StartCommand(
            type="run.start", instruction="第二轮", thread_id="t-regen",
            workspace=str(workspace), regenerate_of="r2",
        ),
        managed=True,
    ))
    ev2 = q2.get_nowait()
    assert ev2.type == "run.progress"
    assert "不会撤销" in ev2.note
    assert launched["thread_id"] == "t-regen"

    # 运行中禁止重新生成
    store.start_run(run_id="r3", thread_id="t-regen", task_name="三", trigger="api", instruction="第三轮", workspace=str(workspace))
    q3 = asyncio.Queue()
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=q3, conn_id="c3",
        command=ws_mod.StartCommand(
            type="run.start", instruction="第三轮", thread_id="t-regen",
            workspace=str(workspace), regenerate_of="r3",
        ),
        managed=True,
    ))
    ev3 = q3.get_nowait()
    assert ev3.type == "run.error"
    assert "运行中" in ev3.message


def test_run_start_attachments_validation(tmp_path, monkeypatch):
    """Phase 8.2：attachments 校验数量 <=4、单张 <=5MB、工作区内合法图片。"""
    import asyncio
    from runtime import ws as ws_mod
    from runtime.storage import RuntimeStore

    workspace = tmp_path / "workspace"
    uploads = workspace / ".axu" / "uploads"
    uploads.mkdir(parents=True)
    ok_img = uploads / "ok.png"
    ok_img.write_bytes(b"\x89PNG\r\n\x1a\nok")
    big_img = uploads / "big.png"
    big_img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * (5 * 1024 * 1024 + 1))

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod, "get_agent", lambda: object())
    monkeypatch.setattr(ws_mod, "resolve_workspace", lambda *_args, **_kwargs: workspace)
    launched = {}

    async def capture_launch(**kwargs):
        launched.update(kwargs)

    monkeypatch.setattr(ws_mod, "_launch_ws_run", capture_launch)

    # 越界路径被拒绝
    q_escape = asyncio.Queue()
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=q_escape, conn_id="c1",
        command=ws_mod.StartCommand(
            type="run.start", instruction="看图", workspace=str(workspace),
            attachments=["../../etc/passwd.png"],
        ),
        managed=True,
    ))
    assert q_escape.get_nowait().type == "run.error"

    # 超过 4 张被拒绝
    q_many = asyncio.Queue()
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=q_many, conn_id="c2",
        command=ws_mod.StartCommand(
            type="run.start", instruction="看图", workspace=str(workspace),
            attachments=[".axu/uploads/ok.png"] * 5,
        ),
        managed=True,
    ))
    assert q_many.get_nowait().type == "run.error"

    # 超过 5 MB 被拒绝
    q_big = asyncio.Queue()
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=q_big, conn_id="c3",
        command=ws_mod.StartCommand(
            type="run.start", instruction="看图", workspace=str(workspace),
            attachments=[".axu/uploads/big.png"],
        ),
        managed=True,
    ))
    assert q_big.get_nowait().type == "run.error"

    # 合法图片通过并仅在 instruction 中记录路径引用
    q_ok = asyncio.Queue()
    asyncio.run(ws_mod._handle_run_start(
        manager=object(), queue=q_ok, conn_id="c4",
        command=ws_mod.StartCommand(
            type="run.start", instruction="请描述图片", workspace=str(workspace),
            attachments=[".axu/uploads/ok.png"],
        ),
        managed=True,
    ))
    assert launched["attachments"] == [".axu/uploads/ok.png"]
    assert ".axu/uploads/ok.png" in launched["instruction"]
    assert "base64" not in launched["instruction"]

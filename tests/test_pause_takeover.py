"""P1-2 暂停、人工接管与中断后继续的隔离回归测试。"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

import runtime.server as server_mod
from agent.context import RepairSession
from agent.graph import build_agent
from fakes import FakeModel
from runtime.storage import RuntimeStore


@pytest.fixture(autouse=True)
def _no_scheduler(monkeypatch):
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)


@pytest.fixture
def isolated_store(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path / "runs.sqlite3")
    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
    monkeypatch.setattr(server_mod, "DATA_DIR", tmp_path)
    return store


def _receive_until(ws, terminal_types: set[str], limit: int = 40) -> list[dict]:
    events = []
    for _ in range(limit):
        event = ws.receive_json()
        events.append(event)
        if event["type"] in terminal_types:
            break
    return events


def test_pause_while_waiting_approval_stops_without_executing_write(
    isolated_store, monkeypatch, tmp_path
):
    """待审批时点击暂停，立即退出等待、不执行写入，且状态落库为 paused（重启不改写为 interrupted）。"""
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path)
    target = tmp_path / "must-not-write.txt"

    write_call = AIMessage(content="", tool_calls=[{
        "name": "write_file",
        "args": {"path": target.name, "content": "should not exist"},
        "id": "call-pause-write",
        "type": "tool_call",
    }])
    agent = build_agent(
        model=FakeModel(messages=iter([write_call, AIMessage(content="不应到达第二轮")])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.start",
                "instruction": "写入文件",
                "thread_id": "thread-pause-approval",
            })
            events = []
            for _ in range(20):
                event = ws.receive_json()
                events.append(event)
                if event["type"] == "approval.request":
                    ws.send_json({"type": "pause"})
                if event["type"] in {"run.paused", "run.cancelled", "run.end", "run.error"}:
                    break

    assert events[-1]["type"] == "run.paused"
    assert not target.exists()
    run_id = events[0]["run_id"]
    record = isolated_store.get_run(run_id)
    assert record["status"] == "paused"
    # 重启收敛只处理 running -> interrupted，不能误改 paused。
    assert isolated_store.mark_interrupted_runs() == 0
    assert isolated_store.get_run(run_id)["status"] == "paused"


def test_pause_after_current_tool_and_takeover_resume_with_plan(
    isolated_store, monkeypatch, tmp_path
):
    """运行中请求暂停：完成当前只读工具后在安全边界停下；人工接管可补充信息并调整计划继续，且不重复执行旧工具。"""
    import threading
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path)
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    target = tmp_path / "out.txt"
    release_read = threading.Event()
    original_read = files_mod._read_lines

    def read_after_pause(path, offset, limit):
        # tool.start 是异步通知；等暂停请求真正入运行管理器，再完成当前读工具。
        release_read.wait(timeout=3)
        return original_read(path, offset, limit)

    monkeypatch.setattr(files_mod, "_read_lines", read_after_pause)

    read_call = AIMessage(content="", tool_calls=[{
        "name": "read_file",
        "args": {"path": "notes.txt"},
        "id": "call-read-1",
        "type": "tool_call",
    }])
    follow_write = AIMessage(content="", tool_calls=[{
        "name": "write_file",
        "args": {"path": target.name, "content": "ok"},
        "id": "call-write-after-resume",
        "type": "tool_call",
    }])
    agent = build_agent(
        model=FakeModel(messages=iter([
            read_call,
            AIMessage(content="不应在暂停后继续第二轮"),
        ])),
        checkpointer=InMemorySaver(),
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.start",
                "instruction": "先读再写",
                "thread_id": "thread-pause-takeover",
            })
            events = []
            for _ in range(25):
                event = ws.receive_json()
                events.append(event)
                if event["type"] == "tool.start" and event["name"] == "read_file":
                    ws.send_json({"type": "pause"})
                    handle = client.app.state.run_manager.get(event["run_id"])
                    try:
                        assert handle.pause_event.wait(timeout=3)
                    finally:
                        release_read.set()
                if event["type"] in {"run.paused", "run.end", "run.error"}:
                    break

        assert any(e["type"] == "tool.end" and e["name"] == "read_file" for e in events)
        assert events[-1]["type"] == "run.paused"
        paused_run_id = events[0]["run_id"]

        takeover = client.get(f"/runs/{paused_run_id}/takeover").json()
        assert takeover["run"]["status"] == "paused"
        assert takeover["can_takeover_resume"] is True
        assert any(c["name"] == "read_file" and c["status"] == "succeeded" for c in takeover["calls"])

        # 接管继续：注入新模型回复，验证补充指令与计划调整生效、旧授权不继承、写入仍需审批。
        agent2 = build_agent(
            model=FakeModel(messages=iter([follow_write, AIMessage(content="接管继续完成")])),
            checkpointer=agent.checkpointer,
        )
        monkeypatch.setattr(server_mod, "get_agent", lambda: agent2)

        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.resume",
                "source_run_id": paused_run_id,
                "thread_id": "thread-pause-takeover",
                "instruction": "请写入 out.txt",
                "plan_todos": [
                    {"id": "step-1", "content": "读取 notes.txt", "status": "completed"},
                    {"id": "step-2", "content": "写入 out.txt", "status": "pending", "adjusted_by": "user"},
                ],
                "plan_version": 1,
            })
            resumed_events = []
            for _ in range(30):
                event = ws.receive_json()
                resumed_events.append(event)
                if event["type"] == "approval.request":
                    ws.send_json({
                        "type": "approval.respond",
                        "run_id": event["run_id"],
                        "call_id": event["call_id"],
                        "approved": True,
                    })
                if event["type"] in {"run.end", "run.error"}:
                    break

        assert resumed_events[-1]["type"] == "run.end"
        assert target.read_text(encoding="utf-8") == "ok"
        assert not any(e["type"] == "tool.start" and e["name"] == "read_file" for e in resumed_events)

        # 重复续跑同一个 source_run_id 必须被拒绝
        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.resume",
                "source_run_id": paused_run_id,
                "thread_id": "thread-pause-takeover",
                "instruction": "再次续跑",
            })
            dup = ws.receive_json()
            assert dup["type"] == "run.error"


def test_baseline_warning_blocks_blind_auto_resume_after_external_edit(
    isolated_store, monkeypatch, tmp_path
):
    """暂停后文件在外部被修改，自动续跑前基线校验必须发现并阻止盲目续跑。"""
    from agent.tools import edits as edits_mod
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path)
    monkeypatch.setattr(edits_mod, "BACKUP_DIR", tmp_path / ".backups")
    target = tmp_path / "app.py"
    target.write_text("value = 1\n", encoding="utf-8")

    backup_id = edits_mod._save_backup(target, "value = 0\n", "value = 1\n", "测试编辑")
    isolated_store.start_run(
        run_id="run-paused-edit",
        thread_id="thread-baseline-check",
        task_name="修改代码",
        trigger="api",
        instruction="修改代码",
    )
    isolated_store.record_approval("run-paused-edit", "c1", "edit_file", "medium", "approved", 1.0)
    isolated_store.record_approved_tool_result("run-paused-edit", "c1", status="succeeded", backup_ids=[backup_id])
    isolated_store.finish_run("run-paused-edit", status="paused")

    # 外部修改磁盘文件
    target.write_text("value = 999\n", encoding="utf-8")

    agent = build_agent(model=FakeModel(messages=iter([AIMessage(content="ok")])), checkpointer=InMemorySaver())
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)

    with TestClient(server_mod.app) as client:
        takeover = client.get("/runs/run-paused-edit/takeover").json()
        assert takeover["baseline_warnings"]
        assert takeover["can_auto_resume"] is False

        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.resume",
                "source_run_id": "run-paused-edit",
                "thread_id": "thread-baseline-check",
            })
            err = ws.receive_json()
        assert err["type"] == "run.error"
        assert "外部被修改" in err["message"]


def test_cross_restart_interrupted_model_node_resumes_safely(isolated_store, monkeypatch, tmp_path):
    """服务重启把停在 model 节点的运行标为 interrupted 后，可直接安全续跑且不重放旧工具。"""
    from langchain_core.messages import HumanMessage, ToolMessage
    from runtime.ws import _resume_checkpoint_error

    (tmp_path / "note.txt").write_text("hello", encoding="utf-8")
    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="已根据读取结果完成总结。")])),
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "thread-interrupted-model"}}
    agent.update_state(
        config,
        {
            "messages": [
                HumanMessage(content="读取 note.txt 并总结"),
                AIMessage(content="", tool_calls=[{
                    "name": "read_file", "args": {"path": "note.txt"}, "id": "r1", "type": "tool_call",
                }]),
                ToolMessage(content="hello", name="read_file", tool_call_id="r1"),
            ],
        },
        as_node="tools",
    )
    isolated_store.start_run(
        run_id="run-int-model",
        thread_id="thread-interrupted-model",
        task_name="总结",
        trigger="api",
        instruction="读取 note.txt 并总结",
    )
    assert isolated_store.mark_interrupted_runs() == 1
    run = isolated_store.get_run("run-int-model")
    assert run is not None
    assert _resume_checkpoint_error(agent, "thread-interrupted-model", run["finished_at"]) is None

    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)
    with TestClient(server_mod.app) as client:
        takeover = client.get("/runs/run-int-model/takeover").json()
        assert takeover["can_auto_resume"] is True

        resumed_events = []
        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.resume",
                "source_run_id": "run-int-model",
                "thread_id": "thread-interrupted-model",
            })
            while True:
                event = ws.receive_json()
                resumed_events.append(event)
                if event["type"] in {"run.end", "run.error"}:
                    break

        assert resumed_events[-1]["type"] == "run.end"
        assert "完成总结" in resumed_events[-1]["output"]
        assert not any(e["type"] == "tool.start" for e in resumed_events)


def test_seal_paused_tool_calls_closes_partial_multi_tool_calls_on_takeover():
    """多工具调用中仅部分回执落库时，接管前仍须闭合剩余未执行的 tool_call_id。"""
    from langchain_core.messages import HumanMessage, ToolMessage
    from runtime.ws import _seal_paused_tool_calls, _unanswered_tool_calls

    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="ok")])),
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "thread-partial-tools"}}
    agent.update_state(
        config,
        {
            "messages": [
                HumanMessage(content="读并写"),
                AIMessage(content="", tool_calls=[
                    {"name": "read_file", "args": {"path": "a.txt"}, "id": "c1", "type": "tool_call"},
                    {"name": "write_file", "args": {"path": "b.txt", "content": "x"}, "id": "c2", "type": "tool_call"},
                ]),
                ToolMessage(content="a", name="read_file", tool_call_id="c1"),
            ],
        },
        as_node="tools",
    )

    _seal_paused_tool_calls(agent, "thread-partial-tools")
    msgs = agent.get_state(config).values["messages"]
    assert _unanswered_tool_calls(msgs) == []
    assert any(isinstance(m, ToolMessage) and m.tool_call_id == "c2" and m.status == "error" for m in msgs)


def test_takeover_resume_preserves_plan_versions_delivery_block_and_rejects_scope_expansion(
    isolated_store, monkeypatch, tmp_path
):
    """暂停后接管续跑应恢复独立的 plan_version/scope_version 与必验阻止状态，拒绝扩大原授权，并支持显式重新确认。"""
    from langchain_core.messages import HumanMessage

    thread_id = "thread-p24-takeover"
    source_run_id = "run-p24-paused"
    agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="已按确认后的需求完成收尾。"),
        ])),
        checkpointer=InMemorySaver(),
    )
    agent.update_state(
        {"configurable": {"thread_id": thread_id}},
        {"messages": [HumanMessage(content="实现历史筛选"), AIMessage(content="已完成 s1")]},
    )
    isolated_store.start_run(
        run_id=source_run_id,
        thread_id=thread_id,
        task_name="复杂开发任务",
        trigger="api",
        instruction="实现历史筛选",
    )
    isolated_store.finish_run(source_run_id, status="paused", output="")
    todos = [
        {
            "id": "s1",
            "content": "实现筛选接口",
            "status": "completed",
            "candidate_files": ["app/history.py"],
            "acceptance_items": [{
                "id": "H01",
                "precondition": "含失败记录",
                "action": "筛选失败",
                "expected": "仅返回失败记录",
                "required": True,
            }],
        },
        {
            "id": "s2",
            "content": "验收筛选",
            "status": "skipped",
            "adjusted_by": "user",
            "reason": "暂跳过",
            "acceptance_ids": ["H01"],
        },
    ]
    task_id = isolated_store.record_plan_version(
        run_id=source_run_id,
        thread_id=thread_id,
        title="复杂开发任务",
        plan_version=4,
        scope_version=1,
        actor="user",
        action="skip_step",
        summary="跳过必验步骤",
        todos=todos,
        skipped_required_steps=[{
            "step_id": "s2",
            "content": "验收筛选",
            "acceptance_ids": ["H01"],
            "reason": "暂跳过",
            "plan_version": 4,
            "scope_version": 1,
        }],
        delivery_blocked=True,
        delivery_block_reason="用户跳过了必验步骤：s2（必验项：H01）",
        authorized_scope_version=1,
        authorized_scope={"write_paths": ["app/history.py"], "required_commands": [], "acceptance_targets": []},
    )
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)

    with TestClient(server_mod.app) as client:
        takeover = client.get(f"/runs/{source_run_id}/takeover").json()
        assert takeover["task_id"] == task_id
        assert takeover["plan_version"] == 4
        assert takeover["scope_version"] == 1
        assert takeover["delivery_blocked"] is True
        assert takeover["can_takeover_resume"] is True

        # 1. 传入扩大原授权范围的新计划 -> 被拒绝
        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.resume",
                "source_run_id": source_run_id,
                "thread_id": thread_id,
                "takeover": True,
                "instruction": "顺便改一下别的文件",
                "plan_todos": [{**todos[0], "candidate_files": ["app/history.py", "app/extra.py"]}],
            })
            err_event = ws.receive_json()
            assert err_event["type"] == "run.error"
            assert "不得扩大原授权范围" in err_event["message"]

        # 2. 不带 instruction 的 reconfirm_requirement -> 被拒绝
        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.resume",
                "source_run_id": source_run_id,
                "thread_id": thread_id,
                "takeover": True,
                "reconfirm_requirement": True,
            })
            err_event = ws.receive_json()
            assert err_event["type"] == "run.error"
            assert "明确修改需求" in err_event["message"]

        # 3. 明确修改需求并重新确认 -> 解除阻止、递增 scope_version 并正常续跑
        with client.websocket_connect("/ws") as ws:
            ws.send_json({
                "type": "run.resume",
                "source_run_id": source_run_id,
                "thread_id": thread_id,
                "takeover": True,
                "instruction": "需求变更为仅交付后端接口，H01 改为后续人工验收",
                "reconfirm_requirement": True,
            })
            events = _receive_until(ws, {"run.end", "run.error"})
            assert events[-1]["type"] == "run.end"
            assert events[-1]["delivery_blocked"] is False
            resumed_run_id = events[0]["run_id"]

        resumed_task = isolated_store.get_dev_task_for_run(resumed_run_id)
        assert resumed_task is not None
        assert resumed_task["task_id"] == task_id
        assert resumed_task["delivery_blocked"] is False


def test_p7_1_takeover_includes_recovery_context_and_reauthorize_resume(isolated_store, tmp_path, monkeypatch):
    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="已核实磁盘状态并继续完成。")])),
        checkpointer=InMemorySaver(),
    )
    source = tmp_path / "src"
    copy_root = tmp_path / "copy"
    source.mkdir()
    copy_root.mkdir()
    (source / "a.py").write_text("v=1\n", encoding="utf-8")
    (copy_root / "a.py").write_text("v=2\n", encoding="utf-8")

    thread_id = "thread-p7-reauth"
    source_run_id = "run-p7-reauth"
    ws = str(source.resolve())
    agent.update_state({"configurable": {"thread_id": thread_id}}, {"messages": []})
    isolated_store.start_run(
        run_id=source_run_id, thread_id=thread_id, task_name="恢复测试",
        trigger="api", instruction="修改 a.py", started_at=1.0, workspace=ws,
    )
    isolated_store.finish_run(source_run_id, status="interrupted", error="服务重启")
    todos = [{"id": "s1", "content": "修改 a.py", "status": "in_progress", "candidate_files": ["a.py"], "acceptance_ids": ["H01"]}]
    task_id = isolated_store.record_plan_version(
        run_id=source_run_id, thread_id=thread_id, workspace=ws, title="恢复测试",
        plan_version=1, scope_version=1, actor="model", action="write_todos",
        todos=todos, authorized_scope_version=1,
        authorized_scope={"write_paths": ["a.py"], "required_commands": [], "acceptance_targets": []},
    )
    isolated_store.record_plan_authorization(
        authorization_id="auth-old", task_id=task_id, run_id=source_run_id,
        thread_id=thread_id, workspace=ws, scope_version=1, plan_version=1,
        write_paths=["a.py"], commands=[], acceptance_targets=[], budget={},
        copy_root=str(copy_root.resolve()), source_baseline={"file_hashes": {}},
    )
    isolated_store.revoke_plan_authorization("auth-old", status="revoked", reason="服务重启")
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)

    with TestClient(server_mod.app) as client:
        takeover = client.get(f"/runs/{source_run_id}/takeover").json()
        assert takeover["recovery_context"]["has_dev_task"] is True
        assert takeover["recovery_context"]["can_reauthorize"] is True

        with client.websocket_connect("/ws") as ws_conn:
            ws_conn.send_json({
                "type": "run.resume",
                "source_run_id": source_run_id,
                "thread_id": thread_id,
                "takeover": True,
                "reauthorize_plan": True,
                "instruction": "核对后继续",
            })
            events = _receive_until(ws_conn, {"run.end", "run.error"})
            assert events[-1]["type"] == "run.end"

        latest_auth = isolated_store.get_latest_plan_authorization(task_id, workspace=ws)
        assert latest_auth is not None
        assert latest_auth["authorization_id"] != "auth-old"
        assert latest_auth["status"] == "expired"


def test_revoke_plan_authorization_expired_preserves_dev_task_status(isolated_store, tmp_path):
    """本轮正常结束导致的授权自然过期（expired）不应把已成功的开发任务改写为 paused。"""
    ws = str((tmp_path / "ws-exp").resolve())
    isolated_store.start_run(
        run_id="run-exp", thread_id="thread-exp", task_name="过期保留测试",
        trigger="api", instruction="测试", started_at=1.0, workspace=ws,
    )
    task_id = isolated_store.record_plan_version(
        run_id="run-exp",
        thread_id="thread-exp",
        workspace=ws,
        title="过期保留测试",
        plan_version=1,
        scope_version=1,
        actor="model",
        action="write_todos",
        todos=[],
        authorized_scope_version=1,
        authorized_scope={"write_paths": ["a.py"], "required_commands": [], "acceptance_targets": []},
    )
    isolated_store.record_plan_authorization(
        authorization_id="auth-exp",
        task_id=task_id,
        run_id="run-exp",
        thread_id="thread-exp",
        workspace=ws,
        scope_version=1,
        plan_version=1,
        write_paths=["a.py"],
        commands=[],
        acceptance_targets=[],
        budget={},
        copy_root=str((tmp_path / "copy-exp").resolve()),
        source_baseline={"file_hashes": {}},
    )
    isolated_store.finish_run("run-exp", status="succeeded")
    assert isolated_store.revoke_plan_authorization("auth-exp", status="expired", reason="本轮正常结束") is True
    task = isolated_store.get_dev_task(task_id, workspace=ws)
    assert task is not None
    assert task["status"] == "authorized"


def test_reauthorize_resume_restores_file_digests_baseline(isolated_store, monkeypatch, tmp_path):
    """暂停恢复重新授权时，应从持久化 source_baseline.file_digests 恢复副本基线，不得把基线文件误判为未登记变更。"""
    import hashlib
    from agent.change_tracking import reconcile_copy

    source = tmp_path / "source"
    source.mkdir()
    a_py = source / "a.py"
    a_py.write_text("print('ok')\n", encoding="utf-8")
    digest_a = hashlib.sha256(a_py.read_bytes()).hexdigest()

    copy_root = tmp_path / "copy"
    copy_root.mkdir()
    (copy_root / "a.py").write_text("print('ok')\n", encoding="utf-8")

    captured_baselines = []
    agent = build_agent(
        model=FakeModel(messages=iter([AIMessage(content="已核对基线并继续完成。")])),
        checkpointer=InMemorySaver(),
    )
    orig_stream = agent.stream

    def _capturing_stream(*args, **kwargs):
        ctx = kwargs.get("context")
        if ctx is not None and getattr(ctx, "isolated_copy", None) is not None:
            captured_baselines.append(dict(ctx.isolated_copy.copied_files))
        yield from orig_stream(*args, **kwargs)

    monkeypatch.setattr(agent, "stream", _capturing_stream)
    thread_id = "thread-p7-digests"
    source_run_id = "run-p7-digests"
    ws = str(source.resolve())
    agent.update_state({"configurable": {"thread_id": thread_id}}, {"messages": []})
    isolated_store.start_run(
        run_id=source_run_id, thread_id=thread_id, task_name="基线恢复测试",
        trigger="api", instruction="修改 a.py", started_at=1.0, workspace=ws,
    )
    isolated_store.finish_run(source_run_id, status="paused", error="暂停")
    todos = [{"id": "s1", "content": "修改 a.py", "status": "in_progress", "candidate_files": ["a.py"], "acceptance_ids": ["H01"]}]
    task_id = isolated_store.record_plan_version(
        run_id=source_run_id, thread_id=thread_id, workspace=ws, title="基线恢复测试",
        plan_version=1, scope_version=1, actor="model", action="write_todos",
        todos=todos, authorized_scope_version=1,
        authorized_scope={"write_paths": ["a.py"], "required_commands": [], "acceptance_targets": []},
    )
    isolated_store.record_plan_authorization(
        authorization_id="auth-old-digests", task_id=task_id, run_id=source_run_id,
        thread_id=thread_id, workspace=ws, scope_version=1, plan_version=1,
        write_paths=["a.py"], commands=[], acceptance_targets=[], budget={},
        copy_root=str(copy_root.resolve()), source_baseline={"file_digests": {"a.py": digest_a}},
    )
    isolated_store.revoke_plan_authorization("auth-old-digests", status="revoked", reason="暂停")
    monkeypatch.setattr(server_mod, "get_agent", lambda: agent)

    with TestClient(server_mod.app) as client:
        with client.websocket_connect("/ws") as ws_conn:
            ws_conn.send_json({
                "type": "run.resume",
                "source_run_id": source_run_id,
                "thread_id": thread_id,
                "takeover": True,
                "reauthorize_plan": True,
                "instruction": "继续修改 a.py",
            })
            events = _receive_until(ws_conn, {"run.end", "run.error"})
            assert events[-1]["type"] == "run.end"

    assert captured_baselines == [{"a.py": digest_a}]
    audit = reconcile_copy(
        root=copy_root,
        baseline=captured_baselines[0],
        allowed_paths={"a.py"},
        store=isolated_store,
        task_id=task_id,
    )
    assert audit["unknown"] == []


def test_baseline_warnings_check_isolated_copy_root_before_source(isolated_store, tmp_path, monkeypatch):
    """隔离副本内已写入但尚未同步回原目录的文件，接管校验时不得误报“已被删除”。"""
    from agent.tools import edits as edits_mod

    source = tmp_path / "src"
    copy_root = tmp_path / "copy"
    source.mkdir()
    copy_root.mkdir()
    (copy_root / "static").mkdir()
    (copy_root / "static" / "app.js").write_text("console.log(2);\n", encoding="utf-8")

    ws = str(source.resolve())
    run_id = "run-copy-baseline"
    thread_id = "thread-copy-baseline"
    isolated_store.start_run(
        run_id=run_id, thread_id=thread_id, task_name="基线核对",
        trigger="api", instruction="写 app.js", started_at=1.0, workspace=ws,
    )
    task_id = isolated_store.record_plan_version(
        run_id=run_id, thread_id=thread_id, workspace=ws, title="基线核对",
        plan_version=1, scope_version=1, actor="model", action="write_todos",
        todos=[], authorized_scope_version=1,
        authorized_scope={"write_paths": ["static/app.js"], "required_commands": [], "acceptance_targets": []},
    )
    isolated_store.record_plan_authorization(
        authorization_id="auth-copy-base", task_id=task_id, run_id=run_id,
        thread_id=thread_id, workspace=ws, scope_version=1, plan_version=1,
        write_paths=["static/app.js"], commands=[], acceptance_targets=[], budget={},
        copy_root=str(copy_root.resolve()), source_baseline={"file_digests": {}},
    )
    isolated_store.record_approval(
        run_id, "call-1", "edit_file", "workspace_write", "approved", 2.0,
    )
    isolated_store.record_approved_tool_result(
        run_id, "call-1", status="succeeded", backup_ids=["bak-1"],
    )
    monkeypatch.setattr(
        edits_mod, "_load_backup",
        lambda bid, **_kwargs: ({"path": "static/app.js", "after": "console.log(2);\n"}, None),
    )

    warnings = isolated_store.get_run_baseline_warnings(run_id, workspace=ws)
    assert warnings == []

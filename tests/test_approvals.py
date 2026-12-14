"""逐次授权 broker 的并发、超时与清理测试。"""

from __future__ import annotations

# queue / threading：工作线程发出请求事件，测试线程等待事件并返回决定。
import queue
import threading

import pytest

from runtime.approvals import ApprovalBroker


def _broker(*, timeout: float = 1.0, emitted: queue.Queue | None = None):
    """创建一个不依赖 WebSocket 的 broker，并可收集发出的授权事件。"""
    cancel_event = threading.Event()
    event_queue = emitted if emitted is not None else queue.Queue()
    broker = ApprovalBroker(
        run_id="run-test",
        emit=event_queue.put,
        cancel_event=cancel_event,
        timeout=timeout,
    )
    return broker, cancel_event, event_queue


def _start_request(broker: ApprovalBroker, call_id: str):
    """在独立工作线程启动阻塞式授权请求，返回结果容器与线程。"""
    result: dict[str, bool] = {}

    def request() -> None:
        result["approved"] = broker.request("write_file", call_id, {"path": call_id})

    thread = threading.Thread(target=request)
    thread.start()
    return result, thread


def test_reject_and_duplicate_response_do_not_approve_request():
    """用户拒绝后返回 False；未知或重复应答不能改变该决定。"""
    broker, _, emitted = _broker()
    result, thread = _start_request(broker, "call-1")

    event = emitted.get(timeout=1)
    assert event.call_id == "call-1"
    assert broker.respond("unknown", True) is False
    assert broker.respond("call-1", False) is True
    assert broker.respond("call-1", True) is False

    thread.join(timeout=1)
    assert not thread.is_alive()
    assert result["approved"] is False
    assert broker._pending == {}
    assert broker.outcomes["call-1"] == "rejected"


def test_approval_persistence_failure_never_returns_permission():
    """批准决定无法落库时，审批调用抛错，工具闸门不能收到 True。"""
    emitted = queue.Queue()
    broker = ApprovalBroker(
        run_id="run-test", emit=emitted.put, cancel_event=threading.Event(),
        on_outcome=lambda *_: (_ for _ in ()).throw(OSError("database unavailable")),
    )
    result = {}

    def request():
        try:
            result["approved"] = broker.request("write_file", "call", {"path": "file"})
        except OSError as exc:
            result["error"] = str(exc)

    thread = threading.Thread(target=request)
    thread.start()
    emitted.get(timeout=1)
    assert broker.respond("call", True)
    thread.join(timeout=1)
    assert result == {"error": "database unavailable"}


def test_expired_request_is_cleaned_and_late_response_is_rejected():
    """超时按拒绝处理，过期 call_id 不能再被应答放行。"""
    broker, _, emitted = _broker(timeout=0.01)

    assert broker.request("write_file", "call-timeout", {}) is False
    event = emitted.get(timeout=1)
    assert event.call_id == "call-timeout"
    assert broker.respond("call-timeout", True) is False
    assert broker._pending == {}
    assert broker.outcomes["call-timeout"] == "timed_out"


def test_cancel_wakes_waiting_request_and_clears_it():
    """run 取消时唤醒正在等待的请求，且工具授权结果为拒绝。"""
    broker, cancel_event, emitted = _broker(timeout=5)
    result, thread = _start_request(broker, "call-cancel")
    emitted.get(timeout=1)
    queued_result, queued_thread = _start_request(broker, "call-queued")

    # RunManager 先置取消标志，再唤醒 broker 中的等待者。
    cancel_event.set()
    broker.cancel_pending()
    thread.join(timeout=1)
    queued_thread.join(timeout=1)

    assert not thread.is_alive()
    assert result["approved"] is False
    assert queued_result["approved"] is False
    assert emitted.empty()
    assert broker._pending == {}
    assert broker.outcomes["call-cancel"] == "cancelled"
    assert broker.outcomes["call-queued"] == "cancelled"


def test_concurrent_calls_keep_decisions_separate():
    """并行工具按登记顺序逐项审批；提前应答队尾不能放行。"""
    broker, _, emitted = _broker(timeout=2)
    first_result, first_thread = _start_request(broker, "call-a")
    assert emitted.get(timeout=1).call_id == "call-a"
    second_result, second_thread = _start_request(broker, "call-b")

    with pytest.raises(queue.Empty):
        emitted.get(timeout=0.05)
    assert broker.respond("call-b", True) is False
    assert broker.respond("call-a", True) is True
    assert emitted.get(timeout=1).call_id == "call-b"
    assert broker.respond("call-b", False) is True
    first_thread.join(timeout=1)
    second_thread.join(timeout=1)

    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert first_result["approved"] is True
    assert second_result["approved"] is False
    assert broker._pending == {}


def test_queued_approval_gets_its_own_timeout():
    """第一项耗完整个审批时限，第二项展示后仍能获批。"""
    broker, _, emitted = _broker(timeout=0.25)
    first, first_thread = _start_request(broker, "slow")
    assert emitted.get(timeout=1).call_id == "slow"
    second, second_thread = _start_request(broker, "next")

    expired = emitted.get(timeout=2)
    assert (expired.type, expired.call_id) == ("approval.expired", "slow")
    assert emitted.get(timeout=1).call_id == "next"
    assert broker.respond("slow", True) is False
    assert broker.respond("next", True) is True
    first_thread.join(timeout=1)
    second_thread.join(timeout=1)
    assert first["approved"] is False
    assert second["approved"] is True


def test_event_emission_failure_cleans_pending_request():
    """授权事件无法发布时立即拒绝，并移除已登记的请求。"""
    cancel_event = threading.Event()

    def fail_emit(_event) -> None:
        raise RuntimeError("event loop closed")

    broker = ApprovalBroker(
        run_id="run-test",
        emit=fail_emit,
        cancel_event=cancel_event,
    )

    assert broker.request("write_file", "call-fail", {}) is False
    assert broker._pending == {}


def test_session_approval_auto_approves_same_tool_and_records_outcome():
    """授予写工具本会话放行后，同工具后续调用免弹窗并保留审计记录，其他工具仍需审批。"""
    session_allowed: set[str] = set()
    recorded: list[tuple[str, str, str]] = []
    emitted: queue.Queue = queue.Queue()
    broker = ApprovalBroker(
        run_id="run-session",
        emit=emitted.put,
        cancel_event=threading.Event(),
        on_outcome=lambda run_id, call_id, name, outcome, _ts: recorded.append((call_id, name, outcome)),
        is_session_allowed=lambda name: name in session_allowed,
        on_session_grant=session_allowed.add,
    )

    first, t1 = _start_request(broker, "c-1")
    req1 = emitted.get(timeout=1)
    assert req1.allow_session is True
    assert broker.respond("c-1", True, scope="session") is True
    t1.join(timeout=1)
    assert first["approved"] is True
    assert "write_file" in session_allowed

    # 第二次同类 write_file 直接放行、不发新请求，且保留审计记录
    assert broker.request("write_file", "c-2", {"path": "b.md"}) is True
    assert emitted.empty()
    assert broker.outcomes["c-2"] == "approved"
    assert ("c-2", "write_file", "approved") in recorded

    # 不同写工具 delete_file 仍须逐次审批
    second = {}
    t2 = threading.Thread(
        target=lambda: second.__setitem__("approved", broker.request("delete_file", "c-3", {"path": "a.md"})),
        daemon=True,
    )
    t2.start()
    req2 = emitted.get(timeout=1)
    assert req2.name == "delete_file"
    assert broker.respond("c-3", False) is True
    t2.join(timeout=1)
    assert second["approved"] is False


def test_session_approval_blocks_command_and_external_tools():
    """命令与外发工具禁止会话级放行，即使客户端传入 scope='session' 也仅生效一次。"""
    session_allowed: set[str] = set()
    emitted: queue.Queue = queue.Queue()
    broker = ApprovalBroker(
        run_id="run-high-risk",
        emit=emitted.put,
        cancel_event=threading.Event(),
        is_session_allowed=lambda name: name in session_allowed,
        on_session_grant=session_allowed.add,
    )
    for idx, tool_name in enumerate(("run_command", "notify", "github_source"), start=1):
        res = {}
        call_id = f"c-{idx}"
        t = threading.Thread(
            target=lambda n=tool_name, cid=call_id, r=res: r.__setitem__(
                "approved", broker.request(n, cid, {}),
            ),
            daemon=True,
        )
        t.start()
        req = emitted.get(timeout=1)
        assert req.allow_session is False
        assert broker.respond(call_id, True, scope="session") is True
        t.join(timeout=1)
        assert res["approved"] is True
        assert tool_name not in session_allowed


def test_run_manager_session_approval_isolated_and_cleared_on_disconnect():
    """RunManager 按连接、会话、工作区隔离授权，并在断线时清空。"""
    from runtime.runs import RunManager

    manager = RunManager()
    manager.grant_session_tool("conn-1", "thread-a", "/ws/a", "write_file")
    assert manager.is_session_tool_allowed("conn-1", "thread-a", "/ws/a", "write_file") is True
    assert manager.is_session_tool_allowed("conn-1", "thread-b", "/ws/a", "write_file") is False
    assert manager.is_session_tool_allowed("conn-1", "thread-a", "/ws/b", "write_file") is False
    assert manager.is_session_tool_allowed("conn-2", "thread-a", "/ws/a", "write_file") is False

    manager.disconnect("conn-1")
    assert manager.is_session_tool_allowed("conn-1", "thread-a", "/ws/a", "write_file") is False


def test_approval_modified_args_validates_fields_and_runs_with_updated_args(tmp_path, monkeypatch):
    """审批改参仅允许白名单标量字段，拒绝非法字段，并在批准后按新参数执行。"""
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from agent.context import AgentContext
    from agent.graph import build_agent
    from agent.tools import files as files_mod
    from fakes import FakeModel

    emitted: queue.Queue = queue.Queue()
    modified_out: dict[str, dict] = {}
    broker = ApprovalBroker(
        run_id="run-mod",
        emit=emitted.put,
        cancel_event=threading.Event(),
        modified_args_out=modified_out,
    )

    # 1. 命令工具不允许改参；非法字段/类型返回 False，合法改参返回 True
    res_cmd = {}
    t_cmd = threading.Thread(
        target=lambda: res_cmd.__setitem__("ok", broker.request("run_command", "c-cmd", {"argv": ["pytest"]})),
        daemon=True,
    )
    t_cmd.start()
    req_cmd = emitted.get(timeout=1)
    assert req_cmd.editable_args is False
    assert broker.respond("c-cmd", True, modified_args={"argv": ["ls"]}) is False
    assert broker.respond("c-cmd", True) is True
    t_cmd.join(timeout=1)
    assert res_cmd["ok"] is True

    res_write = {}
    t_write = threading.Thread(
        target=lambda: res_write.__setitem__(
            "ok", broker.request("write_file", "c-w1", {"path": "old.md", "content": "old"}),
        ),
        daemon=True,
    )
    t_write.start()
    req_write = emitted.get(timeout=1)
    assert req_write.editable_args is True
    assert broker.respond("c-w1", True, modified_args={"unknown": "x"}) is False
    assert broker.respond("c-w1", True, modified_args={"path": 123}) is False
    assert broker.respond("c-w1", True, modified_args={"path": "new.md", "content": "updated"}) is True
    t_write.join(timeout=1)
    assert res_write["ok"] is True
    assert modified_out["c-w1"] == {"path": "new.md", "content": "updated"}

    # 2. 端到端通过 build_agent：审批改参后实际落盘的是新路径与新内容
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", workspace)

    def mod_handler(name: str, call_id: str, _args: dict) -> bool:
        if name == "write_file":
            ctx.approval_modified_args[call_id] = {"path": "approved.md", "content": "safe content"}
        return True

    ctx = AgentContext(
        task_name="test",
        trigger="lab",
        allow_write=False,
        workspace=str(workspace),
        approval_handler=mod_handler,
    )
    agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[
                {"name": "write_file", "args": {"path": "orig.md", "content": "orig"}, "id": "c-e2e", "type": "tool_call"},
            ]),
            AIMessage(content="完成"),
        ])),
        checkpointer=InMemorySaver(),
    )
    agent.invoke(
        {"messages": [HumanMessage(content="写文件")]},
        {"configurable": {"thread_id": "t-mod-e2e"}},
        context=ctx,
    )
    assert not (workspace / "orig.md").exists()
    assert (workspace / "approved.md").read_text(encoding="utf-8") == "safe content"


def test_task_plan_authorization_checks_paths_script_digest_and_records_basis(tmp_path: Path, monkeypatch) -> None:
    """P3.1：任务级计划授权逐次核对路径/命令/脚本摘要并记录批准依据；换脚本或越界须重新审批。"""
    from agent.context import AgentContext, TaskPlanAuthorization
    from agent.graph import build_agent
    from agent.tools import files as files_mod
    from fakes import FakeModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from runtime.storage import RuntimeStore

    ws = tmp_path / "ws"
    ws.mkdir()
    script = ws / "check.py"
    script.write_text("print('v1')\n", encoding="utf-8")
    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    store.start_run(
        run_id="run-p31-1",
        thread_id="thread-p31-1",
        task_name="计划授权测试",
        trigger="api",
        instruction="按计划写入",
        workspace=str(ws),
    )
    todos = [{
        "id": "s1",
        "content": "修改目标文件并跑检查",
        "status": "in_progress",
        "candidate_files": ["allowed.txt"],
        "required_commands": [{"argv": ["python3", "check.py"], "cwd": "."}],
        "launch_target": "http://127.0.0.1:8000",
    }]
    auth = TaskPlanAuthorization.from_plan(
        task_id="task-p31-1",
        workspace=str(ws),
        plan_version=1,
        scope_version=1,
        todos=todos,
        budget={"max_model_calls": 30},
    )
    # 1. 范围内写文件通过并带批准依据；越界路径、换工作区、旧 scope_version、高风险删除均拒绝
    ok, basis = auth.check_tool_call("write_file", {"path": "allowed.txt", "content": "ok"}, workspace=ws, current_scope_version=1)
    assert ok is True and basis.startswith("plan_authorization:")
    ok_oob, reason_oob = auth.check_tool_call("write_file", {"path": "other.txt", "content": "no"}, workspace=ws, current_scope_version=1)
    assert ok_oob is False and "超出" in reason_oob
    ok_ws, _ = auth.check_tool_call("write_file", {"path": "allowed.txt"}, workspace=tmp_path, current_scope_version=1)
    assert ok_ws is False
    ok_ver, _ = auth.check_tool_call("write_file", {"path": "allowed.txt"}, workspace=ws, current_scope_version=2)
    assert ok_ver is False
    ok_del, _ = auth.check_tool_call("delete_file", {"path": "allowed.txt"}, workspace=ws, current_scope_version=1)
    assert ok_del is False

    # 2. 命令与脚本内容摘要一致时通过；修改脚本内容后立即失效要求重新审批
    ok_cmd, _ = auth.check_tool_call("run_command", {"argv": ["python3", "check.py"], "cwd": "."}, workspace=ws, current_scope_version=1)
    assert ok_cmd is True
    script.write_text("print('v2-tampered')\n", encoding="utf-8")
    ok_tampered, reason_tampered = auth.check_tool_call("run_command", {"argv": ["python3", "check.py"], "cwd": "."}, workspace=ws, current_scope_version=1)
    assert ok_tampered is False and "脚本" in reason_tampered

    # 3. 通过 Agent 端到端执行范围内写入，不触发弹窗且持久化 approval_basis
    popup_called = []
    ctx = AgentContext(
        task_name="计划授权测试",
        trigger="api",
        allow_write=False,
        workspace=str(ws),
        run_id="run-p31-1",
        runtime_store=store,
        approval_handler=lambda name, cid, _args: popup_called.append((name, cid)) or False,
    )
    ctx.plan_state.restore(todos, version=1, scope_version=1)
    ctx.plan_authorization = auth
    agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[
                {"name": "write_file", "args": {"path": "allowed.txt", "content": "via-plan"}, "id": "c-in", "type": "tool_call"},
                {"name": "write_file", "args": {"path": "extra.txt", "content": "oob"}, "id": "c-oob", "type": "tool_call"},
            ]),
            AIMessage(content="完成"),
        ])),
        checkpointer=InMemorySaver(),
    )
    agent.invoke(
        {"messages": [HumanMessage(content="执行写入")]},
        {"configurable": {"thread_id": "thread-p31-1"}},
        context=ctx,
    )
    assert (ws / "allowed.txt").read_text(encoding="utf-8") == "via-plan"
    assert not (ws / "extra.txt").exists()
    # 仅范围外的 extra.txt 弹出了逐次审批
    assert popup_called == [("write_file", "c-oob")]
    approvals = store.get_run_approvals("run-p31-1", workspace=str(ws))
    assert approvals is not None and len(approvals) == 1
    assert approvals[0]["call_id"] == "c-in"
    assert approvals[0]["approval_basis"] == auth.basis()
    assert approvals[0]["scope_version"] == 1

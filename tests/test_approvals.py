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


def test_p33_high_risk_ops_and_critical_config_never_auto_approved_by_plan(tmp_path: Path, monkeypatch) -> None:
    """P3.3：安装依赖、删除文件、关键配置变更及 Git 写入必须保持单独逐次审批，不得被计划授权自动放行。"""
    from agent.context import AgentContext, TaskPlanAuthorization
    from agent.graph import build_agent
    from agent.tools import files as files_mod
    from agent.tools.risk import is_critical_config_path, supports_session_approval
    from fakes import FakeModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (ws / ".env.example").write_text("FOO=bar\n", encoding="utf-8")
    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())

    # 1. 风险表：高风险删除、安装依赖、能力配置与 Git 写入均禁止会话级放行
    for tool_name in (
        "install_python_dependency",
        "delete_file",
        "delete_directory",
        "install_skill",
        "configure_mcp_server",
        "git_stage",
        "git_commit",
        "git_branch",
    ):
        assert supports_session_approval(tool_name) is False

    # 2. 关键配置路径识别：依赖/锁文件/环境密钥/工作区规则/CI/部署均判定为关键配置，普通源码与示例模板不误判
    for crit in (
        "pyproject.toml",
        "package.json",
        "package-lock.json",
        "uv.lock",
        "requirements.txt",
        "requirements-dev.txt",
        "Cargo.toml",
        "Cargo.lock",
        ".env",
        ".env.local",
        ".axu/rules.json",
        ".github/workflows/ci.yml",
        "desktop/src-tauri/tauri.conf.json",
    ):
        assert is_critical_config_path(crit) is True, crit
    for normal in ("app.py", "src/service.py", "tests/test_app.py", ".env.example", "docs/README.md"):
        assert is_critical_config_path(normal) is False, normal

    # 3. 即使计划候选写路径显式包含关键配置文件，TaskPlanAuthorization 仍禁止自动放行
    todos = [{
        "id": "s1",
        "content": "修改代码与配置",
        "status": "in_progress",
        "candidate_files": ["app.py", "pyproject.toml", "package.json", ".axu/rules.json", ".env.example"],
    }]
    auth = TaskPlanAuthorization.from_plan(
        task_id="task-p33-risk",
        workspace=str(ws),
        plan_version=1,
        scope_version=1,
        todos=todos,
        budget={"max_model_calls": 30},
    )
    assert auth.check_tool_call("write_file", {"path": "app.py"}, workspace=ws, current_scope_version=1)[0] is True
    assert auth.check_tool_call("write_file", {"path": ".env.example"}, workspace=ws, current_scope_version=1)[0] is True

    for crit_path in ("pyproject.toml", "package.json", ".axu/rules.json"):
        ok, reason = auth.check_tool_call("write_file", {"path": crit_path}, workspace=ws, current_scope_version=1)
        assert ok is False and "关键配置" in reason
    ok_batch, reason_batch = auth.check_tool_call(
        "edit_files",
        {"edits": [{"path": "app.py"}, {"path": "pyproject.toml"}]},
        workspace=ws,
        current_scope_version=1,
    )
    assert ok_batch is False and "关键配置" in reason_batch

    for tool_name, tool_args, keyword in (
        ("install_python_dependency", {"package": "pytest", "version": "8.0.0"}, "安装依赖"),
        ("delete_file", {"path": "app.py"}, "删除"),
        ("delete_directory", {"path": "sub"}, "删除"),
        ("git_stage", {"paths": ["app.py"]}, "Git"),
        ("git_commit", {"message": "feat: x"}, "Git"),
        ("git_branch", {"action": "create", "name": "feat/x"}, "Git"),
        ("configure_mcp_server", {"name": "x"}, "关键配置"),
        ("install_skill", {"name": "x"}, "关键配置"),
    ):
        ok, reason = auth.check_tool_call(tool_name, tool_args, workspace=ws, current_scope_version=1)
        assert ok is False and keyword in reason

    # 4. 端到端通过 Agent：正常计划内写入自动通过，关键配置/删除/安装依赖/Git 写入必须触发逐次审批弹窗
    popup_calls: list[tuple[str, str]] = []
    ctx = AgentContext(
        task_name="p33-approval-gate",
        trigger="api",
        allow_write=False,
        workspace=str(ws),
        approval_handler=lambda name, cid, _args: popup_calls.append((name, cid)) or False,
    )
    ctx.plan_state.restore(todos, version=1, scope_version=1)
    ctx.plan_authorization = auth

    agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[
                {"name": "write_file", "args": {"path": "app.py", "content": "x = 2\n"}, "id": "c-ok", "type": "tool_call"},
                {"name": "write_file", "args": {"path": "pyproject.toml", "content": "hacked"}, "id": "c-cfg", "type": "tool_call"},
                {"name": "delete_file", "args": {"path": "app.py"}, "id": "c-del", "type": "tool_call"},
                {"name": "git_stage", "args": {"paths": ["app.py"]}, "id": "c-git", "type": "tool_call"},
            ]),
            AIMessage(content="完成"),
        ])),
        checkpointer=InMemorySaver(),
    )
    agent.invoke(
        {"messages": [HumanMessage(content="执行修改")]},
        {"configurable": {"thread_id": "t-p33-gate"}},
        context=ctx,
    )
    assert (ws / "app.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (ws / "pyproject.toml").read_text(encoding="utf-8") == '[project]\nname = "demo"\n'
    assert len(popup_calls) == 3
    assert set(popup_calls) == {
        ("write_file", "c-cfg"),
        ("delete_file", "c-del"),
        ("git_stage", "c-git"),
    }


def test_p34_revoke_timeout_diff_and_anti_inheritance(tmp_path, monkeypatch) -> None:
    """P3.4：撤销/超时/拒绝后禁止后续写入并停止进程；权限差异可计算；旧连接/切工作区/重复答复不得继承授权。"""
    from pathlib import Path
    from agent.context import AgentContext, TaskPlanAuthorization
    from agent.graph import build_agent
    from agent.tools import files as files_mod
    from fakes import FakeModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver
    from runtime.runs import RunHandle, RunManager
    from runtime.storage import RuntimeStore

    ws = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws.mkdir()
    ws_b.mkdir()
    (ws / "a.py").write_text("a = 1\n", encoding="utf-8")
    monkeypatch.setattr(files_mod, "SANDBOX", ws.resolve())

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    store.start_run(
        run_id="run-p34",
        thread_id="thread-p34",
        task_name="p34-test",
        trigger="api",
        instruction="测试撤销与防继承",
        workspace=str(ws),
    )

    todos_v1 = [{
        "id": "s1",
        "content": "修改 a.py 并测试",
        "status": "pending",
        "candidate_files": ["a.py"],
        "required_commands": [{"argv": ["pytest", "-q"], "cwd": "."}],
        "launch_target": "http://127.0.0.1:8000",
    }]
    aborted = []
    pause_ev = threading.Event()
    ctx = AgentContext(
        task_name="p34-test",
        trigger="api",
        allow_write=False,
        workspace=str(ws),
        run_id="run-p34",
        thread_id="thread-p34",
        runtime_store=store,
        pause_event=pause_ev,
    )
    ctx.register_abort(lambda: aborted.append("stopped"))
    ctx.plan_state.restore(todos_v1, version=1, scope_version=1)

    manager = RunManager()
    handle = RunHandle(
        run_id="run-p34",
        owner="conn-1",
        thread_id="thread-p34",
        instruction="测试撤销",
        task_name="p34-test",
        pause_event=pause_ev,
        ctx=ctx,
    )
    manager._runs["run-p34"] = handle

    try:
        # 1. 旧连接/其他连接不能批准
        ok_other, _ = manager.approve_plan("run-p34", "conn-old", scope_version=1)
        assert ok_other is False

        # 2. 合法连接批准成功；重复批准同一 scope_version 被拒绝
        ok_app, err_app = manager.approve_plan("run-p34", "conn-1", scope_version=1)
        assert ok_app is True, err_app
        assert ctx.plan_authorization is not None
        auth_id = ctx.plan_authorization.authorization_id
        ok_dup, dup_msg = manager.approve_plan("run-p34", "conn-1", scope_version=1)
        assert ok_dup is False and "重复批准" in dup_msg

        # 3. 切换工作区不能继承授权
        ok_ws, _ = ctx.plan_authorization.check_tool_call(
            "write_file", {"path": "a.py"}, workspace=ws_b, current_scope_version=1,
        )
        assert ok_ws is False

        # 4. 权限差异：变更计划移除命令后，permission_preview 展示差异
        ctx.plan_state.restore(
            [{
                "id": "s1",
                "content": "仅修改 a.py",
                "status": "pending",
                "candidate_files": ["a.py"],
                "required_commands": [],
                "launch_target": "",
            }],
            version=2,
            scope_version=2,
            authorized_scope=ctx.plan_authorization.scope_dict(),
            authorized_scope_version=1,
        )
        diff = ctx.plan_permission_preview()["permission_diff"]
        assert diff["has_diff"] is True
        assert diff["base_scope_version"] == 1
        assert len(diff["removed_commands"]) == 1
        assert diff["removed_targets"] == ["http://127.0.0.1:8000"]

        # 5. 旧连接不能撤销；合法连接撤销后停止进程、置位暂停、落库撤销记录；重复撤销被拒绝
        ok_rev_other, _ = manager.revoke_plan("run-p34", "conn-old", reason="越权撤销")
        assert ok_rev_other is False
        ok_rev, err_rev = manager.revoke_plan("run-p34", "conn-1", reason="用户主动撤销")
        assert ok_rev is True, err_rev
        assert ctx.plan_authorization.revoked is True
        assert pause_ev.is_set()
        assert aborted == ["stopped"]
        assert "用户主动撤销" in ctx.write_blocked_reason
        saved = store.get_plan_authorization(auth_id)
        assert saved is not None and saved["status"] == "revoked"
        assert saved["revoke_reason"] == "用户主动撤销"
        ok_rev_dup, _ = manager.revoke_plan("run-p34", "conn-1", reason="重复撤销")
        assert ok_rev_dup is False

        # 6. 撤销后禁止后续写入（即使原本在范围内）
        ctx.pause_event = None
        agent = build_agent(
            model=FakeModel(messages=iter([
                AIMessage(content="", tool_calls=[
                    {"name": "write_file", "args": {"path": "a.py", "content": "should-not-write"}, "id": "c-after-rev", "type": "tool_call"},
                ]),
                AIMessage(content="已停止"),
            ])),
            checkpointer=InMemorySaver(),
        )
        agent.invoke(
            {"messages": [HumanMessage(content="继续写")]},
            {"configurable": {"thread_id": "thread-p34"}},
            context=ctx,
        )
        assert (ws / "a.py").read_text(encoding="utf-8") == "a = 1\n"
        if ctx.isolated_copy is not None:
            assert (Path(ctx.isolated_copy.copy_root) / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    finally:
        if ctx.isolated_copy is not None:
            from agent.isolated_copy import cleanup_isolated_workspace_copy

            cleanup_isolated_workspace_copy(ctx.isolated_copy)

    # 7. 审批超时（ApprovalBroker）：自动撤销计划授权、禁止后续写入、停止进程并落库 expired
    auth2 = TaskPlanAuthorization.from_plan(
        task_id="task-p34-to",
        workspace=str(ws),
        plan_version=1,
        scope_version=1,
        todos=todos_v1,
        budget={},
    )
    store.record_plan_authorization(
        authorization_id=auth2.authorization_id,
        task_id=auth2.task_id,
        run_id="run-p34",
        thread_id="thread-p34",
        workspace=str(ws),
        scope_version=1,
        plan_version=1,
        write_paths=["a.py"],
        commands=[],
        acceptance_targets=[],
        budget={},
    )
    emitted: queue.Queue = queue.Queue()
    aborted2 = []
    pause2 = threading.Event()
    ctx2 = AgentContext(
        task_name="p34-timeout",
        trigger="api",
        allow_write=False,
        workspace=str(ws),
        run_id="run-p34",
        runtime_store=store,
        pause_event=pause2,
    )
    ctx2.register_abort(lambda: aborted2.append("stopped"))
    broker = ApprovalBroker(
        run_id="run-p34",
        emit=emitted.put,
        cancel_event=threading.Event(),
        pause_event=pause2,
        timeout=0.02,
        outcomes=ctx2.approval_results,
    )
    ctx2.approval_handler = broker.request
    ctx2.plan_state.restore(todos_v1, version=1, scope_version=1)
    ctx2.plan_authorization = auth2

    agent2 = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[
                {"name": "write_file", "args": {"path": "oob.py", "content": "x"}, "id": "c-to", "type": "tool_call"},
            ]),
            AIMessage(content="", tool_calls=[
                {"name": "write_file", "args": {"path": "a.py", "content": "blocked-after-to"}, "id": "c-after-to", "type": "tool_call"},
            ]),
            AIMessage(content="结束"),
        ])),
        checkpointer=InMemorySaver(),
    )
    from agent.context import TaskPausedError

    with pytest.raises(TaskPausedError):
        agent2.invoke(
            {"messages": [HumanMessage(content="触发超时")]},
            {"configurable": {"thread_id": "thread-p34-to"}},
            context=ctx2,
        )
    assert auth2.revoked is True
    assert pause2.is_set()
    assert aborted2 == ["stopped"]
    assert "超时" in ctx2.write_blocked_reason
    assert (ws / "a.py").read_text(encoding="utf-8") == "a = 1\n"
    saved2 = store.get_plan_authorization(auth2.authorization_id)
    assert saved2 is not None and saved2["status"] == "expired"


def test_fetch_web_page_session_approval_is_scoped_to_public_origin():
    """M3：fetch_web_page 仅按公开 http(s) origin 授予会话级放行，跨域/回环/其他外读工具不放行。"""
    from agent.tools.risk import session_approval_key

    assert session_approval_key("fetch_web_page", {"url": "https://docs.python.org/3/library/pathlib.html"}) == "fetch_web_page:https://docs.python.org"
    assert session_approval_key("fetch_web_page", {"url": "https://docs.python.org:443/3/index.html"}) == "fetch_web_page:https://docs.python.org"
    assert session_approval_key("fetch_web_page", {"url": "http://127.0.0.1:8000/secret"}) is None
    assert session_approval_key("fetch_web_page", {"url": "http://localhost/admin"}) is None
    assert session_approval_key("fetch_web_page", {"url": "file:///etc/passwd"}) is None
    assert session_approval_key("web_search", {"query": "test"}) is None

    granted: set[str] = set()
    emitted: queue.Queue = queue.Queue()
    broker = ApprovalBroker(
        run_id="run-web-scope",
        emit=emitted.put,
        cancel_event=threading.Event(),
        is_session_allowed=lambda key: key in granted,
        on_session_grant=granted.add,
    )

    # 1. 首次访问 docs.python.org：开放同域名授权，用户选 session
    res1 = {}
    t1 = threading.Thread(
        target=lambda: res1.__setitem__(
            "ok", broker.request("fetch_web_page", "w1", {"url": "https://docs.python.org/3/a.html"}),
        ),
        daemon=True,
    )
    t1.start()
    req1 = emitted.get(timeout=1)
    assert req1.allow_session is True
    assert broker.respond("w1", True, scope="session") is True
    t1.join(timeout=1)
    assert res1["ok"] is True

    # 2. 同域名第二次访问 -> 自动放行，不再弹 ApprovalRequest
    assert broker.request("fetch_web_page", "w2", {"url": "https://docs.python.org/3/b.html"}) is True
    assert emitted.empty()

    # 3. 跨域名访问 example.org -> 必须重新弹窗审批
    res3 = {}
    t3 = threading.Thread(
        target=lambda: res3.__setitem__(
            "ok", broker.request("fetch_web_page", "w3", {"url": "https://example.org/page"}),
        ),
        daemon=True,
    )
    t3.start()
    req3 = emitted.get(timeout=1)
    assert req3.call_id == "w3" and req3.allow_session is True
    assert broker.respond("w3", False) is True
    t3.join(timeout=1)
    assert res3["ok"] is False

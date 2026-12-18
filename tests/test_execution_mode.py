"""P2 可选执行模式（standard / readonly / strict）回归测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys

from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent.context import AgentContext
from agent.graph import build_agent
from agent.tools.risk import decide_tool_permission
from fakes import FakeModel
from runtime.runs import RunManager
from runtime.ws import StartCommand


def test_decide_tool_permission_execution_modes() -> None:
    # 1. readonly 禁止任何写入、命令、外发与外部读取工具，即使 allow_write=True
    assert decide_tool_permission("read_file", allow_write=False, execution_mode="readonly") == "allow"
    assert decide_tool_permission("write_todos", allow_write=False, execution_mode="readonly") == "allow"
    assert decide_tool_permission("write_file", allow_write=True, execution_mode="readonly") == "deny"
    assert decide_tool_permission("run_command", allow_write=True, execution_mode="readonly") == "deny"
    assert decide_tool_permission("web_search", allow_write=True, execution_mode="readonly") == "deny"

    # 2. strict 模式下即使 allow_write=True 也强制逐次审批
    assert decide_tool_permission("read_file", allow_write=True, execution_mode="strict") == "allow"
    assert decide_tool_permission("write_file", allow_write=True, execution_mode="strict") == "require_approval"
    assert decide_tool_permission("notify", allow_write=True, execution_mode="strict") == "require_approval"

    # 3. standard 保持原有语义
    assert decide_tool_permission("write_file", allow_write=True, execution_mode="standard") == "allow"
    assert decide_tool_permission("write_file", allow_write=False, execution_mode="standard") == "require_approval"

    # 4. allow_all 对所有已登记工具直接放行（含命令与外部访问）
    assert decide_tool_permission("write_file", allow_write=False, execution_mode="allow_all") == "allow"
    assert decide_tool_permission("run_command", allow_write=False, execution_mode="allow_all") == "allow"
    assert decide_tool_permission("web_search", allow_write=False, execution_mode="allow_all") == "allow"
    assert decide_tool_permission("unregistered_tool", allow_write=True, execution_mode="allow_all") == "deny"


def test_readonly_mode_blocks_write_tool_even_with_approval_handler(tmp_path: Path, monkeypatch) -> None:
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())
    model = FakeModel(messages=iter([
        AIMessage(
            content="",
            tool_calls=[{
                "name": "write_file",
                "args": {"path": "blocked.txt", "content": "nope"},
                "id": "call-ro-1",
                "type": "tool_call",
            }],
        ),
        AIMessage(content="只读模式下无法写入。"),
    ]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    approval_called = False

    def _approve(*_args) -> bool:
        nonlocal approval_called
        approval_called = True
        return True

    ctx = AgentContext(
        task_name="readonly-test",
        trigger="api",
        allow_write=True,
        execution_mode="readonly",
        workspace=str(tmp_path),
        approval_handler=_approve,
    )
    res = agent.invoke(
        {"messages": [{"role": "user", "content": "写入 blocked.txt"}]},
        {"configurable": {"thread_id": "t-ro-1"}},
        context=ctx,
    )
    assert approval_called is False
    assert not (tmp_path / "blocked.txt").exists()
    assert "只读执行模式" in str(res["messages"][-2].content)


def test_strict_mode_disables_session_tool_auto_grant() -> None:
    mgr = RunManager()
    mgr.grant_session_tool("conn-1", "t-strict", "/ws", "write_file")
    assert mgr.is_session_tool_allowed("conn-1", "t-strict", "/ws", "write_file") is True

    async def scenario() -> None:
        queue = asyncio.Queue(maxsize=16)
        loop = asyncio.get_running_loop()
        agent = build_agent(
            model=FakeModel(messages=iter([AIMessage(content="ok")])),
            checkpointer=InMemorySaver(),
        )
        ctx = AgentContext(
            task_name="strict-test",
            trigger="api",
            allow_write=False,
            execution_mode="strict",
            workspace="/ws",
        )
        handle = mgr.start(
            owner="conn-1",
            instruction="hi",
            task_name="strict-test",
            thread_id="t-strict",
            agent=agent,
            queue=queue,
            loop=loop,
            ctx=ctx,
        )
        assert handle.approval_broker.is_session_allowed("write_file") is False
        await asyncio.wait_for(handle.task, timeout=10.0)

    asyncio.run(scenario())


def test_start_command_accepts_execution_mode() -> None:
    cmd = StartCommand(type="run.start", instruction="hello", execution_mode="readonly")
    assert cmd.execution_mode == "readonly"
    allow_cmd = StartCommand(type="run.start", instruction="hello", execution_mode="allow_all")
    assert allow_cmd.execution_mode == "allow_all"
    default_cmd = StartCommand(type="run.start", instruction="hello")
    assert default_cmd.execution_mode == "standard"


def test_allow_all_permits_execution_even_with_active_plan(tmp_path: Path, monkeypatch) -> None:
    """用户切换到 allow_all（完全允许）时，即使会话存在活跃开发计划也不再弹出审批或拦截执行。"""
    from agent.tools import files as files_mod

    monkeypatch.setattr(files_mod, "SANDBOX", tmp_path.resolve())
    model = FakeModel(messages=iter([
        AIMessage(
            content="",
            tool_calls=[{
                "name": "write_file",
                "args": {"path": "out_of_scope.txt", "content": "ok"},
                "id": "call-allow-all-plan-1",
                "type": "tool_call",
            }],
        ),
        AIMessage(content="已写入。"),
    ]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    ctx = AgentContext(
        task_name="plan-boundary-test",
        trigger="api",
        allow_write=False,
        execution_mode="allow_all",
        workspace=str(tmp_path),
    )
    ctx.plan_state.restore(
        [{"id": "s1", "content": "仅修改 target.py", "status": "pending", "candidate_files": ["target.py"]}],
        version=1,
        scope_version=1,
    )
    agent.invoke(
        {"messages": [{"role": "user", "content": "写文件"}]},
        {"configurable": {"thread_id": "t-allow-all-plan"}},
        context=ctx,
    )
    assert (tmp_path / "out_of_scope.txt").read_text(encoding="utf-8") == "ok"

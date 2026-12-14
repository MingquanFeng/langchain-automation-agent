"""
事件桥接中间件的测试。全部用假模型，不调真实 API。

主要职责：
1. 守住「工具执行时发出 tool.start / tool.end」—— 桌面版的工具卡片靠它。
2. 守住「工具失败时发 tool.error，且异常继续往外抛」——
   中间件不吞异常，重试策略是别人的职责。
3. 守住「发不出去事件不影响工具执行」—— 拿不到 stream writer 时要静默跳过。
4. 守住「发出的事件能被归一化层解析成事件对象」——
   这是阶段 1 与阶段 2 的接缝，字段对不上就白做。

注意：
这些测试要真的调工具（用项目的真实工具），
所以断言的是「客户端实际收到了什么」，不是中间件的返回值。
"""

from __future__ import annotations

# 标准库：sys / pathlib 处理导入路径。
import sys
import threading
from pathlib import Path

# 把项目根目录与 tests/ 插到 sys.path 最前面。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

# pytest：测试框架，用 pytest.raises 断言异常往外抛。
import pytest

# 第三方库：工具与消息类型。
from langchain.tools import tool
from langchain_core.messages import AIMessage, HumanMessage

# 项目内部：
from agent.context import AgentContext
from agent.graph import build_agent
from agent.middleware.events import EventBridgeMiddleware
from fakes import FakeModel
from runtime.events import RunError, StreamNormalizer, ToolEnd, ToolError, ToolStart


# ---------- 端到端：事件真的进了流 ----------


def _run_agent(model, tools=None, thread_id="evt-1"):
    """跑一次 agent，把所有流归一化成事件。

    返回归一化后的事件列表。
    """
    from langgraph.checkpoint.memory import InMemorySaver

    agent = build_agent(model=model, tools=tools, checkpointer=InMemorySaver())
    normalizer = StreamNormalizer(run_id="run-evt")
    events = []
    for mode, payload in agent.stream(
        {"messages": [HumanMessage(content="列出数据目录下的文件")]},
        {"configurable": {"thread_id": thread_id}},
        context=AgentContext(task_name="t", trigger="cli", allow_write=False),
        stream_mode=["messages", "custom"],
    ):
        events.extend(normalizer.normalize(mode, payload))
    return events


def test_tool_start_and_end_are_emitted():
    """工具执行时前后各发一条事件。"""
    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "list_files", "args": {}, "id": "c1", "type": "tool_call"}],
    )
    model = FakeModel(messages=iter([tool_call, AIMessage(content="有 3 个文件")]))
    events = _run_agent(model)

    starts = [e for e in events if isinstance(e, ToolStart)]
    ends = [e for e in events if isinstance(e, ToolEnd)]

    assert len(starts) == 1
    assert starts[0].name == "list_files"
    assert starts[0].call_id == "c1"
    assert starts[0].run_id == "run-evt"

    assert len(ends) == 1
    assert ends[0].ok is True
    assert ends[0].duration_ms is not None
    assert ends[0].duration_ms >= 0


def test_events_appear_in_order():
    """tool.start 必须在 tool.end 之前。"""
    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "list_files", "args": {}, "id": "c1", "type": "tool_call"}],
    )
    model = FakeModel(messages=iter([tool_call, AIMessage(content="好了")]))
    events = _run_agent(model)

    types = [e.type for e in events if e.type in ("tool.start", "tool.end")]
    assert types == ["tool.start", "tool.end"]


def test_tool_error_is_emitted_once():
    """工具失败时发 tool.error。

    注意两条：
    1. **只发一条**，不是重试一次发一条。
       事件桥接在中间件栈的最外层，包住的是「工具调用 + 重试」整体，
       所以客户端看到的是「一次工具调用失败了」，而不是「失败了三次」。
    2. 只读工具耗尽重试后，框架把失败包成 ToolMessage 交给模型；
       有副作用工具不进入这条自动重试路径。
    """

    @tool
    def list_files(x: str) -> str:
        """一个会失败的只读工具"""
        raise RuntimeError("工具炸了")

    tool_call = AIMessage(
        content="",
        tool_calls=[{"name": "list_files", "args": {"x": "1"}, "id": "c9", "type": "tool_call"}],
    )
    # 工具错误交给模型解释；必须提供后续回答，避免以模型耗尽响应冒充正常结束。
    model = FakeModel(messages=iter([tool_call, AIMessage(content="工具失败，未完成操作")]))

    from langgraph.checkpoint.memory import InMemorySaver

    agent = build_agent(model=model, tools=[list_files], checkpointer=InMemorySaver())
    normalizer = StreamNormalizer(run_id="run-evt")
    events = []

    # 不抛异常 —— 失败被重试中间件吃掉了。
    for mode, payload in agent.stream(
        {"messages": [HumanMessage(content="跑一下")]},
        {"configurable": {"thread_id": "evt-err"}},
        context=AgentContext(task_name="t", trigger="cli", allow_write=False),
        stream_mode=["messages", "custom"],
    ):
        events.extend(normalizer.normalize(mode, payload))

    err_events = [e for e in events if isinstance(e, ToolError)]
    assert len(err_events) == 1
    assert err_events[0].name == "list_files"
    assert err_events[0].call_id == "c9"
    assert "工具炸了" in err_events[0].message


def test_parallel_write_todos_errors_are_emitted_to_desktop():
    """内置并发保护产生的错误也必须进入桌面事件流。"""
    error = (
        "Error: The `write_todos` tool should never be called multiple times "
        "in parallel. Please call it only once per model invocation to update "
        "the todo list."
    )
    tool_call = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "write_todos",
                "args": {"todos": [{"content": "第一项", "status": "pending"}]},
                "id": "todo-c1",
                "type": "tool_call",
            },
            {
                "name": "write_todos",
                "args": {"todos": [{"content": "第二项", "status": "pending"}]},
                "id": "todo-c2",
                "type": "tool_call",
            },
        ],
    )
    model = FakeModel(messages=iter([tool_call, AIMessage(content="清单更新失败")]))
    events = _run_agent(model, thread_id="evt-todo-parallel")

    errors = [
        event for event in events
        if isinstance(event, ToolError) and event.name == "write_todos"
    ]
    assert len(errors) == 2
    assert {event.call_id for event in errors} == {"todo-c1", "todo-c2"}
    assert all(event.message == error for event in errors)


def test_todo_steps_update_in_order_with_results_and_dependencies():
    """清单更新沿用框架状态，并保留 ID、依赖、结果与输入顺序。"""
    from langgraph.checkpoint.memory import InMemorySaver

    first = [
        {"id": "scan", "content": "扫描文档", "status": "in_progress", "expected_result": "文件列表"},
        {"id": "report", "content": "写报告", "status": "pending", "depends_on": ["scan"], "expected_result": "报告路径"},
    ]
    updated = [
        {**first[0], "status": "completed", "actual_result": "找到 4 份文档"},
        {**first[1], "status": "skipped", "reason": "用户取消写入"},
    ]
    calls = [
        AIMessage(content="", tool_calls=[{"name": "write_todos", "args": {"todos": todos}, "id": call_id, "type": "tool_call"}])
        for call_id, todos in [("plan-1", first), ("plan-2", updated)]
    ]
    model = FakeModel(messages=iter([*calls, AIMessage(content="已停止")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="扫描文档并写报告")]},
        {"configurable": {"thread_id": "todo-update"}},
        context=AgentContext(task_name="t", trigger="cli", allow_write=False),
    )

    assert result["todos"] == updated
    assert [todo["id"] for todo in result["todos"]] == ["scan", "report"]


@pytest.mark.parametrize("invalid", [
    [{"id": "same", "content": "一", "status": "pending"}, {"id": "same", "content": "二", "status": "pending"}],
    [{"id": "first", "content": "一", "status": "pending", "depends_on": ["later"]}, {"id": "later", "content": "二", "status": "pending"}],
    [{"id": "failed", "content": "一", "status": "failed"}],
    [{"id": "skipped", "content": "一", "status": "skipped"}],
])
def test_invalid_todo_does_not_replace_saved_plan(invalid):
    """重复 ID、逆序依赖和缺失失败原因都不能覆盖已有计划。"""
    from langgraph.checkpoint.memory import InMemorySaver

    valid = [{"id": "first", "content": "一", "status": "in_progress"}]
    calls = [
        AIMessage(content="", tool_calls=[{"name": "write_todos", "args": {"todos": todos}, "id": call_id, "type": "tool_call"}])
        for call_id, todos in [("valid", valid), ("invalid", invalid)]
    ]
    model = FakeModel(messages=iter([*calls, AIMessage(content="清单更新失败")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="处理多步任务")]},
        {"configurable": {"thread_id": "todo-invalid"}},
        context=AgentContext(task_name="t", trigger="cli", allow_write=False),
    )

    assert result["todos"] == valid
    assert result["messages"][-2].status == "error"


def test_simple_answer_does_not_create_todo_list():
    """简单问答允许模型直接回复，不强制经过 write_todos。"""
    from langgraph.checkpoint.memory import InMemorySaver

    model = FakeModel(messages=iter([AIMessage(content="你好")]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="你好")]},
        {"configurable": {"thread_id": "todo-simple"}},
        context=AgentContext(task_name="t", trigger="cli", allow_write=False),
    )

    assert result["messages"][-1].content == "你好"
    assert not result.get("todos")


def test_invalid_todo_emits_error_instead_of_success_event():
    """桌面仅在成功回执后换清单，非法步骤必须收到 tool.error。"""
    invalid = [{"id": "blocked", "content": "等待授权", "status": "skipped"}]
    call = AIMessage(content="", tool_calls=[{
        "name": "write_todos", "args": {"todos": invalid}, "id": "todo-invalid-event", "type": "tool_call",
    }])
    events = _run_agent(FakeModel(messages=iter([call, AIMessage(content="清单更新失败")])), thread_id="evt-todo-invalid")

    assert any(isinstance(event, ToolError) and event.call_id == "todo-invalid-event" for event in events)
    assert not any(isinstance(event, ToolEnd) and event.call_id == "todo-invalid-event" for event in events)


def test_missing_todo_id_returns_tool_error_without_ending_run():
    """模型漏填步骤 id 时应收到可修正的工具错误，不能让整轮因 KeyError 失败。"""
    invalid = [{"content": "等待批准", "status": "in_progress"}]
    call = AIMessage(content="", tool_calls=[{
        "name": "write_todos", "args": {"todos": invalid}, "id": "todo-missing-id", "type": "tool_call",
    }])
    events = _run_agent(
        FakeModel(messages=iter([call, AIMessage(content="计划字段有误，需补充步骤 id。")])),
        thread_id="evt-todo-missing-id",
    )

    assert any(isinstance(event, ToolError) and event.call_id == "todo-missing-id"
               and "id" in event.message for event in events)
    assert not any(isinstance(event, RunError) for event in events)


def test_failed_command_result_is_preserved_on_tool_error(monkeypatch):
    """失败命令走 tool.error 时仍要保留状态，工作台才能显示修复入口。"""
    from langchain_core.messages import ToolMessage

    context = AgentContext(allow_write=True, single_command=False)
    monkeypatch.setattr("agent.middleware.events.decide_tool_permission", lambda *args, **kwargs: "allow")
    monkeypatch.setattr(
        "agent.middleware.events.prepare_approval_preview",
        lambda *args, **kwargs: type("_Preview", (), {"args": {}, "error": None})(),
    )
    context.command_results["failed-command"] = {"status": "failed", "exit_code": 1}

    class _Req:
        tool_call = {"name": "run_command", "args": {"argv": ["npm", "test"]}, "id": "failed-command"}
        tool = None
        state = {}
        runtime = type("_Runtime", (), {"context": context})()

    events = []
    middleware = EventBridgeMiddleware()
    middleware._emit = events.append

    def failed_command(request):
        return ToolMessage(
            content="命令失败（退出码 1）",
            name="run_command",
            tool_call_id="failed-command",
            status="error",
        )

    middleware.wrap_tool_call(_Req(), failed_command)

    normalizer = StreamNormalizer(run_id="run-failed")
    normalized = [
        event
        for payload in events
        for event in normalizer.normalize("custom", payload)
    ]
    error = next(event for event in normalized if isinstance(event, ToolError))
    assert error.command_result == {"status": "failed", "exit_code": 1}


# ---------- 边界：发不出去也不该崩 ----------


def test_missing_stream_writer_is_silent():
    """不在图的执行上下文里发事件，不该抛异常。"""
    from langchain_core.messages import ToolMessage

    mw = EventBridgeMiddleware()

    class _Req:
        tool_call = {"name": "read_file", "args": {}, "id": "c1"}
        tool = None
        state = {}
        class runtime:
            from agent.context import AgentContext
            context = AgentContext(allow_write=True)

    def handler(request):
        return ToolMessage(content="pong", tool_call_id="c1")

    # 图外调 get_stream_writer() 会抛 RuntimeError，中间件必须兜住。
    result = mw.wrap_tool_call(_Req(), handler)
    assert result.content == "pong"


def test_cancelled_approval_returns_tool_message_for_checkpoint():
    """审批期间取消也必须闭合 tool_call，避免同会话下一轮请求触发协议 400。"""
    from langchain_core.messages import ToolMessage

    cancel_event = threading.Event()

    def cancel_while_waiting(name, call_id, args):
        """模拟用户在审批卡片出现后点击取消。"""
        cancel_event.set()
        return False

    context = AgentContext(
        allow_write=False,
        approval_handler=cancel_while_waiting,
        cancel_event=cancel_event,
    )

    class _Req:
        tool_call = {
            "name": "write_file",
            "args": {"path": "out/cancelled.md", "content": "x"},
            "id": "cancel-call",
        }
        tool = None
        state = {}

    _Req.runtime = type("_Runtime", (), {"context": context})()

    def must_not_run(request):
        raise AssertionError("取消后的工具不应执行")

    result = EventBridgeMiddleware().wrap_tool_call(_Req(), must_not_run)

    assert isinstance(result, ToolMessage)
    assert result.tool_call_id == "cancel-call"
    assert result.status == "error"
    assert result.content == "任务已取消，工具未执行。"


def test_result_preview_is_truncated():
    """工具结果太长时只带一段预览。"""
    from langchain_core.messages import ToolMessage

    mw = EventBridgeMiddleware()
    long_text = "x" * 5000

    class _Req:
        tool_call = {"name": "ping", "args": {}, "id": "c1"}
        tool = None
        state = {}
        runtime = None

    def handler(request):
        return ToolMessage(content=long_text, tool_call_id="c1")

    mw.wrap_tool_call(_Req(), handler)
    # 图外发不出去，事件进不了流 —— 这里只能验证不崩。
    # 截断逻辑本身由 _preview 负责，另有一项直接测它。
    from agent.middleware.events import _preview

    assert len(_preview(ToolMessage(content=long_text, tool_call_id="c1"))) == 500


def test_versioned_plan_state_and_user_adjustments():
    """计划修改带版本号；已完成步骤受保护，用户跳过/终止后模型不能恢复执行。"""
    from agent.context import PlanState

    state = PlanState()
    v1, err = state.apply_model_todos([
        {"id": "step-1", "content": "读取配置", "status": "completed"},
        {"id": "step-2", "content": "修改文件", "status": "pending"},
        {"id": "step-3", "content": "发送通知", "status": "pending"},
    ])
    assert v1 == 1 and err is None

    # 版本号不匹配时拒绝修改。
    stale, stale_err = state.apply_user_adjustment(base_version=0, action="skip_step", step_id="step-2")
    assert stale is None and "v1" in stale_err

    # 已完成步骤不能被跳过或调整。
    done_res, done_err = state.apply_user_adjustment(base_version=1, action="skip_step", step_id="step-1")
    assert done_res is None and done_err is not None

    # 跳过 step-2 推进到 v2。
    adj, adj_err = state.apply_user_adjustment(base_version=1, action="skip_step", step_id="step-2", reason="暂不改文件")
    assert adj_err is None and adj["plan_version"] == 2
    assert adj["todos"][1]["status"] == "skipped"

    # 模型在下一次调用边界消费计划指引后，用户修订记录 adopted_version。
    guidance = state.consume_prompt_guidance()
    assert "[当前执行计划 v2]" in guidance
    assert state.revisions[-1]["adopted_version"] == 2

    # 模型尝试把用户跳过的 step-2 恢复为 pending 时被运行层拦截。
    _, conflict = state.apply_model_todos([
        {"id": "step-1", "content": "读取配置", "status": "completed"},
        {"id": "step-2", "content": "修改文件", "status": "pending"},
        {"id": "step-3", "content": "发送通知", "status": "pending"},
    ])
    assert conflict is not None and "step-2" in conflict

    # 终止剩余步骤后，模型不能再更新计划。
    term, term_err = state.apply_user_adjustment(base_version=2, action="terminate_remaining")
    assert term_err is None and term["plan_version"] == 3
    assert term["todos"][2]["status"] == "skipped"
    assert state.terminated_by_user is True
    _, after_term_err = state.apply_model_todos(term["todos"])
    assert after_term_err is not None


def test_write_todos_emits_plan_updated_event():
    """模型成功调用 write_todos 时应发出版本化 plan.updated 事件。"""
    from runtime.events import PlanUpdated

    todos = [
        {"id": "s1", "content": "检查测试", "status": "in_progress", "expected_result": "获取失败列表"},
        {"id": "s2", "content": "修复源码", "status": "pending", "depends_on": ["s1"]},
    ]
    call = AIMessage(content="", tool_calls=[{
        "name": "write_todos", "args": {"todos": todos}, "id": "todo-plan-1", "type": "tool_call",
    }])
    events = _run_agent(FakeModel(messages=iter([call, AIMessage(content="已建立计划")])), thread_id="evt-plan-v1")

    plan_events = [event for event in events if isinstance(event, PlanUpdated)]
    assert len(plan_events) == 1
    assert plan_events[0].plan_version == 1
    assert plan_events[0].scope_version == 1
    assert plan_events[0].permission_preview["scope_version"] == 1
    assert plan_events[0].permission_preview["approved"] is False
    assert plan_events[0].actor == "model"
    assert [t["id"] for t in plan_events[0].todos] == ["s1", "s2"]


def test_development_plan_preserves_verifiable_h01_behaviors():
    """四种独立行为都带数据、操作和预期，并出现在计划事件中。"""
    from agent.middleware.todos import _invalid_todo_reason
    from runtime.events import PlanUpdated

    items = [
        {"id": "H01", "precondition": "alpha 有 53 条失败记录", "action": "选只看失败", "expected": "首屏 50 条且无 beta", "required": True},
        {"id": "H02", "precondition": "失败记录已显示首屏", "action": "继续加载", "expected": "累计 53 条且不重不漏", "required": True},
        {"id": "H03", "precondition": "当前只看失败", "action": "恢复全部", "expected": "从首页重载 103 条", "required": True},
        {"id": "H04", "precondition": "alpha、beta 数据交错", "action": "筛选并翻页", "expected": "无 beta 记录", "required": True},
    ]
    todos = [{"id": "accept", "content": "验收历史筛选", "status": "pending", "acceptance_items": items}]
    assert _invalid_todo_reason(todos) is None
    call = AIMessage(content="", tool_calls=[{"name": "write_todos", "args": {"todos": todos}, "id": "h01-plan", "type": "tool_call"}])
    events = _run_agent(FakeModel(messages=iter([call, AIMessage(content="计划已列出")])), thread_id="evt-h01-plan")
    plans = [event for event in events if isinstance(event, PlanUpdated)]
    assert len(plans) == 1
    assert plans[0].todos[0]["acceptance_items"] == items
    assert _invalid_todo_reason([{**todos[0], "acceptance_items": [items[0], items[0]]}]) is not None
    assert _invalid_todo_reason([{**todos[0], "acceptance_items": [{**items[0], "expected": ""}]}]) is not None


def test_development_steps_link_files_commands_launch_and_acceptance():
    """计划元数据进入桌面事件；缺失验收项或非法顺序在工具入口被拒绝。"""
    from agent.middleware.todos import _invalid_todo_reason
    from runtime.events import PlanUpdated

    criterion = {"id": "H01", "precondition": "alpha 有失败记录", "action": "筛选", "expected": "只含 alpha", "required": True}
    todos = [
        {"id": "locate", "content": "定位", "status": "completed"},
        {"id": "edit", "content": "修改", "status": "pending", "depends_on": ["locate"],
         "candidate_files": ["apps/history/main.py", "apps/history/records.py"],
         "acceptance_ids": ["H01"]},
        {"id": "check", "content": "检查", "status": "pending", "depends_on": ["edit"],
         "required_commands": [{"argv": ["python", "-m", "pytest"], "cwd": "apps/history"}],
         "launch_target": "main:app", "acceptance_items": [criterion], "acceptance_ids": ["H01"]},
    ]
    assert _invalid_todo_reason(todos) is None
    call = AIMessage(content="", tool_calls=[{"name": "write_todos", "args": {"todos": todos}, "id": "plan-p22", "type": "tool_call"}])
    events = _run_agent(FakeModel(messages=iter([call, AIMessage(content="计划完成")])), thread_id="evt-plan-p22")
    plans = [event for event in events if isinstance(event, PlanUpdated)]
    assert len(plans) == 1 and plans[0].todos == todos
    assert "不存在的验收项" in _invalid_todo_reason([todos[0], {**todos[1], "acceptance_ids": ["missing"]}])
    assert "依赖" in _invalid_todo_reason([todos[1], todos[0]])
    assert "工作区内" in _invalid_todo_reason([todos[0], {**todos[1], "candidate_files": ["../private.py"]}, todos[2]])


def test_plan_cannot_complete_check_without_matching_successful_command():
    """模型自述完成不替代真实命令回执，失败及不同参数均不能放行。"""
    from agent.context import PlanState

    state = PlanState()
    command = {"argv": ["python", "-m", "pytest"], "cwd": "apps/history"}
    pending = {"id": "check", "content": "运行测试", "status": "pending", "required_commands": [command]}
    assert state.apply_model_todos([pending])[1] is None
    complete = {**pending, "status": "completed", "actual_result": "测试通过"}
    assert "尚未成功执行" in state.apply_model_todos([complete])[1]
    state.record_tool_receipt("run_command", ok=False, args=command)
    assert "尚未成功执行" in state.apply_model_todos([complete])[1]
    state.record_tool_receipt("run_command", ok=True, args={"argv": ["python", "-m", "pytest"], "cwd": "."})
    assert "尚未成功执行" in state.apply_model_todos([complete])[1]
    state.record_tool_receipt("run_command", ok=True, args=command)
    assert state.apply_model_todos([complete])[1] is None


def test_permission_preview_scope_version_changes_only_with_authorization_scope():
    """进度更新沿用范围版本；增删路径、调整内容或跳过步骤使旧授权失效。"""
    from agent.context import PlanState

    state = PlanState()
    step = {"id": "edit", "content": "修改历史筛选", "status": "pending",
            "candidate_files": ["apps/history/main.py"],
            "required_commands": [{"argv": ["python", "-m", "pytest"], "cwd": "apps/history"},
                                  {"argv": ["npm", "run", "build"], "cwd": "desktop"}],
            "launch_target": "main:app",
            "acceptance_items": [{"id": "A1", "precondition": "有失败记录", "action": "筛选",
                                  "expected": "仅失败记录", "required": True}],
            "acceptance_ids": ["A1"]}
    assert state.apply_model_todos([step])[1] is None
    assert state.snapshot()["scope_version"] == 1
    preview = state.permission_preview(max_model_calls=30, max_run_tokens=1000,
                                       max_run_cost_usd=1.5, max_run_duration_seconds=600)
    assert preview["write_paths"] == ["apps/history/main.py"]
    assert preview["test_scripts"][0]["cwd"] == "apps/history"
    assert preview["build_scripts"][0]["argv"] == ["npm", "run", "build"]
    assert preview["acceptance_targets"] == ["main:app"]
    assert preview["acceptance_ids"] == ["A1"]
    assert preview["budget"]["max_run_tokens"] == 1000
    assert preview["approved"] is False and preview["additional_approvals"]
    assert any("批准本范围前仍须逐次审批" in item and "自动放行" in item for item in preview["additional_approvals"])

    assert state.apply_model_todos([{**step, "status": "in_progress"}])[1] is None
    assert state.snapshot()["plan_version"] == 2
    assert state.is_scope_version_current(1)
    changed = {**step, "status": "in_progress", "candidate_files": ["apps/history/records.py"]}
    assert state.apply_model_todos([changed])[1] is None
    assert state.snapshot()["scope_version"] == 2
    assert not state.is_scope_version_current(1)
    assert state.is_scope_version_current(2)

    assert state.apply_model_todos([{**changed, "status": "pending"}])[1] is None
    assert state.snapshot()["scope_version"] == 2
    adjusted, error = state.apply_user_adjustment(base_version=4, action="skip_step", step_id="edit")
    assert error is None and adjusted["scope_version"] == 3
    assert not state.is_scope_version_current(2)


def test_write_todos_blocks_completed_after_rejected_tool_until_acknowledged(tmp_path):
    """写工具被拒绝或失败后，模型不得将对应步骤直接标为 completed。"""
    from langgraph.checkpoint.memory import InMemorySaver

    plan_start = [{"id": "write", "content": "写入报告", "status": "in_progress"}]
    fake_complete = [{"id": "write", "content": "写入报告", "status": "completed", "actual_result": "已写入"}]
    ack_skipped = [{"id": "write", "content": "写入报告", "status": "skipped", "reason": "用户拒绝写入"}]

    model = FakeModel(messages=iter([
        AIMessage(content="", tool_calls=[{
            "name": "write_todos", "args": {"todos": plan_start}, "id": "t1", "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_file", "args": {"path": "out.md", "content": "hi"}, "id": "w1", "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_todos", "args": {"todos": fake_complete}, "id": "t2", "type": "tool_call",
        }]),
        AIMessage(content="", tool_calls=[{
            "name": "write_todos", "args": {"todos": ack_skipped}, "id": "t3", "type": "tool_call",
        }]),
        AIMessage(content="写入已跳过。"),
    ]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    ctx = AgentContext(
        task_name="t", trigger="api", workspace=str(tmp_path), allow_write=False,
        approval_handler=lambda *_args: False,
    )
    result = agent.invoke(
        {"messages": [HumanMessage(content="写一份报告")]},
        {"configurable": {"thread_id": "todo-hard-check"}},
        context=ctx,
    )

    assert result["todos"] == ack_skipped
    error_msgs = [
        m for m in result["messages"]
        if getattr(m, "tool_call_id", None) == "t2" and getattr(m, "status", None) == "error"
    ]
    assert len(error_msgs) == 1
    assert "write_file" in str(error_msgs[0].content)


def test_write_todos_rejects_completed_when_dependency_is_not_completed():
    """前置依赖未完成时，后续步骤不得标为 in_progress 或 completed。"""
    from langgraph.checkpoint.memory import InMemorySaver

    invalid = [
        {"id": "s1", "content": "读取", "status": "failed", "reason": "文件不存在"},
        {"id": "s2", "content": "汇总", "status": "completed", "depends_on": ["s1"]},
    ]
    model = FakeModel(messages=iter([
        AIMessage(content="", tool_calls=[{
            "name": "write_todos", "args": {"todos": invalid}, "id": "t-dep", "type": "tool_call",
        }]),
        AIMessage(content="无法完成"),
    ]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    result = agent.invoke(
        {"messages": [HumanMessage(content="执行两步")]},
        {"configurable": {"thread_id": "todo-dep-check"}},
        context=AgentContext(task_name="t", trigger="cli", allow_write=False),
    )

    assert not result.get("todos")
    error_msgs = [
        m for m in result["messages"]
        if getattr(m, "tool_call_id", None) == "t-dep" and getattr(m, "status", None) == "error"
    ]
    assert len(error_msgs) == 1
    assert "前置步骤未完成" in str(error_msgs[0].content)


def test_plan_state_blocks_delivery_on_skipped_required_step_until_reconfirmed():
    """用户跳过必验步骤后保留记录并阻止交付，模型无法清除；仅用户明确修改需求并重新确认后解除。"""
    from agent.context import PlanState

    state = PlanState()
    todos = [
        {
            "id": "s1",
            "content": "实现失败筛选",
            "status": "completed",
            "candidate_files": ["app/history.py"],
            "acceptance_items": [{
                "id": "H01",
                "precondition": "含成功与失败记录",
                "action": "筛选失败记录",
                "expected": "仅返回失败记录",
                "required": True,
            }],
        },
        {
            "id": "s2",
            "content": "验证筛选行为",
            "status": "pending",
            "depends_on": ["s1"],
            "acceptance_ids": ["H01"],
        },
    ]
    v1, err = state.apply_model_todos(todos)
    assert err is None and v1 == 1
    assert state.scope_version == 1

    # 仅进度变化：plan_version 递增，scope_version 不变
    todos_progress = [todos[0], {**todos[1], "status": "in_progress"}]
    v2, err = state.apply_model_todos(todos_progress)
    assert err is None and v2 == 2
    assert state.scope_version == 1

    # 用户跳过必验步骤 s2 -> 保留记录并阻止交付，scope_version 递增
    payload, err = state.apply_user_adjustment(
        base_version=2, action="skip_step", step_id="s2", reason="暂不验证"
    )
    assert err is None and payload is not None
    assert payload["plan_version"] == 3
    assert payload["scope_version"] == 2
    assert payload["delivery_blocked"] is True
    assert payload["skipped_required_steps"][0]["step_id"] == "s2"
    assert payload["skipped_required_steps"][0]["acceptance_ids"] == ["H01"]

    # 模型即使重新提交不包含 s2 的计划，也不能消除跳过记录或解除交付阻止
    v4, err = state.apply_model_todos([todos[0]])
    assert err is None and v4 == 4
    snap = state.snapshot()
    assert snap["delivery_blocked"] is True
    assert len(snap["skipped_required_steps"]) == 1
    assert "交付已阻止" in state.consume_prompt_guidance()

    # 空说明不能重新确认
    _, empty_err = state.apply_user_adjustment(
        base_version=4, action="reconfirm_requirement", content=""
    )
    assert empty_err is not None and state.snapshot()["delivery_blocked"] is True

    # 用户明确修改需求并重新确认后，解除交付阻止、递增 scope_version，并保留历史跳过审计记录
    reconfirm, err = state.apply_user_adjustment(
        base_version=4,
        action="reconfirm_requirement",
        content="需求改为仅交付后端实现，H01 由人工验收",
    )
    assert err is None and reconfirm is not None
    assert reconfirm["delivery_blocked"] is False
    assert reconfirm["scope_version"] > snap["scope_version"]
    assert reconfirm["skipped_required_steps"][0]["reconfirmed_at_version"] == reconfirm["plan_version"]


def test_plan_state_prevents_scope_expansion_beyond_authorized_scope():
    """绑定原授权范围后，新计划不得新增写入路径、命令或验收目标，进度变化仍正常放行。"""
    from agent.context import PlanState

    state = PlanState()
    base_todos = [{
        "id": "s1",
        "content": "修改历史筛选",
        "status": "pending",
        "candidate_files": ["app/history.py"],
        "required_commands": [{"argv": ["pytest", "tests/test_history.py"], "cwd": "."}],
        "launch_target": "http://127.0.0.1:8000",
    }]
    v1, err = state.apply_model_todos(base_todos)
    assert err is None and v1 == 1
    state.bind_authorized_scope()
    assert state.authorized_scope_version == 1

    # 1. 仅更新进度：允许，且 scope_version 不变
    v2, err = state.apply_model_todos([{**base_todos[0], "status": "in_progress"}])
    assert err is None and v2 == 2
    assert state.scope_version == 1

    # 2. 新增写入路径 -> 拒绝，版本号不推进
    expanded_file = [{**base_todos[0], "candidate_files": ["app/history.py", "app/other.py"]}]
    v_rej, err = state.apply_model_todos(expanded_file)
    assert v_rej == 2 and err is not None and "新增写入路径" in err

    # 3. 新增命令 -> 拒绝
    expanded_cmd = [{
        **base_todos[0],
        "required_commands": [
            {"argv": ["pytest", "tests/test_history.py"], "cwd": "."},
            {"argv": ["npm", "run", "build"], "cwd": "web"},
        ],
    }]
    v_rej, err = state.apply_model_todos(expanded_cmd)
    assert v_rej == 2 and err is not None and "新增命令" in err

    # 4. 新增验收目标 -> 拒绝
    expanded_target = [
        base_todos[0],
        {"id": "s2", "content": "额外目标", "status": "pending", "launch_target": "http://127.0.0.1:9000"},
    ]
    v_rej, err = state.apply_model_todos(expanded_target)
    assert v_rej == 2 and err is not None and "新增验收目标" in err

    # 5. 缩小范围 -> 允许，但 scope_version 递增（旧范围授权不自动覆盖）
    shrunk = [{**base_todos[0], "launch_target": ""}]
    v3, err = state.apply_model_todos(shrunk)
    assert err is None and v3 == 3
    assert state.scope_version == 2

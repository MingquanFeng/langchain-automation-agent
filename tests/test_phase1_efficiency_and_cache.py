"""Phase 1 效率与前缀缓存优化测试。"""

from __future__ import annotations

from langchain.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from pydantic import Field

from agent.context import AgentContext
from agent.graph import build_agent
from tests.test_e2e import ToolCapableFakeModel, tool_call


class _RecordingModel(ToolCapableFakeModel):
    calls: list[dict] = Field(default_factory=list)
    bound_tool_names: list[str] = Field(default_factory=list)

    def bind_tools(self, tools, *, tool_choice=None, **kwargs):
        self.bound_tool_names = [getattr(t, "name", "") for t in tools]
        return super().bind_tools(tools, tool_choice=tool_choice, **kwargs)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.calls.append({
            "system": str(messages[0].content) if messages else "",
            "messages": list(messages),
            "tool_names": list(self.bound_tool_names),
        })
        msg = next(self.messages)
        return ChatResult(generations=[ChatGeneration(message=msg)])


def test_system_prefix_remains_static_across_different_contexts(tmp_path):
    """不同运行时上下文/工作区下，SystemMessage 必须保持字节级一致，动态内容放在末尾 context_hint。"""
    model_a = _RecordingModel(messages=iter([AIMessage(content="ok-a")]))
    model_b = _RecordingModel(messages=iter([AIMessage(content="ok-b")]))
    agent_a = build_agent(model=model_a, checkpointer=InMemorySaver(), store=InMemoryStore())
    agent_b = build_agent(model=model_b, checkpointer=InMemorySaver(), store=InMemoryStore())

    ctx_a = AgentContext(task_name="任务A", trigger="cli", allow_write=False, workspace=str(tmp_path))
    ctx_b = AgentContext(task_name="任务B", trigger="api", allow_write=True, execution_mode="strict")

    agent_a.invoke({"messages": [HumanMessage(content="你好")]}, {"configurable": {"thread_id": "p1-a"}}, context=ctx_a)
    agent_b.invoke({"messages": [HumanMessage(content="帮我修复后端接口 bug")]}, {"configurable": {"thread_id": "p1-b"}}, context=ctx_b)

    assert model_a.calls[0]["system"] == model_b.calls[0]["system"]
    assert "任务A" not in model_a.calls[0]["system"]
    assert "任务B" not in model_b.calls[0]["system"]
    assert getattr(model_a.calls[0]["messages"][-1], "name", None) == "context_hint"
    assert "任务A" in str(model_a.calls[0]["messages"][-1].content)
    assert "任务B" in str(model_b.calls[0]["messages"][-1].content)


def test_run_tool_routing_and_search_tools_append_only():
    """轻量问答与复杂开发分流有效，且 search_tools 只增不减解锁低频工具。"""
    # 1. 轻量问答档：工具数量显著低于全量，且不含 run_command / generate_chart
    light_model = _RecordingModel(messages=iter([AIMessage(content="收到")]))
    light_agent = build_agent(model=light_model, checkpointer=InMemorySaver())
    light_ctx = AgentContext(task_name="light", allow_write=False)
    light_agent.invoke({"messages": [HumanMessage(content="你好，简单介绍一下自己")]}, {"configurable": {"thread_id": "p1-light"}}, context=light_ctx)
    light_tools = set(light_ctx.context_debug.get("tool_profile") and light_model.calls[0]["tool_names"] or [])
    assert light_ctx.context_debug["tool_profile"] == "lightweight"
    assert light_ctx.context_debug["tool_count"] < 25
    assert light_ctx.context_debug["tool_schema_chars"] < 13_000
    assert "code_outline" not in light_tools
    assert "ocr_document" not in light_tools
    assert "generate_chart" not in light_tools
    assert "configure_mcp_server" not in light_tools
    assert "search_tools" in light_tools

    # 2. 复杂开发档：包含 code_nav 与命令工具，剔除办公/OCR/图表工具；调用 search_tools 后下一轮追加解锁
    coding_model = _RecordingModel(messages=iter([
        tool_call("search_tools", {"query": "图表"}, "st-1"),
        AIMessage(content="已解锁图表工具"),
    ]))
    coding_agent = build_agent(model=coding_model, checkpointer=InMemorySaver())
    coding_ctx = AgentContext(task_name="coding", allow_write=True)
    coding_agent.invoke(
        {"messages": [HumanMessage(content="修复 backend 接口并跑 pytest 测试")]},
        {"configurable": {"thread_id": "p1-coding"}},
        context=coding_ctx,
    )
    assert coding_ctx.context_debug["tool_profile"] == "coding"
    assert len(coding_model.calls) == 2
    round1_tools = set(coding_model.calls[0]["tool_names"])
    round2_tools = set(coding_model.calls[1]["tool_names"])
    assert "code_outline" in round1_tools
    assert "run_command" in round1_tools
    assert "generate_chart" not in round1_tools
    assert "ocr_document" not in round1_tools
    # 第二轮保留第一轮全部工具并额外解锁 generate_chart
    assert round1_tools.issubset(round2_tools)
    assert "generate_chart" in round2_tools
    assert "generate_chart" in coding_ctx.context_debug["unlocked_tools"]


def test_cached_tokens_tracked_in_metrics_and_context_debug():
    """供应商返回 cache_read 时准确累计 cached_tokens，缺失时保持 None。"""
    msg_with_cache = AIMessage(
        content="done",
        usage_metadata={
            "input_tokens": 1000,
            "output_tokens": 50,
            "total_tokens": 1050,
            "input_token_details": {"cache_read": 800},
        },
    )
    model = _RecordingModel(messages=iter([msg_with_cache]))
    agent = build_agent(model=model, checkpointer=InMemorySaver())
    ctx = AgentContext(task_name="cache-track")
    agent.invoke({"messages": [HumanMessage(content="hi")]}, {"configurable": {"thread_id": "p1-cache"}}, context=ctx)
    snap = ctx.metrics.snapshot()
    assert snap["cached_tokens"] == 800
    assert ctx.context_debug["cached_tokens"] == 800

    msg_without_cache = AIMessage(
        content="done",
        usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    )
    model2 = _RecordingModel(messages=iter([msg_without_cache]))
    agent2 = build_agent(model=model2, checkpointer=InMemorySaver())
    ctx2 = AgentContext(task_name="no-cache-track")
    agent2.invoke({"messages": [HumanMessage(content="hi")]}, {"configurable": {"thread_id": "p1-nocache"}}, context=ctx2)
    assert ctx2.metrics.snapshot()["cached_tokens"] is None

"""单次运行指标的采集与未知用量语义。"""

from __future__ import annotations

from types import SimpleNamespace

from langchain.agents.middleware import ModelResponse
from langchain_core.messages import AIMessage, ToolMessage

from agent.context import AgentContext
from agent.middleware.custom import TimingMiddleware


def test_timing_middleware_counts_current_calls_and_preserves_unknown_usage():
    """旧会话消息不参与本轮计数；缺一次用量就不能给出假总数。"""
    ctx = AgentContext()
    request = SimpleNamespace(runtime=SimpleNamespace(context=ctx))
    middleware = TimingMiddleware()
    first = ModelResponse(result=[AIMessage(
        content="第一轮", usage_metadata={"input_tokens": 8, "output_tokens": 3, "total_tokens": 11},
    )])
    middleware.wrap_model_call(request, lambda _request: first)
    assert ctx.metrics.snapshot()["total_tokens"] == 11
    middleware.wrap_model_call(request, lambda _request: ModelResponse(result=[AIMessage(content="第二轮")]))
    metrics = ctx.metrics.snapshot()
    assert metrics["model_calls"] == 2
    assert metrics["model_errors"] == 0
    assert metrics["input_tokens"] is None
    assert metrics["output_tokens"] is None
    assert metrics["total_tokens"] is None


def test_timing_middleware_records_tool_receipt_errors_and_exceptions():
    """工具失败回执与异常都计错，耗时仍为非负数。"""
    ctx = AgentContext()
    request = SimpleNamespace(runtime=SimpleNamespace(context=ctx))
    middleware = TimingMiddleware()
    middleware.wrap_tool_call(request, lambda _request: ToolMessage(
        content="失败", tool_call_id="one", status="error",
    ))
    try:
        middleware.wrap_tool_call(request, lambda _request: (_ for _ in ()).throw(ValueError("失败")))
    except ValueError:
        pass
    metrics = ctx.metrics.snapshot()
    assert metrics["tool_calls"] == 2
    assert metrics["tool_errors"] == 2
    assert metrics["tool_duration_ms"] >= 0


def test_missing_runtime_context_does_not_log_fake_zero(capsys):
    """直接调用未传 AgentContext 时，日志也不能把缺失用量说成 0。"""
    TimingMiddleware().after_agent(
        {"messages": [AIMessage(content="回复")]}, SimpleNamespace(context=None),
    )
    assert "用量不可用" in capsys.readouterr().out

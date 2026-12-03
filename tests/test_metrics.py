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


def test_call_trace_records_results_without_inputs_or_outputs():
    """逐次轨迹保留用量和错误类型，不复制模型正文或工具参数。"""
    records = []
    ctx = AgentContext(run_id="run-trace", on_call_record=records.append)
    middleware = TimingMiddleware()
    request = SimpleNamespace(runtime=SimpleNamespace(context=ctx))
    middleware.wrap_model_call(request, lambda _: ModelResponse(result=[AIMessage(
        content="private model output",
        usage_metadata={"input_tokens": 8, "output_tokens": 3, "total_tokens": 11},
    )]))
    tool_request = SimpleNamespace(
        runtime=SimpleNamespace(context=ctx),
        tool_call={"id": "call-one", "name": "read_file", "args": {"secret": "private input"}},
    )
    middleware.wrap_tool_call(tool_request, lambda _: ToolMessage(
        content="private tool output", tool_call_id="call-one", status="error",
    ))
    assert [(item["kind"], item["status"]) for item in records] == [
        ("model", "succeeded"), ("tool", "failed"),
    ]
    assert records[0]["total_tokens"] == 11
    assert records[1]["call_id"] == "call-one"
    assert records[1]["error_type"] == "ToolMessageError"
    assert "private" not in str(records)
    try:
        middleware.wrap_model_call(request, lambda _: (_ for _ in ()).throw(TimeoutError("private failure")))
    except TimeoutError:
        pass
    assert records[-1]["kind"] == "model"
    assert records[-1]["status"] == "failed"
    assert records[-1]["error_type"] == "TimeoutError"
    assert "private failure" not in str(records)

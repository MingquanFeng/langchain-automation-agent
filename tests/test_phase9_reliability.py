"""Phase 9：模型降级、不同会话并行与任务经验草稿测试。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from agent.context import AgentContext
from agent.memory import generate_experience_draft
from agent.middleware.custom import ModelFallbackMiddleware
from runtime.runs import RunBusyError, RunManager


def _make_req(ctx: AgentContext):
    class _Req:
        def __init__(self):
            self.messages = [HumanMessage(content="你好")]
            self.runtime = SimpleNamespace(context=ctx, store=None)
            self.model = "primary-model"

        def override(self, **kwargs):
            clone = _Req()
            for k, v in kwargs.items():
                setattr(clone, k, v)
            return clone

    return _Req()


def test_model_fallback_triggers_on_429_and_records_call(monkeypatch):
    import agent.config as cfg_mod

    records: list[dict] = []
    ctx = AgentContext(task_name="降级测试", trigger="api", on_call_record=records.append)
    monkeypatch.setattr(cfg_mod, "FAST_MODEL", replace(cfg_mod.FAST_MODEL, model="fast-backup"))
    monkeypatch.setattr(cfg_mod, "build_fast_model", lambda: "backup-llm-obj")

    class _RateLimit(Exception):
        status_code = 429

    calls = []

    def handler(req):
        calls.append(req.model)
        if req.model == "primary-model":
            raise _RateLimit("429 Too Many Requests")
        return AIMessage(content="降级答复")

    result = ModelFallbackMiddleware().wrap_model_call(_make_req(ctx), handler)
    assert result.content == "降级答复"
    assert calls == ["primary-model", "backup-llm-obj"]
    assert len(records) == 1
    assert records[0]["kind"] == "model"
    assert records[0]["name"] == "fallback:fast-backup"
    assert records[0]["status"] == "succeeded"


def test_model_fallback_skips_when_unconfigured_or_cancelled(monkeypatch):
    import agent.config as cfg_mod

    ctx = AgentContext(task_name="不降级测试", trigger="api")
    monkeypatch.setattr(cfg_mod, "FAST_MODEL", replace(cfg_mod.FAST_MODEL, model=""))

    class _RateLimit(Exception):
        status_code = 429

    def fail_handler(_req):
        raise _RateLimit("429")

    with pytest.raises(_RateLimit):
        ModelFallbackMiddleware().wrap_model_call(_make_req(ctx), fail_handler)

    # 即使配置了备用模型，已取消的任务也绝不降级。
    import threading
    monkeypatch.setattr(cfg_mod, "FAST_MODEL", replace(cfg_mod.FAST_MODEL, model="fast-backup"))
    monkeypatch.setattr(cfg_mod, "build_fast_model", lambda: "backup-llm-obj")
    ev = threading.Event()
    ev.set()
    ctx.cancel_event = ev
    with pytest.raises(_RateLimit):
        ModelFallbackMiddleware().wrap_model_call(_make_req(ctx), fail_handler)


def test_parallel_runs_across_different_threads_and_isolated_cancel():
    from runtime import consumer as consumer_mod

    async def _run():
        manager = RunManager()
        loop = asyncio.get_running_loop()
        q1: asyncio.Queue = asyncio.Queue()
        q2: asyncio.Queue = asyncio.Queue()

        class _BlockingAgent:
            def stream(self, *args, **kwargs):
                return iter([])

        orig_run = consumer_mod.StreamConsumer.run

        def slow_run(self, instruction, ctx, thread_id, *, resume=False):
            ctx.cancel_event.wait(timeout=2.0)

        consumer_mod.StreamConsumer.run = slow_run
        try:
            c1 = AgentContext(task_name="t1", trigger="api")
            c2 = AgentContext(task_name="t2", trigger="api")
            h1 = manager.start(
                owner="conn-1", instruction="任务一", task_name="t1",
                thread_id="thread-a", agent=_BlockingAgent(), queue=q1, loop=loop, ctx=c1,
            )
            # 不同 thread_id 允许并行
            h2 = manager.start(
                owner="conn-1", instruction="任务二", task_name="t2",
                thread_id="thread-b", agent=_BlockingAgent(), queue=q2, loop=loop, ctx=c2,
            )
            assert h1.run_id != h2.run_id
            # 同一 thread_id 仍须互斥拒绝
            with pytest.raises(RunBusyError):
                manager.start(
                    owner="conn-1", instruction="重复", task_name="t1-dup",
                    thread_id="thread-a", agent=_BlockingAgent(), queue=q1, loop=loop, ctx=AgentContext(task_name="dup", trigger="api"),
                )
            # 精确取消 h1 不影响 h2
            assert manager.cancel(h1.run_id) is True
            assert c1.cancel_event is not None and c1.cancel_event.is_set() is True
            assert c2.cancel_event is not None and c2.cancel_event.is_set() is False
            manager.cancel(h2.run_id)
        finally:
            consumer_mod.StreamConsumer.run = orig_run

    asyncio.run(_run())


def test_experience_draft_filters_secrets_and_never_writes_store():
    class _FakeLLM:
        def __init__(self, text: str):
            self._text = text

        def invoke(self, _prompt: str):
            return AIMessage(content=self._text)

    draft = generate_experience_draft(
        "排查 pytest 超时", "应使用隔离副本并限定端口释放", model=_FakeLLM("经验：验收前确保清理测试端口。"),
    )
    assert draft == "经验：验收前确保清理测试端口。"

    fake_secret = "api_key=" + "sk-" + "1234567890abcdef"
    leaked = generate_experience_draft(
        "连接服务", "完成", model=_FakeLLM(f"{fake_secret} 请记住"),
    )
    assert leaked is None

"""P2 模型配置热切换与总任务时限回归测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
import socket
import sys
import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agent.config as config_mod
from agent.context import AgentContext
from agent.graph import build_agent
from agent.http_abort import build_cancellable_http_client
import runtime.runner as runner_mod
import runtime.server as server_mod
from runtime.runs import RunManager


def test_reload_model_config_updates_global_model(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LLM_PROVIDER=openai\nLLM_MODEL=gpt-4o-mini\nLLM_BASE_URL=https://example.invalid/v1\nLLM_API_KEY=sk-test-1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_mod, "APP_HOME", tmp_path)
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("LLM_MODEL", "deepseek-chat")
    monkeypatch.setenv("LLM_BASE_URL", "")
    monkeypatch.setenv("LLM_API_KEY", "")

    orig = (
        config_mod.MODEL.provider,
        config_mod.MODEL.model,
        config_mod.MODEL.base_url,
        config_mod.MODEL.api_key,
    )
    try:
        reloaded = config_mod.reload_model_config()
        assert reloaded is config_mod.MODEL
        assert config_mod.MODEL.provider == "openai"
        assert config_mod.MODEL.model == "gpt-4o-mini"
        assert config_mod.MODEL.base_url == "https://example.invalid/v1"
        assert config_mod.MODEL.api_key == "sk-test-1"
    finally:
        for name, val in zip(("provider", "model", "base_url", "api_key"), orig):
            object.__setattr__(config_mod.MODEL, name, val)


def test_post_model_reload_endpoint_and_active_run_guard(monkeypatch) -> None:
    monkeypatch.setattr(server_mod, "reload_agent", lambda: "rebuilt-agent")
    with TestClient(server_mod.app) as client:
        monkeypatch.setattr(server_mod.app.state.run_manager, "active", lambda: [])
        resp = client.post("/model/reload")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

        # 有活跃任务时拒绝热切换（返回 409）
        monkeypatch.setattr(
            server_mod.app.state.run_manager,
            "active",
            lambda: [SimpleNamespace(run_id="r1")],
        )
        busy = client.post("/model/reload")
        assert busy.status_code == 409


def test_reload_agent_reuses_checkpointer_and_store(monkeypatch) -> None:
    sentinel_cp = InMemorySaver()
    sentinel_store = object()

    class _DummyAgent:
        def __init__(self, cp, st):
            self.checkpointer = cp
            self.store = st

    calls: list[tuple[object, object]] = []
    monkeypatch.setattr(runner_mod, "reload_model_config", lambda: config_mod.MODEL)
    monkeypatch.setattr(
        runner_mod,
        "build_agent",
        lambda *, checkpointer=None, store=None: (
            calls.append((checkpointer, store)) or _DummyAgent(checkpointer, store)
        ),
    )
    old_agent = runner_mod._AGENT
    try:
        runner_mod._AGENT = _DummyAgent(sentinel_cp, sentinel_store)
        rebuilt = runner_mod.reload_agent()
        assert rebuilt.checkpointer is sentinel_cp
        assert rebuilt.store is sentinel_store
        assert calls == [(sentinel_cp, sentinel_store)]
    finally:
        runner_mod._AGENT = old_agent


class _StallingModel(BaseChatModel):
    url: str

    @property
    def _llm_type(self) -> str:
        return "stalling-timeout"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        with build_cancellable_http_client(timeout=10.0) as client:
            client.get(self.url)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content="unreachable"))])


def test_run_manager_enforces_max_run_duration_seconds() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            try:
                conn.recv(4096)
                time.sleep(10)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()

    async def scenario() -> None:
        mgr = RunManager()
        queue = asyncio.Queue(maxsize=32)
        loop = asyncio.get_running_loop()
        agent = build_agent(
            model=_StallingModel(url=f"http://127.0.0.1:{port}/chat"),
            checkpointer=InMemorySaver(),
        )
        ctx = AgentContext(
            task_name="timeout-test",
            trigger="api",
            allow_write=False,
            max_run_duration_seconds=1,
        )
        started = time.perf_counter()
        handle = mgr.start(
            owner="conn-1",
            instruction="hello",
            task_name="timeout-test",
            thread_id="timeout-thread",
            agent=agent,
            queue=queue,
            loop=loop,
            ctx=ctx,
        )
        events = []
        while True:
            event = await asyncio.wait_for(queue.get(), timeout=4.0)
            events.append(event)
            if event.type in ("run.end", "run.cancelled", "run.error"):
                break
        assert events[-1].type == "run.error"
        assert "总时限" in events[-1].message
        assert time.perf_counter() - started < 4.5
        await asyncio.wait_for(handle.task, timeout=2.0)

    try:
        asyncio.run(scenario())
    finally:
        srv.close()


def test_dev_task_deadline_pauses_instead_of_error() -> None:
    """关联开发任务的长任务超时应落为可续跑的 run.paused，而非不可恢复的 run.error。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(2)
    port = srv.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            try:
                conn.recv(4096)
                time.sleep(10)
            except OSError:
                pass
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    threading.Thread(target=serve, daemon=True).start()

    async def scenario() -> None:
        mgr = RunManager()
        queue = asyncio.Queue(maxsize=32)
        loop = asyncio.get_running_loop()
        agent = build_agent(
            model=_StallingModel(url=f"http://127.0.0.1:{port}/chat"),
            checkpointer=InMemorySaver(),
        )
        ctx = AgentContext(
            task_name="dev-timeout-test",
            trigger="api",
            allow_write=False,
            dev_task_id="task-timeout-1",
            max_run_duration_seconds=1,
        )
        started = time.perf_counter()
        handle = mgr.start(
            owner="conn-1",
            instruction="hello",
            task_name="dev-timeout-test",
            thread_id="dev-timeout-thread",
            agent=agent,
            queue=queue,
            loop=loop,
            ctx=ctx,
        )
        events = []
        while True:
            event = await asyncio.wait_for(queue.get(), timeout=4.0)
            events.append(event)
            if event.type in ("run.end", "run.cancelled", "run.error", "run.paused"):
                break
        assert events[-1].type == "run.paused"
        assert "总时限" in events[-1].reason
        assert time.perf_counter() - started < 4.5
        await asyncio.wait_for(handle.task, timeout=2.0)

    try:
        asyncio.run(scenario())
    finally:
        srv.close()

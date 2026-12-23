"""Phase 10：运行时设置热加载、工具组禁用不可见与拒调、数据清理测试。"""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import agent.config as cfg_mod
import runtime.server as server_mod
from agent.context import AgentContext
from agent.middleware.custom import ContextInjectionMiddleware, TaskGateMiddleware
from runtime.storage import RuntimeStore


def test_runtime_settings_put_and_hot_reload(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("KEEP_ME=hello\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "APP_HOME", tmp_path)
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)

    orig_calls = cfg_mod.RUNTIME.max_model_calls
    orig_groups = cfg_mod.RUNTIME.disabled_tool_groups
    orig_budget = cfg_mod.RUNTIME.context_input_budget
    orig_env = {k: os.environ.get(k) for k in ("KEEP_ME", "MAX_MODEL_CALLS", "CONTEXT_INPUT_BUDGET", "DISABLED_TOOL_GROUPS")}
    try:
        with TestClient(server_mod.app) as client:
            monkeypatch.setattr(server_mod.app.state, "desktop_access", None, raising=False)
            r = client.put("/settings/runtime", json={
                "max_model_calls": 42,
                "context_input_budget": 12000,
                "disabled_tool_groups": ["web", "chart"],
            })
            assert r.status_code == 200
            data = r.json()
            assert data["max_model_calls"] == 42
            assert data["context_input_budget"] == 12000
            assert data["disabled_tool_groups"] == ["chart", "web"]
            env_text = env_file.read_text(encoding="utf-8")
            assert "KEEP_ME=hello" in env_text
            assert "MAX_MODEL_CALLS=42" in env_text
            assert "DISABLED_TOOL_GROUPS=chart,web" in env_text

            # 非法值返回 422
            bad = client.put("/settings/runtime", json={"max_model_calls": 0})
            assert bad.status_code == 422
    finally:
        object.__setattr__(cfg_mod.RUNTIME, "max_model_calls", orig_calls)
        object.__setattr__(cfg_mod.RUNTIME, "disabled_tool_groups", orig_groups)
        object.__setattr__(cfg_mod.RUNTIME, "context_input_budget", orig_budget)
        for k, v in orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_disabled_tool_group_hidden_and_blocked(monkeypatch):
    orig_groups = cfg_mod.RUNTIME.disabled_tool_groups
    try:
        object.__setattr__(cfg_mod.RUNTIME, "disabled_tool_groups", ("chart",))
        assert "generate_chart" in cfg_mod.disabled_tool_names()

        # 1. ContextInjectionMiddleware 过滤掉被禁用工具（不可见）
        ctx = AgentContext(task_name="画图", trigger="api")
        fake_chart = SimpleNamespace(name="generate_chart", description="chart")
        fake_read = SimpleNamespace(name="read_file", description="read")

        class _Req:
            def __init__(self):
                self.messages = [HumanMessage(content="请画图")]
                self.system_message = SystemMessage(content="sys")
                self.tools = [fake_chart, fake_read]
                self.runtime = SimpleNamespace(context=ctx, store=None)

            def override(self, **kwargs):
                return SimpleNamespace(**kwargs)

        captured = {}
        ContextInjectionMiddleware().wrap_model_call(_Req(), lambda r: captured.setdefault("req", r))
        tool_names = [t.name for t in captured["req"].tools]
        assert "generate_chart" not in tool_names
        assert "read_file" in tool_names

        # 2. TaskGateMiddleware 直接拒调被禁用工具
        state = {
            "messages": [
                HumanMessage(content="请画图"),
                AIMessage(content="", tool_calls=[{"id": "c1", "name": "generate_chart", "args": {}}]),
            ]
        }
        blocked = TaskGateMiddleware().after_model(state, SimpleNamespace(context=ctx))
        assert blocked is not None
        assert blocked["messages"][0].status == "error"
        assert "禁用" in blocked["messages"][0].content
    finally:
        object.__setattr__(cfg_mod.RUNTIME, "disabled_tool_groups", orig_groups)


def test_data_usage_and_cleanup_older_than(tmp_path, monkeypatch):
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    now = time.time()
    store.start_run(run_id="r-old", thread_id="t1", task_name="旧", trigger="api", instruction="old", started_at=now - 40 * 86400)
    store.finish_run("r-old", status="succeeded", output="ok")
    store.start_run(run_id="r-new", thread_id="t1", task_name="新", trigger="api", instruction="new", started_at=now - 2 * 86400)
    store.finish_run("r-new", status="succeeded", output="ok")
    store.start_run(run_id="r-run", thread_id="t2", task_name="跑", trigger="api", instruction="run", started_at=now - 40 * 86400)

    assert store.cleanup_runs_older_than(30) == 1
    assert store.get_run("r-old") is None
    assert store.get_run("r-new") is not None
    assert store.get_run("r-run") is not None

    monkeypatch.setattr(server_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server_mod, "start_scheduler", lambda *a, **k: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda *a, **k: None)
    with TestClient(server_mod.app) as client:
        monkeypatch.setattr(server_mod.app.state, "desktop_access", None, raising=False)
        monkeypatch.setattr(server_mod.app.state, "runtime_store", store, raising=False)
        usage = client.get("/data/usage")
        assert usage.status_code == 200
        assert usage.json()["total_bytes"] > 0

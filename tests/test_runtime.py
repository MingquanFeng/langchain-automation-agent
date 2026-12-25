"""
命令行入口的测试。

覆盖两个曾经失效的命令行开关：
- --no-schedule：调度器开关
- --reload：开发模式热重载

这些测试要守住的是「命令行的意图真的传到了运行配置里」，
而不是中间某个环节恰好没出问题。
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def test_model_probe_classifies_bad_key_without_exposing_provider_error(monkeypatch):
    """供应商异常可能含凭据；测试结果只返回固定诊断，不回传原文。"""
    from agent.config import ModelConfig

    class AuthenticationError(Exception):
        pass

    def fail(_self):
        raise AuthenticationError("api_key=test-only-secret")

    monkeypatch.setattr(ModelConfig, "build", fail)
    result = ModelConfig(provider="openai", api_key="test-only-secret").probe()
    assert result == {
        "connection": "failed", "tools": "unknown",
        "message": "API Key 无效或没有访问当前模型的权限。",
    }
    assert "test-only-secret" not in str(result)


def test_stepfun_provider_uses_openai_compat_and_default_base_url(monkeypatch):
    """阶跃星辰走 OpenAI 兼容接口，未填地址时使用官方默认端点，空 Key 探测直接报错。"""
    import langchain.chat_models
    from agent.config import ModelConfig

    captured: dict = {}

    def fake_init_chat_model(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(langchain.chat_models, "init_chat_model", fake_init_chat_model)
    ModelConfig(provider="stepfun", model="step-3.5-flash", api_key="test-key", base_url="").build()
    assert captured["model_provider"] == "openai"
    assert captured["model"] == "step-3.5-flash"
    assert captured["base_url"] == "https://api.stepfun.com/v1"

    ModelConfig(
        provider="stepfun", model="step-3.5-flash", api_key="test-key", base_url="https://custom.stepfun.test/v1"
    ).build()
    assert captured["base_url"] == "https://custom.stepfun.test/v1"

    missing_key = ModelConfig(provider="stepfun", model="step-3.5-flash", api_key="").probe()
    assert missing_key["connection"] == "failed"


def test_mimo_provider_uses_openai_compat_and_default_base_url(monkeypatch):
    """小米 MiMo 走 OpenAI 兼容接口，未填地址时使用官方默认端点，空 Key 探测直接报错。"""
    import langchain.chat_models
    from agent.config import ModelConfig

    captured: dict = {}

    def fake_init_chat_model(**kwargs):
        captured.update(kwargs)
        return object()

    monkeypatch.setattr(langchain.chat_models, "init_chat_model", fake_init_chat_model)
    ModelConfig(provider="mimo", model="mimo-v2.6-flash", api_key="test-key", base_url="").build()
    assert captured["model_provider"] == "openai"
    assert captured["model"] == "mimo-v2.6-flash"
    assert captured["base_url"] == "https://api.xiaomimimo.com/v1"

    ModelConfig(
        provider="mimo", model="mimo-v2.6-pro", api_key="test-key", base_url="https://token-plan-cn.xiaomimimo.com/v1"
    ).build()
    assert captured["base_url"] == "https://token-plan-cn.xiaomimimo.com/v1"

    missing_key = ModelConfig(provider="mimo", model="mimo-v2.6-flash", api_key="").probe()
    assert missing_key["connection"] == "failed"


def test_model_probe_real_client_rejects_bad_key_without_leaking_it(monkeypatch):
    """真实 OpenAI 兼容客户端收到本机 401 后，只返回可读诊断。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    from agent.config import ModelConfig

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = b'{"error":{"message":"api_key=test-only-secret","type":"invalid_request_error"}}'
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever)
    worker.start()
    try:
        result = ModelConfig(
            provider="openai", model="test-model", api_key="test-only-secret",
            base_url=f"http://127.0.0.1:{server.server_port}/v1", request_timeout=2,
        ).probe()
        assert result["connection"] == "failed"
        assert "API Key 无效" in result["message"]
        assert "test-only-secret" not in str(result)
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)


def test_model_probe_distinguishes_connection_from_tool_call(monkeypatch):
    """普通对话连接成功但模型没有返回工具调用时，不能误报 Agent 可用。"""
    from langchain_core.messages import AIMessage
    from agent.config import ModelConfig

    class FakeModel:
        tool_calls = []

        def invoke(self, _prompt):
            return AIMessage(content="OK", tool_calls=self.tool_calls)

        def bind_tools(self, tools):
            assert tools[0].name == "axu_capability_probe"
            return self

    model = FakeModel()
    monkeypatch.setattr(ModelConfig, "build", lambda _self: model)
    config = ModelConfig(provider="openai", api_key="test-key")
    assert config.probe()["tools"] == "failed"
    model.tool_calls = [{"name": "axu_capability_probe", "args": {"value": "ready"}, "id": "probe-1"}]
    assert config.probe() == {
        "connection": "ok", "tools": "ok", "message": "连接和工具调用测试通过。",
    }


# ---------- 命令行覆盖通道 ----------


def test_cli_override_beats_env(monkeypatch):
    """命令行覆盖优先于普通环境变量。"""
    from agent.config import _env, set_cli_override

    monkeypatch.setenv("SCHEDULER_ENABLED", "1")
    monkeypatch.delenv("__CLI_SCHEDULER_ENABLED__", raising=False)

    # 没有覆盖时读环境变量
    assert _env("SCHEDULER_ENABLED", "1") == "1"

    set_cli_override("SCHEDULER_ENABLED", "0")
    try:
        assert _env("SCHEDULER_ENABLED", "1") == "0"
    finally:
        monkeypatch.delenv("__CLI_SCHEDULER_ENABLED__", raising=False)


def test_cli_override_survives_config_reload(monkeypatch):
    """回归防护：--no-schedule 曾经完全失效。

    原因：config.py 用 load_dotenv(override=True)，
    .env 里的 SCHEDULER_ENABLED=1 会盖掉命令行设进去的值，
    结果 reload 之后 RUNTIME.scheduler_enabled 仍然是 True，
    调度器照常启动。

    现在命令行覆盖走独立前缀的键，
    .env 碰不到它，reload 也不会清掉它。
    """
    import agent.config as config

    # 模拟 .env 里那行 SCHEDULER_ENABLED=1
    monkeypatch.setenv("SCHEDULER_ENABLED", "1")
    monkeypatch.delenv("__CLI_SCHEDULER_ENABLED__", raising=False)

    config.set_cli_override("SCHEDULER_ENABLED", "0")
    try:
        importlib.reload(config)
        assert config.RUNTIME.scheduler_enabled is False
    finally:
        monkeypatch.delenv("__CLI_SCHEDULER_ENABLED__", raising=False)
        importlib.reload(config)


# ---------- --reload 的启动方式 ----------


def test_reload_mode_passes_import_string(monkeypatch):
    """回归防护：--reload 曾经直接把服务对象交给 uvicorn。

    uvicorn 开启 reload（或 workers）时要求应用以
    「模块:属性」的导入字符串传入，传对象它会直接 sys.exit(1)，
    命令行表现为「启动一下就没了」。
    """
    import runtime.__main__ as entry

    captured: dict = {}

    def fake_run(target, **kwargs):
        captured["target"] = target
        captured["reload"] = kwargs.get("reload")

    monkeypatch.setattr(entry.uvicorn, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["runtime", "--reload"])

    entry.main()

    assert captured["reload"] is True
    assert captured["target"] == "runtime.server:app"


def test_normal_mode_passes_app_object(monkeypatch):
    """不开 reload 时仍然直接传应用对象，不走导入字符串。"""
    import runtime.__main__ as entry

    captured: dict = {}

    def fake_run(target, **kwargs):
        captured["target"] = target
        captured["reload"] = kwargs.get("reload")

    monkeypatch.setattr(entry.uvicorn, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["runtime"])

    entry.main()

    assert captured["reload"] is False
    assert captured["target"] is not "runtime.server:app"


def test_desktop_mode_enforces_loopback_and_disables_reload(monkeypatch):
    """桌面托管凭证模式下只允许监听 127.0.0.1 且禁用热重载。"""
    import pytest
    import runtime.__main__ as entry

    for bad_argv in (
        ["runtime", "--host", "0.0.0.0", "--no-schedule"],
        ["runtime", "--host", "127.0.0.1", "--reload"],
    ):
        monkeypatch.setattr(sys, "argv", bad_argv)
        with pytest.raises(SystemExit) as exc:
            entry.main(desktop_credentials=("a" * 64, "b" * 64))
        assert exc.value.code == 2

    captured: dict = {}

    def fake_run(target, **kwargs):
        captured["target"] = target
        captured["host"] = kwargs.get("host")
        captured["port"] = kwargs.get("port")
        captured["reload"] = kwargs.get("reload")

    monkeypatch.setattr(entry.uvicorn, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["runtime", "--host", "127.0.0.1", "--port", "60123"])
    try:
        entry.main(desktop_credentials=("a" * 64, "b" * 64))
        assert captured["host"] == "127.0.0.1"
        assert captured["port"] == 60123
        assert captured["reload"] is False
        assert captured["target"].state.desktop_access.token == "a" * 64
        assert captured["target"].state.desktop_access.readiness == "b" * 64
        import runtime.server as server
        assert server.RUNTIME.scheduler_enabled is False
    finally:
        if "target" in captured:
            captured["target"].state.desktop_access = None
        monkeypatch.delenv("__CLI_SCHEDULER_ENABLED__", raising=False)
        import agent.config as config
        importlib.reload(config)


def test_scheduler_refresh_keeps_running_instance_and_skips_stale_triggers(monkeypatch):
    """更新任务不重建调度线程；休眠过久的触发不会补执行。"""
    from datetime import datetime, timedelta, timezone
    from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_MISSED
    from apscheduler.executors.base import run_job
    import runtime.scheduler as scheduler_mod
    from runtime.tasks import ScheduledTask

    executed = []
    monkeypatch.setattr(scheduler_mod, "_execute", lambda task: executed.append(task.name))
    first = ScheduledTask(name="first", cron="0 0 1 1 *", instruction="只读")
    second = ScheduledTask(name="second", cron="0 0 1 1 *", instruction="只读")
    try:
        instance = scheduler_mod.start_scheduler([first])
        assert scheduler_mod.start_scheduler([second]) is instance
        assert instance.get_job("first") is None
        job = instance.get_job("second")
        assert job is not None
        assert job.max_instances == 1
        assert job.coalesce is True

        stale = datetime.now(timezone.utc) - timedelta(minutes=5)
        events = run_job(job, "default", [stale], scheduler_mod.__name__)
        assert [event.code for event in events] == [EVENT_JOB_MISSED]
        assert executed == []

        current = datetime.now(timezone.utc)
        events = run_job(job, "default", [current], scheduler_mod.__name__)
        assert [event.code for event in events] == [EVENT_JOB_EXECUTED]
        assert executed == ["second"]
    finally:
        scheduler_mod.stop_scheduler()


def test_disabled_scheduler_task_edit_does_not_start_background_work(monkeypatch):
    """独立服务关闭调度开关时，修改配置不能暗中启动后台任务。"""
    from dataclasses import replace
    from starlette.requests import Request
    import runtime.server as server

    saved = []
    monkeypatch.setattr(server, "RUNTIME", replace(server.RUNTIME, scheduler_enabled=False))
    monkeypatch.setattr(server, "add_task", lambda task: saved.append(task))
    monkeypatch.setattr(server, "remove_task", lambda name: saved.append(name) or True)
    monkeypatch.setattr(server, "start_scheduler", lambda: (_ for _ in ()).throw(AssertionError("调度器不应启动")))
    request = Request({"type": "http", "app": server.app})
    monkeypatch.setattr(server.app.state, "desktop_access", None)

    result = server.create_task(server.ScheduledTaskRequest(
        name="offline", cron="0 9 * * *", instruction="只读检查", allow_write=False,
    ), request)
    assert result["created"] == "offline"
    assert server.delete_task("offline", request)["ok"] is True
    assert len(saved) == 2


def test_sidecar_entrypoint_validates_and_strips_credentials(monkeypatch):
    """sidecar 入口校验 64 位十六进制凭证，并在导入 runtime 前从环境移除。"""
    import os
    import runpy
    import types
    import pytest

    sidecar_path = Path(__file__).resolve().parent.parent / "desktop" / "runtime_sidecar.py"

    monkeypatch.setenv("AUTOMATION_AGENT_SIDECAR_TOKEN", "short")
    monkeypatch.setenv("AUTOMATION_AGENT_SIDECAR_READINESS", "b" * 64)
    with pytest.raises(SystemExit, match="缺少有效的桌面运行时启动凭证"):
        runpy.run_path(str(sidecar_path), run_name="__main__")

    received: dict = {}
    fake_main_mod = types.ModuleType("runtime.__main__")

    def fake_main(*, desktop_credentials=None):
        received["desktop_credentials"] = desktop_credentials
        received["token_in_env"] = "AUTOMATION_AGENT_SIDECAR_TOKEN" in os.environ
        received["readiness_in_env"] = "AUTOMATION_AGENT_SIDECAR_READINESS" in os.environ

    fake_main_mod.main = fake_main
    monkeypatch.setitem(sys.modules, "runtime.__main__", fake_main_mod)
    monkeypatch.setenv("AUTOMATION_AGENT_SIDECAR_TOKEN", "a" * 64)
    monkeypatch.setenv("AUTOMATION_AGENT_SIDECAR_READINESS", "b" * 64)

    runpy.run_path(str(sidecar_path), run_name="__main__")

    assert received == {
        "desktop_credentials": ("a" * 64, "b" * 64),
        "token_in_env": False,
        "readiness_in_env": False,
    }


def test_thread_registry_enforces_global_max_concurrent():
    """全局并发上限生效时，不同会话超限必须立即报忙而不静默排队。"""
    import pytest
    from runtime.concurrency import RunBusyError, ThreadRegistry

    registry = ThreadRegistry(max_concurrent=1)
    lease = registry.claim("thread-a")
    with pytest.raises(RunBusyError, match="并发运行数已达上限"):
        registry.claim("thread-b")
    lease.release()
    lease_b = registry.claim("thread-b")
    lease_b.release()


def test_scheduler_records_missed_jobs_without_replaying():
    """调度器收到 EVENT_JOB_MISSED 时只记录不补跑。"""
    from apscheduler.events import EVENT_JOB_MISSED
    from runtime.scheduler import _MISSED_JOBS, _on_scheduler_event, list_missed_jobs

    _MISSED_JOBS.clear()
    fake_event = type("Missed", (), {
        "code": EVENT_JOB_MISSED,
        "job_id": "daily_digest",
        "scheduled_run_time": "2026-12-09 09:00:00",
    })()
    _on_scheduler_event(fake_event)
    missed = list_missed_jobs()
    assert len(missed) == 1
    assert missed[0]["id"] == "daily_digest"
    assert missed[0]["scheduled_run_time"] == "2026-12-09 09:00:00"
    assert missed[0]["status"] == "pending"
    assert missed[0]["missed_id"]


def test_desktop_scheduler_requires_explicit_authorization(tmp_path, monkeypatch):
    """桌面托管模式默认禁用调度与 /tasks 变更；显式授权后才允许启用。"""
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from runtime import server as server_mod
    from runtime import storage as storage_mod
    from runtime import tasks as tasks_mod

    store = storage_mod.RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    monkeypatch.setattr(server_mod, "get_runtime_store", lambda: store)
    monkeypatch.setattr(server_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(server_mod, "RUNTIME", replace(server_mod.RUNTIME, scheduler_enabled=True))
    monkeypatch.setattr(tasks_mod, "TASKS", [])
    monkeypatch.setattr(server_mod, "start_scheduler", lambda: None)
    monkeypatch.setattr(server_mod, "stop_scheduler", lambda: None)
    monkeypatch.setattr(server_mod, "resolve_workspace", lambda *_args, **_kwargs: tmp_path)

    access = server_mod.DesktopAccess(token="test-desktop-token", readiness="ready-123")
    headers = {"Authorization": "Bearer test-desktop-token", "X-Agent-Workspace": str(tmp_path)}

    monkeypatch.delenv("AUTOMATION_AGENT_DESKTOP_SCHEDULE", raising=False)
    server_mod.app.state.desktop_access = access
    try:
        with TestClient(server_mod.app) as client:
            assert client.get("/health").json()["scheduler"] is False
            denied = client.post(
                "/tasks",
                headers=headers,
                json={"name": "t1", "cron": "0 9 * * *", "instruction": "hi"},
            )
            assert denied.status_code == 403
            assert client.put(
                "/tasks/t1",
                headers=headers,
                json={"name": "t1", "cron": "0 10 * * *", "instruction": "hi2"},
            ).status_code == 403
            assert client.post("/tasks/t1/run", headers=headers).status_code == 403

        triggered: list[tuple[str, str | None]] = []
        monkeypatch.setattr(
            "runtime.scheduler._execute",
            lambda task, *, workspace=None: triggered.append((task.name, workspace)),
        )
        monkeypatch.setenv("AUTOMATION_AGENT_DESKTOP_SCHEDULE", "1")
        server_mod.app.state.desktop_access = access
        with TestClient(server_mod.app) as client:
            assert client.get("/health").json()["scheduler"] is True
            created = client.post(
                "/tasks",
                headers=headers,
                json={"name": "t1", "cron": "0 9 * * *", "instruction": "hi"},
            )
            assert created.status_code == 200

            updated = client.put(
                "/tasks/t1",
                headers=headers,
                json={"name": "t1_renamed", "cron": "0 10 * * *", "instruction": "hi2", "allow_write": True, "enabled": False},
            )
            assert updated.status_code == 200
            assert updated.json()["updated"] == "t1_renamed"
            assert updated.json()["enabled"] is False
            tasks = client.get("/tasks", headers=headers).json()
            assert len(tasks) == 1 and tasks[0]["name"] == "t1_renamed" and tasks[0]["enabled"] is False

            manual = client.post("/tasks/t1_renamed/run", headers=headers)
            assert manual.status_code == 200
            assert manual.json()["started"] == "t1_renamed"
            assert client.post("/tasks/missing/run", headers=headers).status_code == 404
            assert client.put(
                "/tasks/missing",
                headers=headers,
                json={"name": "missing", "cron": "0 9 * * *", "instruction": "hi"},
            ).status_code == 404

            removed = client.delete("/tasks/t1_renamed", headers=headers)
            assert removed.status_code == 200
            assert client.get("/tasks", headers=headers).json() == []
    finally:
        server_mod.app.state.desktop_access = None


def test_desktop_entrypoint_respects_schedule_authorization(monkeypatch):
    """桌面入口在授权后台调度后应开启 SCHEDULER_ENABLED，未授权时保持禁用。"""
    import agent.config
    from runtime.__main__ import _apply_schedule_override

    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(agent.config, "set_cli_override", lambda k, v: calls.append((k, v)))

    monkeypatch.delenv("AUTOMATION_AGENT_DESKTOP_SCHEDULE", raising=False)
    _apply_schedule_override(agent.config, no_schedule=False, desktop_mode=True)
    assert calls[-1] == ("SCHEDULER_ENABLED", "0")

    monkeypatch.setenv("AUTOMATION_AGENT_DESKTOP_SCHEDULE", "1")
    _apply_schedule_override(agent.config, no_schedule=False, desktop_mode=True)
    assert calls[-1] == ("SCHEDULER_ENABLED", "1")

    _apply_schedule_override(agent.config, no_schedule=True, desktop_mode=True)
    assert calls[-1] == ("SCHEDULER_ENABLED", "0")


def test_scheduler_cross_process_lock_and_missed_job_confirm(tmp_path, monkeypatch):
    """跨进程锁阻止双调度器启动；错过触发支持人工确认补跑或忽略。"""
    import fcntl
    import os
    import threading
    from apscheduler.events import EVENT_JOB_MISSED
    from agent import config as config_mod
    from runtime import scheduler as scheduler_mod
    from runtime.tasks import ScheduledTask

    monkeypatch.setattr(config_mod, "APP_HOME", tmp_path)
    lock_file = tmp_path / "scheduler.lock"
    fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        try:
            scheduler_mod.start_scheduler([])
            raise AssertionError("应因锁被占用而拒绝启动第二个调度器")
        except RuntimeError as exc:
            assert "跨进程锁" in str(exc)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    scheduler_mod._MISSED_JOBS.clear()
    task = ScheduledTask(name="daily_digest", cron="0 9 * * *", instruction="汇总待办", enabled=True)
    monkeypatch.setattr(scheduler_mod, "all_tasks", lambda: [task])
    ran = threading.Event()
    monkeypatch.setattr(
        scheduler_mod,
        "run_task",
        lambda **kwargs: (ran.set() or {"output": "done"}),
    )

    scheduler_mod._on_scheduler_event(type("Missed", (), {
        "code": EVENT_JOB_MISSED,
        "job_id": "daily_digest",
        "scheduled_run_time": "2026-12-10 09:00:00",
    })())
    missed_id = scheduler_mod.list_missed_jobs()[-1]["missed_id"]
    replayed = scheduler_mod.confirm_missed_job(missed_id, action="replay")
    assert replayed["status"] == "replayed"
    assert ran.wait(timeout=2.0)

    scheduler_mod._on_scheduler_event(type("Missed", (), {
        "code": EVENT_JOB_MISSED,
        "job_id": "daily_digest",
        "scheduled_run_time": "2026-12-10 10:00:00",
    })())
    dismiss_id = scheduler_mod.list_missed_jobs()[-1]["missed_id"]
    dismissed = scheduler_mod.confirm_missed_job(dismiss_id, action="dismiss")
    assert dismissed["status"] == "dismissed"


def test_p8_test_mode_desktop_entrypoint_disables_scheduler(monkeypatch):
    import runtime.__main__ as main_mod
    from runtime import server as server_mod

    monkeypatch.setenv("AUTOMATION_AGENT_TEST_MODE", "1")
    monkeypatch.setenv("AUTOMATION_AGENT_DESKTOP_SCHEDULE", "1")
    monkeypatch.setattr("sys.argv", ["runtime", "--no-schedule", "--host", "127.0.0.1", "--port", "0"])
    monkeypatch.setattr(main_mod.uvicorn, "run", lambda *a, **kw: None)
    main_mod.main()
    assert server_mod.desktop_schedule_authorized(server_mod.app) is False


def test_scheduler_execute_creates_new_thread_each_run(tmp_path, monkeypatch):
    """同一条定时任务每次触发应新开独立会话，不再复用旧 thread_id 无限堆叠历史。"""
    from runtime import scheduler as scheduler_mod
    from runtime.tasks import ScheduledTask

    monkeypatch.setattr(scheduler_mod, "_scheduler_lock_dir", lambda: tmp_path)
    seen_threads: list[str] = []

    def fake_run_task(**kwargs):
        seen_threads.append(kwargs["thread_id"])
        return {"output": "ok"}

    monkeypatch.setattr(scheduler_mod, "run_task", fake_run_task)
    task = ScheduledTask(name="daily-digest", cron="0 9 * * *", instruction="汇总待办", allow_write=False)

    scheduler_mod._execute(task)
    scheduler_mod._execute(task)

    assert len(seen_threads) == 2
    assert seen_threads[0].startswith("cron-daily-digest-")
    assert seen_threads[1].startswith("cron-daily-digest-")
    assert seen_threads[0] != seen_threads[1]


def test_run_task_records_stream_events(tmp_path, monkeypatch):
    """run_task 在 agent 支持 stream 时应持久化 tool.start / tool.end 供后台进度展示。"""
    from langchain_core.messages import AIMessage
    from runtime import runner as runner_mod
    from runtime.storage import RuntimeStore

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    monkeypatch.setattr(runner_mod, "get_runtime_store", lambda: store)

    class StreamingFakeAgent:
        def stream(self, _inputs, _config, *, context=None, stream_mode=None):
            yield ("custom", {"type": "tool.start", "name": "fetch_web_page", "call_id": "c1", "args": {"url": "https://example.com"}})
            yield ("custom", {"type": "tool.end", "name": "fetch_web_page", "call_id": "c1", "ok": True, "duration_ms": 120})
            yield ("values", {"messages": [AIMessage(content="完成抓取")]})

    monkeypatch.setattr(runner_mod, "get_agent", lambda: StreamingFakeAgent())

    result = runner_mod.run_task(instruction="抓取网页", trigger="schedule", thread_id="cron-test-1")
    events = store.list_run_events(result["run_id"], after_sequence=0)
    assert events is not None
    assert [e["type"] for e in events] == ["tool.start", "tool.end"]
    assert events[0]["name"] == "fetch_web_page"
    assert events[1]["duration_ms"] == 120


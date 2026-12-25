"""notify 多渠道投递、格式适配与设置接口测试。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent.config import RUNTIME
from agent.tools import notify as notify_mod
from runtime import server as server_mod


def test_format_payload_platforms():
    assert notify_mod._format_payload("正文", "标题", "feishu") == {
        "msg_type": "text",
        "content": {"text": "标题\n正文"},
    }
    assert notify_mod._format_payload("正文", "标题", "dingtalk") == {
        "msgtype": "text",
        "text": {"content": "标题\n正文"},
    }
    assert notify_mod._format_payload("正文", "标题", "wecom") == {
        "msgtype": "text",
        "text": {"content": "标题\n正文"},
    }
    assert notify_mod._format_payload("正文", "标题", "slack") == {
        "text": "标题\n正文",
    }


def test_deliver_channels(monkeypatch):
    posted = []

    class FakeResp:
        status_code = 200

        def raise_for_status(self):
            return None

    def fake_post(url, json):
        posted.append((url, json))
        return FakeResp()

    desktop_calls = []
    monkeypatch.setattr(notify_mod._CLIENT, "post", fake_post)
    monkeypatch.setattr(notify_mod, "_deliver_desktop", lambda t, b: desktop_calls.append((t, b)) or True)
    monkeypatch.setattr(
        notify_mod,
        "RUNTIME",
        SimpleNamespace(notify_webhook="", notify_channel="terminal", notify_webhook_format="feishu"),
    )

    assert notify_mod._deliver("terminal", "hello", "t1") == "已输出到终端（未配置 webhook）"
    assert notify_mod._deliver("webhook", "hello", "t2") == "已输出到终端（未配置 webhook）"
    assert notify_mod._deliver("desktop", "hello", "t3") == "已发送桌面系统通知"
    assert desktop_calls == [("t3", "hello")]

    assert notify_mod._deliver("all", "hello", "t4") == "已发送桌面系统通知（未配置 webhook）"
    assert notify_mod._deliver(
        "all",
        "hello",
        "t5",
        webhook_url="https://example.com/hook",
        webhook_format="dingtalk",
    ) == "已发送桌面系统通知并推送到 webhook（HTTP 200）"
    assert posted == [
        ("https://example.com/hook", {"msgtype": "text", "text": {"content": "t5\nhello"}})
    ]


def test_runtime_notify_settings_and_test_endpoint(monkeypatch):
    from agent import config as config_mod

    monkeypatch.setattr(server_mod, "_update_env_file", lambda updates: None)
    monkeypatch.setattr(config_mod, "reload_runtime_config", lambda: RUNTIME)
    fake_rt = SimpleNamespace(
        max_model_calls=60,
        max_run_tokens=0,
        max_run_cost_usd=0.0,
        max_run_duration_seconds=0,
        context_input_budget=18000,
        recent_history_budget=8000,
        summary_max_chars=1800,
        disabled_tool_groups=(),
        notify_channel="desktop",
        notify_webhook_format="wecom",
        notify_webhook="",
    )
    monkeypatch.setattr(server_mod, "RUNTIME", fake_rt)

    client = TestClient(server_mod.app)
    resp = client.get("/settings/runtime")
    assert resp.status_code == 200
    data = resp.json()
    assert data["notify_channel"] == "desktop"
    assert data["notify_webhook_format"] == "wecom"
    assert data["notify_webhook_set"] is False

    bad = client.put("/settings/runtime", json={"notify_channel": "invalid"})
    assert bad.status_code == 422

    bad_url = client.put("/settings/runtime", json={"notify_webhook": "ftp://bad"})
    assert bad_url.status_code == 422

    test_res = client.post("/settings/notify/test", json={"notify_channel": "terminal"})
    assert test_res.status_code == 200
    assert test_res.json()["ok"] is True


def test_duplicate_succeeded_tool_loop_guard():
    """同一轮内相同参数重复调用 notify 或普通工具达到阈值时应触发防死循环熔断。"""
    from langchain_core.messages import ToolMessage
    from agent.context import AgentContext
    from agent.middleware.events import EventBridgeMiddleware

    mw = EventBridgeMiddleware()
    ctx = AgentContext(task_name="t", allow_write=True, allow_external_read=True)
    runtime = SimpleNamespace(context=ctx)

    def make_req(name, args, call_id):
        return SimpleNamespace(tool_call={"name": name, "args": args, "id": call_id}, runtime=runtime)

    ok_handler = lambda req: ToolMessage(content="ok", name=req.tool_call["name"], tool_call_id=req.tool_call["id"])

    # notify 相同参数第 1 次放行，第 2 次拦截
    r1 = mw.wrap_tool_call(make_req("notify", {"text": "hi", "title": "t"}, "n1"), ok_handler)
    assert r1.status != "error"
    r2 = mw.wrap_tool_call(make_req("notify", {"text": "hi", "title": "t"}, "n2"), ok_handler)
    assert r2.status == "error"
    assert "请勿重复调用" in str(r2.content)

    # fetch_web_page 相同参数前 2 次放行，第 3 次拦截
    assert mw.wrap_tool_call(make_req("fetch_web_page", {"url": "https://a.com"}, "f1"), ok_handler).status != "error"
    assert mw.wrap_tool_call(make_req("fetch_web_page", {"url": "https://a.com"}, "f2"), ok_handler).status != "error"
    f3 = mw.wrap_tool_call(make_req("fetch_web_page", {"url": "https://a.com"}, "f3"), ok_handler)
    assert f3.status == "error"
    assert "防重复循环保护" in str(f3.content)
    assert ctx.force_final_answer is True

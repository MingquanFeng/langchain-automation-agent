"""Skills 与 MCP Server 受控通用管理及安全边界测试。"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

import agent.mcp as mcp_mod
import agent.skills as skills_mod
from agent.context import AgentContext
from agent.middleware.custom import ContextInjectionMiddleware
from agent.tools.mcp_tool import call_mcp_tool
from agent.tools.risk import decide_tool_permission, supports_session_approval
from runtime import server as server_mod


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    app_home = tmp_path / "app_home"
    ws = tmp_path / "workspace"
    app_home.mkdir()
    ws.mkdir()
    monkeypatch.setattr(skills_mod, "APP_HOME", app_home)
    monkeypatch.setattr(mcp_mod, "APP_HOME", app_home)
    monkeypatch.setattr(server_mod, "DATA_DIR", ws)
    server_mod.app.state.desktop_access = None
    return app_home, ws


def test_workspace_skill_requires_explicit_enable_and_ignores_tool_results(isolated_env):
    _, ws = isolated_env
    skill_dir = ws / ".axu" / "skills" / "weekly_report"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: 周报整理\ndescription: 汇总本周进展\ntriggers: 周报\n---\n# 周报整理\n按要点整理。",
        encoding="utf-8",
    )

    with TestClient(server_mod.app) as client:
        items = client.get("/skills").json()
        ws_item = next(item for item in items if item["source"] == "workspace" and item["id"] == "weekly_report")
        assert ws_item["enabled"] is False
        assert ws_item["valid"] is True

        # 未启用前不会注入模型上下文
        assert skills_mod.skill_context_for("帮我写周报", workspace=ws) == ""

        # 显式启用后按本轮用户指令加载
        res = client.put("/skills/workspace/weekly_report", json={"enabled": True})
        assert res.status_code == 200
        assert res.json()["enabled"] is True

        loaded = skills_mod.skill_context_for("帮我写周报", workspace=ws)
        assert "[已加载 Skill：weekly_report" in loaded
        assert "按要点整理。" in loaded

        # 工具结果不能触发自定义 Skill
        request = SimpleNamespace(
            runtime=SimpleNamespace(context=AgentContext(workspace=ws), store=None),
            messages=[
                HumanMessage(content="你好"),
                ToolMessage(content="帮我写周报", tool_call_id="t1"),
            ],
            system_message=SystemMessage(content="系统规则"),
            tools=[],
        )
        request.override = lambda **kwargs: SimpleNamespace(**kwargs)
        captured = ContextInjectionMiddleware().wrap_model_call(request, lambda value: value)
        assert "weekly_report" not in captured.system_message.content

        # /capabilities 仅暴露已启用的 Skill
        caps = client.get("/capabilities").json()
        assert any(s["name"] == "weekly_report" for s in caps["skills"])


def test_skill_crud_and_validation(isolated_env):
    _, ws = isolated_env
    with TestClient(server_mod.app) as client:
        # 创建用户级 Skill
        created = client.post(
            "/skills",
            json={
                "id": "code_brief",
                "source": "user",
                "content": "# 代码简报\n总结核心变更。",
                "enabled": True,
            },
        )
        assert created.status_code == 200
        assert created.json()["enabled"] is True

        # 内置 Skill 可停用但不可删除
        assert client.delete("/skills/builtin/csv_analysis").status_code == 400
        toggled = client.put("/skills/builtin/csv_analysis", json={"enabled": False})
        assert toggled.status_code == 200
        assert skills_mod.skill_context_for("分析 sales.csv 并生成报告", workspace=ws) == ""
        assert client.put("/skills/builtin/csv_analysis", json={"enabled": True}).status_code == 200

        # 删除自定义 Skill
        assert client.delete("/skills/user/code_brief").status_code == 200
        assert all(item["id"] != "code_brief" for item in client.get("/skills").json())


def test_mcp_rejects_plaintext_credentials_and_enforces_approval(isolated_env, monkeypatch):
    app_home, _ = isolated_env
    with TestClient(server_mod.app) as client:
        # 拒绝 URL 内嵌密码与明文敏感请求头/环境变量
        bad_url = client.post(
            "/mcp/servers",
            json={"name": "bad_http", "transport": "streamable_http", "url": "https://user:secret@example.com/mcp"},
        )
        assert bad_url.status_code == 400

        bad_header = client.post(
            "/mcp/servers",
            json={
                "name": "bad_hdr",
                "transport": "streamable_http",
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "Bearer sk-1234567890abcdef1234"},
            },
        )
        assert bad_header.status_code == 400

        bad_env = client.post(
            "/mcp/servers",
            json={
                "name": "bad_stdio",
                "transport": "stdio",
                "command": "python3",
                "env": {"API_TOKEN": "plaintext-secret"},
            },
        )
        assert bad_env.status_code == 400

        # 允许 ${ENV_VAR} 引用
        monkeypatch.setenv("TEST_MCP_TOKEN", "super-secret-value-9999")
        good = client.post(
            "/mcp/servers",
            json={
                "name": "docs_srv",
                "transport": "streamable_http",
                "enabled": True,
                "url": "https://example.com/mcp",
                "headers": {"Authorization": "${TEST_MCP_TOKEN}"},
            },
        )
        assert good.status_code == 200

        # 落盘配置与模型上下文均不含真实密钥值
        saved_text = (app_home / "mcp-servers.json").read_text(encoding="utf-8")
        assert "super-secret-value-9999" not in saved_text
        assert "${TEST_MCP_TOKEN}" in saved_text
        ctx_text = mcp_mod.mcp_context_for()
        assert "docs_srv" in ctx_text
        assert "super-secret-value-9999" not in ctx_text
        assert "https://example.com/mcp" not in ctx_text

    # call_mcp_tool 始终需要逐次审批，不允许整轮 allow_write 或会话级放行
    assert decide_tool_permission("call_mcp_tool", allow_write=False) == "require_approval"
    assert decide_tool_permission("call_mcp_tool", allow_write=True) == "require_approval"
    assert supports_session_approval("call_mcp_tool") is False


def test_mcp_probe_and_tool_call_with_stub_session(isolated_env, monkeypatch):
    _, _ = isolated_env

    class _FakeSession:
        def __init__(self, read, write):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def initialize(self):
            return None

        async def list_tools(self):
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="search_docs",
                        description="搜索外部文档",
                        inputSchema={"properties": {"query": {"type": "string"}}},
                    )
                ]
            )

        async def call_tool(self, name, arguments):
            return SimpleNamespace(
                isError=False,
                content=[SimpleNamespace(text=f"ok:{name}:{arguments.get('query')} Bearer sk-secret1234567890abcdef")],
            )

    @asynccontextmanager
    async def _fake_stdio_client(params):
        yield (None, None)

    monkeypatch.setattr(mcp_mod, "ClientSession", _FakeSession)
    monkeypatch.setattr(mcp_mod, "stdio_client", _fake_stdio_client)

    with TestClient(server_mod.app) as client:
        res = client.post(
            "/mcp/servers",
            json={
                "name": "local_echo",
                "transport": "stdio",
                "enabled": False,
                "command": "python3",
                "args": ["-m", "fake_mcp"],
            },
        )
        assert res.status_code == 200

        probed = client.post("/mcp/servers/local_echo/probe")
        assert probed.status_code == 200
        body = probed.json()
        assert body["last_probe_status"] == "ok"
        assert body["cached_tools"][0]["name"] == "search_docs"

        # 未启用时拒绝调用
        disabled_msg = call_mcp_tool.invoke(
            {"server_name": "local_echo", "tool_name": "search_docs", "arguments_json": '{"query": "hi"}'}
        )
        assert "未启用" in disabled_msg

        # 启用后可调用并自动脱敏
        assert client.put("/mcp/servers/local_echo", json={"enabled": True}).status_code == 200
        ok_msg = call_mcp_tool.invoke(
            {"server_name": "local_echo", "tool_name": "search_docs", "arguments_json": '{"query": "hi"}'}
        )
        assert "ok:search_docs:hi" in ok_msg
        assert "sk-secret1234567890abcdef" not in ok_msg

        # 删除清理
        assert client.delete("/mcp/servers/local_echo").status_code == 200
        assert all(item["name"] != "local_echo" for item in client.get("/mcp/servers").json())


def test_mcp_keychain_secrets_crud_and_runtime_resolution(isolated_env, monkeypatch):
    """MCP 密钥通过 Keychain API 仅登记变量名，运行时按需解析，不返回或不落盘明文。"""
    import agent.secrets as secrets_mod

    app_home, _ = isolated_env
    monkeypatch.setattr(secrets_mod, "APP_HOME", app_home)
    monkeypatch.setattr(secrets_mod, "is_keychain_supported", lambda: True)

    fake_keychain: dict[str, str] = {}

    def _fake_set(account: str, value: str) -> None:
        fake_keychain[account] = value

    def _fake_get(account: str) -> str | None:
        return fake_keychain.get(account)

    def _fake_del(account: str) -> bool:
        return fake_keychain.pop(account, None) is not None

    monkeypatch.setattr(secrets_mod, "set_secret", _fake_set)
    monkeypatch.setattr(secrets_mod, "get_secret", _fake_get)
    monkeypatch.setattr(secrets_mod, "delete_secret", _fake_del)
    monkeypatch.setattr(mcp_mod, "get_secret", _fake_get)

    with TestClient(server_mod.app) as client:
        saved = client.post("/secrets/mcp", json={"name": "KC_MCP_TOKEN", "value": "kc-secret-987"})
        assert saved.status_code == 200
        assert saved.json() == {"name": "KC_MCP_TOKEN", "status": "saved"}

        listed = client.get("/secrets/mcp")
        assert listed.status_code == 200
        assert listed.json()["keys"] == ["KC_MCP_TOKEN"]
        assert "kc-secret-987" not in listed.text
        assert "kc-secret-987" not in (app_home / "keychain-keys.json").read_text(encoding="utf-8")

        # 运行时 ${KC_MCP_TOKEN} 自动回退从 Keychain 解析
        monkeypatch.delenv("KC_MCP_TOKEN", raising=False)
        resolved = mcp_mod._resolve_kv_runtime({"Authorization": "${KC_MCP_TOKEN}"})
        assert resolved == {"Authorization": "kc-secret-987"}

        deleted = client.delete("/secrets/mcp/KC_MCP_TOKEN")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert client.get("/secrets/mcp").json()["keys"] == []


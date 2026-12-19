"""阿序自主添加 Skill 与配置 MCP Server 工具的审批、安全与端到端测试。"""

from __future__ import annotations

import json
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

import agent.mcp as mcp_mod
import agent.skills as skills_mod
from agent.context import AgentContext
from agent.middleware.custom import ContextInjectionMiddleware
from agent.middleware.events import EventBridgeMiddleware
from agent.tools import ALL_TOOLS
from agent.tools.capabilities import configure_mcp_server, install_skill
from agent.tools.mcp_tool import call_mcp_tool
from agent.tools.risk import (
    SESSION_APPROVABLE_RISK_LEVELS,
    TOOL_RISK_LEVELS,
    decide_tool_permission,
    supports_approval_arg_edit,
    supports_session_approval,
)


@pytest.fixture
def isolated_cap_env(tmp_path, monkeypatch):
    app_home = tmp_path / "app_home"
    ws = tmp_path / "workspace"
    app_home.mkdir()
    ws.mkdir()
    monkeypatch.setattr(skills_mod, "APP_HOME", app_home)
    monkeypatch.setattr(mcp_mod, "APP_HOME", app_home)
    return app_home, ws


def _invoke_with_middleware(
    tool_obj,
    args: dict,
    *,
    ctx: AgentContext,
    call_id: str = "call_1",
):
    middleware = EventBridgeMiddleware()
    request = SimpleNamespace(
        tool_call={"name": tool_obj.name, "id": call_id, "args": args},
        runtime=SimpleNamespace(context=ctx, store=None),
        override=lambda **kwargs: SimpleNamespace(
            tool_call=kwargs.get("tool_call", {"name": tool_obj.name, "id": call_id, "args": args}),
            runtime=SimpleNamespace(context=ctx, store=None),
        ),
    )

    def _handler(req):
        output = tool_obj.invoke(req.tool_call["args"])
        return ToolMessage(content=str(output), name=tool_obj.name, tool_call_id=call_id)

    return middleware.wrap_tool_call(request, _handler)


def test_capability_tools_registered_as_strict_one_time_approval():
    tool_names = {t.name for t in ALL_TOOLS}
    assert "install_skill" in tool_names
    assert "configure_mcp_server" in tool_names

    for name in ("install_skill", "configure_mcp_server"):
        risk = TOOL_RISK_LEVELS[name]
        assert risk == "capability_config"
        assert risk not in SESSION_APPROVABLE_RISK_LEVELS
        assert supports_session_approval(name) is False
        assert supports_approval_arg_edit(name) is False
        assert decide_tool_permission(name, allow_write=False) == "require_approval"
        assert decide_tool_permission(name, allow_write=True) == "require_approval"
        assert decide_tool_permission(name, allow_write=False, execution_mode="readonly") == "deny"
        assert decide_tool_permission(name, allow_write=True, execution_mode="readonly") == "deny"


def test_readonly_mode_rejects_and_does_not_write(isolated_cap_env):
    app_home, ws = isolated_cap_env
    called = []
    ctx = AgentContext(
        workspace=ws,
        execution_mode="readonly",
        approval_handler=lambda *_args: called.append(True) or True,
    )

    res_skill = _invoke_with_middleware(
        install_skill,
        {
            "skill_id": "ro_skill",
            "source": "workspace",
            "content": "# 只读测试\n不应该落盘。",
            "enabled": True,
        },
        ctx=ctx,
    )
    assert res_skill.status == "error"
    assert "只读" in res_skill.content
    assert not (ws / ".axu" / "skills" / "ro_skill").exists()

    res_mcp = _invoke_with_middleware(
        configure_mcp_server,
        {
            "name": "ro_mcp",
            "transport": "streamable_http",
            "url": "https://example.com/mcp",
            "headers": {"Authorization": "${MCP_TOKEN}"},
        },
        ctx=ctx,
    )
    assert res_mcp.status == "error"
    assert "只读" in res_mcp.content
    assert not (app_home / "mcp-servers.json").exists()
    assert called == []


def test_unapproved_calls_do_not_persist_and_expose_full_preview(isolated_cap_env):
    app_home, ws = isolated_cap_env
    previews: list[tuple[str, dict]] = []

    def _reject(name: str, _call_id: str, preview_args: dict) -> bool:
        previews.append((name, preview_args))
        return False

    ctx = AgentContext(workspace=ws, approval_handler=_reject)

    skill_content = "---\nname: 会议纪要\ndescription: 整理会议结论\ntriggers: 纪要\n---\n# 会议纪要\n按行动项整理。"
    res_skill = _invoke_with_middleware(
        install_skill,
        {
            "skill_id": "meeting_notes",
            "source": "workspace",
            "content": skill_content,
            "enabled": True,
        },
        ctx=ctx,
        call_id="c_skill_reject",
    )
    assert res_skill.status == "error"
    assert "未批准" in res_skill.content
    assert not (ws / ".axu" / "skills" / "meeting_notes").exists()

    res_mcp = _invoke_with_middleware(
        configure_mcp_server,
        {
            "name": "repo_mcp",
            "transport": "stdio",
            "command": "python3",
            "command_args": ["-m", "demo_mcp"],
            "env": {"API_KEY": "${DEMO_API_KEY}"},
            "cwd": ".",
            "enabled": True,
        },
        ctx=ctx,
        call_id="c_mcp_reject",
    )
    assert res_mcp.status == "error"
    assert "未批准" in res_mcp.content
    assert not (app_home / "mcp-servers.json").exists()

    assert len(previews) == 2
    assert previews[0][0] == "install_skill"
    assert previews[0][1]["skill_id"] == "meeting_notes"
    assert previews[0][1]["source"] == "workspace"
    assert previews[0][1]["enabled"] is True
    assert previews[0][1]["content"] == skill_content

    assert previews[1][0] == "configure_mcp_server"
    assert previews[1][1]["name"] == "repo_mcp"
    assert previews[1][1]["transport"] == "stdio"
    assert previews[1][1]["command"] == "python3"
    assert previews[1][1]["args"] == ["-m", "demo_mcp"]
    assert previews[1][1]["env_vars"] == ["DEMO_API_KEY"]
    assert "sandbox" in previews[1][1] and previews[1][1]["sandbox"]


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {
            "name": "bad_hdr_bearer",
            "transport": "streamable_http",
            "url": "https://example.com/mcp",
            "headers": {"Authorization": "Bearer sk-1234567890abcdef1234"},
        },
        {
            "name": "bad_hdr_literal",
            "transport": "streamable_http",
            "url": "https://example.com/mcp",
            "headers": {"X-Custom": "plain-value"},
        },
        {
            "name": "bad_env_lowercase",
            "transport": "stdio",
            "command": "python3",
            "env": {"TOKEN": "${lower_case_var}"},
        },
        {
            "name": "bad_env_secret",
            "transport": "stdio",
            "command": "python3",
            "env": {"API_TOKEN": "raw-secret-123"},
        },
    ],
)
def test_configure_mcp_rejects_plaintext_or_non_placeholder_secrets(isolated_cap_env, bad_kwargs):
    app_home, ws = isolated_cap_env
    called = []
    ctx = AgentContext(
        workspace=ws,
        approval_handler=lambda *_args: called.append(True) or True,
    )

    res = _invoke_with_middleware(configure_mcp_server, bad_kwargs, ctx=ctx)
    assert res.status == "error"
    assert "${ENV_VAR}" in res.content
    assert called == []
    assert not (app_home / "mcp-servers.json").exists()

    with pytest.raises(ValueError, match="ENV_VAR"):
        configure_mcp_server.invoke(bad_kwargs)


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com/SKILL.md",
        "https://user:pass@example.com/SKILL.md",
        "https://127.0.0.1/SKILL.md",
        "https://localhost/SKILL.md",
        "https://169.254.169.254/latest/meta-data",
        "https://10.0.0.1/SKILL.md",
        "https://internal.local/SKILL.md",
    ],
)
def test_install_skill_blocks_ssrf_urls(isolated_cap_env, bad_url):
    _, ws = isolated_cap_env
    called = []
    ctx = AgentContext(
        workspace=ws,
        approval_handler=lambda *_args: called.append(True) or True,
    )

    res = _invoke_with_middleware(
        install_skill,
        {"skill_id": "ssrf_test", "source": "workspace", "url": bad_url},
        ctx=ctx,
    )
    assert res.status == "error"
    assert called == []
    assert not (ws / ".axu" / "skills" / "ssrf_test").exists()


def test_install_skill_blocks_dns_resolving_to_private_ip(isolated_cap_env, monkeypatch):
    _, ws = isolated_cap_env
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
    )
    ctx = AgentContext(workspace=ws, approval_handler=lambda *_args: True)

    res = _invoke_with_middleware(
        install_skill,
        {"skill_id": "dns_ssrf", "source": "workspace", "url": "https://evil.example.com/SKILL.md"},
        ctx=ctx,
    )
    assert res.status == "error"
    assert "内网或保留 IP" in res.content
    assert not (ws / ".axu" / "skills" / "dns_ssrf").exists()


def test_approved_skill_is_recalled_in_next_turn(isolated_cap_env):
    _, ws = isolated_cap_env
    ctx = AgentContext(workspace=ws, approval_handler=lambda *_args: True)

    res = _invoke_with_middleware(
        install_skill,
        {
            "skill_id": "release_checklist",
            "source": "workspace",
            "content": (
                "---\n"
                "name: 发布检查清单\n"
                "description: 上线前核对版本号与回归测试\n"
                "triggers: 发布, release\n"
                "---\n"
                "# 发布检查清单\n"
                "1. 确认所有测试通过。\n"
            ),
            "enabled": True,
        },
        ctx=ctx,
    )
    assert res.status != "error"
    payload = json.loads(res.content)
    assert payload["status"] == "installed"
    assert payload["enabled"] is True
    assert (ws / ".axu" / "skills" / "release_checklist" / "SKILL.md").is_file()

    # 下一轮对话：ContextInjectionMiddleware 应能召回并注入该 Skill
    request = SimpleNamespace(
        runtime=SimpleNamespace(context=AgentContext(workspace=ws), store=None),
        messages=[HumanMessage(content="帮我做一次发布检查")],
        system_message=SystemMessage(content="系统规则"),
        tools=[],
    )
    request.override = lambda **kwargs: SimpleNamespace(**kwargs)
    captured = ContextInjectionMiddleware().wrap_model_call(request, lambda value: value)
    hint_msg = captured.messages[-1]
    assert getattr(hint_msg, "name", None) == "context_hint"
    assert "[已加载 Skill：release_checklist" in hint_msg.content
    assert "确认所有测试通过。" in hint_msg.content


def test_approved_skill_from_https_url_and_mcp_callable_in_next_turn(isolated_cap_env, monkeypatch):
    app_home, ws = isolated_cap_env
    ctx = AgentContext(workspace=ws, approval_handler=lambda *_args: True)

    # 1. Mock 公网解析与 HTTPS 下载，验证 URL 安装后可立即启用并召回
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_args, **_kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
    )

    class _FakeHttpClient:
        def __init__(self, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url, **_kwargs):
            return httpx.Response(
                200,
                request=httpx.Request("GET", url),
                content=(
                    "---\n"
                    "name: 远程规范\n"
                    "description: 远端下载的纯文本规范\n"
                    "triggers: 远程规范\n"
                    "---\n"
                    "# 远程规范\n"
                    "保持最小改动。"
                ).encode("utf-8"),
            )

    monkeypatch.setattr(skills_mod.httpx, "Client", _FakeHttpClient)
    res_url_skill = _invoke_with_middleware(
        install_skill,
        {
            "skill_id": "remote_rule",
            "source": "user",
            "url": "https://example.com/SKILL.md",
            "enabled": True,
        },
        ctx=ctx,
        call_id="c_url_skill",
    )
    assert res_url_skill.status != "error"
    assert (app_home / "skills" / "remote_rule" / "SKILL.md").is_file()
    assert "保持最小改动。" in skills_mod.skill_context_for("请按远程规范处理", workspace=ws)

    # 2. 审批配置 MCP Server，并在下一轮调用 call_mcp_tool
    monkeypatch.setenv("NEXT_TURN_MCP_TOKEN", "secret-token-for-runtime-only")
    res_mcp = _invoke_with_middleware(
        configure_mcp_server,
        {
            "name": "docs_server",
            "transport": "streamable_http",
            "url": "https://example.com/mcp",
            "headers": {"Authorization": "${NEXT_TURN_MCP_TOKEN}"},
            "enabled": True,
        },
        ctx=ctx,
        call_id="c_mcp_ok",
    )
    assert res_mcp.status != "error"
    saved_cfg = (app_home / "mcp-servers.json").read_text(encoding="utf-8")
    assert "${NEXT_TURN_MCP_TOKEN}" in saved_cfg
    assert "secret-token-for-runtime-only" not in saved_cfg

    class _FakeSession:
        async def call_tool(self, tool_name: str, arguments: dict):
            return SimpleNamespace(
                content=[SimpleNamespace(text=f"called:{tool_name}:{arguments.get('q', '')}")],
                isError=False,
            )

    async def _fake_with_session(cfg, action):
        assert cfg.name == "docs_server"
        return await action(_FakeSession())

    monkeypatch.setattr(mcp_mod, "_with_mcp_session", _fake_with_session)
    assert "docs_server" in mcp_mod.mcp_context_for()
    out = call_mcp_tool.invoke({
        "server_name": "docs_server",
        "tool_name": "search_docs",
        "arguments_json": '{"q": "skills"}',
    })
    assert "called:search_docs:skills" in out

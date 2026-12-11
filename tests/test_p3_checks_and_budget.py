"""P3 可扩展项目检查白名单与连续工具失败熔断单元测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import ToolMessage

from agent.context import AgentContext
from agent.middleware.events import EventBridgeMiddleware
from agent.tools import commands as commands_mod
from agent.tools import files as files_mod


def test_builtin_linters_and_typecheckers_whitelist(tmp_path, monkeypatch):
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    (ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (ws / "package.json").write_text('{"name": "demo"}', encoding="utf-8")
    (ws / "src").mkdir()

    # 模拟环境存在 ruff / mypy / tsc / eslint / npx
    monkeypatch.setattr(
        commands_mod.shutil,
        "which",
        lambda name, path=None: f"/usr/local/bin/{name}" if name in {"ruff", "mypy", "tsc", "eslint", "npx", "node", "npm"} else None,
    )

    p_ruff, err_ruff = commands_mod.prepare_command_preview({"argv": ["ruff", "check", "src"]})
    assert not err_ruff and p_ruff["category"] == "python_lint"

    p_ruff_fmt, err_ruff_fmt = commands_mod.prepare_command_preview({"argv": ["ruff", "format", "--check", "src"]})
    assert not err_ruff_fmt and p_ruff_fmt["category"] == "python_lint"

    _, err_ruff_fix = commands_mod.prepare_command_preview({"argv": ["ruff", "check", "--fix", "src"]})
    assert "不允许" in err_ruff_fix

    p_mypy, err_mypy = commands_mod.prepare_command_preview({"argv": ["mypy", "src"]})
    assert not err_mypy and p_mypy["category"] == "python_typecheck"

    _, err_mypy_exec = commands_mod.prepare_command_preview({"argv": ["mypy", "--python-executable=/tmp/x", "src"]})
    assert "不允许" in err_mypy_exec

    p_tsc, err_tsc = commands_mod.prepare_command_preview({"argv": ["npx", "tsc", "--noEmit"]})
    assert not err_tsc and p_tsc["category"] == "node_typecheck"

    _, err_tsc_emit = commands_mod.prepare_command_preview({"argv": ["tsc"]})
    assert "--noEmit" in err_tsc_emit

    p_eslint, err_eslint = commands_mod.prepare_command_preview({"argv": ["eslint", "src"]})
    assert not err_eslint and p_eslint["category"] == "node_lint"

    _, err_eslint_fix = commands_mod.prepare_command_preview({"argv": ["eslint", "--fix", "src"]})
    assert "不允许" in err_eslint_fix


def test_project_declared_checks_json_and_security_filters(tmp_path, monkeypatch):
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    (ws / ".axu").mkdir()
    (ws / "src").mkdir()
    (ws / ".axu" / "checks.json").write_text(
        json.dumps({
            "checks": [
                {"argv": ["pytest-arch", "--check"]},
                {"argv": ["sh", "-c", "whoami"]},
                {"argv": ["python", "-c", "print(1)"]},
            ],
            "allowed_commands": [
                ["biome", "check"],
            ],
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        commands_mod.shutil,
        "which",
        lambda name, path=None: f"/usr/local/bin/{name}" if name in {"pytest-arch", "biome"} else None,
    )

    p1, err1 = commands_mod.prepare_command_preview({"argv": ["pytest-arch", "--check", "src"]})
    assert not err1 and p1["category"] == "project_check"

    p2, err2 = commands_mod.prepare_command_preview({"argv": ["biome", "check", "src"]})
    assert not err2 and p2["category"] == "project_check"

    # 危险解释器声明必须被忽略
    _, err_sh = commands_mod.prepare_command_preview({"argv": ["sh", "-c", "whoami"]})
    assert "白名单" in err_sh

    _, err_py = commands_mod.prepare_command_preview({"argv": ["python", "-c", "print(1)"]})
    assert "仅允许" in err_py

    # 越界路径被拦截
    _, err_escape = commands_mod.prepare_command_preview({"argv": ["biome", "check", "../outside"]})
    assert "工作目录内" in err_escape


def test_consecutive_tool_failure_circuit_breaker(tmp_path):
    ctx = AgentContext(workspace=tmp_path.resolve())
    eb = EventBridgeMiddleware()

    def _err_handler(req):
        return ToolMessage(content="bad", name=req.tool_call["name"], tool_call_id=req.tool_call["id"], status="error")

    def _ok_handler(req):
        return ToolMessage(content="ok", name=req.tool_call["name"], tool_call_id=req.tool_call["id"])

    # 同一工具连续失败 3 次后触发单工具熔断
    for i in range(3):
        req = SimpleNamespace(
            tool_call={"name": "read_file", "id": f"c{i}", "args": {}},
            runtime=SimpleNamespace(context=ctx, store=None),
        )
        res = eb.wrap_tool_call(req, _err_handler)
        assert res.status == "error"

    blocked_req = SimpleNamespace(
        tool_call={"name": "read_file", "id": "c3", "args": {}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    called = False

    def _should_not_run(_req):
        nonlocal called
        called = True
        return _ok_handler(_req)

    blocked_res = eb.wrap_tool_call(blocked_req, _should_not_run)
    assert called is False
    assert blocked_res.status == "error"
    assert "防死循环熔断" in blocked_res.content

    # 换一个工具成功执行后，失败计数应清零
    ok_req = SimpleNamespace(
        tool_call={"name": "list_files", "id": "c4", "args": {}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    ok_res = eb.wrap_tool_call(ok_req, _ok_handler)
    assert getattr(ok_res, "status", None) != "error"
    assert ctx.consecutive_tool_failures == 0
    assert ctx.same_tool_failures == 0

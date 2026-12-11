"""只读代码大纲、批量检索与只读 Git 工具单元测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent.tools import ALL_TOOLS
from agent.tools import files as files_mod
from agent.tools.code_nav import (
    batch_search_text,
    code_outline,
    git_diff,
    git_log,
    git_status,
)
from agent.tools.risk import TOOL_RISK_LEVELS, decide_tool_permission


@pytest.fixture
def sandbox_ws(tmp_path, monkeypatch) -> Path:
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    return ws


def test_code_nav_tools_are_read_only():
    names = {t.name for t in ALL_TOOLS}
    for name in ("code_outline", "batch_search_text", "git_status", "git_diff", "git_log"):
        assert name in names
        assert TOOL_RISK_LEVELS[name] == "read_only"
        assert decide_tool_permission(name, allow_write=False, execution_mode="readonly") == "allow"


def test_code_outline_python_js_markdown_and_security(sandbox_ws: Path):
    (sandbox_ws / "app.py").write_text(
        "class Greeter:\n"
        "    def hello(self, name: str) -> str:\n"
        "        return f'hi {name}'\n\n"
        "async def run(flag: bool = False) -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    (sandbox_ws / "ui.ts").write_text(
        "export class Panel {}\nexport async function renderCard(id: string) {}\n",
        encoding="utf-8",
    )
    (sandbox_ws / "README.md").write_text("# 标题一\n正文\n## 子标题\n", encoding="utf-8")
    (sandbox_ws / ".env").write_text("SECRET=123\n", encoding="utf-8")

    py_out = code_outline.invoke({"path": "app.py"})
    assert "L1-L3 class Greeter" in py_out
    assert "L2-L3 def hello(self, name: str) -> str" in py_out
    assert "L5-L6 async def run(flag: bool) -> None" in py_out

    ts_out = code_outline.invoke({"path": "ui.ts"})
    assert "L1 export class Panel" in ts_out
    assert "L2 export async function renderCard" in ts_out

    md_out = code_outline.invoke({"path": "README.md"})
    assert "L1 # 标题一" in md_out
    assert "L3 ## 子标题" in md_out

    assert "敏感" in code_outline.invoke({"path": ".env"})
    assert "超出允许范围" in code_outline.invoke({"path": "../outside.py"})


def test_batch_search_text_literal_regex_and_skips_sensitive(sandbox_ws: Path):
    (sandbox_ws / "src").mkdir()
    (sandbox_ws / "src" / "main.py").write_text(
        "def compute_total(x):\n    return x + 1\n",
        encoding="utf-8",
    )
    (sandbox_ws / ".env").write_text("API_KEY=compute_total_secret\n", encoding="utf-8")
    (sandbox_ws / "node_modules").mkdir()
    (sandbox_ws / "node_modules" / "pkg.js").write_text("compute_total()", encoding="utf-8")

    out = batch_search_text.invoke({
        "queries": ["compute_total", r"def\s+compute_\w+"],
        "use_regex": True,
    })
    assert "src/main.py:1:" in out
    assert ".env" not in out
    assert "pkg.js" not in out
    assert "已跳过目录：node_modules" in out

    bad_re = batch_search_text.invoke({"queries": ["[unclosed"], "use_regex": True})
    assert "正则表达式无效" in bad_re


def test_git_readonly_tools_in_repo_and_sensitive_path_blocked(sandbox_ws: Path):
    subprocess.run(["git", "init"], cwd=sandbox_ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=sandbox_ws, check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=sandbox_ws, check=True)

    f = sandbox_ws / "hello.py"
    f.write_text("print('v1')\n", encoding="utf-8")
    subprocess.run(["git", "add", "hello.py"], cwd=sandbox_ws, check=True)
    subprocess.run(["git", "commit", "-m", "init commit"], cwd=sandbox_ws, check=True, capture_output=True)

    f.write_text("print('v2')\n", encoding="utf-8")

    status_out = git_status.invoke({})
    assert "hello.py" in status_out

    diff_out = git_diff.invoke({"path": "hello.py"})
    assert "-print('v1')" in diff_out
    assert "+print('v2')" in diff_out

    log_out = git_log.invoke({"limit": 5})
    assert "init commit" in log_out

    assert "敏感" in git_diff.invoke({"path": ".env"})
    assert "超出允许范围" in git_log.invoke({"path": "../outside.py"})


def test_command_output_structured_summary():
    from agent.tools.commands import _summarize_command_output

    short = "2 passed in 0.12s"
    assert _summarize_command_output(short) == short

    noisy_lines = [f"passing line {i}" for i in range(60)]
    noisy_lines[10] = "FAILED tests/test_demo.py::test_add - AssertionError: 1 != 2"
    noisy_lines[11] = "E   assert 1 == 2"
    noisy_lines[55] = "1 failed, 59 passed in 1.20s"
    summarized = _summarize_command_output("\n".join(noisy_lines))
    assert "[结构化日志摘要 · 共 60 行]" in summarized
    assert "L11: FAILED tests/test_demo.py::test_add" in summarized
    assert "L12: E   assert 1 == 2" in summarized
    assert "L56: 1 failed, 59 passed in 1.20s" in summarized
    assert "[尾部日志]" in summarized


def test_verify_after_edit_gate_marks_and_blocks_until_check(sandbox_ws: Path):
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, ToolMessage
    from agent.context import AgentContext
    from agent.middleware.custom import TaskGateMiddleware
    from agent.middleware.events import EventBridgeMiddleware

    ctx = AgentContext(workspace=sandbox_ws, verify_after_edit=True, approval_handler=lambda *_args: True)
    eb = EventBridgeMiddleware()
    gate = TaskGateMiddleware()

    # 1. 编辑源码文件后触发 pending_verify_after_edit
    req = SimpleNamespace(
        tool_call={"name": "write_file", "id": "c_edit", "args": {"path": "app.py", "content": "x = 1"}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )
    eb.wrap_tool_call(req, lambda _r: ToolMessage(content="ok", name="write_file", tool_call_id="c_edit"))
    assert ctx.pending_verify_after_edit is True
    assert "app.py" in ctx.edited_code_files

    # 2. 模型尝试直接结束（无 tool_calls）时被闸门拦回 model
    state = {"messages": [AIMessage(content="已完成修改。")]}
    runtime = SimpleNamespace(context=ctx)
    gate_res = gate.after_model(state, runtime)
    assert gate_res is not None
    assert gate_res["jump_to"] == "model"
    assert "改后验证闸门" in gate_res["messages"][0].content

    # 3. run_command 成功后清除闸门状态，再次结束直接放行
    (sandbox_ws / "tests").mkdir()
    (sandbox_ws / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    cmd_req = SimpleNamespace(
        tool_call={"name": "run_command", "id": "c_cmd", "args": {"argv": ["python", "-m", "pytest"]}},
        runtime=SimpleNamespace(context=ctx, store=None),
    )

    def _ok_cmd(_r):
        ctx.command_results["c_cmd"] = {"status": "succeeded", "exit_code": 0}
        return ToolMessage(content="ok", name="run_command", tool_call_id="c_cmd")

    eb.wrap_tool_call(cmd_req, _ok_cmd)
    assert ctx.pending_verify_after_edit is False
    assert gate.after_model(state, runtime) is None


"""P1 工程开发能力单元测试：只读探索子代理、结构化压缩记忆与测试命令会话放行。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.middleware.custom import _summarize_turn_groups
from agent.tools import ALL_TOOLS
from agent.tools import files as files_mod
from agent.tools import subagent as subagent_mod
from agent.tools.risk import (
    TOOL_RISK_LEVELS,
    decide_tool_permission,
    supports_session_approval,
)
from agent.tools.subagent import explore_codebase


def test_explore_codebase_registered_and_sandboxed(tmp_path, monkeypatch):
    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)
    assert "explore_codebase" in {t.name for t in ALL_TOOLS}
    assert TOOL_RISK_LEVELS["explore_codebase"] == "read_only"
    assert decide_tool_permission("explore_codebase", allow_write=False, execution_mode="readonly") == "allow"

    assert "不能为空" in explore_codebase.invoke({"task": "   "})
    assert "超出允许范围" in explore_codebase.invoke({"task": "查找入口", "path": "../outside"})

    captured: dict = {}

    class _FakeExplorer:
        def invoke(self, payload, *, config, context):
            captured["payload"] = payload
            captured["config"] = config
            captured["context"] = context
            return {
                "messages": [
                    AIMessage(content="定位结果：app.py:12 定义了 main()，Bearer sk-1234567890abcdef1234")
                ]
            }

    monkeypatch.setattr(subagent_mod, "_build_explorer_agent", lambda: _FakeExplorer())
    out = explore_codebase.invoke({"task": "找出 main 函数位置", "path": "."})
    assert "app.py:12" in out
    assert "sk-1234567890abcdef1234" not in out
    assert captured["context"].execution_mode == "readonly"
    assert captured["context"].allow_write is False
    assert captured["config"]["recursion_limit"] == subagent_mod.MAX_SUBAGENT_RECURSION


def test_compaction_summary_preserves_files_edits_and_blockers():
    groups = [
        [
            HumanMessage(content="排查 calc.py 失败原因"),
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "code_outline", "id": "t1", "args": {"path": "calc.py"}},
                    {"name": "edit_file", "id": "t2", "args": {"path": "calc.py"}},
                    {"name": "run_command", "id": "t3", "args": {"argv": ["pytest"]}},
                ],
            ),
            ToolMessage(content="AssertionError in test_calc", name="run_command", tool_call_id="t3", status="error"),
        ]
    ]
    summary = _summarize_turn_groups(groups)
    assert "已定位/读取文件：calc.py" in summary
    assert "已修改文件：calc.py" in summary
    assert "历史错误/阻塞：run_command: AssertionError in test_calc" in summary


def test_session_approval_preserves_workspace_write_and_strict_command():
    assert supports_session_approval("edit_file") is True
    assert supports_session_approval("edit_files") is True
    assert supports_session_approval("run_command") is False
    assert decide_tool_permission("run_command", allow_write=True) == "require_approval"
    assert supports_session_approval("install_python_dependency") is False
    assert supports_session_approval("install_skill") is False
    assert supports_session_approval("configure_mcp_server") is False
    assert supports_session_approval("call_mcp_tool") is False

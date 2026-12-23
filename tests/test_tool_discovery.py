"""工具智能发现（search_tools）多字段排序、过滤与 MCP 提示单元测试。"""

from __future__ import annotations

from types import SimpleNamespace

from agent import config as config_mod
from agent import mcp as mcp_mod
from agent.context import AgentContext
from agent.tools.capabilities import search_tools


def _run_search(query: str, ctx: AgentContext) -> str:
    """以最小 runtime 包装直接调用 search_tools 工具函数。"""
    return search_tools.func(query=query, runtime=SimpleNamespace(context=ctx))


def test_search_tools_empty_query_returns_guidance():
    ctx = AgentContext(task_name="disc-empty")
    out = _run_search("   ", ctx)
    assert "请提供至少一个搜索关键词" in out
    assert not ctx.unlocked_tools


def test_search_tools_synonym_ranking_and_risk_labels():
    ctx = AgentContext(task_name="disc-ocr")
    out = _run_search("提取扫描图片文字", ctx)
    lines = [ln for ln in out.splitlines() if ln.startswith("- ")]
    assert lines
    assert lines[0].startswith("- ocr_document [read_only]:")
    assert "ocr_document" in ctx.unlocked_tools


def test_search_tools_respects_top_k_and_exact_match_priority():
    ctx = AgentContext(task_name="disc-exact")
    out = _run_search("read_file", ctx)
    lines = [ln for ln in out.splitlines() if ln.startswith("- ")]
    assert 1 <= len(lines) <= 8
    assert lines[0].startswith("- read_file [read_only]:")


def test_search_tools_filters_disabled_tool_groups(monkeypatch):
    monkeypatch.setattr(config_mod, "disabled_tool_names", lambda: frozenset({"generate_chart"}))
    ctx = AgentContext(task_name="disc-disabled")
    out = _run_search("generate_chart", ctx)
    assert "generate_chart" not in ctx.unlocked_tools
    assert "- generate_chart " not in out


def test_search_tools_readonly_excludes_write_tools():
    ctx = AgentContext(task_name="disc-ro", execution_mode="readonly")
    out = _run_search("excel", ctx)
    assert "read_xlsx [read_only]" in out
    assert "write_xlsx" not in out
    assert "write_xlsx" not in ctx.unlocked_tools

    notify_out = _run_search("通知", ctx)
    assert "notify" not in notify_out
    assert "notify" not in ctx.unlocked_tools


def test_search_tools_hints_enabled_mcp_cached_tools_only(monkeypatch):
    fake_servers = [
        SimpleNamespace(
            name="jira_live",
            enabled=True,
            cached_tools=({"name": "search_issues", "description": "Search Jira issues by JQL"},),
        ),
        SimpleNamespace(
            name="jira_off",
            enabled=False,
            cached_tools=({"name": "search_issues", "description": "Disabled Jira server"},),
        ),
    ]
    monkeypatch.setattr(mcp_mod, "list_mcp_servers", lambda: fake_servers)

    ctx = AgentContext(task_name="disc-mcp", execution_mode="standard")
    out = _run_search("jira jql", ctx)
    assert "jira_live/search_issues" in out
    assert "jira_off/search_issues" not in out
    assert "call_mcp_tool" in ctx.unlocked_tools

    ro_ctx = AgentContext(task_name="disc-mcp-ro", execution_mode="readonly")
    ro_out = _run_search("jira jql", ro_ctx)
    assert "jira_live/search_issues" not in ro_out
    assert "call_mcp_tool" not in ro_ctx.unlocked_tools

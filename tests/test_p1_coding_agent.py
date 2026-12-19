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
    assert "inspect_project_entries" in {t.name for t in subagent_mod._READONLY_EXPLORE_TOOLS}
    assert "trace_call_path" in {t.name for t in subagent_mod._READONLY_EXPLORE_TOOLS}
    assert "analyze_feature_impact" in {t.name for t in subagent_mod._READONLY_EXPLORE_TOOLS}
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


def test_file_digest_stale_detection_and_cross_workspace_isolation(tmp_path):
    from langchain_core.messages import SystemMessage
    from agent.context import AgentContext
    from agent.middleware.custom import ContextInjectionMiddleware

    ws_a = (tmp_path / "ws_a").resolve()
    ws_b = (tmp_path / "ws_b").resolve()
    ws_a.mkdir()
    ws_b.mkdir()
    target_a = ws_a / "records.py"
    target_a.write_text("def list_records():\n    return []\n", encoding="utf-8")

    ctx = AgentContext(workspace=ws_a)
    digest1 = ctx.record_file_digest(ws_a, "records.py")
    assert digest1 is not None
    ctx.record_constraint("先筛选后分页")
    assert ctx.detect_stale_files(ws_a) == []

    # 1. 文件内容改变后，detect_stale_files 立即识别并注入 [文件变更提醒]
    target_a.write_text("def list_records():\n    return [1]\n", encoding="utf-8")
    stale = ctx.detect_stale_files(ws_a)
    assert stale == ["records.py"]

    summary = _summarize_turn_groups(
        [[
            HumanMessage(content="定位分页逻辑"),
            AIMessage(content="", tool_calls=[{"name": "read_file", "id": "t1", "args": {"path": "records.py"}}]),
            ToolMessage(content="records.py:5014: def list_records()", name="read_file", tool_call_id="t1"),
        ]],
        file_digests=ctx.file_digests,
        stale_files=stale,
        constraints=ctx.key_constraints,
    )
    assert "关键代码位置：records.py:5014" in summary
    assert "records.py[已变更，需重读]" in summary
    assert "关键约束：先筛选后分页" in summary

    captured_system: list[str] = []

    class _FakeReq:
        def __init__(self, context):
            self.runtime = SimpleNamespace(context=context, store=None)
            self.messages = [HumanMessage(content="继续分析")]
            self.system_message = SystemMessage(content="base")
            self.tools = []

        def override(self, **kwargs):
            hint = kwargs["messages"][-1]
            captured_system.append(str(getattr(hint, "content", "")))
            return SimpleNamespace(**kwargs)

    mw = ContextInjectionMiddleware()
    mw.wrap_model_call(_FakeReq(ctx), lambda r: r)
    assert "[文件变更提醒]" in captured_system[-1]
    assert "records.py" in captured_system[-1]

    # 2. 切换工作区后清空旧文件摘要与约束，禁止跨工作区复用旧内容
    ctx.workspace = ws_b
    mw.wrap_model_call(_FakeReq(ctx), lambda r: r)
    assert "[工作区切换隔离]" in captured_system[-1]
    assert ctx.file_digests == {}
    assert ctx.key_constraints == []


def test_approved_isolated_copy_is_explained_to_model(tmp_path):
    """批准范围后每次模型调用都能得知运行时已重定向副本，避免手工再复制项目。"""
    from langchain_core.messages import SystemMessage
    from agent.context import AgentContext
    from agent.middleware.custom import ContextInjectionMiddleware

    ctx = AgentContext(workspace=tmp_path)
    ctx.isolated_copy = SimpleNamespace(copy_root=str(tmp_path / "copy"))
    ctx.plan_authorization = SimpleNamespace(revoked=False)

    class Request:
        runtime = SimpleNamespace(context=ctx, store=None)
        messages = [HumanMessage(content="继续开发")]
        system_message = SystemMessage(content="base")
        tools = []

        def override(self, **kwargs):
            return SimpleNamespace(**kwargs)

    result = ContextInjectionMiddleware().wrap_model_call(Request(), lambda request: request)
    hint_content = str(result.messages[-1].content)
    assert "[开发任务隔离副本已就绪]" in hint_content
    assert "不要手工创建或复制另一份项目" in hint_content
    assert "仅更新计划步骤进度时原样保留候选文件" in hint_content


def test_approval_handler_guides_model_to_request_tool_approval(tmp_path):
    """有逐次审批入口时，模型应调用工具请求审批，而不是只在文字中等待。"""
    from langchain_core.messages import SystemMessage
    from agent.context import AgentContext
    from agent.middleware.custom import ContextInjectionMiddleware

    ctx = AgentContext(workspace=tmp_path, allow_write=False, approval_handler=lambda *_: False)

    class Request:
        runtime = SimpleNamespace(context=ctx, store=None)
        messages = [HumanMessage(content="修复当前项目")]
        system_message = SystemMessage(content="base")
        tools = []

        def override(self, **kwargs):
            return SimpleNamespace(**kwargs)

    result = ContextInjectionMiddleware().wrap_model_call(Request(), lambda request: request)
    hint_content = str(result.messages[-1].content)
    assert "直接调用对应工具提交审批" in hint_content
    assert "仍须按计划流程等待授权" in hint_content


def test_explore_codebase_returns_explainable_results_on_budget_cancel_and_permission(tmp_path, monkeypatch):
    from langgraph.errors import GraphRecursionError
    from agent.context import RunBudgetExceededError, TaskCancelledError

    ws = tmp_path.resolve()
    monkeypatch.setattr(files_mod, "SANDBOX", ws)

    def _raise_explorer(exc):
        class _Raising:
            def invoke(self, *_args, **_kwargs):
                raise exc
        return _Raising()

    monkeypatch.setattr(subagent_mod, "_build_explorer_agent", lambda: _raise_explorer(GraphRecursionError("limit")))
    assert "步数预算上限" in explore_codebase.invoke({"task": "全库扫描"})

    monkeypatch.setattr(subagent_mod, "_build_explorer_agent", lambda: _raise_explorer(RunBudgetExceededError("token超限")))
    assert "超出运行预算" in explore_codebase.invoke({"task": "全库扫描"})

    monkeypatch.setattr(subagent_mod, "_build_explorer_agent", lambda: _raise_explorer(TaskCancelledError("cancelled")))
    assert "已取消" in explore_codebase.invoke({"task": "全库扫描"})

    monkeypatch.setattr(subagent_mod, "_build_explorer_agent", lambda: _raise_explorer(PermissionError("access denied")))
    assert "权限受限" in explore_codebase.invoke({"task": "全库扫描"})

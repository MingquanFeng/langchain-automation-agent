"""Phase 4 双模型路由与只读审查子 Agent 测试。"""

from __future__ import annotations

from pathlib import Path

from langchain.messages import AIMessage

from agent import config as cfg_mod
from agent.context import AgentContext, run_context_scope
from agent.tools import subagent as subagent_mod
from agent.tools.risk import decide_tool_permission
from agent.workspace import workspace_scope


def test_fast_model_config_fallback_and_override(monkeypatch):
    """未配置 FAST_MODEL_NAME 时回退主模型；配置后使用快模型参数构建。"""
    called: list[tuple[str, str]] = []

    def _fake_build(self):
        called.append((self.provider, self.model))
        return f"model:{self.provider}:{self.model}"

    monkeypatch.setattr(cfg_mod.ModelConfig, "build", _fake_build)
    monkeypatch.setattr(cfg_mod, "MODEL", cfg_mod.ModelConfig(provider="deepseek", model="deepseek-chat"))
    monkeypatch.setattr(cfg_mod, "FAST_MODEL", cfg_mod.ModelConfig(provider="deepseek", model=""))

    assert cfg_mod.has_fast_model_configured() is False
    assert cfg_mod.build_fast_model() == "model:deepseek:deepseek-chat"

    monkeypatch.setattr(cfg_mod, "FAST_MODEL", cfg_mod.ModelConfig(provider="openai", model="gpt-4o-mini"))
    assert cfg_mod.has_fast_model_configured() is True
    assert cfg_mod.build_fast_model() == "model:openai:gpt-4o-mini"
    assert called == [("deepseek", "deepseek-chat"), ("openai", "gpt-4o-mini")]


def test_review_changes_subagent_is_readonly_and_records_review(tmp_path: Path, monkeypatch):
    """review_changes 只能使用只读工具，把计划范围传给子代理，并把结论写入 ctx.last_code_review。"""
    assert decide_tool_permission("review_changes", allow_write=False) == "allow"
    readonly_names = {t.name for t in subagent_mod._READONLY_REVIEW_TOOLS}
    assert "write_file" not in readonly_names
    assert "run_command" not in readonly_names
    assert "directory_tree" not in readonly_names
    assert "git_diff" in readonly_names

    captured: dict = {}

    class _FakeReviewer:
        def invoke(self, payload, config=None, context=None):
            captured["prompt"] = payload["messages"][0].content
            captured["context"] = context
            return {"messages": [AIMessage(content="结论：未发现越界改动，测试覆盖完整。")]}

    monkeypatch.setattr(subagent_mod, "_build_reviewer_agent", lambda: _FakeReviewer())
    ctx = AgentContext(workspace=tmp_path)
    ctx.isolated_copy = object()
    ctx.plan_state.todos = [
        {"id": "s1", "content": "修复接口", "candidate_files": ["api.py"], "acceptance_ids": ["H01"]}
    ]

    with workspace_scope(tmp_path), run_context_scope(ctx):
        out = subagent_mod.review_changes.invoke({"focus": "检查越界修改"})

    assert "未发现越界改动" in out
    assert ctx.last_code_review == out
    assert "api.py" in captured["prompt"]
    assert "H01" in captured["prompt"]
    assert "检查越界修改" in captured["prompt"]
    assert captured["context"].allow_write is False
    assert captured["context"].execution_mode == "readonly"

    # 非 Git 且无隔离副本时快速返回，不触发冗余子代理调用
    plain_ctx = AgentContext(workspace=tmp_path)
    with workspace_scope(tmp_path), run_context_scope(plain_ctx):
        fast_out = subagent_mod.review_changes.invoke({"focus": "检查"})
    assert "无代码变更 diff 可供审查" in fast_out

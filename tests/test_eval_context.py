"""隔离上下文样本的判定边界。"""

from pathlib import Path

from evals.run_context_baseline import large_tool_output, long_conversation, workspace_switch


def test_context_probe_enforces_chat_budget_without_losing_other_boundaries(tmp_path: Path) -> None:
    """长历史应触发请求级预算压缩；工具清理、原始历史与工作区记忆隔离仍须通过。"""
    large = large_tool_output()
    chat = long_conversation()
    switch = workspace_switch(tmp_path)

    assert large["passed"] and large["checks"]["original_history_preserved"]
    assert chat["passed"] and chat["checks"]["input_within_32k"]
    assert chat["input_tokens_approx"] <= 32_000 < chat["original_tokens_approx"]
    assert chat["checks"]["current_instruction_present"]
    assert chat["checks"]["original_history_preserved"]
    assert switch["passed"]

"""隔离上下文样本的判定边界。"""

from pathlib import Path

from evals.run_context_baseline import large_tool_output, long_conversation, workspace_switch


def test_context_probe_identifies_unbounded_chat_without_losing_other_boundaries(tmp_path: Path) -> None:
    """长历史超预算应被发现；工具清理与工作区记忆仍须有客观证据。"""
    large = large_tool_output()
    chat = long_conversation()
    switch = workspace_switch(tmp_path)

    assert large["passed"] and large["checks"]["original_history_preserved"]
    assert not chat["passed"] and not chat["checks"]["input_within_32k"]
    assert chat["checks"]["current_instruction_present"]
    assert chat["checks"]["original_history_preserved"]
    assert switch["passed"]

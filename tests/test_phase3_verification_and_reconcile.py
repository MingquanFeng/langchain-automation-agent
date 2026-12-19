"""Phase 3 验证智能化与最终答复强对账测试。"""

from __future__ import annotations

from pathlib import Path

from agent.tools.commands import _persist_command_log, _summarize_command_output
from agent.verification import recommend_affected_tests, reconcile_final_reply_with_report


def test_recommend_affected_tests_matches_naming_and_imports(tmp_path: Path):
    """变更文件应匹配命名约定及 import 引用它的测试文件，排除无关测试。"""
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "billing.py").write_text("def calc(): return 1\n", encoding="utf-8")
    (tmp_path / "src" / "auth.py").write_text("def login(): return True\n", encoding="utf-8")
    (tmp_path / "tests" / "test_billing.py").write_text("def test_calc(): pass\n", encoding="utf-8")
    (tmp_path / "tests" / "test_checkout.py").write_text(
        "from src.billing import calc\ndef test_flow(): assert calc() == 1\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_auth.py").write_text("def test_login(): pass\n", encoding="utf-8")

    rec = recommend_affected_tests(["src/billing.py"], tmp_path)
    assert "tests/test_billing.py" in rec
    assert "tests/test_checkout.py" in rec
    assert "tests/test_auth.py" not in rec


def test_summarize_command_output_and_persist_log(tmp_path: Path, monkeypatch):
    """长失败输出应提取关键断言行并将完整原始日志落盘。"""
    from agent import config as cfg_mod

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    noise = "\n".join(f"noise line {i}" for i in range(60))
    raw = f"{noise}\nFAILED tests/test_demo.py::test_x\nE   assert 1 == 2\n1 failed, 10 passed\n"

    summary = _summarize_command_output(raw)
    assert "[结构化日志摘要" in summary
    assert "FAILED tests/test_demo.py::test_x" in summary
    assert "assert 1 == 2" in summary
    assert "noise line 1\n" not in summary

    log_path = _persist_command_log("call-p3-1", raw)
    assert log_path
    assert Path(log_path).read_text(encoding="utf-8") == raw


def test_reconcile_final_reply_blocks_optimistic_claim_with_not_run():
    """正式报告存在 not_run 或 failed 项时，模型宣称全部通过必须被强制追加对账修正。"""
    report = {
        "acceptance_items": [
            {"id": "a1", "status": "passed"},
            {"id": "a2", "status": "not_run"},
            {"id": "a3", "status": "failed"},
        ]
    }
    text, changed = reconcile_final_reply_with_report("所有测试已全部通过，任务已完成交付。", report)
    assert changed is True
    assert "[运行时验收对账修正]" in text
    assert "尚未运行（not_run）：a2" in text
    assert "未通过：a3(failed)" in text

    # 全部 passed 时不改动原文
    ok_report = {"acceptance_items": [{"id": "a1", "status": "passed"}]}
    unchanged, changed2 = reconcile_final_reply_with_report("全部通过。", ok_report)
    assert changed2 is False
    assert unchanged == "全部通过。"


def test_write_todos_consecutive_failure_emits_stop_guidance():
    """write_todos 连续校验失败达到 3 次时应明确引导模型停止重试并直接汇报结果。"""
    from types import SimpleNamespace
    from langchain.messages import ToolMessage
    from agent.context import AgentContext
    from agent.middleware.todos import ObservableTodoListMiddleware

    mw = ObservableTodoListMiddleware()
    ctx = AgentContext()
    ctx.plan_state.unresolved_failures["run_command"] = "exit 1"
    req = SimpleNamespace(
        tool_call={
            "id": "todo-retry-1",
            "name": "write_todos",
            "args": {"todos": [{"id": "s1", "content": "跑测试", "status": "completed"}]},
        },
        runtime=SimpleNamespace(context=ctx),
    )

    last_msg = None
    for _ in range(3):
        last_msg = mw.wrap_tool_call(req, lambda r: ToolMessage(content="ok", tool_call_id="todo-retry-1"))
    assert last_msg is not None
    assert last_msg.status == "error"
    assert "连续失败 3 次" in last_msg.content
    assert "直接向用户汇报" in last_msg.content

"""Markdown 报告的磁盘核验和运行终态，全部使用临时工作区。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from runtime.events import RunEnd, ReportVerification, ToolEnd, ToolStart
from runtime.report_verification import MarkdownReportVerifier, is_markdown_report_request
from runtime.server import _record_terminal_event
from runtime.storage import RuntimeStore


@pytest.fixture
def workspace(tmp_path):
    source = Path(__file__).resolve().parents[1] / "evals/fixtures/markdown"
    target = tmp_path / "workspace"
    shutil.copytree(source, target)
    return target


def _observe(verifier: MarkdownReportVerifier, name: str, path: str, call_id: str) -> None:
    verifier.observe(ToolStart(run_id="test", name=name, call_id=call_id, args={"path": path}))
    verifier.observe(ToolEnd(run_id="test", name=name, call_id=call_id))


def _report(workspace: Path) -> Path:
    sources = sorted(path.relative_to(workspace).as_posix()
                     for path in workspace.rglob("*.md"))
    target = workspace / "out/learning-summary.md"
    target.parent.mkdir()
    target.write_text(
        "# 学习总结\n\n## Python\n\n## 桌面\n\n" + "\n".join(sources),
        encoding="utf-8",
    )
    return target


def test_markdown_report_verification_uses_disk_and_real_tool_events(workspace):
    verifier = MarkdownReportVerifier(str(workspace))
    for index, source in enumerate(verifier.sources):
        _observe(verifier, "read_file", source, f"read-{index}")
    target = _report(workspace)
    _observe(verifier, "write_file", "out/learning-summary.md", "write")

    result = verifier.verify()
    assert result.status == "passed"
    assert result.path == str(target)
    assert all(result.checks.values())


@pytest.mark.parametrize("damage", ["missing_report", "empty_report", "missing_source", "source_changed"])
def test_markdown_report_verification_rejects_incomplete_results(workspace, damage):
    verifier = MarkdownReportVerifier(str(workspace))
    for index, source in enumerate(verifier.sources):
        _observe(verifier, "read_file", source, f"read-{index}")
    target = _report(workspace)
    _observe(verifier, "write_file", "out/learning-summary.md", "write")
    if damage == "missing_report":
        target.unlink()
    elif damage == "empty_report":
        target.write_text("", encoding="utf-8")
    elif damage == "missing_source":
        target.write_text("# 学习总结\n\n## Python\n\n## 桌面\n", encoding="utf-8")
    else:
        (workspace / "python/01-basics.md").write_text("changed", encoding="utf-8")

    result = verifier.verify()
    assert result.status == "failed"
    assert not all(result.checks.values())


def test_markdown_report_without_write_does_not_trust_model_claim(workspace):
    verifier = MarkdownReportVerifier(str(workspace))
    result = verifier.verify()
    assert result.status == "failed"
    assert result.path is None
    assert result.checks["one_report_write"] is False


def test_only_explicit_markdown_report_tasks_activate_verification():
    assert is_markdown_report_request("分析所有 Markdown，生成学习总结报告")
    assert is_markdown_report_request("汇总全部 .md 文件并写入报告")
    assert not is_markdown_report_request(
        "分析 sales.csv 全部数据行，按 category 汇总，写入 out/sales-analysis.md 报告"
    )
    assert not is_markdown_report_request("读取 README.md，生成一份 Markdown 报告")
    assert not is_markdown_report_request("读取 README.md 并回答一个问题")
    assert not is_markdown_report_request("写一份普通周报")


def test_failed_report_check_is_saved_as_failed_run(tmp_path):
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(run_id="r", thread_id="t", task_name="report", trigger="api", instruction="report")
    check = ReportVerification(status="failed", message="报告不存在")
    _record_terminal_event(store, RunEnd(
        run_id="r", output="模型声称完成\n\n[系统核验] 报告不存在", report_verification=check,
    ))
    run = store.list_runs()[0]
    assert run["status"] == "failed"
    assert run["error"] == "报告不存在"
    assert "系统核验" in run["output"]


def test_markdown_report_verification_counts_save_json_as_extra_write(workspace):
    verifier = MarkdownReportVerifier(str(workspace))
    for index, source in enumerate(verifier.sources):
        _observe(verifier, "read_file", source, f"read-{index}")
    _report(workspace)
    _observe(verifier, "write_file", "out/learning-summary.md", "write-report")
    _observe(verifier, "save_json", "out/summary.json", "write-json")

    result = verifier.verify()
    assert result.status == "failed"
    assert result.checks["one_report_write"] is False

"""Markdown 报告的磁盘核验和运行终态，全部使用临时工作区。"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from runtime.events import RunEnd, ReportVerification, ToolEnd, ToolStart
from runtime.report_verification import (
    CsvReportVerifier,
    GeneralWriteVerifier,
    MarkdownReportVerifier,
    create_output_verifier,
    is_csv_report_request,
    is_markdown_report_request,
)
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


def test_csv_report_verification_passes_and_rejects_missing_evidence(tmp_path):
    workspace = tmp_path / "csv_ws"
    workspace.mkdir()
    csv_file = workspace / "sales.csv"
    csv_file.write_text("category,amount\nHardware,100\n", encoding="utf-8")
    instruction = "分析 sales.csv 全部数据行，按 category 汇总，写入 out/sales-analysis.md 报告"
    assert is_csv_report_request(instruction)

    verifier = create_output_verifier(str(workspace), instruction)
    assert isinstance(verifier, CsvReportVerifier)
    _observe(verifier, "read_csv", "sales.csv", "read-1")
    out = workspace / "out/sales-analysis.md"
    out.parent.mkdir()
    out.write_text("# 销售分析\n\n来源：`sales.csv`\n\nHardware: 100\n", encoding="utf-8")
    _observe(verifier, "write_file", "out/sales-analysis.md", "write-1")

    passed = verifier.verify()
    assert passed.status == "passed"
    assert passed.path == str(out)
    assert all(passed.checks.values())

    # 未读取 CSV 或原件被篡改时必须判失败
    unread = CsvReportVerifier(str(workspace), instruction)
    _observe(unread, "write_file", "out/sales-analysis.md", "write-2")
    assert unread.verify().status == "failed"
    assert unread.verify().checks["sources_read"] is False

    csv_file.write_text("category,amount\nHardware,999\n", encoding="utf-8")
    assert verifier.verify().status == "failed"
    assert verifier.verify().checks["originals_unchanged"] is False


def test_csv_report_verification_allows_chart_plus_report(tmp_path):
    workspace = tmp_path / "csv_chart_ws"
    workspace.mkdir()
    csv_file = workspace / "sales.csv"
    csv_file.write_text("category,amount\nHardware,100\nSoftware,200\n", encoding="utf-8")
    instruction = "分析 sales.csv，生成图表 out/chart.svg 并写入 out/report.md 报告"

    verifier = create_output_verifier(str(workspace), instruction)
    assert isinstance(verifier, CsvReportVerifier)
    _observe(verifier, "read_csv", "sales.csv", "read-1")

    chart = workspace / "out/chart.svg"
    chart.parent.mkdir()
    chart.write_text('<svg xmlns="http://www.w3.org/2000/svg"><rect width="10" height="10"/></svg>', encoding="utf-8")
    _observe(verifier, "generate_chart", "out/chart.svg", "chart-1")

    report = workspace / "out/report.md"
    report.write_text("# 销售分析报告\n\n来源：`sales.csv`\n\n图表见 `out/chart.svg`。\n", encoding="utf-8")
    _observe(verifier, "write_file", "out/report.md", "write-1")

    passed = verifier.verify()
    assert passed.status == "passed"
    assert passed.path == str(report)
    assert passed.checks["one_report_write"] is True
    assert passed.checks["charts_verified"] is True

    # 图表缺失或损坏时必须判失败
    chart.write_text("not svg", encoding="utf-8")
    bad = verifier.verify()
    assert bad.status == "failed"
    assert bad.checks["charts_verified"] is False


def test_general_write_verifier_skips_qa_and_enforces_disk_evidence(tmp_path):
    workspace = tmp_path / "gen_ws"
    workspace.mkdir()

    qa = create_output_verifier(str(workspace), "读取 README.md 并回答一个问题")
    assert isinstance(qa, GeneralWriteVerifier)
    assert qa.verify() is None

    # 明确要求写文件但未真正调用写工具：不能报成功
    claimed = create_output_verifier(str(workspace), "把整理结果写入 out/result.txt")
    assert claimed is not None
    claimed_res = claimed.verify()
    assert claimed_res is not None
    assert claimed_res.status == "failed"
    assert claimed_res.checks["write_executed"] is False

    # 写工具调用成功且磁盘存在非空文件：通过；文件丢失则失败
    real = create_output_verifier(str(workspace), "把整理结果写入 out/result.txt")
    assert real is not None
    target = workspace / "out/result.txt"
    target.parent.mkdir()
    target.write_text("done\n", encoding="utf-8")
    _observe(real, "write_file", "out/result.txt", "w-1")
    ok_res = real.verify()
    assert ok_res is not None
    assert ok_res.status == "passed"
    assert ok_res.path == str(target)

    target.unlink()
    bad_res = real.verify()
    assert bad_res is not None
    assert bad_res.status == "failed"
    assert bad_res.checks["targets_verified"] is False


def test_general_write_verifier_checks_json_and_directory_and_delete(tmp_path):
    workspace = tmp_path / "ops_ws"
    workspace.mkdir()
    verifier = GeneralWriteVerifier(str(workspace), "创建目录并保存 JSON 后删除临时文件")

    (workspace / "sub").mkdir()
    _observe(verifier, "create_directory", "sub", "d-1")

    json_path = workspace / "sub/data.json"
    json_path.write_text('{"ok": true}', encoding="utf-8")
    _observe(verifier, "save_json", "sub/data.json", "j-1")

    _observe(verifier, "delete_file", "sub/missing.tmp", "del-1")

    res = verifier.verify()
    assert res is not None
    assert res.status == "passed"
    assert res.path == str(json_path)

    json_path.write_text("{broken json", encoding="utf-8")
    bad = verifier.verify()
    assert bad is not None
    assert bad.status == "failed"


def test_is_file_write_request_ignores_negated_write_clauses() -> None:
    from runtime.report_verification import is_file_write_request

    assert is_file_write_request("读取 verify_20261210/note_a.md 和 note_b.md，用一句话总结，不要创建新文件。") is False
    assert is_file_write_request("Summarize note_a.md without creating a new file.") is False
    assert is_file_write_request("你现在写入文件需要审批吗/") is False
    assert is_file_write_request("写入文件需要授权吗？") is False
    assert is_file_write_request("读取 note_a.md 并生成报告 summary.md，不要修改原文件。") is True
    assert is_file_write_request("只读定位 main.py，不修改文件。") is False
    assert is_file_write_request("只读定位 main.py，不修改文件，然后生成报告 summary.md。") is True
    assert is_file_write_request("请只读分析项目，制定修改 app/history.py 的开发计划与权限预览，不要修改任何文件。") is False
    assert is_file_write_request("先制定开发计划，列出拟修改的文件 records.py 和测试命令，暂不修改代码。") is False
    assert is_file_write_request("Plan how to modify app/history.py without writing any files.") is False


def test_readonly_execution_mode_does_not_fail_write_verification_when_no_writes(tmp_path) -> None:
    workspace = tmp_path / "ro_ws"
    workspace.mkdir()
    verifier = create_output_verifier(
        str(workspace),
        "把结果写入 out/result.txt",
        execution_mode="readonly",
    )
    assert isinstance(verifier, GeneralWriteVerifier)
    assert verifier.verify() is None

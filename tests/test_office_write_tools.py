"""Phase 11：write_docx / write_xlsx 生成、回读、越界拦截、权限与核验测试。"""

from __future__ import annotations

import json
import zipfile

import pytest

from agent.config import RUNTIME, TOOL_GROUPS, disabled_tool_names
from agent.context import AgentContext
from agent.middleware.custom import _select_run_tool_profile
from agent.tools import ALL_TOOLS
from agent.tools import files as files_mod
from agent.tools.files import read_docx, read_xlsx, write_docx, write_xlsx
from agent.tools.risk import TOOL_RISK_LEVELS, decide_tool_permission
from runtime.events import ToolEnd, ToolStart
from runtime.report_verification import GeneralWriteVerifier, create_output_verifier


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (workspace / ".env").write_text("LLM_API_KEY=fake\n", encoding="utf-8")
    monkeypatch.setattr(files_mod, "SANDBOX", workspace)
    return workspace, outside


def _observe(verifier: GeneralWriteVerifier, name: str, path: str, call_id: str) -> None:
    verifier.observe(ToolStart(run_id="r1", call_id=call_id, name=name, args={"path": path}))
    verifier.observe(ToolEnd(run_id="r1", call_id=call_id, name=name, ok=True, summary="ok"))


def test_office_write_tools_registered_and_grouped():
    tool_names = {t.name for t in ALL_TOOLS}
    assert {"write_docx", "write_xlsx"}.issubset(tool_names)
    assert TOOL_RISK_LEVELS["write_docx"] == "workspace_write"
    assert TOOL_RISK_LEVELS["write_xlsx"] == "workspace_write"
    assert decide_tool_permission("write_docx", allow_write=False) == "require_approval"
    assert decide_tool_permission("write_xlsx", allow_write=False) == "require_approval"
    assert {"write_docx", "write_xlsx"}.issubset(TOOL_GROUPS["office"])

    prev = RUNTIME.disabled_tool_groups
    try:
        object.__setattr__(RUNTIME, "disabled_tool_groups", ("office",))
        disabled = disabled_tool_names()
        assert {"write_docx", "write_xlsx", "read_docx", "read_xlsx", "read_pdf"}.issubset(disabled)
    finally:
        object.__setattr__(RUNTIME, "disabled_tool_groups", prev)


def test_office_write_tools_profile_excludes_writes_in_readonly():
    ro_ctx = AgentContext(execution_mode="readonly")
    profile, tools = _select_run_tool_profile("生成 word 报告 report.docx", ro_ctx)
    assert profile == "readonly"
    assert "read_docx" in tools
    assert "write_docx" not in tools
    assert "write_xlsx" not in tools

    std_ctx = AgentContext(execution_mode="standard")
    std_profile, std_tools = _select_run_tool_profile("生成 excel 汇总表 budget.xlsx", std_ctx)
    assert std_profile == "office"
    assert {"write_docx", "write_xlsx", "read_docx", "read_xlsx"}.issubset(std_tools)


def test_write_docx_and_read_back_with_structure(sandbox):
    workspace, _ = sandbox
    md = "\n".join([
        "# 年度总结",
        "",
        "这是一段包含 **粗体**、*斜体* 和 `code` 的正文。",
        "",
        "- 要点一",
        "- 要点二",
        "",
        "1. 步骤甲",
        "2. 步骤乙",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        "| 收入 | 120 万 |",
        "| 利润 | 35 万 |",
    ])
    res = write_docx.invoke({"path": "reports/summary.docx", "markdown": md})
    assert "已生成 Word 文档" in res
    target = workspace / "reports/summary.docx"
    assert target.is_file()
    assert zipfile.is_zipfile(target)

    payload = json.loads(read_docx.invoke({"path": "reports/summary.docx", "limit": 50}))
    assert payload["total_paragraphs"] >= 7
    joined = "\n".join(payload["paragraphs"])
    for expected in ("年度总结", "粗体", "要点一", "步骤甲", "指标", "收入", "120 万"):
        assert expected in joined

    # 用 python-docx 回读验证表格存在
    from docx import Document

    doc = Document(str(target))
    assert len(doc.tables) == 1
    assert doc.tables[0].rows[0].cells[0].text == "指标"
    assert doc.tables[0].rows[1].cells[1].text == "120 万"


def test_write_xlsx_multi_sheet_header_style_types_and_formula_safety(sandbox):
    workspace, _ = sandbox
    sheets = [
        {
            "name": "财务汇总",
            "headers": ["类别", "金额", "占比", "备注"],
            "rows": [
                ["硬件", 500, 0.25, "=SUM(A1:B1)"],
                ["软件", 1500.5, 0.75, "正常"],
            ],
        },
        {
            "name": "非法/名称*测试:超长工作表名012345678901234567890",
            "headers": ["项", "完成"],
            "rows": [["A", True]],
        },
    ]
    res = write_xlsx.invoke({"path": "reports/budget.xlsx", "sheets": sheets})
    assert "已生成 Excel 工作簿" in res
    target = workspace / "reports/budget.xlsx"
    assert target.is_file()
    assert zipfile.is_zipfile(target)

    # 通过 read_xlsx 回读
    p1 = json.loads(read_xlsx.invoke({"path": "reports/budget.xlsx"}))
    assert len(p1["sheets"]) == 2
    assert p1["sheet"] == "财务汇总"
    assert p1["rows"][0] == ["类别", "金额", "占比", "备注"]
    assert p1["rows"][1][0] == "硬件"
    assert p1["rows"][1][1] == "500"
    assert p1["rows"][1][3] == "=SUM(A1:B1)"

    # 用 openpyxl 验证样式与原生数值类型
    from openpyxl import load_workbook

    wb = load_workbook(str(target))
    ws = wb["财务汇总"]
    assert ws["A1"].font.bold is True
    assert ws["A1"].fill.fill_type == "solid"
    assert ws["B2"].value == 500
    assert isinstance(ws["B2"].value, (int, float))
    assert ws["B3"].value == 1500.5
    assert isinstance(ws["B3"].value, float)
    assert ws["D2"].data_type == "s"
    assert ws["D2"].value == "=SUM(A1:B1)"


def test_office_write_rejects_traversal_sensitive_and_bad_inputs(sandbox):
    assert "超出允许范围" in write_docx.invoke({"path": "../escape.docx", "markdown": "# hi"})
    assert "超出允许范围" in write_xlsx.invoke({"path": "../escape.xlsx", "sheets": [{"name": "S1", "rows": [[1]]}]})
    assert "安全原因" in write_docx.invoke({"path": ".env", "markdown": "# hi"})
    assert "不是 .docx" in write_docx.invoke({"path": "bad.txt", "markdown": "# hi"})
    assert "不是 .xlsx" in write_xlsx.invoke({"path": "bad.csv", "sheets": [{"name": "S1", "rows": [[1]]}]})
    assert "不能为空" in write_docx.invoke({"path": "empty.docx", "markdown": "   "})
    assert "非空列表" in write_xlsx.invoke({"path": "empty.xlsx", "sheets": []})


def test_general_write_verifier_checks_docx_and_xlsx(sandbox):
    workspace, _ = sandbox
    write_docx.invoke({"path": "out/report.docx", "markdown": "# 报告\n\n内容。"})
    write_xlsx.invoke({"path": "out/data.xlsx", "sheets": [{"name": "Sheet1", "headers": ["K", "V"], "rows": [["a", 1]]}]})

    v_docx = create_output_verifier(str(workspace), "生成 Word 报告 out/report.docx")
    assert isinstance(v_docx, GeneralWriteVerifier)
    _observe(v_docx, "write_docx", "out/report.docx", "c1")
    ok_docx = v_docx.verify()
    assert ok_docx is not None and ok_docx.status == "passed"

    v_xlsx = create_output_verifier(str(workspace), "生成 Excel 表格 out/data.xlsx")
    assert isinstance(v_xlsx, GeneralWriteVerifier)
    _observe(v_xlsx, "write_xlsx", "out/data.xlsx", "c2")
    ok_xlsx = v_xlsx.verify()
    assert ok_xlsx is not None and ok_xlsx.status == "passed"

    # 损坏的 zip/docx 必须核验失败
    (workspace / "out/report.docx").write_bytes(b"not a zip archive")
    bad_docx = v_docx.verify()
    assert bad_docx is not None and bad_docx.status == "failed"
    assert bad_docx.checks["targets_verified"] is False

    # 合法 zip 但缺少 xl/workbook.xml 的 xlsx 必须核验失败
    with zipfile.ZipFile(workspace / "out/data.xlsx", "w") as zf:
        zf.writestr("hello.txt", "world")
    bad_xlsx = v_xlsx.verify()
    assert bad_xlsx is not None and bad_xlsx.status == "failed"
    assert bad_xlsx.checks["targets_verified"] is False


def test_general_write_verifier_collects_all_verified_paths(sandbox):
    workspace, _ = sandbox
    write_docx.invoke({"path": "out/a.docx", "markdown": "# 文档 A"})
    write_xlsx.invoke({"path": "out/b.xlsx", "sheets": [{"name": "S1", "headers": ["K"], "rows": [["v"]]}]})

    verifier = create_output_verifier(str(workspace), "生成 out/a.docx 和 out/b.xlsx")
    assert isinstance(verifier, GeneralWriteVerifier)
    _observe(verifier, "write_docx", "out/a.docx", "c1")
    _observe(verifier, "write_xlsx", "out/b.xlsx", "c2")
    _observe(verifier, "write_docx", "out/a.docx", "c3")  # 重复写入应去重

    res = verifier.verify()
    assert res is not None and res.status == "passed"
    assert res.paths == [
        str((workspace / "out/a.docx").resolve()),
        str((workspace / "out/b.xlsx").resolve()),
    ]
    assert res.path == str((workspace / "out/a.docx").resolve())


def test_write_docx_embeds_svg_chart_and_blocks_traversal(sandbox):
    workspace, _ = sandbox
    svg_dir = workspace / "charts"
    svg_dir.mkdir()
    (svg_dir / "sales.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="160">'
        '<rect width="320" height="160" fill="#f8fafc"/>'
        '<rect x="40" y="60" width="60" height="80" fill="#2563eb"/>'
        '<text x="40" y="36" fill="#0f172a">Sales</text></svg>',
        encoding="utf-8",
    )
    md = "\n".join([
        "# 图表报告",
        "",
        "![销售柱状图](charts/sales.svg)",
        "",
        "![越界图片](../outside.svg)",
    ])
    res = write_docx.invoke({"path": "reports/with_chart.docx", "markdown": md})
    assert "图片 1" in res
    target = workspace / "reports/with_chart.docx"
    with zipfile.ZipFile(target) as zf:
        media = [n for n in zf.namelist() if n.startswith("word/media/")]
    assert len(media) == 1
    assert media[0].lower().endswith(".png")
    payload = json.loads(read_docx.invoke({"path": "reports/with_chart.docx"}))
    joined = "\n".join(payload["paragraphs"])
    assert "销售柱状图" in joined
    assert "图片未嵌入：越界图片" in joined

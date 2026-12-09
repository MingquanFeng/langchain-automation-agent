"""验证 P2-2 文件元信息与受控文件管理工具有效性及权限边界。"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from agent.context import AgentContext
from agent.graph import build_agent
from agent.tools import files as files_mod
from agent.tools.files import (
    copy_directory,
    copy_file,
    create_directory,
    delete_directory,
    delete_file,
    file_info,
    move_directory,
    move_file,
    read_docx,
    read_pdf,
    read_xlsx,
)
from agent.tools.risk import decide_tool_permission
from fakes import FakeModel


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    (workspace / ".env").write_text("LLM_API_KEY=fake\n", encoding="utf-8")
    (workspace / "memory.sqlite").write_bytes(b"sqlite")
    (workspace / "notes.md").write_text("hello world", encoding="utf-8")
    (workspace / "docs").mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", workspace)
    return workspace, outside


def test_file_info_reads_metadata_and_blocks_sensitive_or_outside(sandbox):
    workspace, outside = sandbox

    file_res = json.loads(file_info.invoke({"path": "notes.md"}))
    assert file_res["path"] == "notes.md"
    assert file_res["type"] == "file"
    assert file_res["size_bytes"] == 11
    assert file_res["suffix"] == ".md"
    assert "T" in file_res["modified_at"]

    dir_res = json.loads(file_info.invoke({"path": "docs"}))
    assert dir_res["path"] == "docs"
    assert dir_res["type"] == "directory"

    assert "安全原因" in file_info.invoke({"path": ".env"})
    assert "数据库" in file_info.invoke({"path": "memory.sqlite"})
    assert "超出允许范围" in file_info.invoke({"path": str(outside)})

    escape = workspace / "link.txt"
    escape.symlink_to(outside)
    assert "超出允许范围" in file_info.invoke({"path": "link.txt"})


def test_copy_file_respects_overwrite_sensitive_and_size_limit(sandbox, monkeypatch):
    workspace, outside = sandbox

    assert "已复制 notes.md 到 copy/notes.md" in copy_file.invoke({
        "source": "notes.md",
        "destination": "copy/notes.md",
    })
    assert (workspace / "copy" / "notes.md").read_text(encoding="utf-8") == "hello world"
    assert (workspace / "notes.md").exists()

    (workspace / "copy" / "notes.md").write_text("changed", encoding="utf-8")
    assert "已存在" in copy_file.invoke({"source": "notes.md", "destination": "copy/notes.md"})
    assert (workspace / "copy" / "notes.md").read_text(encoding="utf-8") == "changed"

    assert "已复制" in copy_file.invoke({
        "source": "notes.md",
        "destination": "copy/notes.md",
        "overwrite": True,
    })
    assert (workspace / "copy" / "notes.md").read_text(encoding="utf-8") == "hello world"

    assert "安全原因" in copy_file.invoke({"source": ".env", "destination": "leak.txt"})
    assert "安全原因" in copy_file.invoke({"source": "notes.md", "destination": ".env", "overwrite": True})
    assert "超出允许范围" in copy_file.invoke({"source": str(outside), "destination": "leak.txt"})
    assert "普通文件" in copy_file.invoke({"source": "docs", "destination": "docs_copy"})

    monkeypatch.setattr(files_mod, "MAX_COPY_BYTES", 5)
    assert "超过单次复制上限" in copy_file.invoke({"source": "notes.md", "destination": "too_big.md"})


def test_move_and_delete_file_protect_workspace_and_sensitive_files(sandbox):
    workspace, outside = sandbox

    assert "已移动 notes.md 到 moved/notes.md" in move_file.invoke({
        "source": "notes.md",
        "destination": "moved/notes.md",
    })
    assert not (workspace / "notes.md").exists()
    assert (workspace / "moved" / "notes.md").read_text(encoding="utf-8") == "hello world"

    (workspace / "target.md").write_text("old", encoding="utf-8")
    assert "已存在" in move_file.invoke({"source": "moved/notes.md", "destination": "target.md"})
    assert (workspace / "target.md").read_text(encoding="utf-8") == "old"

    assert "安全原因" in move_file.invoke({"source": ".env", "destination": "env.txt"})
    assert "超出允许范围" in move_file.invoke({"source": "moved/notes.md", "destination": str(outside)})

    assert "安全原因" in delete_file.invoke({"path": ".env"})
    assert "数据库" in delete_file.invoke({"path": "memory.sqlite"})
    assert "目录" in delete_file.invoke({"path": "docs"})
    assert "超出允许范围" in delete_file.invoke({"path": str(outside)})
    assert outside.exists()

    assert "已删除 moved/notes.md" in delete_file.invoke({"path": "moved/notes.md"})
    assert not (workspace / "moved" / "notes.md").exists()


def test_create_directory_respects_workspace_sensitive_and_existing_paths(sandbox):
    workspace, outside = sandbox

    assert "已创建目录 nested/sub" in create_directory.invoke({"path": "nested/sub"})
    assert (workspace / "nested" / "sub").is_dir()

    assert "目录已存在：nested/sub" in create_directory.invoke({"path": "nested/sub"})
    assert "目录已存在：." in create_directory.invoke({"path": "."})
    assert "不能为空" in create_directory.invoke({"path": "   "})
    assert "不是目录" in create_directory.invoke({"path": "notes.md"})
    assert "创建目录失败" in create_directory.invoke({"path": "notes.md/child"})

    assert "安全原因" in create_directory.invoke({"path": ".ssh"})
    assert "安全原因" in create_directory.invoke({"path": ".env/sub"})
    assert "保留名称" in create_directory.invoke({"path": "memory.sqlite"})
    assert "超出允许范围" in create_directory.invoke({"path": str(outside.parent / "new_dir")})
    assert not (outside.parent / "new_dir").exists()


def test_file_management_tools_require_approval_for_mutations_only(sandbox):
    workspace, _ = sandbox

    assert decide_tool_permission("file_info", allow_write=False) == "allow"
    for name in ("create_directory", "copy_file", "move_file", "delete_file"):
        assert decide_tool_permission(name, allow_write=False) == "require_approval"

    # 1. 只读模式下 file_info 可直通，copy_file 被闸门拦截
    blocked_agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[
                {"name": "file_info", "args": {"path": "notes.md"}, "id": "c-info", "type": "tool_call"},
                {"name": "copy_file", "args": {"source": "notes.md", "destination": "blocked.md"}, "id": "c-copy", "type": "tool_call"},
            ]),
            AIMessage(content="完成"),
        ])),
        checkpointer=InMemorySaver(),
    )
    blocked_agent.invoke(
        {"messages": [HumanMessage(content="检查并复制")]},
        {"configurable": {"thread_id": "t-file-mgmt-readonly"}},
        context=AgentContext(task_name="test", trigger="lab", allow_write=False, workspace=str(workspace)),
    )
    assert not (workspace / "blocked.md").exists()

    # 2. 有 approval_handler 时逐次审批：拒绝不删，批准才删
    decisions: list[tuple[str, bool]] = []

    def handler(tool_name: str, _call_id: str, _args: dict) -> bool:
        approved = tool_name != "delete_file" or len(decisions) > 0
        decisions.append((tool_name, approved))
        return approved

    interactive_agent = build_agent(
        model=FakeModel(messages=iter([
            AIMessage(content="", tool_calls=[
                {"name": "delete_file", "args": {"path": "notes.md"}, "id": "c-del-1", "type": "tool_call"},
            ]),
            AIMessage(content="", tool_calls=[
                {"name": "delete_file", "args": {"path": "notes.md"}, "id": "c-del-2", "type": "tool_call"},
            ]),
            AIMessage(content="已处理"),
        ])),
        checkpointer=InMemorySaver(),
    )
    interactive_agent.invoke(
        {"messages": [HumanMessage(content="删除 notes.md")]},
        {"configurable": {"thread_id": "t-file-mgmt-approve"}},
        context=AgentContext(
            task_name="test",
            trigger="lab",
            allow_write=False,
            workspace=str(workspace),
            approval_handler=handler,
        ),
    )
    assert decisions == [("delete_file", False), ("delete_file", True)]
    assert not (workspace / "notes.md").exists()


def test_directory_operations_respect_workspace_safety_and_limits(sandbox):
    workspace, outside = sandbox
    (workspace / "docs" / "sub").mkdir(parents=True)
    (workspace / "docs" / "sub" / "nested.md").write_text("nested", encoding="utf-8")

    # 1. copy_directory
    assert "已复制目录 docs 到 docs_copy" in copy_directory.invoke({
        "source": "docs", "destination": "docs_copy",
    })
    assert (workspace / "docs_copy" / "sub" / "nested.md").read_text(encoding="utf-8") == "nested"
    assert "目标目录已存在" in copy_directory.invoke({"source": "docs", "destination": "docs_copy"})
    assert "源目录内部" in copy_directory.invoke({"source": "docs", "destination": "docs/inner"})
    assert "工作区根目录" in copy_directory.invoke({"source": ".", "destination": "root_copy"})

    # 包含敏感文件或越界软链接时拒绝整目录复制
    (workspace / "docs" / ".env").write_text("SECRET=1", encoding="utf-8")
    assert "安全原因" in copy_directory.invoke({"source": "docs", "destination": "docs_leak"})
    (workspace / "docs" / ".env").unlink()

    # 2. move_directory
    assert "已移动目录 docs_copy 到 docs_moved" in move_directory.invoke({
        "source": "docs_copy", "destination": "docs_moved",
    })
    assert not (workspace / "docs_copy").exists()
    assert (workspace / "docs_moved" / "sub" / "nested.md").is_file()
    assert "超出允许范围" in move_directory.invoke({
        "source": "docs_moved", "destination": str(outside.parent / "moved_out"),
    })

    # 3. delete_directory：非空必须 recursive=True，敏感目录与根目录受保护
    assert "目录非空" in delete_directory.invoke({"path": "docs_moved"})
    assert (workspace / "docs_moved").is_dir()
    assert "已删除目录 docs_moved" in delete_directory.invoke({
        "path": "docs_moved", "recursive": True,
    })
    assert not (workspace / "docs_moved").exists()
    assert "工作区根目录" in delete_directory.invoke({"path": ".", "recursive": True})
    assert "安全原因" in delete_directory.invoke({"path": ".ssh", "recursive": True})
    for name in ("copy_directory", "move_directory", "delete_directory"):
        assert decide_tool_permission(name, allow_write=False) == "require_approval"


def test_read_docx_and_read_xlsx_support_pagination_and_reject_unsafe_xml(sandbox):
    import json
    import zipfile

    workspace, _ = sandbox
    assert decide_tool_permission("read_docx", allow_write=False) == "allow"
    assert decide_tool_permission("read_xlsx", allow_write=False) == "allow"

    docx_path = workspace / "sample.docx"
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            "<w:p><w:r><w:t>第一段</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>第二段</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>第三段</w:t></w:r></w:p>"
            "</w:body></w:document>",
        )

    doc_page = json.loads(read_docx.invoke({"path": "sample.docx", "offset": 1, "limit": 1}))
    assert doc_page["total_paragraphs"] == 3
    assert doc_page["paragraphs"] == ["第二段"]
    assert doc_page["has_more"] is True

    # 拒绝包含 DOCTYPE 的恶意 XML
    evil_docx = workspace / "evil.docx"
    with zipfile.ZipFile(evil_docx, "w") as zf:
        zf.writestr("word/document.xml", '<!DOCTYPE foo><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>')
    assert "安全原因" in read_docx.invoke({"path": "evil.docx"})

    xlsx_path = workspace / "budget.xlsx"
    with zipfile.ZipFile(xlsx_path, "w") as zf:
        zf.writestr(
            "xl/workbook.xml",
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Summary" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/sharedStrings.xml",
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<si><t>类别</t></si><si><t>金额</t></si><si><t>硬件</t></si></sst>",
        )
        zf.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            "<sheetData>"
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
            '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="C2"><v>500</v></c></row>'
            "</sheetData></worksheet>",
        )

    xl_data = json.loads(read_xlsx.invoke({"path": "budget.xlsx", "sheet": "Summary"}))
    assert xl_data["sheet"] == "Summary"
    assert xl_data["sheets"] == ["Summary"]
    assert xl_data["total_rows"] == 2
    assert xl_data["rows"] == [["类别", "金额"], ["硬件", "", "500"]]
    assert "未找到工作表" in read_xlsx.invoke({"path": "budget.xlsx", "sheet": "Missing"})


def test_read_pdf_extracts_text_and_rejects_encrypted_or_invalid(sandbox):
    import json
    import zlib

    workspace, _ = sandbox
    assert decide_tool_permission("read_pdf", allow_write=False) == "allow"

    compressed = zlib.compress(b"BT (Hello PDF) Tj [(Axu) 10 (Agent)] TJ ET")
    pdf_bytes = (
        b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n"
        + compressed
        + b"\nendstream\nendobj\n%%EOF"
    )
    (workspace / "doc.pdf").write_bytes(pdf_bytes)
    parsed = json.loads(read_pdf.invoke({"path": "doc.pdf"}))
    assert parsed["total_chunks"] == 1
    assert "Hello PDF" in parsed["chunks"][0]
    assert "AxuAgent" in parsed["chunks"][0]

    (workspace / "locked.pdf").write_bytes(b"%PDF-1.4\n/Encrypt << >>\n%%EOF")
    assert "加密" in read_pdf.invoke({"path": "locked.pdf"})

    (workspace / "bad.pdf").write_bytes(b"NOT A PDF")
    assert "不是有效的 PDF" in read_pdf.invoke({"path": "bad.pdf"})

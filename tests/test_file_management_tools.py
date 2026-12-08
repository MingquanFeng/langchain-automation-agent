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
from agent.tools.files import copy_file, delete_file, file_info, move_file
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


def test_file_management_tools_require_approval_for_mutations_only(sandbox):
    workspace, _ = sandbox

    assert decide_tool_permission("file_info", allow_write=False) == "allow"
    for name in ("copy_file", "move_file", "delete_file"):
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

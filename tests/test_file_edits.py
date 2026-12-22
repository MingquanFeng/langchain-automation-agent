"""结构化编辑的差异审批、并发校验、备份和恢复测试。

测试把工作区和备份库都替换成 pytest 临时目录，不触碰开发数据。预览与执行分成
两个明确阶段，用外部改写模拟用户审批期间的竞态，确保旧预览不能覆盖新内容。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from agent.context import AgentContext, RepairSession
from agent.graph import build_agent
from agent.tools import edits as edits_mod
from agent.tools import files as files_mod
from agent.workspace import workspace_scope
from agent.change_tracking import capture_text, record_tool_changes, reconcile_copy, snapshot_copy
from fakes import FakeModel
from runtime.storage import RuntimeStore


# ============================================================
# 1. 测试工作区和执行辅助函数
# ============================================================

def test_p4_change_ledger_tracks_batches_new_files_and_unknown_script_write(tmp_path):
    """多批编辑和新增文件可追溯；脚本额外写入不得进入交付清单。"""
    root = tmp_path / "copy"
    root.mkdir()
    (root / "main.py").write_text("old\n", encoding="utf-8")
    baseline = snapshot_copy(root)
    store = RuntimeStore(tmp_path / "ledger.sqlite3")
    todos = [{"id": "T1", "candidate_files": ["main.py", "test_main.py"],
              "acceptance_ids": ["H01"]}]
    allowed = {"main.py", "test_main.py"}

    def write_and_record(call_id, writes, tool_name="edit_files"):
        before = snapshot_copy(root)
        text = capture_text(root, before)
        for path, content in writes.items():
            (root / path).write_text(content, encoding="utf-8")
        return record_tool_changes(
            root=root, before=before, after=snapshot_copy(root), before_text=text,
            baseline=baseline, allowed_paths=allowed, todos=todos, store=store,
            task_id="task", run_id="run", call_id=call_id, tool_name=tool_name,
        )

    first = write_and_record("first", {"main.py": "new\n", "test_main.py": "assert True\n"})
    assert {row["path"] for row in first} == {"main.py", "test_main.py"}
    assert all(row["step_ids"] == ["T1"] and row["acceptance_ids"] == ["H01"] for row in first)
    assert "-old" in first[0]["diff"] and "+new" in first[0]["diff"]
    write_and_record("second", {"main.py": "newer\n"})
    assert [row["call_id"] for row in store.list_dev_file_changes("task")] == ["first", "first", "second"]
    assert reconcile_copy(root=root, baseline=baseline, allowed_paths=allowed,
                          store=store, task_id="task")["deliverable"]

    write_and_record("script", {"surprise.txt": "side effect\n"}, "run_command")
    review = reconcile_copy(root=root, baseline=baseline, allowed_paths=allowed,
                            store=store, task_id="task")
    assert review["unknown"] == ["surprise.txt"]
    assert not review["deliverable"]
    # 未经账本的外部改写也不能借用上一批摘要通过核对。
    (root / "main.py").write_text("external\n", encoding="utf-8")
    review = reconcile_copy(root=root, baseline=baseline, allowed_paths=allowed,
                            store=store, task_id="task")
    assert "main.py" in review["unknown"]

    # 测试运行时生成的临时 SQLite 数据库不应污染副本差异账本。
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests" / "test_todo.db").write_bytes(b"sqlite-temp")
    snap_with_db = snapshot_copy(root)
    assert "tests/test_todo.db" not in snap_with_db


def test_p4_audit_covers_every_workspace_write_tool():
    """新增文件管理工具时必须进入同一账本扫描入口。"""
    from agent.middleware.events import _P4_AUDITED_TOOLS
    from agent.tools.risk import TOOL_RISK_LEVELS

    workspace_writes = {
        name for name, level in TOOL_RISK_LEVELS.items() if level == "workspace_write"
    }
    assert workspace_writes <= _P4_AUDITED_TOOLS

@pytest.fixture
def edit_workspace(tmp_path, monkeypatch):
    """每项测试使用独立工作区、备份库和预备状态表。"""
    workspace = tmp_path / "workspace"
    backups = tmp_path / "backups"
    workspace.mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", workspace.resolve())
    monkeypatch.setattr(edits_mod, "BACKUP_DIR", backups.resolve())
    with edits_mod._PREPARED_LOCK:
        edits_mod._PREPARED.clear()
        edits_mod._PREPARED_GROUPS.clear()
    yield workspace, backups
    with edits_mod._PREPARED_LOCK:
        edits_mod._PREPARED.clear()
        edits_mod._PREPARED_GROUPS.clear()


def test_group_preview_combines_same_file_and_rechecks_whole_baseline(edit_workspace):
    """一张卡展示两份完整差异；同文件多处替换合并，旧批准遇到外部改写失效。"""
    workspace, backups = edit_workspace
    (workspace / "src").mkdir()
    first = workspace / "src" / "a.py"
    second = workspace / "src" / "b.py"
    first.write_text("one\ntwo\n", encoding="utf-8")
    second.write_text("three\n", encoding="utf-8")
    context = AgentContext()
    preview = edits_mod.prepare_approval_preview("edit_files", "group-call", {
        "edits": [
            {"path": "src/a.py", "old_text": "one", "new_text": "ONE"},
            {"path": "src/a.py", "old_text": "two", "new_text": "TWO"},
            {"path": "src/b.py", "old_text": "three", "new_text": "THREE"},
        ],
    }, context)
    assert preview.error is None
    assert [item["path"] for item in preview.args["files"]] == ["src/a.py", "src/b.py"]
    assert "-one" in preview.args["diff"] and "+TWO" in preview.args["diff"]
    assert "-three" in preview.args["diff"] and "+THREE" in preview.args["diff"]
    assert first.read_text(encoding="utf-8") == "one\ntwo\n"
    assert not backups.exists()
    second.write_text("external\n", encoding="utf-8")
    group = edits_mod.take_prepared_edit_group(context, "group-call")
    assert "src/b.py 在等待批准期间发生了变化" in edits_mod.validate_prepared_edit_group(group)
    assert edits_mod.take_prepared_edit_group(context, "group-call") is None


def test_group_preview_rejects_invalid_member_without_storing_approval(edit_workspace):
    """任一文件预览失败时整组不产生可批准快照，拒绝时也清理快照。"""
    workspace, _ = edit_workspace
    (workspace / "a.py").write_text("before\n", encoding="utf-8")
    context = AgentContext()
    preview = edits_mod.prepare_approval_preview("edit_files", "bad-group", {
        "edits": [
            {"path": "a.py", "old_text": "before", "new_text": "after"},
            {"path": "missing.py", "old_text": "x", "new_text": "y"},
        ],
    }, context)
    assert preview.error and edits_mod.take_prepared_edit_group(context, "bad-group") is None
    good = edits_mod.prepare_approval_preview("edit_files", "rejected-group", {
        "edits": [{"path": "a.py", "old_text": "before", "new_text": "after"}],
    }, context)
    assert good.error is None
    edits_mod.discard_approval_preview(context, "rejected-group")
    assert edits_mod.take_prepared_edit_group(context, "rejected-group") is None


def test_plan_approval_invalidates_prepared_source_edit(edit_workspace):
    """编辑等待逐次审批时才批准计划，旧预览不能写入原目录。"""
    source, _ = edit_workspace
    original = source / "calculator.py"
    original.write_text("return a + b\n", encoding="utf-8")
    copy = source.parent / "isolated-copy"
    copy.mkdir()
    copied = copy / "calculator.py"
    copied.write_text(original.read_text(encoding="utf-8"), encoding="utf-8")
    context = AgentContext()
    args = {"path": "calculator.py", "old_text": "a + b", "new_text": "a * b"}

    preview = edits_mod.prepare_approval_preview("edit_file", "pending", args, context)
    assert preview.error is None
    context.isolated_copy = SimpleNamespace(copy_root=str(copy))
    with workspace_scope(copy):
        result = edits_mod._execute_prepared(edits_mod._take_prepared(context, "pending"), context)

    assert "旧预览已失效" in result
    assert original.read_text(encoding="utf-8") == "return a + b\n"
    assert copied.read_text(encoding="utf-8") == "return a + b\n"

    with workspace_scope(copy):
        fresh = edits_mod.prepare_approval_preview("edit_file", "fresh", args, context)
        assert fresh.error is None
        result = edits_mod._execute_prepared(edits_mod._take_prepared(context, "fresh"), context)
    assert result.startswith("已编辑 ")
    assert original.read_text(encoding="utf-8") == "return a + b\n"
    assert copied.read_text(encoding="utf-8") == "return a * b\n"


def _runtime(context, call_id):
    """构造工具函数只使用的 ToolRuntime 字段替身。"""
    return SimpleNamespace(context=context, tool_call_id=call_id)


def _repair_store(tmp_path, monkeypatch, workspace):
    """建立真实 SQLite 修复来源并将工具的存储入口指向隔离库。"""
    import runtime.storage as storage_mod

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.start_run(run_id="source", thread_id="thread", task_name="check", trigger="api",
                    instruction="check", workspace=str(workspace))
    check_id = store.start_command_execution(
        run_id="source", call_id="check", category="python_test", argv='["python3"]',
        cwd=".", timeout_seconds=30, workspace=str(workspace),
    )
    store.finish_command_execution(check_id, status="failed", exit_code=1, output_summary="failed")
    store.finish_run("source", status="failed")
    store.start_run(run_id="repair", thread_id="thread", task_name="repair", trigger="api",
                    instruction="repair", workspace=str(workspace),
                    repair_source_run_id="source", repair_source_call_id="check")
    monkeypatch.setattr(storage_mod, "get_runtime_store", lambda: store)
    context = AgentContext(run_id="repair", workspace=str(workspace), repair_session=RepairSession(
        argv=["python3"], cwd=".", timeout_seconds=30, output_summary="failed",
        source_run_id="source", source_call_id="check",
    ))
    return store, context


def test_group_edit_writes_after_one_preview_and_records_progress(edit_workspace, tmp_path, monkeypatch):
    """批准后的两文件写入各有备份，整组和文件进度可持久读取。"""
    workspace, backups = edit_workspace
    store, context = _repair_store(tmp_path, monkeypatch, workspace)
    (workspace / "a.py").write_text("old a\n", encoding="utf-8")
    (workspace / "b.py").write_text("old b\n", encoding="utf-8")
    edits = [
        {"path": "a.py", "old_text": "old a", "new_text": "new a"},
        {"path": "b.py", "old_text": "old b", "new_text": "new b"},
    ]
    assert edits_mod.prepare_approval_preview("edit_files", "group-write", {"edits": edits}, context).error is None
    result = edits_mod.edit_files.func(edits=edits, runtime=_runtime(context, "group-write"))
    assert result.startswith("已编辑整组 2 个文件")
    assert context.edit_results["group-write"] == "succeeded"
    assert (workspace / "a.py").read_text(encoding="utf-8") == "new a\n"
    assert (workspace / "b.py").read_text(encoding="utf-8") == "new b\n"
    assert len(list(backups.glob("*.json"))) == 2
    group_id = store.unfinished_repair_change_groups(str(workspace))[0]
    group = store.get_repair_change_group(group_id, workspace=str(workspace))
    assert group["status"] == "applied"
    assert [file["status"] for file in group["files"]] == ["written", "written"]
    assert edits_mod.edit_files.func(edits=edits, runtime=_runtime(context, "group-write")) == "缺少已批准的整组差异，本次未写入。"


def test_group_edit_rolls_back_first_when_second_write_fails(edit_workspace, tmp_path, monkeypatch):
    """第二个文件写失败后撤回第一处，第三处仍为原文。"""
    workspace, _ = edit_workspace
    store, context = _repair_store(tmp_path, monkeypatch, workspace)
    for name in ("a.py", "b.py", "c.py"):
        (workspace / name).write_text("old\n", encoding="utf-8")
    edits = [{"path": name, "old_text": "old", "new_text": "new"}
             for name in ("a.py", "b.py", "c.py")]
    assert edits_mod.prepare_approval_preview("edit_files", "group-fail", {"edits": edits}, context).error is None
    original_write = files_mod._atomic_write

    def fail_second(target, content):
        if target.name == "b.py" and content == "new\n":
            raise OSError("injected write failure")
        return original_write(target, content)

    monkeypatch.setattr(files_mod, "_atomic_write", fail_second)
    result = edits_mod.edit_files.func(edits=edits, runtime=_runtime(context, "group-fail"))
    assert "injected write failure" in result
    assert "a.py：已撤回" in result
    assert [name.read_text(encoding="utf-8") for name in (workspace / "a.py", workspace / "b.py", workspace / "c.py")] == ["old\n"] * 3
    group = store.get_repair_change_group(store.unfinished_repair_change_groups(str(workspace))[0], workspace=str(workspace)) if store.unfinished_repair_change_groups(str(workspace)) else None
    assert group is None


def test_group_edit_keeps_external_change_during_rollback(edit_workspace, tmp_path, monkeypatch):
    """写第二个文件失败前用户又改了第一处，撤回必须保留该外部内容。"""
    workspace, _ = edit_workspace
    store, context = _repair_store(tmp_path, monkeypatch, workspace)
    first = workspace / "a.py"
    second = workspace / "b.py"
    first.write_text("old\n", encoding="utf-8")
    second.write_text("old\n", encoding="utf-8")
    edits = [{"path": name, "old_text": "old", "new_text": "new"} for name in ("a.py", "b.py")]
    assert edits_mod.prepare_approval_preview("edit_files", "external", {"edits": edits}, context).error is None
    original_write = files_mod._atomic_write

    def external_change(target, content):
        if target.name == "b.py":
            first.write_text("user edit\n", encoding="utf-8")
            raise OSError("injected write failure")
        return original_write(target, content)

    monkeypatch.setattr(files_mod, "_atomic_write", external_change)
    result = edits_mod.edit_files.func(edits=edits, runtime=_runtime(context, "external"))
    assert "a.py：外部内容已保留" in result
    assert first.read_text(encoding="utf-8") == "user edit\n"
    assert second.read_text(encoding="utf-8") == "old\n"
    group = store.get_repair_change_group(store.unfinished_repair_change_groups(str(workspace))[0], workspace=str(workspace))
    assert group["status"] == "conflict"


def test_group_edit_uses_one_approval_and_rejects_changed_baseline(edit_workspace, tmp_path, monkeypatch):
    """整组只有一次审批；审批期间任一文件变化，全组保持现状。"""
    workspace, backups = edit_workspace
    _, context = _repair_store(tmp_path, monkeypatch, workspace)
    first = workspace / "a.py"
    second = workspace / "b.py"
    first.write_text("old\n", encoding="utf-8")
    second.write_text("old\n", encoding="utf-8")
    calls = []

    def approve(name, call_id, args):
        calls.append((name, call_id, args))
        second.write_text("external\n", encoding="utf-8")
        return True

    context.approval_handler = approve
    context.allow_write = False
    model_call = AIMessage(content="", tool_calls=[{
        "name": "edit_files",
        "args": {"edits": [
            {"path": "a.py", "old_text": "old", "new_text": "new"},
            {"path": "b.py", "old_text": "old", "new_text": "new"},
        ]},
        "id": "one-group",
        "type": "tool_call",
    }])
    agent = build_agent(model=FakeModel(messages=iter([model_call, AIMessage(content="已停止")])),
                        checkpointer=InMemorySaver())
    agent.invoke({"messages": [HumanMessage(content="修复检查")]},
                 {"configurable": {"thread_id": "group-approval"}}, context=context)
    assert len(calls) == 1
    assert calls[0][:2] == ("edit_files", "one-group")
    assert [file["path"] for file in calls[0][2]["files"]] == ["a.py", "b.py"]
    assert first.read_text(encoding="utf-8") == "old\n"
    assert second.read_text(encoding="utf-8") == "external\n"
    assert not backups.exists()


def test_group_repair_stops_after_three_failed_checks(edit_workspace, tmp_path, monkeypatch):
    """每轮整组只批一次、复验一次；三轮失败后第四组不得写入。"""
    from agent.tools import commands as commands_mod

    workspace, _ = edit_workspace
    store, context = _repair_store(tmp_path, monkeypatch, workspace)
    (workspace / "package.json").write_text('{"scripts":{"test":"node --test"}}', encoding="utf-8")
    (workspace / "src").mkdir()
    for name in ("a.js", "b.js"):
        (workspace / "src" / name).write_text("// attempt 0\n", encoding="utf-8")
    context.repair_session.argv = ["npm", "run", "test"]
    context.repair_session.timeout_seconds = 60
    context.allow_write = False
    approvals = []
    context.approval_handler = lambda name, call_id, args: approvals.append(name) or True
    monkeypatch.setattr(commands_mod, "_run_process", lambda *args: ("failed", 1, "still failing"))
    replies = []
    for attempt in range(1, 5):
        replies.append(AIMessage(content="", tool_calls=[{
            "name": "edit_files", "id": f"group-{attempt}", "type": "tool_call",
            "args": {"edits": [{
                "path": f"src/{name}", "old_text": f"attempt {attempt - 1}",
                "new_text": f"attempt {attempt}",
            } for name in ("a.js", "b.js")]},
        }]))
        replies.append(AIMessage(content="", tool_calls=[{
            "name": "run_command", "id": f"verify-{attempt}", "type": "tool_call",
            "args": {"argv": ["npm", "run", "test"], "cwd": ".", "timeout_seconds": 60},
        }]))
    replies.append(AIMessage(content="三轮失败，停止。"))
    agent = build_agent(model=FakeModel(messages=iter(replies)), checkpointer=InMemorySaver())
    agent.invoke({"messages": [HumanMessage(content="修复失败检查")]},
                 {"configurable": {"thread_id": "three-group-rounds"}}, context=context)
    assert approvals == ["edit_files", "run_command"] * 3
    assert context.repair_session.attempts == 3
    assert context.repair_session.terminal_status == "failed"
    assert (workspace / "src" / "a.js").read_text(encoding="utf-8") == "// attempt 3\n"
    assert (workspace / "src" / "b.js").read_text(encoding="utf-8") == "// attempt 3\n"
    assert store.unfinished_repair_change_groups(str(workspace)) == []


def _prepare_edit(context, call_id, *, path="src/app.py", old="旧值", new="新值", replace_all=False):
    return edits_mod.prepare_approval_preview(
        "edit_file",
        call_id,
        {"path": path, "old_text": old, "new_text": new, "replace_all": replace_all},
        context,
    )


# ============================================================
# 2. 预览、批准和备份
# ============================================================

def test_edit_preview_is_side_effect_free_and_approved_edit_creates_backup(edit_workspace):
    """预览不写文件；执行前保留权限和原文备份，结果返回 backup_id。"""
    workspace, backups = edit_workspace
    target = workspace / "src" / "app.py"
    target.parent.mkdir()
    target.write_text("第一行\n旧值\n末行\n", encoding="utf-8")
    target.chmod(0o744)
    context = AgentContext()

    preview = _prepare_edit(context, "edit-1")
    assert preview.error is None
    assert preview.args["path"] == "src/app.py"
    assert "--- a/src/app.py" in preview.args["diff"]
    assert "+新值" in preview.args["diff"] and "-旧值" in preview.args["diff"]
    assert set(preview.args) == {"path", "summary", "diff"}
    assert target.read_text(encoding="utf-8") == "第一行\n旧值\n末行\n"
    assert not backups.exists()

    result = edits_mod.edit_file.func(
        path="src/app.py",
        old_text="旧值",
        new_text="新值",
        replace_all=False,
        runtime=_runtime(context, "edit-1"),
    )
    match = re.search(r"备份 (\d{8}T\d{6}Z-[0-9a-f]{12})", result)
    assert match, result
    assert target.read_text(encoding="utf-8") == "第一行\n新值\n末行\n"
    assert (target.stat().st_mode & 0o777) == 0o744
    backup = backups / f"{match.group(1)}.json"
    assert backup.is_file()
    assert (backup.stat().st_mode & 0o777) == 0o600

    listed = edits_mod.list_file_backups.invoke({"path": "src/app.py"})
    assert match.group(1) in listed and "src/app.py" in listed
    assert "第一行" not in listed  # 列表只给元数据，不泄露完整备份正文。


def test_restore_has_reverse_diff_and_creates_rollback_backup(edit_workspace):
    """恢复先展示反向 diff，覆盖前再备份当前状态，因此恢复也可撤销。"""
    workspace, backups = edit_workspace
    target = workspace / "note.txt"
    target.write_text("版本一\n", encoding="utf-8")
    context = AgentContext()
    preview = _prepare_edit(context, "edit-restore", path="note.txt", old="版本一", new="版本二")
    assert preview.error is None
    edit_result = edits_mod.edit_file.func(
        path="note.txt", old_text="版本一", new_text="版本二", replace_all=False,
        runtime=_runtime(context, "edit-restore"),
    )
    original_backup = re.search(r"备份 (\S+)。", edit_result).group(1)

    restore_preview = edits_mod.prepare_approval_preview(
        "restore_file_backup",
        "restore-1",
        {"backup_id": original_backup},
        context,
    )
    assert restore_preview.error is None
    assert restore_preview.args["backup_id"] == original_backup
    assert "-版本二" in restore_preview.args["diff"]
    assert "+版本一" in restore_preview.args["diff"]
    assert target.read_text(encoding="utf-8") == "版本二\n"

    restore_result = edits_mod.restore_file_backup.func(
        backup_id=original_backup,
        runtime=_runtime(context, "restore-1"),
    )
    assert target.read_text(encoding="utf-8") == "版本一\n"
    rollback = re.search(r"备份 (\S+)。", restore_result).group(1)
    assert rollback != original_backup
    assert len(list(backups.glob("*.json"))) == 2


# ============================================================
# 3. 拒绝、竞态与安全边界
# ============================================================

def test_rejected_agent_edit_shows_diff_but_never_writes_or_backs_up(edit_workspace):
    """真实中间件链把安全 diff 交给审批回调，拒绝后工具 handler 不执行。"""
    workspace, backups = edit_workspace
    target = workspace / "config.txt"
    target.write_text("mode=old\n", encoding="utf-8")
    captured = []

    tool_call = AIMessage(content="", tool_calls=[{
        "name": "edit_file",
        "args": {"path": "config.txt", "old_text": "mode=old", "new_text": "mode=new"},
        "id": "reject-edit",
        "type": "tool_call",
    }])
    agent = build_agent(
        model=FakeModel(messages=iter([tool_call, AIMessage(content="已取消修改")])),
        checkpointer=InMemorySaver(),
    )
    context = AgentContext(allow_write=False)

    def reject(name, call_id, args):
        captured.append((name, call_id, args))
        return False

    context.approval_handler = reject
    agent.invoke(
        {"messages": [HumanMessage(content="改配置")]},
        {"configurable": {"thread_id": "reject-edit"}},
        context=context,
    )
    assert target.read_text(encoding="utf-8") == "mode=old\n"
    assert not backups.exists()
    assert len(captured) == 1
    name, call_id, args = captured[0]
    assert (name, call_id) == ("edit_file", "reject-edit")
    assert "diff" in args and "old_text" not in args and "new_text" not in args
    with edits_mod._PREPARED_LOCK:
        assert edits_mod._PREPARED == {}


def test_file_changed_while_waiting_for_approval_is_not_overwritten(edit_workspace):
    """批准前后的 SHA-256 不一致时拒绝旧预览，且不创建误导性备份。"""
    workspace, backups = edit_workspace
    target = workspace / "race.txt"
    target.write_text("旧值\n", encoding="utf-8")
    context = AgentContext()
    assert _prepare_edit(context, "race", path="race.txt").error is None
    target.write_text("其他进程的新内容\n", encoding="utf-8")

    result = edits_mod.edit_file.func(
        path="race.txt", old_text="旧值", new_text="新值", replace_all=False,
        runtime=_runtime(context, "race"),
    )
    assert "等待批准期间发生了变化" in result
    assert target.read_text(encoding="utf-8") == "其他进程的新内容\n"
    assert not backups.exists()


def test_edit_rejects_ambiguous_sensitive_binary_and_oversized_files(edit_workspace):
    """歧义替换和不可安全编辑的文件在审批前失败，不产生预备状态。"""
    workspace, _ = edit_workspace
    (workspace / "many.txt").write_text("旧值 旧值", encoding="utf-8")
    (workspace / ".env").write_text("TOKEN=secret", encoding="utf-8")
    (workspace / "binary.bin").write_bytes(b"\x00old")
    (workspace / "invalid.txt").write_bytes(b"\xffold")
    (workspace / "large.txt").write_bytes(b"x" * (edits_mod.MAX_EDIT_BYTES + 1))
    context = AgentContext()

    ambiguous = _prepare_edit(context, "ambiguous", path="many.txt")
    assert "出现 2 次" in ambiguous.error
    assert "安全原因" in _prepare_edit(context, "secret", path=".env").error
    assert "二进制" in _prepare_edit(context, "binary", path="binary.bin", old="old").error
    assert "UTF-8" in _prepare_edit(context, "invalid", path="invalid.txt", old="old").error
    assert "编辑上限" in _prepare_edit(context, "large", path="large.txt", old="x").error


def test_backup_ids_and_workspace_ownership_are_validated(edit_workspace, monkeypatch, tmp_path):
    """非法 ID 不能穿越备份目录，切换工作目录后也不能误恢复旧项目。"""
    workspace, _ = edit_workspace
    target = workspace / "owner.txt"
    target.write_text("one", encoding="utf-8")
    context = AgentContext()
    assert _prepare_edit(context, "owner", path="owner.txt", old="one", new="two").error is None
    result = edits_mod.edit_file.func(
        path="owner.txt", old_text="one", new_text="two", replace_all=False,
        runtime=_runtime(context, "owner"),
    )
    backup_id = re.search(r"备份 (\S+)。", result).group(1)

    invalid = edits_mod.prepare_approval_preview(
        "restore_file_backup", "bad-id", {"backup_id": "../../etc/passwd"}, context,
    )
    assert "格式无效" in invalid.error

    other = tmp_path / "other-workspace"
    other.mkdir()
    monkeypatch.setattr(files_mod, "SANDBOX", other.resolve())
    wrong_workspace = edits_mod.prepare_approval_preview(
        "restore_file_backup", "wrong-workspace", {"backup_id": backup_id}, context,
    )
    assert "另一个工作目录" in wrong_workspace.error

    # 合法的任务副本归属（allowed_workspaces）应允许读取该备份。
    allowed_record, allowed_err = edits_mod._load_backup(
        backup_id, allowed_workspaces=[workspace],
    )
    assert allowed_err == ""
    assert allowed_record is not None
    assert allowed_record["backup_id"] == backup_id

    # 无关副本目录即使出现在 allowed_workspaces 中，也不能放行其他项目的备份。
    unrelated_copy = tmp_path / "unrelated-copy"
    unrelated_copy.mkdir()
    denied_record, denied_err = edits_mod._load_backup(
        backup_id, allowed_workspaces=[unrelated_copy],
    )
    assert denied_record is None
    assert "另一个工作目录" in denied_err


def test_backup_pruning_keeps_other_workspace_records(edit_workspace, tmp_path):
    """一个项目超过备份上限时，只删除本项目最旧备份。"""
    _, backups = edit_workspace
    project_a, project_b = tmp_path / "project-a", tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    backups.mkdir()

    project_a_backups = []
    for index in range(edits_mod.MAX_BACKUPS + 1):
        path = backups / f"project-a-{index:03}.json"
        path.write_text(json.dumps({"workspace": str(project_a)}), encoding="utf-8")
        os.utime(path, (index + 1, index + 1))
        project_a_backups.append(path)
    project_b_backup = backups / "project-b.json"
    project_b_backup.write_text(json.dumps({"workspace": str(project_b)}), encoding="utf-8")

    with workspace_scope(project_a):
        edits_mod._prune_backups()

    assert not project_a_backups[0].exists()
    assert all(path.exists() for path in project_a_backups[1:])
    assert project_b_backup.exists()


def test_backup_pruning_keeps_unfinished_repair_backup(edit_workspace, tmp_path, monkeypatch):
    """未完成的整组修复仍引用最旧备份时，清理必须保留它。"""
    import runtime.storage as storage_mod

    _, backups = edit_workspace
    workspace = tmp_path / "repair-workspace"
    workspace.mkdir()
    backups.mkdir()
    backup_paths = []
    for index in range(edits_mod.MAX_BACKUPS + 1):
        path = backups / f"repair-{index:03}.json"
        path.write_text(json.dumps({"workspace": str(workspace)}), encoding="utf-8")
        os.utime(path, (index + 1, index + 1))
        backup_paths.append(path)

    class ProtectedStore:
        def protected_repair_backup_ids(self, current_workspace):
            assert current_workspace == str(workspace)
            return {backup_paths[0].stem}

    monkeypatch.setattr(storage_mod, "get_runtime_store", lambda: ProtectedStore())
    with workspace_scope(workspace):
        edits_mod._prune_backups()
    assert all(path.exists() for path in backup_paths)


def test_repair_concurrent_edits_only_one_passes_edit_pending_gate(edit_workspace):
    """同一修复轮次并发发起两个 edit_file 时，仅第一个能进入审批。"""
    import threading
    from types import SimpleNamespace
    from agent.context import AgentContext, RepairSession
    from agent.middleware.events import EventBridgeMiddleware

    workspace, _ = edit_workspace
    target_a = workspace / "app" / "a.py"
    target_b = workspace / "app" / "b.py"
    target_a.parent.mkdir(parents=True, exist_ok=True)
    target_a.write_text("x = 1\n", encoding="utf-8")
    target_b.write_text("y = 1\n", encoding="utf-8")

    entered = threading.Barrier(2)
    release_first = threading.Event()
    approved_calls = []

    def approve(name, call_id, _args):
        approved_calls.append(call_id)
        release_first.wait(timeout=5)
        return False

    session = RepairSession(argv=["pytest"], cwd=".", timeout_seconds=60, output_summary="failed")
    ctx = AgentContext(
        allow_write=False,
        workspace=str(workspace),
        approval_handler=approve,
        repair_session=session,
    )
    mw = EventBridgeMiddleware()
    results = {}

    def invoke(call_id, path, old_text, new_text):
        entered.wait(timeout=5)
        req = SimpleNamespace(
            tool_call={"id": call_id, "name": "edit_file", "args": {"path": path, "old_text": old_text, "new_text": new_text}},
            runtime=SimpleNamespace(context=ctx),
        )
        results[call_id] = mw.wrap_tool_call(req, lambda _r: None)

    t1 = threading.Thread(target=invoke, args=("c1", "app/a.py", "x = 1", "x = 2"))
    t2 = threading.Thread(target=invoke, args=("c2", "app/b.py", "y = 1", "y = 2"))
    t1.start()
    t2.start()
    # 等到其中一个进入审批后放行
    for _ in range(100):
        if approved_calls:
            break
        threading.Event().wait(0.02)
    release_first.set()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert len(approved_calls) == 1
    rejected_msg = next(msg for cid, msg in results.items() if cid != approved_calls[0])
    assert "等待上一处编辑" in rejected_msg.content


def test_p4_approved_extra_write_path_does_not_fail_preflight(tmp_path):
    """隔离副本中经逐次审批写入的计划外文件，后续写入前核对不得将其误判为未知变更。"""
    from types import SimpleNamespace
    from agent.context import AgentContext, TaskPlanAuthorization
    from agent.middleware.events import EventBridgeMiddleware
    from runtime.storage import RuntimeStore

    ws = tmp_path / "ws"
    copy_root = tmp_path / "copy"
    ws.mkdir()
    copy_root.mkdir()
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    auth = TaskPlanAuthorization(
        authorization_id="auth-extra",
        task_id="task-extra",
        workspace=str(ws),
        scope_version=1,
        plan_version=1,
        write_paths=("tests/test_api.py",),
    )
    ctx = AgentContext(
        allow_write=True,
        workspace=str(ws),
        isolated_copy=SimpleNamespace(
            task_id="task-extra",
            source_root=str(ws),
            copy_root=str(copy_root),
            copied_files={},
            inherited_rules=None,
        ),
        plan_authorization=auth,
        runtime_store=store,
        approval_handler=lambda name, call_id, preview: True,
    )
    mw = EventBridgeMiddleware()

    # 1. 逐次审批写入计划外文件 tests/conftest.py
    req1 = SimpleNamespace(
        tool_call={"id": "c-extra", "name": "write_file", "args": {"path": "tests/conftest.py", "content": "x = 1\n"}},
        runtime=SimpleNamespace(context=ctx),
    )
    def write_conftest(_r):
        p = copy_root / "tests" / "conftest.py"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x = 1\n", encoding="utf-8")
        return "ok"
    assert mw.wrap_tool_call(req1, write_conftest) == "ok"
    assert "tests/conftest.py" in auth.approved_extra_write_paths

    # 2. 后续再写计划内文件 tests/test_api.py 时，preflight 不应因 conftest.py 抛 ValueError
    req2 = SimpleNamespace(
        tool_call={"id": "c-plan", "name": "write_file", "args": {"path": "tests/test_api.py", "content": "def test_ok(): pass\n"}},
        runtime=SimpleNamespace(context=ctx),
    )
    def write_test(_r):
        p = copy_root / "tests" / "test_api.py"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("def test_ok(): pass\n", encoding="utf-8")
        return "ok"
    assert mw.wrap_tool_call(req2, write_test) == "ok"
    assert ctx.change_audit["unknown"] == []

    # 3. 模拟暂停后重新构造 TaskPlanAuthorization（内存中 approved_extra_write_paths 清空），仍不应误判为未知变更
    auth_reloaded = TaskPlanAuthorization(
        authorization_id="auth-extra",
        task_id="task-extra",
        workspace=str(ws),
        scope_version=1,
        plan_version=1,
        write_paths=("tests/test_api.py",),
    )
    ctx_reloaded = AgentContext(
        allow_write=True,
        workspace=str(ws),
        isolated_copy=ctx.isolated_copy,
        plan_authorization=auth_reloaded,
        runtime_store=store,
        approval_handler=lambda name, call_id, preview: True,
    )
    req3 = SimpleNamespace(
        tool_call={"id": "c-plan-2", "name": "write_file", "args": {"path": "tests/test_api.py", "content": "def test_ok2(): pass\n"}},
        runtime=SimpleNamespace(context=ctx_reloaded),
    )
    assert mw.wrap_tool_call(req3, write_test) == "ok"
    assert ctx_reloaded.change_audit["unknown"] == []


def test_edit_rstrip_fallback_and_line_hint_on_mismatch(edit_workspace):
    """精确匹配因行尾空白差一点失败时，若行尾归一化后全文件唯一匹配应成功；仍失败时应给出行号提示。"""
    workspace, _ = edit_workspace
    target = workspace / "app.js"
    target.write_text("function a() {   \n  return 1;\n}\nfunction b() {\n  return 2;\n}\n", encoding="utf-8")
    context = AgentContext()

    # 1. old_text 少了行尾空格，但按 rstrip 全文件唯一匹配，应成功替换
    preview = _prepare_edit(
        context,
        "rstrip-ok",
        path="app.js",
        old="function a() {\n  return 1;\n}",
        new="function a() {\n  return 10;\n}",
    )
    assert preview.error is None
    res = edits_mod.edit_file.func(
        path="app.js",
        old_text="function a() {\n  return 1;\n}",
        new_text="function a() {\n  return 10;\n}",
        replace_all=False,
        runtime=_runtime(context, "rstrip-ok"),
    )
    assert res.startswith("已编辑 ")
    assert "return 10;" in target.read_text(encoding="utf-8")

    # 2. 仍不匹配时，应提示总行数与相近行号，且 edit_files 标明 edits[idx]
    group_res = edits_mod.prepare_approval_preview(
        "edit_files",
        "group-hint",
        {
            "edits": [
                {"path": "app.js", "old_text": "function b() {\n  return 999;\n}", "new_text": "x"},
            ]
        },
        context,
    )
    assert group_res.error is not None
    assert "edits[1] (app.js)" in group_res.error
    assert "共 6 行" in group_res.error
    assert "第 4 行附近" in group_res.error

"""Phase 12：里程碑拆分、结构化任务笔记、分支交付与 Alembic 迁移演练测试。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent.task_delivery import deliver_task_on_branch, build_task_recovery_context
from agent.tools import commands as cmd_mod
from agent.tools.commands import CommandValidationError, _validate_argv
from agent.workspace import workspace_scope
from runtime.storage import RuntimeStore


def _make_store(tmp_path: Path) -> RuntimeStore:
    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    return store


def test_dev_task_notes_and_milestones_persist_and_redact(tmp_path):
    store = _make_store(tmp_path)
    ws = str(tmp_path / "ws")
    task_id = store.record_plan_version(
        task_id="task-p12",
        run_id="run-p12",
        thread_id="t1",
        workspace=ws,
        title="大需求拆解",
        plan_version=1,
        scope_version=1,
        actor="agent",
        action="create",
        todos=[],
        status="in_progress",
    )

    notes = store.update_dev_task_notes(
        task_id,
        decisions=["使用 SQLite 持久化", "使用 SQLite 持久化"],
        contracts=["API 返回 JSON 对象"],
        pitfalls=["禁止泄露 sk-1234567890abcdef1234567890"],
    )
    assert notes["decisions"] == ["使用 SQLite 持久化"]
    assert notes["contracts"] == ["API 返回 JSON 对象"]
    assert "sk-1234567890abcdef1234567890" not in notes["pitfalls"][0]

    milestones = store.upsert_dev_task_milestones(
        task_id,
        [
            {"id": "m1", "title": "存储层扩展", "status": "verified", "scope_paths": ["runtime/storage.py"]},
            {"id": "m2", "title": "分支交付", "status": "pending", "scope_paths": ["agent/task_delivery.py"]},
        ],
    )
    assert [m["id"] for m in milestones] == ["m1", "m2"]
    assert milestones[0]["status"] == "verified"

    with pytest.raises(ValueError):
        store.upsert_dev_task_milestones(task_id, [{"id": "m3", "title": "坏状态", "status": "bogus"}])

    rec = build_task_recovery_context(store, run_id="missing-run", workspace=ws)
    assert rec["has_dev_task"] is False
    task = store.get_dev_task(task_id, workspace=ws)
    assert task is not None
    assert len(task["milestones"]) == 2
    assert task["notes"]["decisions"] == ["使用 SQLite 持久化"]


def test_deliver_task_on_branch_validates_and_never_pushes(tmp_path, monkeypatch):
    store = _make_store(tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    copy_root = tmp_path / "copy"
    copy_root.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    # 未确认时拒绝
    denied = deliver_task_on_branch(
        store,
        task_id="t-1",
        workspace=str(repo),
        branch_name="feat/demo",
        user_confirmed_sync=False,
    )
    assert denied["ok"] is False
    assert "确认" in denied["reason"]

    # 非法分支名拒绝
    bad_branch = deliver_task_on_branch(
        store,
        task_id="t-1",
        workspace=str(repo),
        branch_name="../bad branch",
        user_confirmed_sync=True,
    )
    assert bad_branch["ok"] is False
    assert "不合法" in bad_branch["reason"]

    # 已存在分支拒绝（如当前默认分支）
    cur = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, text=True).strip()
    exists = deliver_task_on_branch(
        store,
        task_id="t-1",
        workspace=str(repo),
        branch_name=cur,
        user_confirmed_sync=True,
    )
    assert exists["ok"] is False
    assert "已存在" in exists["reason"]

    # 模拟 preflight 与 sync 成功时，创建分支并本地提交且不 push
    (copy_root / "app.py").write_text("x = 2\n", encoding="utf-8")
    monkeypatch.setattr(
        "agent.task_delivery.preflight_sync_to_source",
        lambda *a, **kw: {"ok": True, "copy_root": str(copy_root), "plan_items": []},
    )

    def _fake_sync(store_arg, *, task_id, workspace, acceptance_cleanup=None, user_confirmed_sync=False):
        (Path(workspace) / "app.py").write_text("x = 2\n", encoding="utf-8")
        return {"ok": True, "sync_id": "s1", "sync_state": "delivered", "files": [{"path": "app.py"}]}

    monkeypatch.setattr("agent.task_delivery.sync_task_to_source", _fake_sync)

    ok_res = deliver_task_on_branch(
        store,
        task_id="task-abc12345",
        workspace=str(repo),
        branch_name="feat/phase12-demo",
        commit_message="feat: demo branch delivery",
        user_confirmed_sync=True,
    )
    assert ok_res["ok"] is True
    assert ok_res["delivery_mode"] == "branch"
    assert ok_res["branch_name"] == "feat/phase12-demo"
    assert ok_res["pushed"] is False
    assert "未执行 `git push`" in ok_res["changelog"]
    now_branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=repo, text=True).strip()
    assert now_branch == "feat/phase12-demo"
    last_msg = subprocess.check_output(["git", "log", "-1", "--pretty=%s"], cwd=repo, text=True).strip()
    assert last_msg == "feat: demo branch delivery"


def test_alembic_migration_rehearsal_validation(tmp_path):
    ws = tmp_path / "alembic_ws"
    ws.mkdir()
    (ws / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")

    with workspace_scope(ws):
        # 只读检查允许
        argv, _, cat = _validate_argv(["alembic", "current"], ".", 30)
        assert cat == "migration_rehearsal"
        assert argv == ["alembic", "current"]

        # --sql 离线演练允许
        _, _, cat = _validate_argv(["alembic", "upgrade", "head", "--sql"], ".", 30)
        assert cat == "migration_rehearsal"

        # 隔离测试库允许
        _, _, cat = _validate_argv(["alembic", "upgrade", "+1", "-x", "db=.axu-repro/test.sqlite"], ".", 30)
        assert cat == "migration_rehearsal"

        # 直接对原库执行迁移必须拒绝
        with pytest.raises(CommandValidationError, match="禁止直接对原库"):
            _validate_argv(["alembic", "upgrade", "head"], ".", 30)

        # 提及生产库必须拒绝
        with pytest.raises(CommandValidationError, match="生产库"):
            _validate_argv(["alembic", "upgrade", "head", "-x", "db=production.sqlite"], ".", 30)

        # 非白名单子命令必须拒绝
        with pytest.raises(CommandValidationError):
            _validate_argv(["alembic", "stamp", "head"], ".", 30)

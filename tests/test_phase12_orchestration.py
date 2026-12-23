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


def test_infer_sync_state_rejects_partial_required_acceptance_items():
    from agent.task_delivery import _infer_sync_state

    dev_task = {"status": "paused", "delivery_blocked": False}
    checks = [{"acceptance_id": "a4", "required": True, "status": "passed", "effective_passed": True}]
    plan_items_partial = [
        {"id": "a1", "required": True, "status": "not_run", "evidence": {"checks": []}},
        {"id": "a2", "required": True, "status": "not_run", "evidence": {"checks": []}},
        {"id": "a3", "required": True, "status": "not_run", "evidence": {"checks": []}},
        {"id": "a4", "required": True, "status": "passed", "evidence": {"checks": [{"effective_passed": True}]}},
    ]
    assert _infer_sync_state(dev_task, [], checks, plan_acceptance_items=plan_items_partial) == "not_synced"

    plan_items_all_passed = [
        {"id": "a1", "required": True, "status": "passed", "evidence": {"checks": [{"effective_passed": True}]}},
        {"id": "a4", "required": True, "status": "passed", "evidence": {"checks": [{"effective_passed": True}]}},
    ]
    assert _infer_sync_state(dev_task, [], checks, plan_acceptance_items=plan_items_all_passed) == "acceptance_passed"


def test_match_command_backtracks_depends_on_without_overriding_unlinked_or_e2e():
    """pytest 命令命中 s3 时应回溯无独立命令的前置实现步骤 a1/a2/a3，同时忽略无依赖或本地验收项。"""
    from agent.verification import match_command_to_acceptance_ids

    todos = [
        {
            "id": "s1",
            "depends_on": [],
            "required_commands": [],
            "acceptance_ids": ["a1"],
            "acceptance_items": [{"id": "a1", "expected": "greet('') 抛 ValueError", "required": True}],
        },
        {
            "id": "s2",
            "depends_on": ["s1"],
            "required_commands": [],
            "acceptance_ids": ["a2", "a3"],
            "acceptance_items": [
                {"id": "a2", "expected": "pytest 正常入参用例通过", "required": True},
                {"id": "a3", "expected": "pytest 空字符串用例通过", "required": True},
            ],
        },
        {
            "id": "s3",
            "depends_on": ["s2"],
            "required_commands": [{"argv": ["python3", "-m", "pytest", "-q"], "cwd": "."}],
            "acceptance_ids": ["a4"],
            "acceptance_items": [{"id": "a4", "expected": "退出码 0，全部通过", "required": True}],
        },
        {
            "id": "s4",
            "depends_on": [],
            "required_commands": [],
            "acceptance_ids": ["a5"],
            "acceptance_items": [{"id": "a5", "expected": "无证据独立项应保持 not_run", "required": True}],
        },
        {
            "id": "s5",
            "depends_on": [],
            "required_commands": [],
            "acceptance_ids": ["a6"],
            "acceptance_items": [{"id": "a6", "expected": "浏览器端到端验收通过", "required": True}],
        },
    ]
    matches, matched = match_command_to_acceptance_ids(todos, ["python3", "-I", "-m", "pytest", "-q"], ".")
    assert matched is True
    ids = {m[0] for m in matches}
    assert ids == {"a1", "a2", "a3", "a4"}
    assert "a5" not in ids
    assert "a6" not in ids

    # 明确声明“不启动浏览器 / 无浏览器步骤”的前端文本契约项，应允许由 pytest 绑定证据；
    # 真正要求浏览器端到端验收的项仍保持拦截。
    contract_todos = [
        {
            "id": "s4",
            "depends_on": [],
            "required_commands": [{"argv": ["python3", "-m", "pytest", "-q"], "cwd": "."}],
            "acceptance_ids": ["ac3", "ac_e2e"],
            "acceptance_items": [
                {
                    "id": "ac3",
                    "precondition": "web/app.js 存在，测试不启动浏览器",
                    "action": "运行 python3 -m pytest -q 覆盖前端契约用例",
                    "expected": "文件文本断言全部通过，无浏览器步骤",
                    "required": True,
                },
                {
                    "id": "ac_e2e",
                    "precondition": "本地服务已启动",
                    "action": "启动浏览器访问页面完成端到端交互验收",
                    "expected": "浏览器渲染正确",
                    "required": True,
                },
            ],
        }
    ]
    c_matches, c_matched = match_command_to_acceptance_ids(contract_todos, ["python3", "-I", "-m", "pytest", "-q"], ".")
    assert c_matched is True
    assert {m[0] for m in c_matches} == {"ac3"}


def test_sync_gates_on_required_checks_stale_digest_and_allows_branch_commit(tmp_path):
    """回归：失败/旧版本必验项阻止交付；全部必验项在当前版本通过后允许创建功能分支并提交。"""
    import subprocess
    from agent.task_delivery import deliver_task_on_branch
    from agent.verification import compute_code_and_config_digest
    from runtime.storage import RuntimeStore

    ws = tmp_path / "repo"
    copy_dir = tmp_path / "copy"
    ws.mkdir()
    copy_dir.mkdir()
    (ws / "app.py").write_text("def greet(name):\n    return f'hi {name}'\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "add", "app.py"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=ws, check=True, capture_output=True)

    (copy_dir / "app.py").write_text(
        "def greet(name):\n    if not name:\n        raise ValueError('empty')\n    return f'hi {name}'\n",
        encoding="utf-8",
    )

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    task_id = "task-p12-gate"
    ws_str = str(ws.resolve())
    todos = [
        {
            "id": "s1", "content": "修改 app.py", "status": "completed", "depends_on": [],
            "candidate_files": ["app.py"], "required_commands": [],
            "acceptance_ids": ["a1"],
            "acceptance_items": [{"id": "a1", "expected": "抛 ValueError", "required": True}],
        },
        {
            "id": "s2", "content": "运行 pytest", "status": "completed", "depends_on": ["s1"],
            "candidate_files": [], "required_commands": [{"argv": ["python3", "-m", "pytest", "-q"], "cwd": "."}],
            "acceptance_ids": ["a2"],
            "acceptance_items": [{"id": "a2", "expected": "退出码 0", "required": True}],
        },
    ]
    store.record_plan_version(
        task_id=task_id, run_id="run-1", thread_id="th-1", workspace=ws_str,
        title="gate test", plan_version=1, scope_version=1,
        actor="agent", action="create", todos=todos, status="paused",
    )
    # 顺便验证任务笔记保存后可重新加载
    store.update_dev_task_notes(task_id, decisions=["使用 pytest 回溯前置必验项"])
    assert store.get_dev_task(task_id, workspace=ws_str)["notes"]["decisions"] == ["使用 pytest 回溯前置必验项"]
    import hashlib
    orig_hash = hashlib.sha256((ws / "app.py").read_bytes()).hexdigest()
    store.record_plan_authorization(
        authorization_id="auth-1", task_id=task_id, run_id="run-1", thread_id="th-1",
        workspace=ws_str, scope_version=1, plan_version=1,
        write_paths=["app.py"], commands=[], acceptance_targets=[], budget={},
        copy_root=str(copy_dir.resolve()),
        source_baseline={"file_hashes": {"app.py": orig_hash}},
    )
    with store._connect() as conn:
        conn.execute(
            "UPDATE dev_tasks SET authorized_scope_version = 1 WHERE task_id = ?",
            (task_id,),
        )
    store.record_dev_file_change(
        task_id=task_id, run_id="run-1", call_id="c1", tool_name="edit_file",
        path="app.py", kind="modified", classification="expected",
        baseline_sha256=orig_hash, before_sha256=orig_hash,
        after_sha256=hashlib.sha256((copy_dir / "app.py").read_bytes()).hexdigest(),
        step_ids=["s1"], acceptance_ids=["a1"], diff="...",
    )

    # 1. 无证据时阻断
    res_none = deliver_task_on_branch(
        store, task_id=task_id, workspace=ws_str,
        branch_name="feat/p12-codex-drill", commit_message="feat: add empty name guard",
        user_confirmed_sync=True,
    )
    assert res_none["ok"] is False and "not_run" in res_none["reason"]

    # 2. 失败验收阻断
    current_digest, _ = compute_code_and_config_digest(copy_dir)
    for aid in ("a1", "a2"):
        store.record_acceptance_check(
            task_id=task_id, run_id="run-1", call_id="c2", acceptance_id=aid,
            required=True, code_digest=current_digest, cwd=".", argv=["python3", "-I", "-m", "pytest", "-q"],
            exit_code=1, status="failed", summary="1 failed",
        )
    res_fail = deliver_task_on_branch(
        store, task_id=task_id, workspace=ws_str,
        branch_name="feat/p12-codex-drill", commit_message="feat: add empty name guard",
        user_confirmed_sync=True,
    )
    assert res_fail["ok"] is False and "failed" in res_fail["reason"]

    # 3. 旧代码摘要失效阻断
    for aid in ("a1", "a2"):
        store.record_acceptance_check(
            task_id=task_id, run_id="run-1", call_id="c3", acceptance_id=aid,
            required=True, code_digest="old-digest-000", cwd=".", argv=["python3", "-I", "-m", "pytest", "-q"],
            exit_code=0, status="passed", summary="2 passed",
        )
    res_stale = deliver_task_on_branch(
        store, task_id=task_id, workspace=ws_str,
        branch_name="feat/p12-codex-drill", commit_message="feat: add empty name guard",
        user_confirmed_sync=True,
    )
    assert res_stale["ok"] is False and "旧代码版本" in res_stale["reason"]

    # 4. 全部必验项在当前版本通过后允许创建分支并提交（不推送）
    for aid in ("a1", "a2"):
        store.record_acceptance_check(
            task_id=task_id, run_id="run-1", call_id="c4", acceptance_id=aid,
            required=True, code_digest=current_digest, cwd=".", argv=["python3", "-I", "-m", "pytest", "-q"],
            exit_code=0, status="passed", summary="2 passed",
        )
    res_ok = deliver_task_on_branch(
        store, task_id=task_id, workspace=ws_str,
        branch_name="feat/p12-codex-drill", commit_message="feat: add empty name guard",
        user_confirmed_sync=True,
    )
    assert res_ok["ok"] is True, res_ok
    branch = subprocess.run(["git", "branch", "--show-current"], cwd=ws, check=True, capture_output=True, text=True).stdout.strip()
    assert branch == "feat/p12-codex-drill"


def test_file_digests_baseline_ignores_unchanged_readme_and_mtime_but_blocks_real_edit(tmp_path):
    """回归：source_baseline 使用 file_digests 时，未改动的 README.md（即使时间戳不同）不得被误判；真实未登记修改仍拦截。"""
    import hashlib
    import os
    import subprocess
    from agent.change_tracking import reconcile_copy
    from agent.task_delivery import deliver_task_on_branch
    from agent.verification import compute_code_and_config_digest
    from runtime.storage import RuntimeStore

    ws = tmp_path / "repo"
    copy_dir = tmp_path / "copy"
    ws.mkdir()
    copy_dir.mkdir()
    readme_text = "# Phase 12 Git Drill\n"
    (ws / "README.md").write_text(readme_text, encoding="utf-8")
    (ws / "app.py").write_text("def greet(name):\n    return f'hi {name}'\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "add", "README.md", "app.py"], cwd=ws, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "chore: init"], cwd=ws, check=True, capture_output=True)

    # 副本 README.md 内容完全一致，但刻意修改时间戳模拟复制后的元数据差异
    (copy_dir / "README.md").write_text(readme_text, encoding="utf-8")
    os.utime(copy_dir / "README.md", (1_700_000_000, 1_700_000_000))
    (copy_dir / "app.py").write_text(
        "def greet(name):\n    if not name:\n        raise ValueError('empty')\n    return f'hi {name}'\n",
        encoding="utf-8",
    )
    (copy_dir / "tests").mkdir()
    (copy_dir / "tests" / "test_app.py").write_text(
        "from app import greet\n\ndef test_ok():\n    assert greet('a') == 'hi a'\n",
        encoding="utf-8",
    )

    readme_sha = hashlib.sha256((ws / "README.md").read_bytes()).hexdigest()
    app_orig_sha = hashlib.sha256((ws / "app.py").read_bytes()).hexdigest()
    app_new_sha = hashlib.sha256((copy_dir / "app.py").read_bytes()).hexdigest()
    test_new_sha = hashlib.sha256((copy_dir / "tests" / "test_app.py").read_bytes()).hexdigest()

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    task_id = "task-p12-digests"
    ws_str = str(ws.resolve())
    todos = [
        {
            "id": "s1", "content": "修改 app.py 并新增 tests/test_app.py", "status": "completed",
            "depends_on": [], "candidate_files": ["app.py", "tests/test_app.py"],
            "required_commands": [{"argv": ["python3", "-m", "pytest", "-q"], "cwd": "."}],
            "acceptance_ids": ["a1"],
            "acceptance_items": [{"id": "a1", "expected": "pytest 通过", "required": True}],
        },
    ]
    store.record_plan_version(
        task_id=task_id, run_id="run-1", thread_id="th-1", workspace=ws_str,
        title="digests test", plan_version=1, scope_version=1,
        actor="agent", action="create", todos=todos, status="succeeded",
    )
    # 故意仅持久化 file_digests（与 IsolatedWorkspaceCopy.baseline_summary() 完全一致）
    store.record_plan_authorization(
        authorization_id="auth-d1", task_id=task_id, run_id="run-1", thread_id="th-1",
        workspace=ws_str, scope_version=1, plan_version=1,
        write_paths=["app.py", "tests/test_app.py"], commands=[], acceptance_targets=[], budget={},
        copy_root=str(copy_dir.resolve()),
        source_baseline={"file_digests": {"README.md": readme_sha, "app.py": app_orig_sha}},
    )
    with store._connect() as conn:
        conn.execute("UPDATE dev_tasks SET authorized_scope_version = 1 WHERE task_id = ?", (task_id,))
    store.record_dev_file_change(
        task_id=task_id, run_id="run-1", call_id="c1", tool_name="edit_file",
        path="app.py", kind="modified", classification="expected",
        baseline_sha256=app_orig_sha, before_sha256=app_orig_sha, after_sha256=app_new_sha,
        step_ids=["s1"], acceptance_ids=["a1"], diff="...",
    )
    store.record_dev_file_change(
        task_id=task_id, run_id="run-1", call_id="c2", tool_name="write_file",
        path="tests/test_app.py", kind="added", classification="expected",
        baseline_sha256="", before_sha256="", after_sha256=test_new_sha,
        step_ids=["s1"], acceptance_ids=["a1"], diff="...",
    )

    # 1. review_copy_changes 底层 reconcile_copy 报告零未知变更，仅包含 app.py 和 tests/test_app.py
    review = reconcile_copy(
        root=copy_dir,
        baseline={"README.md": readme_sha, "app.py": app_orig_sha},
        allowed_paths={"app.py", "tests/test_app.py"},
        store=store,
        task_id=task_id,
    )
    assert review["unknown"] == []
    assert set(review["expected"]) == {"app.py", "tests/test_app.py"}

    # 2. README.md 发生真实未登记修改时，交付必须拦截并给出判定依据
    (copy_dir / "README.md").write_text("# modified without approval\n", encoding="utf-8")
    digest_dirty, _ = compute_code_and_config_digest(copy_dir)
    store.record_acceptance_check(
        task_id=task_id, run_id="run-1", call_id="c3", acceptance_id="a1",
        required=True, code_digest=digest_dirty, cwd=".", argv=["python3", "-I", "-m", "pytest", "-q"],
        exit_code=0, status="passed", summary="1 passed",
    )
    blocked = deliver_task_on_branch(
        store, task_id=task_id, workspace=ws_str,
        branch_name="feat/p12-codex-drill", commit_message="feat: add empty name guard",
        user_confirmed_sync=True,
    )
    assert blocked["ok"] is False
    assert "README.md" in blocked["reason"]
    assert "内容摘要与基线不一致且未登记" in blocked["reason"]

    # 3. 恢复 README.md 原内容并保留不同时间戳后，交付应成功创建功能分支并提交
    (copy_dir / "README.md").write_text(readme_text, encoding="utf-8")
    os.utime(copy_dir / "README.md", (1_700_000_123, 1_700_000_123))
    digest_clean, _ = compute_code_and_config_digest(copy_dir)
    store.record_acceptance_check(
        task_id=task_id, run_id="run-1", call_id="c4", acceptance_id="a1",
        required=True, code_digest=digest_clean, cwd=".", argv=["python3", "-I", "-m", "pytest", "-q"],
        exit_code=0, status="passed", summary="1 passed",
    )
    delivered = deliver_task_on_branch(
        store, task_id=task_id, workspace=ws_str,
        branch_name="feat/p12-codex-drill", commit_message="feat: add empty name guard",
        user_confirmed_sync=True,
    )
    assert delivered["ok"] is True, delivered
    assert delivered.get("branch_name") == "feat/p12-codex-drill"
    assert delivered.get("commit_sha")
    assert delivered.get("commit_message") == "feat: add empty name guard"
    cur_branch = subprocess.run(["git", "branch", "--show-current"], cwd=ws, check=True, capture_output=True, text=True).stdout.strip()
    assert cur_branch == "feat/p12-codex-drill"


def test_task_report_commands_fallback_to_latest_plan_and_compact_summary(tmp_path):
    """回归：无 authorized_scope 时仍从 latest_plan.todos 回退匹配 planned_argv，并提取 pytest 末尾汇总行。"""
    from agent.task_delivery import build_and_archive_task_report
    from runtime.storage import RuntimeStore

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()
    ws = str((tmp_path / "ws").resolve())
    Path(ws).mkdir()
    task_id = "task-p13-cmd-fallback"
    todos = [
        {
            "id": "s1",
            "content": "运行 pytest",
            "status": "completed",
            "depends_on": [],
            "candidate_files": [],
            "required_commands": [{"argv": ["python3", "-m", "pytest", "-q"], "cwd": "."}],
            "acceptance_ids": ["AC1"],
            "acceptance_items": [{"id": "AC1", "expected": "通过", "required": True}],
        }
    ]
    store.start_run(
        run_id="run-1", thread_id="th-1", task_name="fallback test",
        trigger="api", instruction="run pytest", workspace=ws, dev_task_id=task_id,
    )
    store.record_plan_version(
        task_id=task_id, run_id="run-1", thread_id="th-1", workspace=ws,
        title="fallback test", plan_version=1, scope_version=1,
        actor="agent", action="create", todos=todos, status="succeeded",
    )
    exec_id = store.start_command_execution(
        run_id="run-1", call_id="c1", category="python_test",
        argv='["python3", "-I", "-m", "pytest", "-q"]', cwd=".", timeout_seconds=60, workspace=ws,
    )
    store.finish_command_execution(
        exec_id,
        status="succeeded",
        exit_code=0,
        output_summary=(
            ".....................................                                    [100%]\n"
            "=============================== warnings summary ===============================\n"
            "anyio/pytest_plugin.py:14: PytestRemovedIn10Warning\n"
            "37 passed, 1 warning in 0.08s\n"
        ),
    )
    built = build_and_archive_task_report(store, task_id=task_id, workspace=ws)
    cmds = built["report"]["commands"]
    assert len(cmds) == 1
    assert cmds[0]["planned_argv"] == ["python3", "-m", "pytest", "-q"]
    assert cmds[0]["actual_argv"] == ["python3", "-I", "-m", "pytest", "-q"]
    assert cmds[0]["exit_code"] == 0
    assert cmds[0]["result_summary"] == "37 passed, 1 warning in 0.08s"

"""P7：恢复未完成任务、归档截图与报告、同步前统一核对及逐文件安全写回测试。"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage
from langgraph.checkpoint.memory import InMemorySaver
import pytest

from agent.isolated_copy import capture_git_baseline, cleanup_isolated_workspace_copy
from agent.task_delivery import (
    archive_acceptance_screenshots,
    build_and_archive_task_report,
    build_task_recovery_context,
    is_sync_excluded_path,
    preflight_sync_to_source,
    recover_sync_batches,
    sync_task_to_source,
    verify_before_reauthorize_resume,
)
from agent.verification import compute_code_and_config_digest
from runtime import server as server_mod
from runtime.storage import RuntimeStore


_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _setup_task_and_copy(tmp_path: Path):
    source = tmp_path / "source_proj"
    copy_root = tmp_path / "copy_proj"
    source.mkdir(parents=True)
    copy_root.mkdir(parents=True)

    (source / "app.py").write_text("def greet():\n    return 'old'\n", encoding="utf-8")
    (source / "dep.py").write_text("VALUE = 1\n", encoding="utf-8")
    (copy_root / "app.py").write_text("import dep\n\ndef greet():\n    return f'new-{dep.VALUE}'\n", encoding="utf-8")
    (copy_root / "dep.py").write_text("VALUE = 1\n", encoding="utf-8")

    # 初始化 git 仓库以验证暂存区保护
    subprocess.run(["git", "init"], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "add", "app.py", "dep.py"], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=source, check=True, capture_output=True)

    store = RuntimeStore(tmp_path / "runtime.sqlite3")
    store.initialize()

    ws = str(source.resolve())
    run_id = "run-p7-1"
    thread_id = "thread-p7-1"
    store.start_run(
        run_id=run_id,
        thread_id=thread_id,
        task_name="P7 测试任务",
        trigger="api",
        instruction="修改 greet",
        started_at=100.0,
        workspace=ws,
    )
    todos = [{
        "id": "s1",
        "content": "修改 app.py",
        "status": "completed",
        "candidate_files": ["app.py"],
        "acceptance_ids": ["H01"],
        "acceptance_items": [{
            "id": "H01",
            "precondition": "存在 app.py",
            "action": "调用 greet",
            "expected": "返回 new-1",
            "required": True,
        }],
    }]
    task_id = store.record_plan_version(
        run_id=run_id,
        thread_id=thread_id,
        workspace=ws,
        title="P7 测试任务",
        plan_version=1,
        scope_version=1,
        actor="model",
        action="write_todos",
        summary="初始计划",
        todos=todos,
        authorized_scope_version=1,
        authorized_scope={"write_paths": ["app.py"], "required_commands": [], "acceptance_targets": ["http://127.0.0.1:8000"]},
    )
    baseline_hashes = {
        "app.py": _sha("def greet():\n    return 'old'\n"),
        "dep.py": _sha("VALUE = 1\n"),
    }
    store.record_plan_authorization(
        authorization_id="auth-p7-1",
        task_id=task_id,
        run_id=run_id,
        thread_id=thread_id,
        workspace=ws,
        scope_version=1,
        plan_version=1,
        write_paths=["app.py"],
        commands=[],
        acceptance_targets=["http://127.0.0.1:8000"],
        budget={"max_model_calls": 30},
        copy_root=str(copy_root.resolve()),
        source_baseline={"file_hashes": baseline_hashes, "git_baseline": capture_git_baseline(source)},
    )
    store.record_dev_file_change(
        task_id=task_id,
        run_id=run_id,
        call_id="call-1",
        tool_name="edit_file",
        path="app.py",
        kind="modified",
        before_sha256=baseline_hashes["app.py"],
        after_sha256=_sha((copy_root / "app.py").read_text(encoding="utf-8")),
        baseline_sha256=baseline_hashes["app.py"],
        classification="expected",
        step_ids=["s1"],
        acceptance_ids=["H01"],
        diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+new\n",
    )
    code_digest, _ = compute_code_and_config_digest(copy_root)
    store.record_acceptance_check(
        task_id=task_id,
        run_id=run_id,
        acceptance_id="H01",
        step_id="s1",
        required=True,
        code_digest=code_digest,
        cwd=".",
        argv=["pytest", "-q"],
        exit_code=0,
        status="passed",
        summary="1 passed",
    )
    return store, source, copy_root, task_id, run_id, thread_id, ws


def test_p7_1_recovery_context_and_reauthorize_check(tmp_path: Path):
    store, source, copy_root, task_id, run_id, thread_id, ws = _setup_task_and_copy(tmp_path)
    # 模拟重启前步骤 s1 仍停留在 in_progress 但磁盘已落盘，且有一个问题轮次
    todos = [{
        "id": "s1",
        "content": "修改 app.py",
        "status": "in_progress",
        "candidate_files": ["app.py"],
        "acceptance_ids": ["H01"],
    }]
    store.record_plan_version(
        task_id=task_id,
        run_id=run_id,
        thread_id=thread_id,
        workspace=ws,
        plan_version=2,
        scope_version=1,
        actor="model",
        action="write_todos",
        todos=todos,
    )
    store.record_task_issue_discovery(
        task_id=task_id, workspace=ws, acceptance_id="H01", failure_behavior="fail", test_id="test_h01", error_summary="boom"
    )
    store.begin_task_issue_fix(task_id, acceptance_ids=["H01"])
    store.complete_task_issue_verification(task_id, acceptance_id="H01", passed=False, failed_test_ids=["test_h01"])
    store.accumulate_dev_task_usage(task_id, model_calls=3, tool_calls=4, tokens=1200, duration_ms=2500)

    rec = build_task_recovery_context(store, run_id=run_id, workspace=ws)
    assert rec["has_dev_task"] is True
    assert rec["file_changes_summary"]["expected"] == ["app.py"]
    assert rec["issue_rounds"][0]["rounds_used"] == 1
    assert rec["budget_summary"]["remaining_model_calls"] == 27
    assert rec["pending_write_verifications"][0]["disk_state"] == "written_verified_on_disk"

    # 若副本代码在重启后与旧通过版本不一致，核对会标为 stale 且提示先核实
    (copy_root / "app.py").write_text("def greet():\n    return 'edited_again'\n", encoding="utf-8")
    verify = verify_before_reauthorize_resume(store, task_id=task_id, run_id=run_id, workspace=ws)
    assert verify["ok"] is True
    assert verify["stale_marked"] == 1
    assert "[恢复核对]" in verify["summary_prompt"]
    checks = store.list_acceptance_checks(task_id, workspace=ws)
    assert checks[0]["status"] == "stale"


def test_p7_2_archive_screenshots_and_report_survives_copy_cleanup(tmp_path: Path):
    store, source, copy_root, task_id, run_id, _thread_id, ws = _setup_task_and_copy(tmp_path)
    shot_dir = copy_root / ".axu-env" / "shots"
    shot_dir.mkdir(parents=True)
    ok_png = shot_dir / "reverify_passed.png"
    ok_png.write_bytes(_PNG_BYTES)
    bad_png = shot_dir / "failure_empty.png"
    bad_png.write_bytes(b"not-a-png")

    archived = archive_acceptance_screenshots(
        store,
        task_id=task_id,
        run_id=run_id,
        workspace=ws,
        acceptance_report={
            "phase": "reverify",
            "web_result": {
                "checks": {"reset_all": {"passed": True}},
                "screenshots": {
                    "reverify_passed": str(ok_png),
                    "failure_empty": str(bad_png),
                },
            },
        },
        acceptance_id="H01",
    )
    by_label = {s["label"]: s for s in archived}
    assert by_label["reverify_passed"]["status"] == "archived"
    assert by_label["reverify_passed"]["needs_recapture"] is False
    assert by_label["reverify_passed"]["window_scope"] == "target_test_window"
    assert by_label["failure_empty"]["status"] == "missing"
    assert by_label["failure_empty"]["needs_recapture"] is True

    # 敏感信息标记测试
    sens_archived = archive_acceptance_screenshots(
        store,
        task_id=task_id,
        run_id=run_id,
        workspace=ws,
        acceptance_report={
            "phase": "verify",
            "web_result": {
                "checks": {"leak": {"actual": "sk-1234567890abcdef1234567890abcdef"}},
                "screenshots": {"initial_list": str(ok_png)},
            },
        },
        acceptance_id="H01",
    )
    assert sens_archived[0]["status"] == "sensitive_flagged"
    assert sens_archived[0]["needs_recapture"] is True

    # 清理测试副本后，报告与有效归档截图仍可回看
    report = build_and_archive_task_report(store, task_id=task_id, workspace=ws)
    assert cleanup_isolated_workspace_copy(copy_root) is True
    assert not copy_root.exists()

    loaded = store.get_task_report(task_id, workspace=ws)
    assert loaded is not None
    assert loaded["report"]["acceptance_items"][0]["id"] == "H01"
    assert Path(loaded["report_md_path"]).is_file()
    ok_shot_id = by_label["reverify_passed"]["shot_id"]
    assert Path(store.get_task_screenshot(task_id, ok_shot_id, workspace=ws)["archived_path"]).is_file()


def test_p7_3_preflight_blocks_conflicts_and_excludes_artifacts(tmp_path: Path):
    assert is_sync_excluded_path("__pycache__/app.cpython-313.pyc") is True
    assert is_sync_excluded_path(".axu-env/data/test.sqlite3") is True
    assert is_sync_excluded_path("shots/reverify_passed.png") is True
    assert is_sync_excluded_path("app.py") is False

    store, source, copy_root, task_id, run_id, _thread_id, ws = _setup_task_and_copy(tmp_path)

    # 1. 外部修改相关依赖 dep.py -> 冲突阻断，原目录保持原样
    (source / "dep.py").write_text("VALUE = 999\n", encoding="utf-8")
    res_dep = preflight_sync_to_source(store, task_id=task_id, workspace=ws)
    assert res_dep["ok"] is False
    assert res_dep["sync_state"] == "sync_blocked"
    assert any(c["path"] == "dep.py" for c in res_dep["conflicts"])
    assert "return 'old'" in (source / "app.py").read_text(encoding="utf-8")

    # 恢复 dep.py，测试新增重名文件冲突
    (source / "dep.py").write_text("VALUE = 1\n", encoding="utf-8")
    (source / "new_mod.py").write_text("# existing\n", encoding="utf-8")
    (copy_root / "new_mod.py").write_text("# from copy\n", encoding="utf-8")
    store.record_plan_authorization(
        authorization_id="auth-p7-2",
        task_id=task_id,
        run_id=run_id,
        thread_id="thread-p7-1",
        workspace=ws,
        scope_version=1,
        plan_version=1,
        write_paths=["app.py", "new_mod.py"],
        commands=[],
        acceptance_targets=[],
        budget={},
        copy_root=str(copy_root.resolve()),
        source_baseline={"file_hashes": {
            "app.py": _sha("def greet():\n    return 'old'\n"),
            "dep.py": _sha("VALUE = 1\n"),
        }},
    )
    store.record_dev_file_change(
        task_id=task_id, run_id=run_id, call_id="call-2", tool_name="write_file",
        path="new_mod.py", kind="added", before_sha256=None,
        after_sha256=_sha("# from copy\n"), baseline_sha256=None,
        classification="expected", step_ids=["s1"], acceptance_ids=["H01"], diff="",
    )
    code_digest, _ = compute_code_and_config_digest(copy_root)
    store.record_acceptance_check(
        task_id=task_id, run_id=run_id, acceptance_id="H01", step_id="s1",
        required=True, code_digest=code_digest, cwd=".", argv=["pytest", "-q"],
        exit_code=0, status="passed", summary="1 passed",
    )
    res_dup = preflight_sync_to_source(store, task_id=task_id, workspace=ws)
    assert res_dup["ok"] is False
    assert any(c["path"] == "new_mod.py" and "同名" in c["reason"] for c in res_dup["conflicts"])


def test_p7_4_sync_rollback_preserves_external_and_backfills_report(tmp_path: Path):
    store, source, copy_root, task_id, run_id, _thread_id, ws = _setup_task_and_copy(tmp_path)

    # 正常同步成功：写后核对文件与 git 暂存区，报告状态变为 delivered
    res = sync_task_to_source(store, task_id=task_id, workspace=ws)
    assert res["ok"] is True
    assert res["sync_state"] == "delivered"
    assert "new-{dep.VALUE}" in (source / "app.py").read_text(encoding="utf-8")
    assert store.get_dev_task(task_id, workspace=ws)["status"] == "delivered"

    # 测试写完未补记报告的崩溃恢复：构造一个 applying 且所有文件已 written 的批次
    sync_id = "sync-crash-1"
    target_sha = _sha((copy_root / "app.py").read_text(encoding="utf-8"))
    store.update_dev_task_status(task_id, status="succeeded")
    store.create_sync_batch(
        sync_id=sync_id,
        task_id=task_id,
        workspace=ws,
        copy_root=str(copy_root),
        source_git_before=capture_git_baseline(source),
        files=[{
            "path": "app.py",
            "kind": "modified",
            "source_before_sha256": _sha("old"),
            "source_before_content": "old",
            "target_after_sha256": target_sha,
        }],
        status="applying",
    )
    store.update_sync_file_record(sync_id, "app.py", status="written")
    recovered = recover_sync_batches(store, workspace=ws, task_id=task_id)
    assert recovered[0]["status"] == "delivered"
    assert recovered[0]["backfilled"] is True
    assert store.get_task_report(task_id, workspace=ws)["sync_state"] == "delivered"

    # 测试中途异常回滚时保留外部修改
    store2, source2, copy_root2, task_id2, _r2, _t2, ws2 = _setup_task_and_copy(tmp_path / "case2")
    def _fail_and_external_edit(_rel: str, _idx: int):
        # 模拟写入后瞬间发生外部修改，再触发异常
        (source2 / "app.py").write_text("# external user edit\n", encoding="utf-8")
        raise RuntimeError("disk io error")

    # 让 _atomic_write 在 write_hook 之后不执行，或者直接在 hook 抛错后检查外部改动保留
    # 这里用 sync_batches 直接模拟写入一半后被外部改写
    batch_id = "sync-partial-1"
    store2.create_sync_batch(
        sync_id=batch_id,
        task_id=task_id2,
        workspace=ws2,
        copy_root=str(copy_root2),
        source_git_before=capture_git_baseline(source2),
        files=[{
            "path": "app.py",
            "kind": "modified",
            "source_before_sha256": _sha("def greet():\n    return 'old'\n"),
            "source_before_content": "def greet():\n    return 'old'\n",
            "target_after_sha256": _sha((copy_root2 / "app.py").read_text(encoding="utf-8")),
        }],
        status="applying",
    )
    store2.update_sync_file_record(batch_id, "app.py", status="written")
    (source2 / "app.py").write_text("# external user edit\n", encoding="utf-8")
    rec_partial = recover_sync_batches(store2, workspace=ws2, task_id=task_id2)
    assert rec_partial[0]["status"] == "conflict"
    assert (source2 / "app.py").read_text(encoding="utf-8") == "# external user edit\n"


def test_p9_component_checks_share_task_and_one_failure_blocks_delivery(tmp_path: Path):
    """同一任务的前端、服务端与桌面必验项分别记账；任一失败阻断整批同步。"""
    store, source, copy_root, task_id, run_id, thread_id, workspace = _setup_task_and_copy(tmp_path)
    component_checks = [
        ("P9-WEB", ["node", "--check", "desktop/web/workbench.js"]),
        ("P9-API", ["pytest", "tests/test_p9_history_range.py"]),
        ("P9-DESKTOP", ["desktop", "acceptance"]),
    ]
    store.record_plan_version(
        task_id=task_id, run_id=run_id, thread_id=thread_id, workspace=workspace,
        plan_version=2, scope_version=1, actor="model", action="write_todos",
        todos=[{
            "id": "p9-joint", "content": "联合验收", "status": "completed",
            "candidate_files": ["app.py"],
            "acceptance_items": [
                {"id": acceptance_id, "precondition": "同一隔离副本", "action": "执行组件检查",
                 "expected": "通过", "required": True}
                for acceptance_id, _ in component_checks
            ],
        }],
        authorized_scope_version=1,
        authorized_scope={"write_paths": ["app.py"], "required_commands": [], "acceptance_targets": []},
    )
    digest, _ = compute_code_and_config_digest(copy_root)
    for acceptance_id, argv in component_checks:
        passed = acceptance_id != "P9-DESKTOP"
        store.record_acceptance_check(
            task_id=task_id, run_id=run_id, acceptance_id=acceptance_id,
            step_id="p9-joint", required=True, code_digest=digest, argv=argv,
            exit_code=0 if passed else 1, status="passed" if passed else "failed",
            summary="通过" if passed else "客户端状态丢失",
        )

    blocked = preflight_sync_to_source(store, task_id=task_id, workspace=workspace)
    assert blocked["ok"] is False
    assert "P9-DESKTOP" in blocked["reason"]
    assert "return 'old'" in (source / "app.py").read_text(encoding="utf-8")
    report = store.get_task_report(task_id, workspace=workspace)
    assert report is not None
    assert {item["id"] for item in report["report"]["acceptance_items"]} >= {
        "P9-WEB", "P9-API", "P9-DESKTOP",
    }

    # 故障修复后只复验失败的桌面项；三项仍绑定同一任务和当前代码摘要。
    store.record_acceptance_check(
        task_id=task_id, run_id=run_id, acceptance_id="P9-DESKTOP",
        step_id="p9-joint", required=True, code_digest=digest,
        argv=["desktop", "acceptance"], exit_code=0, status="passed", summary="重启恢复通过",
    )
    ready = preflight_sync_to_source(store, task_id=task_id, workspace=workspace)
    assert ready["ok"] is True

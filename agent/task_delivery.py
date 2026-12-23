"""P7：复杂开发任务的恢复核对、证据归档、统一预检与安全同步。

本模块将 P3～P6 产生的计划版本、任务授权、隔离副本变更账本、验收检查与截图证据
串联为完整的交付闭环：
1. P7.1 恢复未完成任务：加载进度、修改、问题轮次、剩余预算与阻塞原因，核对原目录、
   副本、未决写入与证据，不盲目重放重启前已写入但未记完成的步骤。
2. P7.2 归档截图与报告：将目标测试窗口截图与脱敏交付报告归档至独立于测试副本的
   `task_archives/` 目录与 SQLite，清理副本后仍可按原工作区与任务编号回看。
3. P7.3 同步前统一核对：授权有效、必验项在最新版本通过、证据完整、测试进程退出后，
   对同一原目录串行检查已有目标、新增重名与相关依赖，冲突时保持原样并列出路径。
4. P7.4 逐文件状态与异常恢复：写前/写后记录并核对文件与暂存区；中途异常仅恢复仍匹配
   本次写入的文件，保留外部改动；全部已写完而报告未更新时核对后补记结果。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from .change_tracking import reconcile_copy, snapshot_copy
from .isolated_copy import EXCLUDED_DIR_NAMES, ISOLATED_ENV_DIRNAME, REPRO_DIRNAME, capture_git_baseline
from .redaction import redact_sensitive_text, redact_value
from .verification import compute_code_and_config_digest

# ============================================================
# 1. 常量与同一原目录串行锁
# ============================================================

_SYNC_EXCLUDED_DIRS = EXCLUDED_DIR_NAMES | {
    ISOLATED_ENV_DIRNAME,
    REPRO_DIRNAME,
    "acceptance-screenshots",
    "dist",
    "build",
}
_SYNC_EXCLUDED_SUFFIXES = (
    ".sqlite",
    ".sqlite3",
    ".db",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".pyc",
    ".pyo",
)
_SYNC_EXCLUDED_NAMES = {
    ".env",
    ".env.local",
    ".DS_Store",
}
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_MAX_BACKUP_TEXT_BYTES = 1_000_000

_WORKSPACE_SYNC_LOCKS_GUARD = threading.Lock()
_WORKSPACE_SYNC_LOCKS: dict[str, threading.RLock] = {}

_IMPORT_RE = re.compile(
    r"(?:^\s*(?:from|import)\s+([a-zA-Z0-9_\.]+)|require\(\s*['\"]([^'\"]+)['\"]\s*\)|import\s+.*?from\s+['\"]([^'\"]+)['\"])",
    re.MULTILINE,
)


def get_workspace_sync_lock(workspace: str | Path) -> threading.RLock:
    """P7.3：为同一原工作区提供进程内串行写锁，避免多任务并发写回同一原目录。"""
    key = str(Path(workspace).expanduser().resolve())
    with _WORKSPACE_SYNC_LOCKS_GUARD:
        lock = _WORKSPACE_SYNC_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _WORKSPACE_SYNC_LOCKS[key] = lock
        return lock


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65_536):
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)


def is_sync_excluded_path(rel_path: str) -> bool:
    """P7.3：排除缓存、测试数据、环境变量与截图，仅允许已批准的代码/文档差异写回。"""
    norm = PurePosixPath(rel_path.replace("\\", "/")).as_posix().lstrip("./")
    if not norm:
        return True
    parts = PurePosixPath(norm).parts
    if any(part in _SYNC_EXCLUDED_DIRS for part in parts):
        return True
    name = parts[-1]
    if name in _SYNC_EXCLUDED_NAMES:
        return True
    lower = name.lower()
    return any(lower.endswith(suffix) for suffix in _SYNC_EXCLUDED_SUFFIXES)


def task_archive_dir(store_path: str | Path, workspace: str, task_id: str) -> Path:
    """P7.2：返回独立于隔离测试副本的任务归档目录（清理副本后仍可回看）。"""
    ws_norm = str(Path(workspace).expanduser().resolve()) if workspace else "default"
    ws_hash = hashlib.sha256(ws_norm.encode("utf-8")).hexdigest()[:12]
    safe_task = re.sub(r"[^a-zA-Z0-9._-]", "_", task_id or "unknown")
    return Path(store_path).expanduser().resolve().parent / "task_archives" / ws_hash / safe_task


# ============================================================
# 2. P7.1：恢复未完成任务与重启核对
# ============================================================

def _budget_summary_from_task(dev_task: dict[str, Any] | None) -> dict[str, Any]:
    if not dev_task:
        return {}
    limits = dict(dev_task.get("budget_limits") or {})
    max_model = int(limits.get("max_model_calls") or 30)
    max_tool = int(limits.get("max_tool_calls") or 50)
    max_tokens = int(limits.get("max_run_tokens") or 400_000)
    max_duration_s = float(limits.get("max_run_duration_seconds") or 600.0)

    used_model = int(dev_task.get("used_model_calls") or 0)
    used_tool = int(dev_task.get("used_tool_calls") or 0)
    used_tokens = dev_task.get("used_tokens")
    used_duration_ms = int(dev_task.get("used_duration_ms") or 0)
    used_duration_s = round(used_duration_ms / 1000.0, 2)

    return {
        "used_model_calls": used_model,
        "max_model_calls": max_model,
        "remaining_model_calls": max(0, max_model - used_model),
        "used_tool_calls": used_tool,
        "max_tool_calls": max_tool,
        "remaining_tool_calls": max(0, max_tool - used_tool),
        "used_tokens": used_tokens,
        "max_run_tokens": max_tokens,
        "remaining_tokens": max(0, max_tokens - int(used_tokens)) if isinstance(used_tokens, int) else None,
        "used_duration_seconds": used_duration_s,
        "max_run_duration_seconds": max_duration_s,
        "remaining_duration_seconds": round(max(0.0, max_duration_s - used_duration_s), 2),
        "used_cost_usd": dev_task.get("used_cost_usd"),
        "cost_known": bool(dev_task.get("cost_known")),
        "exhausted": bool(dev_task.get("budget_exhausted")),
        "exhausted_reason": dev_task.get("budget_exhausted_reason") or "",
    }


def build_task_recovery_context(
    store: Any,
    *,
    run_id: str,
    workspace: str | None,
) -> dict[str, Any]:
    """P7.1：加载原工作区的进度、修改、问题轮次、剩余预算、阻塞原因与未决写入核对线索。"""
    dev_task = store.get_dev_task_for_run(run_id, workspace=workspace)
    if dev_task is None:
        return {
            "has_dev_task": False,
            "task_status": None,
            "file_changes_summary": {"total": 0, "expected": [], "unknown": []},
            "issue_rounds": [],
            "budget_summary": {},
            "latest_authorization": None,
            "copy_root": "",
            "copy_root_exists": False,
            "pending_write_verifications": [],
            "can_reauthorize": False,
        }

    task_id = dev_task["task_id"]
    ws = workspace or dev_task.get("workspace") or ""
    latest_plan = store.get_latest_plan_version(task_id=task_id, workspace=ws)
    latest_auth = store.get_latest_plan_authorization(task_id, workspace=ws)
    changes = store.list_dev_file_changes(task_id)
    issues = store.list_task_issues(task_id, workspace=ws)
    checks = store.list_acceptance_checks(task_id, workspace=ws)

    expected_paths = sorted({c["path"] for c in changes if c.get("classification") == "expected"})
    unknown_paths = sorted({c["path"] for c in changes if c.get("classification") != "expected"})

    copy_root_str = (latest_auth or {}).get("copy_root") or ""
    copy_root_path = Path(copy_root_str).expanduser().resolve() if copy_root_str else None
    copy_exists = bool(copy_root_path and copy_root_path.is_dir())

    # 识别重启前已写入但未记录步骤完成的候选步骤
    latest_by_path: dict[str, dict[str, Any]] = {c["path"]: c for c in changes}
    todos = (latest_plan or {}).get("todos") or []
    pending_writes: list[dict[str, Any]] = []
    for todo in todos:
        if not isinstance(todo, dict):
            continue
        if todo.get("status") != "in_progress":
            continue
        for cand in (todo.get("candidate_files") or []):
            change = latest_by_path.get(cand)
            disk_sha = _sha256_file(copy_root_path / cand) if copy_exists and copy_root_path else None
            if change is not None or disk_sha is not None:
                if change and disk_sha is not None and disk_sha == change.get("after_sha256"):
                    disk_state = "written_verified_on_disk"
                elif change and disk_sha == change.get("before_sha256"):
                    disk_state = "not_written"
                elif disk_sha is not None and change is not None:
                    disk_state = "external_modified"
                else:
                    disk_state = "unknown"
                pending_writes.append({
                    "step_id": todo.get("id") or "",
                    "step_content": todo.get("content") or "",
                    "path": cand,
                    "recorded_after_sha256": change.get("after_sha256") if change else None,
                    "disk_sha256": disk_sha,
                    "disk_state": disk_state,
                })

    can_reauthorize = bool(
        (dev_task.get("authorized_scope") or (latest_plan or {}).get("permission_preview"))
        and (not copy_root_str or copy_exists)
    )

    return {
        "has_dev_task": True,
        "task_id": task_id,
        "task_status": dev_task.get("status"),
        "delivery_blocked": bool(dev_task.get("delivery_blocked")),
        "delivery_block_reason": dev_task.get("delivery_block_reason") or "",
        "file_changes_summary": {
            "total": len(changes),
            "expected": expected_paths,
            "unknown": unknown_paths,
        },
        "issue_rounds": [
            {
                "issue_id": item["issue_id"],
                "acceptance_id": item["acceptance_id"],
                "test_id": item["test_id"],
                "rounds_used": item["rounds_used"],
                "status": item["status"],
                "last_error_summary": item.get("last_error_summary") or "",
            }
            for item in issues
        ],
        "acceptance_checks_summary": [
            {
                "acceptance_id": c["acceptance_id"],
                "status": c["status"],
                "required": c["required"],
                "code_digest": c["code_digest"],
            }
            for c in checks
        ],
        "budget_summary": _budget_summary_from_task(dev_task),
        "latest_authorization": {
            "authorization_id": latest_auth["authorization_id"],
            "status": latest_auth["status"],
            "scope_version": latest_auth["scope_version"],
            "revoke_reason": latest_auth.get("revoke_reason") or "",
        } if latest_auth else None,
        "copy_root": copy_root_str,
        "copy_root_exists": copy_exists,
        "pending_write_verifications": pending_writes,
        "can_reauthorize": can_reauthorize,
        "milestones": list(dev_task.get("milestones") or []),
        "task_notes": dict(dev_task.get("notes") or {}),
    }


def _extract_baseline_hashes(source_baseline: dict[str, Any] | None) -> dict[str, str]:
    """统一读取持久化副本基线文件摘要：优先使用 file_digests，兼容旧测试夹具中的 file_hashes。"""
    if not isinstance(source_baseline, dict):
        return {}
    digests = source_baseline.get("file_digests")
    if isinstance(digests, dict) and digests:
        return dict(digests)
    hashes = source_baseline.get("file_hashes")
    return dict(hashes) if isinstance(hashes, dict) else {}


def verify_before_reauthorize_resume(
    store: Any,
    *,
    task_id: str,
    run_id: str,
    workspace: str,
) -> dict[str, Any]:
    """P7.1：用户确认并重新授权后，核对原目录、副本、未决写入与证据，避免盲目重放。"""
    recovery = build_task_recovery_context(store, run_id=run_id, workspace=workspace)
    latest_auth = store.get_latest_plan_authorization(task_id, workspace=workspace)
    source_root = Path(workspace).expanduser().resolve() if workspace else None
    copy_root_str = (latest_auth or {}).get("copy_root") or ""
    copy_root = Path(copy_root_str).expanduser().resolve() if copy_root_str else None

    source_warnings: list[str] = []
    if source_root and source_root.is_dir() and latest_auth and latest_auth.get("source_baseline"):
        baseline = latest_auth["source_baseline"]
        baseline_hashes = _extract_baseline_hashes(baseline)
        for rel, old_sha in baseline_hashes.items():
            cur_sha = _sha256_file(source_root / rel)
            if cur_sha != old_sha:
                source_warnings.append(f"原目录文件在暂停期间发生变化：{rel}")

    copy_reconcile: dict[str, Any] = {"expected": [], "unknown": [], "deliverable": True}
    stale_marked = 0
    if copy_root and copy_root.is_dir():
        baseline_hashes = _extract_baseline_hashes((latest_auth or {}).get("source_baseline"))
        allowed = set((latest_auth or {}).get("write_paths") or [])
        if baseline_hashes:
            copy_reconcile = reconcile_copy(
                root=copy_root,
                baseline=baseline_hashes,
                allowed_paths=allowed,
                store=store,
                task_id=task_id,
            )
        current_digest, _ = compute_code_and_config_digest(copy_root)
        checks = store.list_acceptance_checks(task_id, workspace=workspace)
        outdated_ids = [
            c["acceptance_id"]
            for c in checks
            if c.get("status") == "passed" and c.get("code_digest") and c.get("code_digest") != current_digest
        ]
        if outdated_ids:
            stale_marked = store.mark_acceptance_checks_stale(
                task_id,
                acceptance_ids=outdated_ids,
                reason="恢复核对发现副本源码与上次通过版本不一致，须重新验证。",
            )
    elif copy_root_str:
        return {
            "ok": False,
            "reason": f"隔离副本目录不存在，无法恢复任务：{copy_root_str}",
            "recovery": recovery,
            "source_warnings": source_warnings,
            "copy_reconcile": copy_reconcile,
            "stale_marked": stale_marked,
            "summary_prompt": "",
        }

    notes: list[str] = []
    if source_warnings:
        notes.append("原目录变更提醒：" + "；".join(source_warnings[:5]))
    if copy_reconcile.get("unknown"):
        notes.append("副本存在未登记变更：" + "、".join(copy_reconcile["unknown"][:5]))
    for item in recovery.get("pending_write_verifications") or []:
        if item["disk_state"] == "written_verified_on_disk":
            notes.append(
                f"步骤 {item['step_id']} 目标文件 {item['path']} 在重启前已落盘并核对摘要一致，"
                "请先运行检查核实结果并更新状态，不要盲目重复写入。"
            )
        elif item["disk_state"] == "external_modified":
            notes.append(f"步骤 {item['step_id']} 目标文件 {item['path']} 与记录摘要不一致，请先只读核对。")
    if stale_marked:
        notes.append(f"已将 {stale_marked} 项版本过期的验收记录标记为待复验（stale）。")

    summary_prompt = ("\n[恢复核对] " + "\n".join(notes)) if notes else ""
    return {
        "ok": True,
        "reason": "",
        "recovery": recovery,
        "source_warnings": source_warnings,
        "copy_reconcile": copy_reconcile,
        "stale_marked": stale_marked,
        "summary_prompt": summary_prompt,
    }


# ============================================================
# 3. P7.2：归档截图与交付报告
# ============================================================

def _classify_screenshot_phase(key: str, default_phase: str) -> str:
    lower = key.lower()
    if "fail" in lower or "error" in lower:
        return "failure"
    if "reverify" in lower or default_phase == "reverify":
        return "reverify"
    return "success"


def archive_acceptance_screenshots(
    store: Any,
    *,
    task_id: str,
    run_id: str,
    workspace: str,
    acceptance_report: dict[str, Any],
    acceptance_id: str = "H01",
) -> list[dict[str, Any]]:
    """P7.2：校验并归档目标测试窗口截图；缺失或含敏感信息时明确标记并要求补采。"""
    if not task_id or not acceptance_report:
        return []
    web_res = acceptance_report.get("web_result")
    if not isinstance(web_res, dict):
        return []

    archive_root = task_archive_dir(store.path, workspace, task_id) / "screenshots"
    archive_root.mkdir(parents=True, exist_ok=True)
    phase_default = str(acceptance_report.get("phase") or "verify")
    raw_shots = web_res.get("screenshots") or {}
    checks_text = json.dumps(web_res.get("checks") or {}, ensure_ascii=False)
    text_has_sensitive = redact_sensitive_text(checks_text) != checks_text

    archived: list[dict[str, Any]] = []
    if not raw_shots:
        shot_id = f"shot-{task_id}-missing-{phase_default}"
        rec = store.record_task_screenshot(
            shot_id=shot_id,
            task_id=task_id,
            run_id=run_id,
            workspace=workspace,
            acceptance_id=acceptance_id,
            phase=phase_default,
            label="界面验收截图缺失",
            window_scope="target_test_window",
            status="missing",
            needs_recapture=True,
            sensitive_flagged=False,
            source_path="",
            archived_path="",
            sha256="",
            size_bytes=0,
        )
        return [rec]

    for key, src_str in raw_shots.items():
        shot_phase = _classify_screenshot_phase(key, phase_default)
        shot_id = f"shot-{task_id}-{re.sub(r'[^a-zA-Z0-9_-]', '_', key)}"
        src_path = Path(str(src_str)) if src_str else None
        if src_path is None or not src_path.is_file():
            rec = store.record_task_screenshot(
                shot_id=shot_id,
                task_id=task_id,
                run_id=run_id,
                workspace=workspace,
                acceptance_id=acceptance_id,
                phase=shot_phase,
                label=key,
                window_scope="target_test_window",
                status="missing",
                needs_recapture=True,
                sensitive_flagged=False,
                source_path=str(src_str or ""),
                archived_path="",
                sha256="",
                size_bytes=0,
            )
            archived.append(rec)
            continue

        data = src_path.read_bytes()
        valid_png = len(data) > len(_PNG_MAGIC) and data.startswith(_PNG_MAGIC)
        key_sensitive = redact_sensitive_text(key) != key
        if not valid_png:
            rec = store.record_task_screenshot(
                shot_id=shot_id,
                task_id=task_id,
                run_id=run_id,
                workspace=workspace,
                acceptance_id=acceptance_id,
                phase=shot_phase,
                label=key,
                window_scope="target_test_window",
                status="missing",
                needs_recapture=True,
                sensitive_flagged=False,
                source_path=str(src_path),
                archived_path="",
                sha256="",
                size_bytes=len(data),
            )
            archived.append(rec)
            continue

        if text_has_sensitive or key_sensitive:
            rec = store.record_task_screenshot(
                shot_id=shot_id,
                task_id=task_id,
                run_id=run_id,
                workspace=workspace,
                acceptance_id=acceptance_id,
                phase=shot_phase,
                label=redact_sensitive_text(key),
                window_scope="target_test_window",
                status="sensitive_flagged",
                needs_recapture=True,
                sensitive_flagged=True,
                source_path=str(src_path),
                archived_path="",
                sha256=_sha256_bytes(data),
                size_bytes=len(data),
            )
            archived.append(rec)
            continue

        dest = archive_root / f"{shot_id}.png"
        _atomic_write_bytes(dest, data)
        rec = store.record_task_screenshot(
            shot_id=shot_id,
            task_id=task_id,
            run_id=run_id,
            workspace=workspace,
            acceptance_id=acceptance_id,
            phase=shot_phase,
            label=key,
            window_scope="target_test_window",
            status="archived",
            needs_recapture=False,
            sensitive_flagged=False,
            source_path=str(src_path),
            archived_path=str(dest),
            sha256=_sha256_bytes(data),
            size_bytes=len(data),
        )
        archived.append(rec)
    return archived


def _infer_sync_state(
    dev_task: dict[str, Any],
    sync_batches: list[dict[str, Any]],
    acceptance_checks: list[dict[str, Any]],
    explicit_state: str | None = None,
    plan_acceptance_items: list[dict[str, Any]] | None = None,
) -> str:
    if explicit_state:
        return explicit_state
    if sync_batches:
        latest_status = sync_batches[0]["status"]
        if latest_status == "delivered":
            return "delivered"
        if latest_status in {"blocked", "conflict"}:
            return "sync_blocked"
        if latest_status == "rolled_back":
            return "rolled_back"
    if dev_task.get("status") == "delivered":
        return "delivered"
    if dev_task.get("delivery_blocked"):
        return "sync_blocked"
    # 必须核对计划中声明的全部必验项，不能只看已落库的 acceptance_checks 子集，
    # 否则未执行（not_run）的验收项会被漏掉并误判为“验收通过（待同步）”。
    if plan_acceptance_items is not None:
        req_items = [item for item in plan_acceptance_items if item.get("required")]
        if not req_items:
            return "not_synced"
        for item in req_items:
            if item.get("status") != "passed":
                return "not_synced"
            linked = (item.get("evidence") or {}).get("checks") or []
            if linked and not linked[0].get("effective_passed", True):
                return "not_synced"
        return "acceptance_passed"
    req_checks = [c for c in acceptance_checks if c.get("required")]
    if req_checks and all(c.get("status") == "passed" and c.get("effective_passed") for c in req_checks):
        return "acceptance_passed"
    return "not_synced"


def build_and_archive_task_report(
    store: Any,
    *,
    task_id: str,
    workspace: str,
    sync_state: str | None = None,
    sync_block_reason: str = "",
    conflicts: list[dict[str, Any]] | None = None,
    code_review: str = "",
) -> dict[str, Any]:
    """P7.2 / P7.4：生成并归档结构化与 Markdown 交付报告（清理测试副本后仍可回看）。"""
    dev_task = store.get_dev_task(task_id, workspace=workspace)
    if dev_task is None:
        return {}
    latest_plan = store.get_latest_plan_version(task_id=task_id, workspace=workspace)
    checks = store.list_acceptance_checks(task_id, workspace=workspace)
    screenshots = store.list_task_screenshots(task_id, workspace=workspace)
    changes = store.list_dev_file_changes(task_id)
    commands = store.list_commands_for_task(task_id)
    issues = store.list_task_issues(task_id, workspace=workspace)
    sync_batches = store.list_sync_batches(task_id=task_id, workspace=workspace)

    # 组装每个验收项的预期、实际、版本与证据
    checks_by_acc: dict[str, list[dict[str, Any]]] = {}
    for chk in checks:
        checks_by_acc.setdefault(chk["acceptance_id"], []).append(chk)
    shots_by_acc: dict[str, list[dict[str, Any]]] = {}
    for shot in screenshots:
        shots_by_acc.setdefault(shot["acceptance_id"], []).append(shot)

    acceptance_items: list[dict[str, Any]] = []
    seen_acc_ids: set[str] = set()
    for todo in (latest_plan or {}).get("todos") or []:
        if not isinstance(todo, dict):
            continue
        for item in todo.get("acceptance_items") or []:
            if not isinstance(item, dict):
                continue
            acc_id = str(item.get("id") or "").strip()
            if not acc_id or acc_id in seen_acc_ids:
                continue
            seen_acc_ids.add(acc_id)
            linked_checks = checks_by_acc.get(acc_id, [])
            linked_shots = shots_by_acc.get(acc_id, [])
            latest_check = linked_checks[0] if linked_checks else None
            chk_status = (latest_check or {}).get("status") or "not_run"
            chk_digest = (latest_check or {}).get("code_digest") or ""
            actual_text = (
                (latest_check or {}).get("summary")
                or (f"未执行（无验证证据；计划备注：{todo.get('actual_result')}）" if chk_status == "not_run" and todo.get("actual_result") else "未执行")
            )
            acceptance_items.append({
                "id": acc_id,
                "required": bool(item.get("required", True)),
                "expected": redact_sensitive_text(str(item.get("expected") or "")),
                "actual": redact_sensitive_text(str(actual_text)),
                "version": {
                    "plan_version": dev_task["plan_version"],
                    "scope_version": dev_task["scope_version"],
                    "code_digest": chk_digest,
                },
                "status": chk_status,
                "block_reason": (
                    f"必验项 {acc_id} 尚未通过（当前状态：{chk_status}）。"
                    if bool(item.get("required", True)) and (chk_status != "passed" or not (latest_check or {}).get("effective_passed"))
                    else ""
                ),
                "evidence": {
                    "checks": linked_checks,
                    "screenshots": [
                        {
                            "shot_id": s["shot_id"],
                            "phase": s["phase"],
                            "status": s["status"],
                            "needs_recapture": s["needs_recapture"],
                            "window_scope": s["window_scope"],
                        }
                        for s in linked_shots
                    ],
                },
            })
    for acc_id, linked_checks in checks_by_acc.items():
        if acc_id in seen_acc_ids:
            continue
        latest_check = linked_checks[0]
        acceptance_items.append({
            "id": acc_id,
            "required": bool(latest_check.get("required")),
            "expected": "检查通过且代码版本一致",
            "actual": redact_sensitive_text(latest_check.get("summary") or ""),
            "version": {
                "plan_version": dev_task["plan_version"],
                "scope_version": dev_task["scope_version"],
                "code_digest": latest_check.get("code_digest") or "",
            },
            "status": latest_check.get("status") or "not_run",
            "evidence": {
                "checks": linked_checks,
                "screenshots": shots_by_acc.get(acc_id, []),
            },
        })

    # 在汇总完计划声明的全部验收项后再推断同步状态，避免未执行必验项被漏判为通过。
    resolved_sync_state = _infer_sync_state(
        dev_task,
        sync_batches,
        checks,
        explicit_state=sync_state,
        plan_acceptance_items=acceptance_items,
    )
    resolved_block_reason = sync_block_reason or (
        sync_batches[0]["error_message"] if sync_batches and resolved_sync_state == "sync_blocked" else ""
    ) or (dev_task.get("delivery_block_reason") or "")

    # 仅保留最后一次有效变更并脱敏
    latest_diff_by_path: dict[str, dict[str, Any]] = {}
    for ch in changes:
        if is_sync_excluded_path(ch["path"]):
            continue
        latest_diff_by_path[ch["path"]] = {
            "path": ch["path"],
            "kind": ch["kind"],
            "classification": ch["classification"],
            "before_sha256": ch["before_sha256"],
            "after_sha256": ch["after_sha256"],
            "diff": redact_sensitive_text(ch.get("diff") or ""),
        }

    # 合并计划中的 required_commands（同时兼容已授权范围与 latest_plan.todos，避免逐次审批任务 planned_argv 为空）。
    planned_cmds: list[dict[str, Any]] = []
    auth_scope = dev_task.get("authorized_scope") or {}
    if isinstance(auth_scope, dict) and isinstance(auth_scope.get("required_commands"), list):
        planned_cmds.extend(item for item in auth_scope["required_commands"] if isinstance(item, dict))
    for todo in (latest_plan or {}).get("todos") or []:
        if not isinstance(todo, dict):
            continue
        for item in todo.get("required_commands") or []:
            if isinstance(item, dict) and item not in planned_cmds:
                planned_cmds.append(item)

    def _find_planned_argv(actual_argv: list[str], cmd_cwd: str) -> list[str]:
        def _strip_iso(tokens: list[str]) -> list[str]:
            out = list(tokens)
            if len(out) >= 3 and out[1] == "-I":
                out.pop(1)
            return out

        norm_actual = _strip_iso(actual_argv)
        norm_cwd = "." if cmd_cwd in {"", "./"} else cmd_cwd
        for item in planned_cmds:
            p_argv = [str(a) for a in (item.get("argv") or [])]
            p_cwd = str(item.get("cwd") or ".")
            p_cwd = "." if p_cwd in {"", "./"} else p_cwd
            if p_argv and p_cwd == norm_cwd and (p_argv == actual_argv or _strip_iso(p_argv) == norm_actual):
                return [redact_sensitive_text(a) for a in p_argv]
        return []

    def _compact_command_summary(raw_output: str) -> str:
        """优先提取 pytest/测试末尾汇总行（如 37 passed, 1 warning in 0.08s），过滤 warnings 噪声。"""
        text = redact_sensitive_text(raw_output or "")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        picked = [
            ln for ln in lines
            if (" passed" in ln or " failed" in ln or " error" in ln or " skipped" in ln)
            and not ln.startswith("===")
            and "warnings summary" not in ln.lower()
        ]
        if picked:
            return picked[-1][:300]
        return lines[-1][:300] if lines else ""

    redacted_commands = []
    for cmd in commands:
        actual_argv = [redact_sensitive_text(str(a)) for a in cmd["argv"]]
        planned_argv = _find_planned_argv([str(a) for a in cmd["argv"]], str(cmd["cwd"] or "."))
        raw_out = cmd.get("output_summary") or ""
        redacted_commands.append({
            "category": cmd["category"],
            "argv": actual_argv,
            "actual_argv": actual_argv,
            "planned_argv": planned_argv,
            "cwd": cmd["cwd"],
            "exit_code": cmd["exit_code"],
            "status": cmd["status"],
            "result_summary": _compact_command_summary(raw_out),
            "output_summary": redact_sensitive_text(raw_out),
        })

    report_payload: dict[str, Any] = redact_value({
        "task_id": task_id,
        "workspace": workspace,
        "title": dev_task.get("title") or "开发任务",
        "plan_version": dev_task.get("plan_version", 0),
        "scope_version": dev_task.get("scope_version", 0),
        "sync_state": resolved_sync_state,
        "sync_block_reason": resolved_block_reason,
        "conflicts": conflicts or (sync_batches[0]["conflicts"] if sync_batches else []),
        "acceptance_items": acceptance_items,
        "screenshots": screenshots,
        "diffs": list(latest_diff_by_path.values()),
        "commands": redacted_commands,
        "repair_process": issues,
        "sync_batches": sync_batches[:3],
        "budget": _budget_summary_from_task(dev_task),
        "code_review": redact_sensitive_text(code_review) if code_review else "",
        "updated_at": time.time(),
    })

    archive_root = task_archive_dir(store.path, workspace, task_id)
    archive_root.mkdir(parents=True, exist_ok=True)
    md_path = archive_root / "report.md"
    json_path = archive_root / "report.json"

    state_labels = {
        "acceptance_passed": "验收通过（待同步）",
        "sync_blocked": "同步受阻",
        "delivered": "已交付",
        "not_synced": "未同步",
        "rolled_back": "已回滚",
        "conflict": "同步冲突",
    }
    md_lines = [
        f"# 开发任务交付报告：{report_payload['title']} ({task_id})",
        "",
        f"- **原工作区**：`{workspace}`",
        f"- **同步状态**：{state_labels.get(resolved_sync_state, resolved_sync_state)}",
        f"- **版本**：计划 v{dev_task['plan_version']} · 范围 v{dev_task['scope_version']}",
    ]
    if resolved_block_reason:
        md_lines.append(f"- **阻塞原因**：{resolved_block_reason}")
    md_lines.extend(["", "## 验收项"])
    for item in acceptance_items:
        md_lines.append(
            f"- `{item['id']}` [{item['status']}] 预期：{item['expected']} | 实际：{item['actual']} | 版本：`{item['version']['code_digest'][:12]}`"
        )
    md_lines.extend(["", "## 截图证据"])
    if not screenshots:
        md_lines.append("- 无截图记录")
    for s in screenshots:
        flag = "（需补采）" if s["needs_recapture"] else ""
        md_lines.append(f"- `{s['shot_id']}` [{s['phase']}/{s['status']}]{flag} 窗口={s['window_scope']}")
    md_lines.extend(["", "## 脱敏差异"])
    for d in report_payload["diffs"]:
        md_lines.append(f"- `{d['path']}` ({d['kind']}, {d['classification']})")
    if report_payload.get("code_review"):
        md_lines.extend(["", "## 独立审查摘要", report_payload["code_review"]])

    _atomic_write_bytes(md_path, "\n".join(md_lines).encode("utf-8"))
    _atomic_write_bytes(json_path, json.dumps(report_payload, ensure_ascii=False, indent=2).encode("utf-8"))

    return store.upsert_task_report(
        task_id=task_id,
        workspace=workspace,
        title=dev_task.get("title") or "开发任务",
        plan_version=int(dev_task.get("plan_version") or 0),
        scope_version=int(dev_task.get("scope_version") or 0),
        sync_state=resolved_sync_state,
        sync_block_reason=resolved_block_reason,
        report=report_payload,
        report_md_path=str(md_path),
    )


# ============================================================
# 4. P7.3：同步前统一核对
# ============================================================

def _extract_related_paths(copy_root: Path, changed_paths: list[str], baseline_paths: set[str]) -> set[str]:
    """扫描拟写回文件中的静态导入路径，找出原目录中需要一同核对的关联依赖文件。"""
    related: set[str] = set()
    for rel in changed_paths:
        target = copy_root / rel
        if not target.is_file() or target.suffix.lower() not in {".py", ".js", ".ts", ".mjs"}:
            continue
        try:
            text = target.read_text(encoding="utf-8", errors="ignore")[:200_000]
        except OSError:
            continue
        parent = PurePosixPath(rel).parent
        for match in _IMPORT_RE.finditer(text):
            mod = match.group(1) or match.group(2) or match.group(3) or ""
            if not mod:
                continue
            cand_rel = mod.replace(".", "/")
            for ext in (".py", ".js", ".ts", "/__init__.py", "/index.js"):
                candidate = f"{cand_rel}{ext}".lstrip("/")
                if candidate in baseline_paths:
                    related.add(candidate)
                if parent.as_posix() != ".":
                    rel_cand = (parent / f"{mod.lstrip('./')}{ext}").as_posix()
                    if rel_cand in baseline_paths:
                        related.add(rel_cand)
    return related


def preflight_sync_to_source(
    store: Any,
    *,
    task_id: str,
    workspace: str,
    acceptance_cleanup: dict[str, Any] | None = None,
    user_confirmed_sync: bool = False,
) -> dict[str, Any]:
    """P7.3：同步前统一核对授权、版本验收、证据完整性、进程退出，再串行检查原目录冲突。"""
    dev_task = store.get_dev_task(task_id, workspace=workspace)
    if dev_task is None:
        return {"ok": False, "sync_state": "sync_blocked", "reason": "找不到当前工作区的开发任务。", "conflicts": []}

    latest_auth = store.get_latest_plan_authorization(task_id, workspace=workspace)
    auth_status = (latest_auth or {}).get("status")
    auth_valid = (
        latest_auth is not None
        and int(latest_auth.get("scope_version") or 0) == int(dev_task.get("authorized_scope_version") or 0)
        and (
            auth_status == "active"
            or (
                user_confirmed_sync
                and auth_status == "expired"
                and dev_task.get("status") not in {"paused", "cancelled", "blocked", "failed"}
            )
        )
    )
    if not auth_valid:
        reason = "计划授权已撤销或已失效，禁止同步到原目录。"
        build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
        return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    if dev_task.get("delivery_blocked"):
        reason = dev_task.get("delivery_block_reason") or "任务交付已被阻塞，禁止同步。"
        build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
        return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    copy_root_str = latest_auth.get("copy_root") or ""
    copy_root = Path(copy_root_str).expanduser().resolve() if copy_root_str else None
    if copy_root is None or not copy_root.is_dir():
        reason = "隔离副本目录不存在，无法核对并同步变更。"
        build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
        return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    # 检查测试进程与未决写入组是否已退出
    from runtime.concurrency import THREAD_RUNS

    with THREAD_RUNS._lock:
        if dev_task["thread_id"] in THREAD_RUNS._leases:
            reason = "该会话仍有任务正在运行，必须等执行进程完全退出后再同步。"
            build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
            return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    latest_run_id = dev_task.get("latest_run_id") or ""
    if latest_run_id and store.has_pending_repair_group(latest_run_id):
        reason = "仍有未完成的多文件修复组，禁止同步。"
        build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
        return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    if acceptance_cleanup is not None and not acceptance_cleanup.get("cleanup_complete", True):
        reason = f"测试进程或浏览器资源尚未退出：{acceptance_cleanup.get('cleanup_error') or '清理未完成'}。"
        build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
        return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    from .preview_manager import PREVIEW_MANAGER

    active_preview = PREVIEW_MANAGER.has_active_preview(workspace)
    if active_preview is not None:
        reason = f"工作区仍有常驻预览服务运行中（127.0.0.1:{active_preview['port']}），请先停止预览服务后再同步。"
        build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
        return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    # 核对必验项是否在最新版本通过
    current_digest, _ = compute_code_and_config_digest(copy_root)
    checks = store.list_acceptance_checks(task_id, workspace=workspace)
    latest_plan = store.get_latest_plan_version(task_id=task_id, workspace=workspace)
    required_acc_ids: set[str] = set()
    for todo in (latest_plan or {}).get("todos") or []:
        if not isinstance(todo, dict):
            continue
        for item in todo.get("acceptance_items") or []:
            if isinstance(item, dict) and item.get("required", True) and item.get("id"):
                required_acc_ids.add(str(item["id"]))

    checks_by_acc = {c["acceptance_id"]: c for c in checks}
    for acc_id in sorted(required_acc_ids):
        chk = checks_by_acc.get(acc_id)
        if chk is None or chk["status"] != "passed" or not chk["effective_passed"]:
            reason = f"必验项 {acc_id} 尚未通过（当前状态：{(chk or {}).get('status', 'not_run')}）。"
            build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
            return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}
        if chk.get("code_digest") and chk["code_digest"] != current_digest:
            reason = f"必验项 {acc_id} 的通过证据基于旧代码版本，须在当前最新版本重新验证。"
            build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
            return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    for chk in checks:
        if chk.get("required") and (
            chk["status"] != "passed"
            or not chk["effective_passed"]
            or (chk.get("code_digest") and chk["code_digest"] != current_digest)
        ):
            reason = f"必验检查 {chk['acceptance_id']} 未在最新版本通过（{chk['status']}）。"
            build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
            return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    # 核对证据完整性（截图缺失或含敏感信息阻断）
    screenshots = store.list_task_screenshots(task_id, workspace=workspace)
    for shot in screenshots:
        if shot.get("needs_recapture") or shot.get("status") != "archived":
            reason = f"截图证据 {shot['shot_id']} 状态为 {shot['status']}，须补采后再同步。"
            build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
            return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    # 核对副本差异账本（统一兼容 file_digests 与 file_hashes，与 review_copy_changes 规则一致）
    baseline = _extract_baseline_hashes(latest_auth.get("source_baseline"))
    allowed_paths = set(latest_auth.get("write_paths") or [])
    reconcile = reconcile_copy(
        root=copy_root,
        baseline=baseline,
        allowed_paths=allowed_paths,
        store=store,
        task_id=task_id,
    )
    if not reconcile["deliverable"]:
        details = reconcile.get("unknown_details") or {}
        items = [
            f"{p}（{details[p]}）" if p in details else p
            for p in reconcile["unknown"][:5]
        ]
        reason = f"副本存在未登记或未知变更：{'、'.join(items)}"
        build_and_archive_task_report(store, task_id=task_id, workspace=workspace, sync_state="sync_blocked", sync_block_reason=reason)
        return {"ok": False, "sync_state": "sync_blocked", "reason": reason, "conflicts": []}

    # 仅筛选已批准且非缓存/测试数据/截图的差异
    approved_paths = [p for p in reconcile["expected"] if not is_sync_excluded_path(p)]
    source_root = Path(workspace).expanduser().resolve()
    changes_by_path = {c["path"]: c for c in store.list_dev_file_changes(task_id)}

    # 在同一原目录锁下检查已有目标、新增重名与相关依赖
    with get_workspace_sync_lock(source_root):
        conflicts: list[dict[str, Any]] = []
        plan_items: list[dict[str, Any]] = []
        for rel in approved_paths:
            ch = changes_by_path.get(rel) or {}
            kind = ch.get("kind") or ("added" if rel not in baseline else "modified")
            src_target = source_root / rel
            copy_target = copy_root / rel
            cur_source_sha = _sha256_file(src_target)
            baseline_sha = baseline.get(rel)

            if kind == "added":
                if src_target.exists():
                    conflicts.append({"path": rel, "reason": "原目录已存在同名新增文件"})
                    continue
            else:
                if cur_source_sha != baseline_sha:
                    conflicts.append({"path": rel, "reason": "原目录目标文件自基线后已被外部修改"})
                    continue

            if kind != "deleted" and not copy_target.is_file():
                conflicts.append({"path": rel, "reason": "副本源文件缺失"})
                continue

            plan_items.append({
                "path": rel,
                "kind": kind,
                "source_before_sha256": cur_source_sha,
                "target_after_sha256": _sha256_file(copy_target) if kind != "deleted" else None,
            })

        # 复核相关依赖文件在原目录是否被外部改动
        related_paths = _extract_related_paths(copy_root, approved_paths, set(baseline.keys()))
        for rel in sorted(related_paths - set(approved_paths)):
            cur_rel_sha = _sha256_file(source_root / rel)
            if cur_rel_sha != baseline.get(rel):
                conflicts.append({"path": rel, "reason": "关联依赖文件在原目录已被外部修改"})

        if conflicts:
            conflict_paths = "、".join(c["path"] for c in conflicts[:8])
            reason = f"原目录存在冲突，已保持原样并阻止同步：{conflict_paths}"
            build_and_archive_task_report(
                store,
                task_id=task_id,
                workspace=workspace,
                sync_state="sync_blocked",
                sync_block_reason=reason,
                conflicts=conflicts,
            )
            return {
                "ok": False,
                "sync_state": "sync_blocked",
                "reason": reason,
                "conflicts": conflicts,
            }

    return {
        "ok": True,
        "sync_state": "acceptance_passed",
        "copy_root": str(copy_root),
        "plan_items": plan_items,
        "conflicts": [],
        "reason": "",
    }


# ============================================================
# 5. P7.4：逐文件记录前后状态、写后核对与异常恢复
# ============================================================

def _read_bounded_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        if path.stat().st_size > _MAX_BACKUP_TEXT_BYTES:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def sync_task_to_source(
    store: Any,
    *,
    task_id: str,
    workspace: str,
    acceptance_cleanup: dict[str, Any] | None = None,
    write_hook: Callable[[str, int], None] | None = None,
    user_confirmed_sync: bool = False,
) -> dict[str, Any]:
    """P7.3 / P7.4：串行核对并安全写回已批准差异，记录每个文件写入前后状态与暂存区核对。"""
    source_root = Path(workspace).expanduser().resolve()
    with get_workspace_sync_lock(source_root):
        pre = preflight_sync_to_source(
            store,
            task_id=task_id,
            workspace=workspace,
            acceptance_cleanup=acceptance_cleanup,
            user_confirmed_sync=user_confirmed_sync,
        )
        if not pre["ok"]:
            return pre

        copy_root = Path(pre["copy_root"]).resolve()
        plan_items: list[dict[str, Any]] = pre["plan_items"]
        sync_id = f"sync-{uuid.uuid4().hex[:10]}"
        source_git_before = capture_git_baseline(source_root)

        batch_files: list[dict[str, Any]] = []
        for item in plan_items:
            src_file = source_root / item["path"]
            batch_files.append({
                "path": item["path"],
                "kind": item["kind"],
                "source_before_sha256": item["source_before_sha256"],
                "source_before_content": _read_bounded_text(src_file) if item["kind"] != "added" else None,
                "target_after_sha256": item["target_after_sha256"],
            })

        store.create_sync_batch(
            sync_id=sync_id,
            task_id=task_id,
            workspace=workspace,
            copy_root=str(copy_root),
            source_git_before=source_git_before,
            files=batch_files,
            status="applying",
        )

        try:
            for idx, item in enumerate(plan_items):
                rel = item["path"]
                src_target = source_root / rel
                copy_target = copy_root / rel
                if _sha256_file(src_target) != item["source_before_sha256"]:
                    raise RuntimeError(f"写入前复核失败，原目录文件已变化：{rel}")
                store.update_sync_file_record(sync_id, rel, status="backed_up")
                if write_hook is not None:
                    write_hook(rel, idx)
                if item["kind"] == "deleted":
                    if src_target.exists():
                        src_target.unlink()
                else:
                    _atomic_write_bytes(src_target, copy_target.read_bytes())
                store.update_sync_file_record(sync_id, rel, status="written")

            # 写完后再次核对全部文件与 Git 暂存区
            for item in plan_items:
                rel = item["path"]
                actual_sha = _sha256_file(source_root / rel)
                if actual_sha != item["target_after_sha256"]:
                    raise RuntimeError(f"写后磁盘核对不一致：{rel}")
                store.update_sync_file_record(
                    sync_id,
                    rel,
                    status="verified",
                    actual_after_sha256=actual_sha,
                )

            source_git_after = capture_git_baseline(source_root)
            if source_git_after.get("staged_files") != source_git_before.get("staged_files"):
                raise RuntimeError("写后核对发现 Git 暂存区发生意外变化")

            store.update_sync_batch(
                sync_id,
                status="delivered",
                source_git_after=source_git_after,
            )
            store.update_dev_task_status(task_id, status="delivered")
            report = build_and_archive_task_report(
                store,
                task_id=task_id,
                workspace=workspace,
                sync_state="delivered",
            )
            return {
                "ok": True,
                "sync_id": sync_id,
                "sync_state": "delivered",
                "files": store.get_sync_batch(sync_id)["files"],
                "conflicts": [],
                "report": report,
                "reason": "",
            }
        except Exception as exc:
            # 中途异常仅恢复仍匹配本次写入的文件，外部改动保留并提示处理
            recovery = _rollback_sync_batch_locked(store, sync_id=sync_id, source_root=source_root, error=str(exc))
            report = build_and_archive_task_report(
                store,
                task_id=task_id,
                workspace=workspace,
                sync_state="sync_blocked" if recovery["conflicts"] else "rolled_back",
                sync_block_reason=recovery["reason"],
                conflicts=recovery["conflicts"],
            )
            return {
                "ok": False,
                "sync_id": sync_id,
                "sync_state": report.get("sync_state", "sync_blocked"),
                "files": store.get_sync_batch(sync_id)["files"],
                "conflicts": recovery["conflicts"],
                "report": report,
                "reason": recovery["reason"],
            }


_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/-]{1,80}$")


def _run_git_cmd(cwd: Path, args: list[str], timeout: int = 20) -> tuple[int | None, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        return proc.returncode, redact_sensitive_text(out)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)


def _validate_delivery_branch_name(name: str) -> tuple[str | None, str]:
    cleaned = (name or "").strip()
    if (
        not cleaned
        or not _BRANCH_NAME_RE.match(cleaned)
        or cleaned.startswith(("-", "/", "."))
        or cleaned.endswith(("/", "."))
        or ".." in cleaned
        or "//" in cleaned
        or cleaned.upper() == "HEAD"
        or cleaned.startswith("refs/")
    ):
        return None, f"分支名不合法：{name}"
    return cleaned, ""


def deliver_task_on_branch(
    store: Any,
    *,
    task_id: str,
    workspace: str,
    branch_name: str,
    commit_message: str = "",
    acceptance_cleanup: dict[str, Any] | None = None,
    user_confirmed_sync: bool = False,
) -> dict[str, Any]:
    """Phase 12.2：新建本地功能分支 + 安全写回 + git_commit + 生成变更说明（绝不自动 push）。"""
    if not user_confirmed_sync:
        return {
            "ok": False,
            "sync_state": "sync_blocked",
            "delivery_mode": "branch",
            "reason": "分支交付需要用户显式确认。",
        }
    validated_branch, err = _validate_delivery_branch_name(branch_name)
    if err or not validated_branch:
        return {
            "ok": False,
            "sync_state": "sync_blocked",
            "delivery_mode": "branch",
            "reason": err,
        }
    source_root = Path(workspace).expanduser().resolve()
    with get_workspace_sync_lock(source_root):
        code, inside = _run_git_cmd(source_root, ["rev-parse", "--is-inside-work-tree"])
        if code != 0 or inside.strip() != "true":
            return {
                "ok": False,
                "sync_state": "sync_blocked",
                "delivery_mode": "branch",
                "reason": "原工作目录不是 Git 仓库，无法执行分支交付。",
            }
        b_code, orig_branch = _run_git_cmd(source_root, ["rev-parse", "--abbrev-ref", "HEAD"])
        orig_branch = orig_branch.strip() if b_code == 0 else ""
        ex_code, _ = _run_git_cmd(source_root, ["show-ref", "--verify", f"refs/heads/{validated_branch}"])
        if ex_code == 0:
            return {
                "ok": False,
                "sync_state": "sync_blocked",
                "delivery_mode": "branch",
                "reason": f"分支已存在：{validated_branch}，请更换新功能分支名。",
            }
        st_code, staged_out = _run_git_cmd(source_root, ["diff", "--cached", "--name-only"])
        if st_code == 0 and staged_out.strip():
            return {
                "ok": False,
                "sync_state": "sync_blocked",
                "delivery_mode": "branch",
                "reason": "原仓库存在已暂存（staged）改动，已阻止自动切换分支与提交。",
            }
        pre = preflight_sync_to_source(
            store,
            task_id=task_id,
            workspace=workspace,
            acceptance_cleanup=acceptance_cleanup,
            user_confirmed_sync=True,
        )
        if not pre["ok"]:
            return {**pre, "delivery_mode": "branch"}

        co_code, co_out = _run_git_cmd(source_root, ["checkout", "-b", validated_branch])
        if co_code != 0:
            return {
                "ok": False,
                "sync_state": "sync_blocked",
                "delivery_mode": "branch",
                "reason": f"创建分支失败：{co_out}",
            }

        sync_res = sync_task_to_source(
            store,
            task_id=task_id,
            workspace=workspace,
            acceptance_cleanup=acceptance_cleanup,
            user_confirmed_sync=True,
        )
        if not sync_res.get("ok"):
            if orig_branch and orig_branch != "HEAD":
                _run_git_cmd(source_root, ["checkout", orig_branch])
            return {**sync_res, "delivery_mode": "branch", "branch_name": validated_branch}

        synced_paths = [
            f["path"] for f in (sync_res.get("files") or [])
            if isinstance(f, dict) and f.get("path")
        ]
        add_code, add_out = _run_git_cmd(source_root, ["add", "--", *synced_paths])
        if add_code != 0:
            return {
                "ok": False,
                "sync_state": "sync_blocked",
                "delivery_mode": "branch",
                "branch_name": validated_branch,
                "reason": f"暂存交付文件失败：{add_out}",
            }
        final_msg = redact_sensitive_text(
            (commit_message or f"feat(task-{task_id[:8]}): 交付开发任务变更").strip()
        )[:2000]
        cm_code, cm_out = _run_git_cmd(source_root, ["commit", "-m", final_msg])
        if cm_code != 0:
            return {
                "ok": False,
                "sync_state": "sync_blocked",
                "delivery_mode": "branch",
                "branch_name": validated_branch,
                "reason": f"本地提交失败：{cm_out}",
            }
        sha_code, commit_sha = _run_git_cmd(source_root, ["rev-parse", "--short", "HEAD"])
        commit_sha = commit_sha.strip() if sha_code == 0 else ""
        changelog_lines = [
            f"# 分支交付变更说明（`{validated_branch}`）",
            "",
            f"- 任务 ID：`{task_id}`",
            f"- 提交：`{commit_sha}` — {final_msg}",
            "- 已同步并提交文件：",
            *[f"  - `{p}`" for p in synced_paths],
            "",
            "> 未执行 `git push`，请审阅后按需推送。",
        ]
        return {
            **sync_res,
            "delivery_mode": "branch",
            "branch_name": validated_branch,
            "commit_sha": commit_sha,
            "commit_message": final_msg,
            "changelog": "\n".join(changelog_lines),
            "pushed": False,
        }


def _rollback_sync_batch_locked(
    store: Any,
    *,
    sync_id: str,
    source_root: Path,
    error: str,
) -> dict[str, Any]:
    batch = store.get_sync_batch(sync_id)
    if batch is None:
        return {"conflicts": [], "reason": error}

    conflicts: list[dict[str, Any]] = []
    for f in batch["files"]:
        rel = f["path"]
        target = source_root / rel
        cur_sha = _sha256_file(target)
        if f["status"] == "pending":
            store.update_sync_file_record(sync_id, rel, status="rolled_back", actual_after_sha256=cur_sha)
            continue

        if cur_sha == f["target_after_sha256"]:
            if f["kind"] == "added":
                if target.exists():
                    target.unlink()
                store.update_sync_file_record(sync_id, rel, status="rolled_back", actual_after_sha256=None)
            elif f["source_before_content"] is not None:
                _atomic_write_bytes(target, f["source_before_content"].encode("utf-8"))
                store.update_sync_file_record(
                    sync_id, rel, status="rolled_back", actual_after_sha256=_sha256_file(target),
                )
            else:
                conflicts.append({"path": rel, "reason": "缺少写前原文，无法自动恢复"})
                store.update_sync_file_record(sync_id, rel, status="conflict", actual_after_sha256=cur_sha)
        elif cur_sha == f["source_before_sha256"]:
            store.update_sync_file_record(sync_id, rel, status="rolled_back", actual_after_sha256=cur_sha)
        else:
            # 外部改动保留，绝不覆盖
            conflicts.append({"path": rel, "reason": "同步中断期间原目录文件被外部修改，已保留外部内容"})
            store.update_sync_file_record(
                sync_id, rel, status="conflict", actual_after_sha256=cur_sha,
                error_message="保留外部改动",
            )

    final_status = "conflict" if conflicts else "rolled_back"
    reason = f"同步中断：{error}" + (
        f"（保留外部改动：{'、'.join(c['path'] for c in conflicts)}）" if conflicts else "（已安全回滚本次写入）"
    )
    store.update_sync_batch(sync_id, status=final_status, conflicts=conflicts, error_message=reason)
    return {"conflicts": conflicts, "reason": reason}


def recover_sync_batches(
    store: Any,
    *,
    workspace: str | None = None,
    task_id: str | None = None,
) -> list[dict[str, Any]]:
    """P7.4：恢复未闭合的同步批次；若全部已写完而报告未更新，核对后补记结果。"""
    pending_batches = store.list_sync_batches(
        task_id=task_id,
        workspace=workspace,
        statuses=("applying", "written_unreported"),
    )
    results: list[dict[str, Any]] = []
    for batch in pending_batches:
        ws = batch["workspace"]
        source_root = Path(ws).expanduser().resolve()
        with get_workspace_sync_lock(source_root):
            all_written = all(f["status"] in {"written", "verified"} for f in batch["files"])
            all_match_disk = all(
                _sha256_file(source_root / f["path"]) == f["target_after_sha256"]
                for f in batch["files"]
            )
            git_after = capture_git_baseline(source_root)
            staged_ok = git_after.get("staged_files") == (batch.get("source_git_before") or {}).get("staged_files")

            if all_written and all_match_disk and staged_ok:
                for f in batch["files"]:
                    store.update_sync_file_record(
                        batch["sync_id"],
                        f["path"],
                        status="verified",
                        actual_after_sha256=f["target_after_sha256"],
                    )
                store.update_sync_batch(batch["sync_id"], status="delivered", source_git_after=git_after)
                store.update_dev_task_status(batch["task_id"], status="delivered")
                build_and_archive_task_report(
                    store,
                    task_id=batch["task_id"],
                    workspace=ws,
                    sync_state="delivered",
                )
                results.append({"sync_id": batch["sync_id"], "task_id": batch["task_id"], "status": "delivered", "backfilled": True})
            else:
                rec = _rollback_sync_batch_locked(
                    store,
                    sync_id=batch["sync_id"],
                    source_root=source_root,
                    error="服务重启时检测到未完成的同步批次",
                )
                build_and_archive_task_report(
                    store,
                    task_id=batch["task_id"],
                    workspace=ws,
                    sync_state="sync_blocked" if rec["conflicts"] else "rolled_back",
                    sync_block_reason=rec["reason"],
                    conflicts=rec["conflicts"],
                )
                results.append({
                    "sync_id": batch["sync_id"],
                    "task_id": batch["task_id"],
                    "status": "conflict" if rec["conflicts"] else "rolled_back",
                    "conflicts": rec["conflicts"],
                })
    return results

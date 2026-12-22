"""P4：隔离副本的文件变更账本与整体差异核对。

账本以副本创建时的文件摘要为起点。工具执行前后均扫描副本，记录实际磁盘内容，
包括命令间接写入和新文件。仅摘要与有限文本差异进入数据库；未知文件不进入交付清单。
"""

from __future__ import annotations

import difflib
import hashlib
from pathlib import Path
import threading
from typing import Any

from .isolated_copy import EXCLUDED_DIR_NAMES, ISOLATED_ENV_DIRNAME, REPRO_DIRNAME
from .redaction import redact_sensitive_text


_SKIP_DIRS = EXCLUDED_DIR_NAMES | {ISOLATED_ENV_DIRNAME, REPRO_DIRNAME}
_SKIP_SUFFIXES = (
    ".sqlite",
    ".sqlite3",
    ".db",
    ".sqlite-wal",
    ".sqlite-shm",
    ".sqlite3-wal",
    ".sqlite3-shm",
    ".db-wal",
    ".db-shm",
    ".pyc",
    ".pyo",
)
_MAX_FILES = 20_000
_MAX_DIFF_BYTES = 1_000_000
# LangGraph 可并行执行同一轮工具；扫描与写入必须按副本串行，避免读到半成品。
AUDIT_LOCK = threading.RLock()


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        while part := handle.read(65_536):
            h.update(part)
    return h.hexdigest()


def snapshot_copy(root: str | Path) -> dict[str, str]:
    """读取副本普通文件摘要；符号链接和扫描错误必须显式失败。"""
    base = Path(root).resolve()
    result: dict[str, str] = {}
    for path in base.rglob("*"):
        rel = path.relative_to(base)
        if any(part in _SKIP_DIRS for part in rel.parts):
            continue
        if path.is_symlink():
            raise ValueError(f"副本出现符号链接：{rel.as_posix()}")
        if not path.is_file():
            continue
        if path.name.lower().endswith(_SKIP_SUFFIXES):
            continue
        if len(result) >= _MAX_FILES:
            raise ValueError("副本文件过多，无法完成完整差异核对")
        try:
            result[rel.as_posix()] = _digest(path)
        except FileNotFoundError:
            # 原子写入的 .tmp 文件可能在遍历与打开之间消失；最终扫描仍会看到目标文件。
            continue
    return result


def capture_text(root: str | Path, paths: dict[str, str]) -> dict[str, bytes]:
    """为写前差异保存有限原文；超过内存预算的文件只保留摘要。"""
    base = Path(root).resolve()
    result: dict[str, bytes] = {}
    total = 0
    for path in paths:
        target = base / path
        try:
            size = target.stat().st_size
        except FileNotFoundError:
            continue
        if size > _MAX_DIFF_BYTES or total + size > 16_000_000:
            continue
        try:
            result[path] = target.read_bytes()
        except FileNotFoundError:
            continue
        total += size
    return result


def _diff(before: bytes | None, after: bytes | None, path: str) -> str:
    """只保存有界、脱敏的文本差异；二进制和大文件仍有摘要记录。"""
    if before is not None and len(before) > _MAX_DIFF_BYTES:
        return "（原文件过大，仅记录摘要）"
    if after is not None and len(after) > _MAX_DIFF_BYTES:
        return "（新文件过大，仅记录摘要）"
    try:
        old = (before or b"").decode("utf-8").splitlines(keepends=True)
        new = (after or b"").decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return "（二进制文件，仅记录摘要）"
    lines = difflib.unified_diff(old, new, fromfile=f"a/{path}", tofile=f"b/{path}")
    return redact_sensitive_text("".join(lines)[:20_000])


def _planned_links(todos: list[dict[str, Any]], path: str) -> tuple[list[str], list[str]]:
    steps: list[str] = []
    criteria: list[str] = []
    for todo in todos:
        if path not in (todo.get("candidate_files") or []):
            continue
        step = str(todo.get("id") or "")
        if step:
            steps.append(step)
        criteria.extend(str(item) for item in (todo.get("acceptance_ids") or []))
    return steps, list(dict.fromkeys(criteria))


def record_tool_changes(
    *,
    root: str | Path,
    before: dict[str, str],
    after: dict[str, str],
    before_text: dict[str, bytes],
    baseline: dict[str, str],
    allowed_paths: set[str],
    todos: list[dict[str, Any]],
    store: Any,
    task_id: str,
    run_id: str,
    call_id: str,
    tool_name: str,
    approved_extra_paths: set[str] | None = None,
) -> list[dict[str, Any]]:
    """按实际摘要记入单次工具差异。命令产生的文件须在计划范围内才可交付。"""
    base = Path(root).resolve()
    extra_paths = set(approved_extra_paths or ())
    records: list[dict[str, Any]] = []
    for path in sorted(before.keys() | after.keys()):
        old_sha, new_sha = before.get(path), after.get(path)
        if old_sha == new_sha:
            continue
        steps, criteria = _planned_links(todos, path)
        expected = (path in allowed_paths and bool(steps)) or (
            tool_name in {"write_file", "edit_file", "delete_file"} and path in extra_paths
        )
        kind = "added" if old_sha is None else "deleted" if new_sha is None else "modified"
        # 工具返回成功也不能替代写后回读：摘要来自重新扫描，而非拟写内容。
        old_bytes = before_text.get(path) if old_sha is not None else None
        new_target = base / path
        try:
            new_bytes = (
                new_target.read_bytes() if new_sha is not None and new_target.stat().st_size <= _MAX_DIFF_BYTES
                else None
            )
        except FileNotFoundError:
            new_bytes = None
        diff = (
            "（原文件内容超过差异预算，仅记录摘要）"
            if old_sha is not None and old_bytes is None else
            "（新文件过大，仅记录摘要）"
            if new_sha is not None and new_bytes is None else
            _diff(old_bytes, new_bytes, path)
        )
        record = {
            "path": path, "kind": kind, "before_sha256": old_sha,
            "after_sha256": new_sha, "baseline_sha256": baseline.get(path),
            "classification": "expected" if expected else "unknown",
            "step_ids": steps, "acceptance_ids": criteria,
            "diff": diff,
            "tool_name": tool_name, "call_id": call_id,
        }
        store.record_dev_file_change(task_id=task_id, run_id=run_id, **record)
        records.append(record)
    return records


def reconcile_copy(
    *, root: str | Path, baseline: dict[str, str],
    allowed_paths: set[str], store: Any, task_id: str,
) -> dict[str, Any]:
    """核对副本所有差异及账本末次摘要，未知、未登记和外部改写均阻止交付。

    比较仅基于文件内容 SHA-256 摘要，忽略时间戳和复制产生的元数据差异。
    """
    current = snapshot_copy(root)
    recorded = {row["path"]: row for row in store.list_dev_file_changes(task_id)}
    expected: list[str] = []
    unknown: list[str] = []
    unknown_details: dict[str, str] = {}
    for path in sorted(baseline.keys() | current.keys()):
        base_sha = baseline.get(path)
        cur_sha = current.get(path)
        if base_sha == cur_sha:
            continue
        row = recorded.get(path)
        is_approved_tool_write = (
            row is not None
            and row.get("tool_name") in {"write_file", "edit_file", "delete_file"}
            and row["classification"] == "expected"
        )
        if ((path in allowed_paths or is_approved_tool_write) and row is not None
                and row["classification"] == "expected"
                and row["after_sha256"] == cur_sha):
            expected.append(path)
        else:
            unknown.append(path)
            if base_sha is None and row is None:
                unknown_details[path] = "不在基线中且未登记"
            elif row is None:
                unknown_details[path] = "内容摘要与基线不一致且未登记"
            elif row["classification"] != "expected":
                unknown_details[path] = f"账本分类为 {row['classification']}"
            elif row["after_sha256"] != cur_sha:
                unknown_details[path] = "当前内容摘要与账本末次记录不一致"
            else:
                unknown_details[path] = "未在授权写入范围内"
    return {
        "expected": expected,
        "unknown": unknown,
        "unknown_details": unknown_details,
        "deliverable": not unknown,
    }

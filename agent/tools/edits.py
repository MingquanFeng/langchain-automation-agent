"""带差异预览、乐观并发校验和备份恢复的结构化文本编辑工具。

调用关系：
1. EventBridgeMiddleware 在请求用户批准前调用 `prepare_approval_preview()`，只在内存中
   计算 proposed content 和 unified diff，并按「运行上下文 + tool_call_id」保存预备状态。
2. 用户批准后，`edit_file` / `restore_file_backup` 通过 ToolRuntime 取得同一个上下文和
   call_id，再次核对当前文件摘要。文件在等待批准期间变化时拒绝写入。
3. 真正覆盖前把原文保存到应用数据目录的隐藏备份库；恢复操作也会先备份当前状态，
   因此恢复错版本后仍可再次恢复。

关键边界：
- 只编辑工作目录内的 UTF-8 文本，不读取敏感配置、密钥、二进制或超大文件。
- 审批事件只携带路径、变更统计和截断后的 diff，不重复发送完整 old/new 参数。
- 备份与用户选择的工作目录分开保存，扫描工具不会把备份内容送进模型上下文。
- 这是单进程内的乐观并发保护；摘要不一致时必须重新读取并生成新的编辑请求。
"""

from __future__ import annotations

# datetime：生成 UTC 时间和可排序的备份 ID。
from datetime import datetime, timezone

# dataclass：保存审批和执行之间的内存预备状态。
from dataclasses import dataclass

# difflib：生成用户可审核的 unified diff。
import difflib

# hashlib：对批准时和执行时的文件内容做乐观并发校验。
import hashlib

# json：保存自描述备份元数据和原文。
import json
import logging

# os：设置备份目录和文件权限。
import os

# Path：备份和工作区路径处理。
from pathlib import Path

# re：严格限制外部传入的 backup_id，避免目录穿越。
import re
import sqlite3

# threading：多个不同会话可并发准备和执行编辑。
import threading

# uuid：为同一秒创建的多个备份分配唯一 ID。
import uuid

# Any：审批参数来自模型工具调用，运行时仍需逐字段校验。
from typing import Any

# ToolRuntime：注入 tool_call_id 和本次 AgentContext，不暴露给模型 schema。
from langchain.tools import ToolRuntime, tool

# RUNTIME.sqlite_path 始终位于应用数据目录，切换工作目录不会搬走备份。
from agent.config import RUNTIME

# AgentContext：约束 ToolRuntime.context 的真实类型，避免运行时序列化按 None 处理。
from agent.context import AgentContext, resolve_runtime_store
from agent.redaction import redact_sensitive_text, redact_value
from agent.workspace import workspace_scope

# 复用文件工具的沙箱、敏感路径判断和原子写实现，确保安全规则一致。
from agent.tools import files as files_mod
from agent.tools.capabilities import prepare_mcp_preview, prepare_skill_preview
from agent.tools.code_nav import prepare_git_preview
from agent.tools.commands import prepare_command_preview, prepare_install_preview


# ============================================================
# 1. 配置与预备状态
# ============================================================

# 单个可编辑文件上限。模型发来的替换片段远小于这个值，1MB 足够覆盖常见源码，
# 同时避免为了生成 diff 和备份把任意大文件读进内存。
MAX_EDIT_BYTES = 1_000_000

# 审批卡片只展示有限 diff；完整变更仍由 proposed content 在内存中执行。
MAX_DIFF_LINES = 400
MAX_DIFF_CHARS = 20_000

# 每个安装最多保留最近 100 份备份，防止长期编辑无限占用磁盘。
MAX_BACKUPS = 100
MAX_BACKUP_LIST = 50

# 默认备份库位于记忆数据库旁的隐藏目录；测试会替换为 pytest 临时目录。
BACKUP_DIR = Path(RUNTIME.sqlite_path).expanduser().resolve().parent / ".automation-agent-backups"

# ID 只允许程序生成的 UTC 时间 + 12 位十六进制随机串。
BACKUP_ID_RE = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{12}")
logger = logging.getLogger(__name__)
_RECOVERY_LOCK = threading.Lock()


@dataclass(frozen=True)
class ApprovalPreview:
    """EventBridge 使用的安全展示参数和可选的预处理错误。"""

    args: dict[str, Any]
    error: str | None = None


@dataclass(frozen=True)
class _PreparedChange:
    """批准后执行所需的不可变快照，不包含在 WebSocket 事件里。"""

    operation: str
    path: str
    target: Path
    expected_sha256: str
    proposed_text: str
    diff: str
    summary: str
    source_backup_id: str | None = None
    before_text: str = ""


@dataclass(frozen=True)
class _PreparedGroup:
    """一次审批对应的多文件快照；每个文件只保留最终拟议内容。"""

    changes: tuple[_PreparedChange, ...]


# (id(AgentContext), tool_call_id) → 预备状态。上下文对象在整次 run 中保持同一身份，
# 即使不同 run 的模型重复使用 call_id，也不会串用预览。
_PREPARED: dict[tuple[int, str], _PreparedChange] = {}
_PREPARED_LOCK = threading.Lock()
_PREPARED_GROUPS: dict[tuple[int, str], _PreparedGroup] = {}


# ============================================================
# 2. 文本、差异与备份辅助函数
# ============================================================

def _digest(text: str) -> str:
    """返回 UTF-8 文本的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_editable(path: str) -> tuple[Path | None, str | None, str]:
    """读取可编辑文本；失败时返回给模型可执行的中文说明。"""
    target, err = files_mod._resolve_safe(path)
    if target is None:
        return None, None, err
    if files_mod._is_sensitive_path(path, target):
        return None, None, "出于安全原因，不能编辑敏感配置或密钥文件。"
    rule_err = files_mod._check_workspace_rule(target, write=True)
    if rule_err:
        return None, None, rule_err
    if not target.exists():
        return None, None, f"文件不存在：{path}。新建文件请使用 write_file。"
    if target.is_dir():
        return None, None, f"{path} 是目录，不是文件。"
    if target.name in files_mod.BLOCKED_NAMES:
        return None, None, f"{path} 是运行时自己的数据库，不能编辑。"

    try:
        size = target.stat().st_size
        if size > MAX_EDIT_BYTES:
            return None, None, f"文件共 {size} 字节，超过 {MAX_EDIT_BYTES} 字节编辑上限。"
        with target.open("rb") as handle:
            raw = handle.read(MAX_EDIT_BYTES + 1)
    except OSError as exc:
        return None, None, f"无法读取 {path}：{type(exc).__name__}: {exc}"
    if len(raw) > MAX_EDIT_BYTES:
        return None, None, f"文件超过 {MAX_EDIT_BYTES} 字节编辑上限。"
    if b"\x00" in raw[:8192]:
        return None, None, f"{path} 是二进制文件，不能用文本编辑工具修改。"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, None, f"{path} 不是有效的 UTF-8 文本，不能安全编辑。"
    return target, text, ""


def _rstrip_line_replace(current: str, old_text: str, new_text: str) -> str | None:
    """当精确匹配失败时，仅在忽略行尾空白后全文件唯一匹配 1 次的情况下安全替换。"""
    old_lines = old_text.splitlines()
    if not old_lines or not any(line.strip() for line in old_lines):
        return None
    cur_lines = current.splitlines(keepends=True)
    n = len(old_lines)
    if len(cur_lines) < n:
        return None
    norm_old = [line.rstrip(" \t\r\n") for line in old_lines]
    matches: list[int] = []
    for idx in range(len(cur_lines) - n + 1):
        if [cur_lines[idx + j].rstrip(" \t\r\n") for j in range(n)] == norm_old:
            matches.append(idx)
            if len(matches) > 1:
                return None
    if len(matches) != 1:
        return None
    start = matches[0]
    before = "".join(cur_lines[:start])
    matched_block = "".join(cur_lines[start : start + n])
    after = "".join(cur_lines[start + n :])
    # 若原 old_text 不含末尾换行而文件对应行有换行，保留该换行避免粘连下一行
    suffix_nl = ""
    if not old_text.endswith(("\n", "\r")) and matched_block.endswith(("\r\n", "\n")) and not new_text.endswith(("\n", "\r")):
        suffix_nl = "\r\n" if matched_block.endswith("\r\n") else "\n"
    return before + new_text + suffix_nl + after


def _missing_old_text_hint(current: str, old_text: str) -> str:
    """生成带总行数与相近行号的定位提示，避免模型盲目分段重读整个文件。"""
    cur_lines = current.splitlines()
    total_lines = len(cur_lines)
    probe = ""
    for line in old_text.splitlines():
        stripped = line.strip()
        if len(stripped) >= 4:
            probe = stripped
            break
        if not probe and stripped:
            probe = stripped
    hits: list[int] = []
    if probe:
        for lineno, line in enumerate(cur_lines, 1):
            if probe in line:
                hits.append(lineno)
                if len(hits) >= 3:
                    break
    if hits:
        locs = "、".join(str(h) for h in hits)
        return f"文件中找不到 old_text（共 {total_lines} 行）；首段相近内容出现在第 {locs} 行附近，请用 read_file 读取该范围后使用完全一致的原文。"
    return f"文件中找不到 old_text（共 {total_lines} 行）；请先用 read_file 读取目标范围后使用完全一致的原文。"


def _replacement(
    current: str,
    old_text: str,
    new_text: str,
    replace_all: bool,
) -> tuple[str | None, str]:
    """在内存中应用精确替换；歧义或无变化时拒绝生成编辑。"""
    if not old_text:
        return None, "old_text 不能为空；请提供能唯一定位修改位置的原文。"
    if old_text == new_text:
        return None, "old_text 与 new_text 相同，没有需要保存的变化。"
    occurrences = current.count(old_text)
    if occurrences == 0:
        if not replace_all:
            relaxed = _rstrip_line_replace(current, old_text, new_text)
            if relaxed is not None and relaxed != current:
                return relaxed, ""
        return None, _missing_old_text_hint(current, old_text)
    if occurrences > 1 and not replace_all:
        return None, (
            f"old_text 在文件中出现 {occurrences} 次。请扩大上下文使它唯一，"
            "或明确设置 replace_all=true。"
        )
    if replace_all:
        return current.replace(old_text, new_text), ""
    return current.replace(old_text, new_text, 1), ""


def _unified_diff(path: str, before: str, after: str) -> tuple[str, str]:
    """生成带统计信息且限制长度的 unified diff。"""
    lines = list(difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
    ))
    additions = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
    deletions = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
    summary = f"新增 {additions} 行，删除 {deletions} 行"

    shown = lines[:MAX_DIFF_LINES]
    diff = "\n".join(line.rstrip("\n") for line in shown)
    truncated = len(lines) > len(shown)
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS]
        truncated = True
    if truncated:
        diff += "\n…（差异过长，审批预览已截断）"
    return diff or "（没有文本差异）", summary


def _backup_path(backup_id: str) -> Path | None:
    """把合法 ID 映射到备份文件；非法 ID 不参与任何文件操作。"""
    if not BACKUP_ID_RE.fullmatch(backup_id):
        return None
    return BACKUP_DIR / f"{backup_id}.json"


def _norm_workspace_key(path: str | Path) -> str:
    """把工作目录路径规范化为可比对的字符串键，兼容符号链接与尾斜杠差异。"""
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return str(path)


def _load_backup(
    backup_id: str,
    *,
    allowed_workspaces: tuple[str | Path, ...] | list[str | Path] | set[str | Path] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """读取并校验备份元数据、工作区归属和内容摘要。

    除当前 `files_mod.workspace_root()` 外，仅额外放行调用方明确传入、已核验属于
    当前任务的合法副本目录（`allowed_workspaces`）；跨工作目录或无关副本的备份仍会被拦截。
    """
    path = _backup_path(backup_id)
    if path is None:
        return None, "backup_id 格式无效。请先调用 list_file_backups 获取可用 ID。"
    if not path.is_file():
        return None, f"找不到备份：{backup_id}"
    try:
        if path.stat().st_size > MAX_EDIT_BYTES * 2:
            return None, f"备份 {backup_id} 异常过大，已拒绝读取。"
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"无法读取备份 {backup_id}：{type(exc).__name__}: {exc}"
    if not isinstance(record, dict):
        return None, f"备份 {backup_id} 格式无效。"
    current_ws = files_mod.workspace_root()
    allowed_keys = {_norm_workspace_key(current_ws)}
    if allowed_workspaces:
        for ws in allowed_workspaces:
            if ws:
                allowed_keys.add(_norm_workspace_key(ws))
    backup_ws = record.get("workspace")
    if not isinstance(backup_ws, str) or not backup_ws or _norm_workspace_key(backup_ws) not in allowed_keys:
        return None, (
            f"该备份属于另一个工作目录（备份目录：{backup_ws or '未知'}，"
            f"当前目录：{current_ws}），不能恢复到当前工作目录。"
        )
    content = record.get("content")
    relative = record.get("path")
    if not isinstance(content, str) or not isinstance(relative, str):
        return None, f"备份 {backup_id} 缺少必要字段。"
    if record.get("before_sha256") != _digest(content):
        return None, f"备份 {backup_id} 内容校验失败，已拒绝恢复。"
    return record, ""


def _prune_backups() -> None:
    """只清理当前工作区的旧备份，不影响其他项目的恢复记录。"""
    try:
        workspace = str(files_mod.workspace_root())
        # 未完成的多文件组在异常退出后仍需原始备份；查询失败时保守地跳过清理。
        protected = resolve_runtime_store().protected_repair_backup_ids(workspace)
        backups = []
        for candidate in BACKUP_DIR.glob("*.json"):
            try:
                record = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(record, dict) and record.get("workspace") == workspace:
                backups.append(candidate)
        backups.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        for stale in backups[MAX_BACKUPS:]:
            if stale.stem not in protected:
                stale.unlink(missing_ok=True)
    except (OSError, sqlite3.Error):
        pass


def _save_backup(target: Path, before: str, after: str, reason: str) -> str:
    """在覆盖前保存原文，返回后续可用于恢复的 backup_id。"""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(BACKUP_DIR, 0o700)
    except OSError:
        pass
    now = datetime.now(timezone.utc)
    workspace = files_mod.workspace_root()
    backup_id = f"{now.strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:12]}"
    record = {
        "version": 1,
        "backup_id": backup_id,
        "workspace": str(workspace),
        "path": str(target.relative_to(workspace)),
        "created_at": now.isoformat(),
        "reason": reason,
        "before_sha256": _digest(before),
        "after_sha256": _digest(after),
        "content": before,
    }
    destination = BACKUP_DIR / f"{backup_id}.json"
    files_mod._atomic_write(
        destination,
        json.dumps(record, ensure_ascii=False, indent=2),
    )
    try:
        os.chmod(destination, 0o600)
    except OSError:
        pass
    _prune_backups()
    return backup_id


# ============================================================
# 3. 审批预览的准备、获取和清理
# ============================================================

def _key(context: object | None, call_id: str) -> tuple[int, str] | None:
    """构造 run 内唯一键；无上下文或空 call_id 时不保存跨阶段状态。"""
    if context is None or not call_id:
        return None
    return id(context), call_id


def _store_prepared(context: object | None, call_id: str, change: _PreparedChange) -> None:
    key = _key(context, call_id)
    if key is None:
        return
    with _PREPARED_LOCK:
        _PREPARED[key] = change


def _take_prepared(context: object | None, call_id: str) -> _PreparedChange | None:
    key = _key(context, call_id)
    if key is None:
        return None
    with _PREPARED_LOCK:
        return _PREPARED.pop(key, None)


def discard_approval_preview(context: object | None, call_id: str) -> None:
    """拒绝、取消、校验失败或 handler 结束后清理尚未消费的预备状态。"""
    _take_prepared(context, call_id)
    key = _key(context, call_id)
    if key is not None:
        with _PREPARED_LOCK:
            _PREPARED_GROUPS.pop(key, None)


def _prepare_edit(args: dict[str, Any]) -> tuple[_PreparedChange | None, str]:
    """校验 edit_file 参数并生成不落盘的拟议内容。"""
    path = args.get("path")
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    replace_all = args.get("replace_all", False)
    if not all(isinstance(value, str) for value in (path, old_text, new_text)):
        return None, "edit_file 的 path、old_text、new_text 必须是字符串。"
    if type(replace_all) is not bool:
        return None, "edit_file 的 replace_all 必须是布尔值。"
    target, current, err = _read_editable(path)
    if target is None or current is None:
        return None, err
    proposed, err = _replacement(current, old_text, new_text, replace_all)
    if proposed is None:
        return None, err
    relative = str(target.relative_to(files_mod.workspace_root()))
    diff, summary = _unified_diff(relative, current, proposed)
    return _PreparedChange(
        operation="edit",
        path=relative,
        target=target,
        expected_sha256=_digest(current),
        proposed_text=proposed,
        diff=diff,
        summary=summary,
    ), ""


def _prepare_restore(args: dict[str, Any]) -> tuple[_PreparedChange | None, str]:
    """读取指定备份并生成恢复前的反向差异。"""
    backup_id = args.get("backup_id")
    if not isinstance(backup_id, str):
        return None, "restore_file_backup 的 backup_id 必须是字符串。"
    record, err = _load_backup(backup_id)
    if record is None:
        return None, err
    target, current, err = _read_editable(record["path"])
    if target is None or current is None:
        return None, err
    proposed = record["content"]
    if proposed == current:
        return None, "当前文件与该备份内容相同，无需恢复。"
    relative = str(target.relative_to(files_mod.workspace_root()))
    diff, summary = _unified_diff(relative, current, proposed)
    return _PreparedChange(
        operation="restore",
        path=relative,
        target=target,
        expected_sha256=_digest(current),
        proposed_text=proposed,
        diff=diff,
        summary=summary,
        source_backup_id=backup_id,
    ), ""


def _prepare_edit_group(edits: object) -> tuple[_PreparedGroup | None, str]:
    """按输入顺序合并同文件替换，所有文件先校验再生成完整差异。"""
    if not isinstance(edits, list) or not 1 <= len(edits) <= 20:
        return None, "整组编辑需要 1-20 处修改。"
    original: dict[Path, str] = {}
    proposed: dict[Path, str] = {}
    for idx, edit in enumerate(edits, 1):
        if not isinstance(edit, dict):
            return None, f"整组编辑第 {idx} 项必须包含 path、old_text 和 new_text。"
        path = edit.get("path")
        old_text = edit.get("old_text")
        new_text = edit.get("new_text")
        replace_all = edit.get("replace_all", False)
        if not all(isinstance(value, str) for value in (path, old_text, new_text)):
            return None, f"整组编辑第 {idx} 项的 path、old_text、new_text 必须是字符串。"
        if type(replace_all) is not bool:
            return None, f"整组编辑第 {idx} 项的 replace_all 必须是布尔值。"
        target, current, err = _read_editable(path)
        if target is None or current is None:
            return None, err
        if target not in original:
            original[target] = current
            proposed[target] = current
        elif current != original[target]:
            return None, "文件在生成整组预览时发生变化，请重新读取。"
        updated, err = _replacement(proposed[target], old_text, new_text, replace_all)
        if updated is None:
            return None, f"edits[{idx}] ({path})：{err}"
        proposed[target] = updated

    changes = []
    for target, before in original.items():
        after = proposed[target]
        relative = str(target.relative_to(files_mod.workspace_root()))
        if after == before:
            return None, f"{relative} 的修改未产生最终文本变化。"
        # 整组审批必须展示完整差异；超过事件承载上限时拒绝预览。
        lines = difflib.unified_diff(
            before.splitlines(keepends=True), after.splitlines(keepends=True),
            fromfile=f"a/{relative}", tofile=f"b/{relative}", lineterm="",
        )
        diff = "\n".join(line.rstrip("\n") for line in lines)
        changes.append(_PreparedChange(
            operation="edit", path=relative, target=target,
            expected_sha256=_digest(before), proposed_text=after,
            diff=diff, summary=f"{relative} 的修改", before_text=before,
        ))
    if sum(len(change.diff) for change in changes) > 200_000:
        return None, "整组差异超过 200000 字符，无法完整展示；请缩小本轮修改。"
    return _PreparedGroup(tuple(changes)), ""


def take_prepared_edit_group(context: object | None, call_id: str) -> _PreparedGroup | None:
    """批准后的执行阶段取出整组快照；同一调用只能消费一次。"""
    key = _key(context, call_id)
    if key is None:
        return None
    with _PREPARED_LOCK:
        return _PREPARED_GROUPS.pop(key, None)


def validate_prepared_edit_group(group: _PreparedGroup) -> str:
    """批准后先复核全组基线，任一文件变化都禁止开始写入。"""
    for change in group.changes:
        target, current, err = _read_editable(change.path)
        if target is None or current is None:
            return err
        if target != change.target or _digest(current) != change.expected_sha256:
            return f"{change.path} 在等待批准期间发生了变化，整组未写入。"
    return ""


def prepare_approval_preview(
    tool_name: str,
    call_id: str,
    args: dict[str, Any],
    context: object | None,
) -> ApprovalPreview:
    """为支持预览的写工具生成安全展示参数；其他工具原样返回。"""
    if tool_name == "edit_file":
        change, err = _prepare_edit(args)
    elif tool_name == "edit_files":
        group, err = _prepare_edit_group(args.get("edits"))
        if group is None:
            return ApprovalPreview(args={"files": []}, error=redact_sensitive_text(err))
        key = _key(context, call_id)
        if key is None:
            return ApprovalPreview(args={"files": []}, error="缺少审批上下文，不能准备整组编辑。")
        with _PREPARED_LOCK:
            _PREPARED_GROUPS[key] = group
        return ApprovalPreview(args={
            "files": [{"path": change.path, "summary": change.summary} for change in group.changes],
            "summary": f"修改 {len(group.changes)} 个文件",
            "diff": redact_sensitive_text("\n\n".join(change.diff for change in group.changes)),
        })
    elif tool_name == "restore_file_backup":
        change, err = _prepare_restore(args)
    elif tool_name == "run_command":
        display, err = prepare_command_preview(args, context=context)
        return ApprovalPreview(args=display, error=redact_sensitive_text(err) if err else None)
    elif tool_name == "install_python_dependency":
        display, err = prepare_install_preview(args)
        return ApprovalPreview(args=display, error=redact_sensitive_text(err) if err else None)
    elif tool_name == "install_skill":
        display, err = prepare_skill_preview(args)
        return ApprovalPreview(args=display, error=redact_sensitive_text(err) if err else None)
    elif tool_name == "configure_mcp_server":
        display, err = prepare_mcp_preview(args)
        return ApprovalPreview(args=display, error=redact_sensitive_text(err) if err else None)
    elif tool_name in {"git_stage", "git_commit", "git_branch"}:
        display, err = prepare_git_preview(tool_name, args)
        return ApprovalPreview(args=redact_value(display), error=redact_sensitive_text(err) if err else None)
    else:
        return ApprovalPreview(args=redact_value(dict(args)))
    if change is None:
        return ApprovalPreview(
            args=redact_value({"path": args.get("path", "")}),
            error=redact_sensitive_text(err) if err else None,
        )
    _store_prepared(context, call_id, change)
    display = {
        "path": change.path,
        "summary": change.summary,
        "diff": redact_sensitive_text(change.diff),
    }
    if change.source_backup_id:
        display["backup_id"] = change.source_backup_id
    return ApprovalPreview(args=display)


def _execute_prepared(
    change: _PreparedChange,
    context: object | None = None,
    call_id: str = "",
) -> str:
    """再次校验摘要，保存原文备份，然后原子覆盖目标文件。"""
    isolated = getattr(context, "isolated_copy", None)
    if isolated is not None and getattr(isolated, "copy_root", None):
        copy_root = Path(isolated.copy_root).expanduser().resolve()
        if not change.target.is_relative_to(copy_root):
            return "审批等待期间工作区已切换到隔离副本；旧预览已失效，本次未写入。请重新读取并发起编辑。"
    target, current, err = _read_editable(change.path)
    if target is None or current is None:
        return err
    if target != change.target or _digest(current) != change.expected_sha256:
        return "文件在等待批准期间发生了变化，本次操作未写入。请重新读取并生成新的预览。"
    try:
        rollback_id = _save_backup(
            target,
            current,
            change.proposed_text,
            reason=change.operation,
        )
        files_mod._atomic_write(target, change.proposed_text)
    except OSError as exc:
        return f"保存失败，原文件未被非原子覆盖：{type(exc).__name__}: {exc}"
    if context is not None and call_id and hasattr(context, "edit_backup_ids"):
        context.edit_backup_ids[call_id] = [rollback_id]
    action = "已恢复" if change.operation == "restore" else "已编辑"
    return (
        f"{action} {change.path}（{change.summary}）。"
        f"覆盖前内容已保存为备份 {rollback_id}。"
    )


def _execute_prepared_group(
    group: _PreparedGroup,
    context: AgentContext,
    call_id: str = "",
) -> str:
    """写前复核全组基线，逐文件备份并原子写入；失败时撤回已写文件。

    在受控修复会话中额外持久化 `repair_change_groups` 审计记录；
    在普通编程会话中同样提供整组并发保护、逐文件备份与原子回滚。
    """
    isolated = getattr(context, "isolated_copy", None)
    if isolated is not None and getattr(isolated, "copy_root", None):
        copy_root = Path(isolated.copy_root).expanduser().resolve()
        if any(not change.target.is_relative_to(copy_root) for change in group.changes):
            return "审批等待期间工作区已切换到隔离副本；旧预览已失效，本次未写入。请重新读取并发起编辑。"
    error = validate_prepared_edit_group(group)
    if error:
        return error

    session = getattr(context, "repair_session", None)
    run_id = getattr(context, "run_id", "") or ""
    tracking_repair = session is not None and bool(run_id)
    store = resolve_runtime_store(context) if tracking_repair else None
    group_id = uuid.uuid4().hex if tracking_repair else ""
    files = [{
        "path": change.path,
        "before_content": change.before_text,
        "before_sha256": change.expected_sha256,
        "after_sha256": _digest(change.proposed_text),
    } for change in group.changes]
    write_started: list[_PreparedChange] = []
    try:
        if tracking_repair and store is not None and session is not None:
            store.create_repair_change_group(
                group_id, run_id, session.attempts + 1,
                str(files_mod.workspace_root()), files,
            )
            store.update_repair_change_group(group_id, status="applying")
        backups = []
        backup_reason = "repair_group" if tracking_repair else "edit_files"
        for change in group.changes:
            # 等待审批期间和前一个文件写入期间，都可能发生外部改动。
            target, current, read_error = _read_editable(change.path)
            if target != change.target or current is None or _digest(current) != change.expected_sha256:
                raise ValueError(read_error or f"{change.path} 在整组写入期间发生变化。")
            backup_id = _save_backup(target, current, change.proposed_text, reason=backup_reason)
            if tracking_repair and store is not None:
                store.update_repair_change_file(group_id, change.path, status="backed_up", backup_id=backup_id)
                store.update_repair_session(run_id, backup_id=backup_id)
            write_started.append(change)
            files_mod._atomic_write(target, change.proposed_text)
            if tracking_repair and store is not None:
                store.update_repair_change_file(group_id, change.path, status="written")
            backups.append(backup_id)
        if tracking_repair and store is not None:
            store.update_repair_change_group(group_id, status="applied")
        if call_id and hasattr(context, "edit_backup_ids"):
            context.edit_backup_ids[call_id] = backups
        return f"已编辑整组 {len(group.changes)} 个文件。备份：{'、'.join(backups)}。"
    except Exception as exc:
        # 已写文件可能尚未更新进度。按实际摘要判断，保留用户随后改过的文件。
        reports = []
        conflict = False
        for change in group.changes:
            try:
                target, current, read_error = _read_editable(change.path)
                if target != change.target or current is None:
                    conflict = True
                    reports.append(f"{change.path}：无法核对（{read_error}）")
                elif change not in write_started:
                    reports.append(f"{change.path}：未写入")
                elif _digest(current) == _digest(change.proposed_text):
                    files_mod._atomic_write(target, change.before_text)
                    if tracking_repair and store is not None:
                        store.update_repair_change_file(group_id, change.path, status="rolled_back")
                    reports.append(f"{change.path}：已撤回")
                elif _digest(current) != change.expected_sha256:
                    conflict = True
                    if tracking_repair and store is not None:
                        store.update_repair_change_file(group_id, change.path, status="conflict")
                    reports.append(f"{change.path}：外部内容已保留")
                else:
                    reports.append(f"{change.path}：未写入")
            except Exception as rollback_error:
                conflict = True
                reports.append(f"{change.path}：撤回失败（{type(rollback_error).__name__}）")
        if tracking_repair and store is not None:
            try:
                store.update_repair_change_group(group_id, status="conflict" if conflict else "rolled_back")
            except Exception:
                logger.exception("无法更新整组修复终态：%s", group_id)
        return f"整组写入失败：{type(exc).__name__}: {exc}。" + "；".join(reports)


def recover_repair_change_groups(store: Any, workspace: str) -> list[dict[str, Any]]:
    """进入工作区时核对已中断的整组；部分写入安全撤回，完整写入保留待复验。"""
    reports = []
    # 同一 sidecar 的重复进入请求串行处理；运行中的组由存储查询排除。
    with _RECOVERY_LOCK, workspace_scope(workspace):
        for group_id in store.recoverable_repair_change_groups(workspace):
            group = store.get_repair_change_group(group_id, workspace=workspace)
            if group is None:
                continue
            complete = group["status"] == "applied"
            conflict = False
            files = []
            for file in group["files"]:
                path = file["path"]
                target, current, error = _read_editable(path)
                digest = _digest(current) if current is not None else None
                if target is None or digest is None:
                    status = "无法核对"
                    conflict = True
                elif complete:
                    status = "保留修改，等待原命令复验" if digest == file["after_sha256"] else "外部内容已保留"
                    conflict |= digest != file["after_sha256"]
                elif digest == file["before_sha256"]:
                    status = "未写入或已撤回"
                    store.update_repair_change_file(group_id, path, status="rolled_back")
                elif digest == file["after_sha256"] and file["status"] in {"backed_up", "written"}:
                    try:
                        files_mod._atomic_write(target, file["before_content"])
                        store.update_repair_change_file(group_id, path, status="rolled_back")
                        status = "已撤回"
                    except OSError as exc:
                        logger.warning("整组恢复撤回失败：%s (%s)", path, type(exc).__name__)
                        status = "撤回失败"
                        conflict = True
                else:
                    status = "外部内容已保留"
                    store.update_repair_change_file(group_id, path, status="conflict")
                    conflict = True
                if error:
                    logger.warning("整组恢复无法核对：%s (%s)", path, error)
                files.append({"path": path, "status": status})
            group_status = "conflict" if conflict else "pending_check" if complete else "rolled_back"
            store.update_repair_change_group(group_id, status=group_status)
            reports.append({"group_id": group_id, "status": group_status, "files": files})
    return reports


# ============================================================
# 4. 给模型调用的编辑与恢复工具
# ============================================================

@tool(parse_docstring=True)
def edit_file(
    path: str,
    old_text: str,
    new_text: str,
    replace_all: bool = False,
    runtime: ToolRuntime[AgentContext] = None,
) -> str:
    """精确替换现有文本；交互入口会先展示 diff，批准后备份并原子保存。

    Args:
        path: 工作目录内的现有文本文件。
        old_text: 文件中完全一致的原文；默认必须只出现一次。
        new_text: 替换后的文本。
        replace_all: 明确设为 true 时替换所有匹配；默认 false，遇到多处匹配会拒绝。

    Returns:
        编辑结果和可恢复的 backup_id；原文不匹配或文件已变化时不会写入。
    """
    context = getattr(runtime, "context", None)
    call_id = str(getattr(runtime, "tool_call_id", "") or "")
    change = _take_prepared(context, call_id)
    if change is None:
        change, err = _prepare_edit({
            "path": path,
            "old_text": old_text,
            "new_text": new_text,
            "replace_all": replace_all,
        })
        if change is None:
            return err
    result = _execute_prepared(change, context=context, call_id=call_id)
    # LangChain 会将普通字符串包装为成功的 ToolMessage。保存机器可读回执后，
    # 修复状态才能由实际写入结果而不是 ToolMessage 形态驱动。
    if context is not None and call_id:
        if result.startswith("已编辑 "):
            context.edit_results[call_id] = "succeeded"
            backup_ids = getattr(context, "edit_backup_ids", {}).get(call_id)
            if backup_ids and getattr(context, "run_id", None):
                try:
                    resolve_runtime_store(context).update_repair_session(context.run_id, backup_id=backup_ids[0])
                except Exception:
                    logger.exception("无法保存修复备份标识：%s", context.run_id)
        elif "等待批准期间发生了变化" in result:
            context.edit_results[call_id] = "conflicted"
        else:
            context.edit_results[call_id] = "failed"
    return result


@tool(parse_docstring=True)
def edit_files(
    edits: list[dict],
    runtime: ToolRuntime[AgentContext] = None,
) -> str:
    """从失败检查修复入口修改一组相关文件；一次审批全部差异，再逐文件安全写入。

    Args:
        edits: 修改列表。每项包含 path、old_text、new_text，可选 replace_all；同文件多项按顺序合并。

    Returns:
        整组写入结果、备份 ID，或失败时各文件的安全撤回结果。
    """
    context = getattr(runtime, "context", None)
    call_id = str(getattr(runtime, "tool_call_id", "") or "")
    group = take_prepared_edit_group(context, call_id)
    if context is None or group is None:
        return "缺少已批准的整组差异，本次未写入。"
    result = _execute_prepared_group(group, context, call_id=call_id)
    context.edit_results[call_id] = "succeeded" if result.startswith("已编辑整组 ") else (
        "conflicted" if "外部内容已保留" in result or "发生变化" in result else "failed"
    )
    return result


@tool(parse_docstring=True)
def list_file_backups(path: str = "", limit: int = 20) -> str:
    """列出当前工作目录可恢复的最近文件备份。

    Args:
        path: 可选的相对文件路径；为空时列出当前工作目录的全部备份。
        limit: 最多返回多少条，范围 1-50。

    Returns:
        每行包含 backup_id、时间、文件、原因和原文大小；不返回备份正文。
    """
    if not 1 <= limit <= MAX_BACKUP_LIST:
        return f"limit 必须在 1-{MAX_BACKUP_LIST} 之间。"
    relative_filter = ""
    if path:
        target, err = files_mod._resolve_safe(path)
        if target is None:
            return err
        if files_mod._is_sensitive_path(path, target):
            return "出于安全原因，不能查看敏感配置或密钥文件的备份。"
        relative_filter = str(target.relative_to(files_mod.workspace_root()))
    if not BACKUP_DIR.is_dir():
        return "当前工作目录还没有文件备份。"

    records = []
    for candidate in sorted(BACKUP_DIR.glob("*.json"), reverse=True):
        backup_id = candidate.stem
        record, _ = _load_backup(backup_id)
        if record is None:
            continue
        if relative_filter and record["path"] != relative_filter:
            continue
        records.append(record)
        if len(records) >= limit:
            break
    if not records:
        return "没有匹配当前工作目录和路径的文件备份。"
    return "\n".join(
        f"{record['backup_id']}  {record['created_at']}  {record['path']}  "
        f"({record['reason']}, {len(record['content'])} 字符)"
        for record in records
    )


@tool(parse_docstring=True)
def restore_file_backup(
    backup_id: str,
    runtime: ToolRuntime[AgentContext] = None,
) -> str:
    """恢复一份文件备份；交互入口会先展示反向 diff，并备份恢复前状态。

    Args:
        backup_id: `list_file_backups` 返回的备份 ID。

    Returns:
        恢复结果，以及恢复前状态的新 backup_id；文件已变化时拒绝写入。
    """
    context = getattr(runtime, "context", None)
    call_id = str(getattr(runtime, "tool_call_id", "") or "")
    change = _take_prepared(context, call_id)
    if change is None:
        change, err = _prepare_restore({"backup_id": backup_id})
        if change is None:
            return err
    return _execute_prepared(change, context=context, call_id=call_id)


# 只读列表在前；编辑和恢复会修改工作区，风险表登记为 workspace_write。
EDIT_TOOLS = [list_file_backups, edit_file, edit_files, restore_file_backup]

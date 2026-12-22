"""运行历史、指标、成果、检查审计与会话检查点管理路由。"""

from __future__ import annotations

import base64
import csv
import io
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from agent.redaction import redact_sensitive_text
from agent.workspace import current_workspace, match_workspace_rule, workspace_scope

from .concurrency import THREAD_RUNS
from .events import THINK_RE
from .runs import RunBusyError

logger = logging.getLogger(__name__)
router = APIRouter()
HistoryScope = Literal["current", "legacy"]


def _history_workspace(scope: HistoryScope = "current") -> str | None:
    """托管服务只使用宿主选定的规范路径；独立服务沿用原有的全局历史接口。"""
    from runtime import server as server_mod

    if getattr(server_mod.app.state, "desktop_access", None) is None:
        return None
    return str(current_workspace(server_mod.DATA_DIR)) if scope == "current" else ""


def _check_thread_scope(thread_id: str, scope: HistoryScope) -> None:
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    if workspace is not None:
        owners = server_mod.app.state.runtime_store.thread_workspaces(thread_id)
        if owners.get(thread_id, "") != workspace:
            raise HTTPException(status_code=404, detail="此范围内没有该会话")


@router.get("/runs")
def list_agent_runs(
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    scope: HistoryScope = "current",
    started_after: float | None = Query(default=None, ge=0),
    started_before: float | None = Query(default=None, ge=0),
) -> list[dict]:
    """按 UTC 起始时间范围筛选运行记录，再按原排序分页；旧参数保持兼容。"""
    from runtime import server as server_mod

    if started_after is not None and started_before is not None and started_after >= started_before:
        raise HTTPException(status_code=422, detail="开始时间必须早于结束时间")
    return server_mod.app.state.runtime_store.list_runs(
        limit=limit, offset=offset, workspace=_history_workspace(scope),
        started_after=started_after, started_before=started_before,
    )


@router.get("/metrics")
def run_metrics(
    thread_id: str | None = Query(default=None, min_length=1, max_length=256),
    started_after: float | None = Query(default=None, ge=0),
    started_before: float | None = Query(default=None, ge=0),
    scope: HistoryScope = "current",
) -> dict:
    """按当前工作区、会话和 UTC Unix 时间区间汇总已结束运行。"""
    from runtime import server as server_mod

    if started_after is not None and started_before is not None and started_after >= started_before:
        raise HTTPException(status_code=422, detail="开始时间必须早于结束时间")
    if thread_id is not None:
        _check_thread_scope(thread_id, scope)
    return server_mod.app.state.runtime_store.summarize_runs(
        workspace=_history_workspace(scope), thread_id=thread_id,
        started_after=started_after, started_before=started_before,
    )


@router.get("/runs/interrupted")
def list_interrupted_runs(
    scope: HistoryScope = "current",
    limit: int = Query(default=10, ge=1, le=50),
) -> dict:
    """列出当前工作区内最新可续跑的中断/暂停运行记录（用于跨重启恢复提示）。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    candidates = [
        run for run in store.list_runs(limit=100, offset=0, workspace=workspace)
        if run["status"] in {"interrupted", "paused"} and run["trigger"] == "api"
    ]
    items: list[dict] = []
    for run in candidates:
        if not store.is_latest_thread_run(run["run_id"], run["thread_id"]):
            continue
        takeover = get_run_takeover(run["run_id"], scope=scope)
        if takeover["can_takeover_resume"]:
            items.append(takeover)
        if len(items) >= limit:
            break
    return {"items": items}


@router.get("/runs/active")
def list_active_runs(scope: HistoryScope = "current") -> dict:
    """列出当前活跃或已断连后台托管中的运行，供窗口重连/重开后自动恢复。"""
    from runtime import server as server_mod

    ws = _history_workspace(scope)
    manager = getattr(server_mod.app.state, "run_manager", None)
    runs: list[dict] = []
    if manager is not None:
        for handle in manager.active():
            run_ws = str(getattr(handle.ctx, "workspace", "") or "")
            if ws and run_ws and Path(run_ws).resolve() != Path(ws).resolve():
                continue
            auth = getattr(handle.ctx, "plan_authorization", None)
            runs.append({
                "run_id": handle.run_id,
                "thread_id": handle.thread_id,
                "task_name": handle.task_name,
                "instruction": handle.instruction,
                "workspace": run_ws,
                "detached": bool(handle.detached),
                "plan_authorized": bool(auth is not None and not getattr(auth, "revoked", False)),
                "started_at": handle.started_at,
            })
    return {"runs": runs}


@router.get("/runs/{run_id}")
def get_agent_run(run_id: str, scope: HistoryScope = "current") -> dict:
    """断线后按 ID 查询真实落库状态，不依据断线时的客户端推测。"""
    from runtime import server as server_mod

    run = server_mod.app.state.runtime_store.get_run(run_id, workspace=_history_workspace(scope))
    if run is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    return run


@router.get("/runs/{run_id}/tasks")
def list_run_task_items(run_id: str, scope: str = Query(default="workspace")) -> dict:
    """获取指定运行持久化的子任务清单与计划版本历史（兼容旧库无版本记录的会话）。"""
    from runtime import server as server_mod

    store = server_mod.app.state.runtime_store
    ws = _history_workspace(scope)
    if store.get_run(run_id, workspace=ws) is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    items = store.list_task_items(run_id, workspace=ws)
    dev_task = store.get_dev_task_for_run(run_id, workspace=ws)
    versions = store.list_plan_versions(run_id=run_id, workspace=ws)
    latest = versions[-1] if versions else None
    return {
        "run_id": run_id,
        "task_id": dev_task["task_id"] if dev_task else None,
        "plan_version": latest["plan_version"] if latest else (dev_task["plan_version"] if dev_task else 0),
        "scope_version": latest["scope_version"] if latest else (dev_task["scope_version"] if dev_task else 0),
        "delivery_blocked": bool(dev_task["delivery_blocked"]) if dev_task else False,
        "delivery_block_reason": dev_task["delivery_block_reason"] if dev_task else "",
        "skipped_required_steps": dev_task["skipped_required_steps"] if dev_task else [],
        "items": items,
        "plan_versions": [
            {
                "plan_version": v["plan_version"],
                "scope_version": v["scope_version"],
                "actor": v["actor"],
                "action": v["action"],
                "summary": v["summary"],
                "delivery_blocked": v["delivery_blocked"],
                "created_at": v["created_at"],
            }
            for v in versions
        ],
    }


@router.get("/artifacts")
def list_artifacts() -> list[dict]:
    """优先从独立 artifacts 表读取，并兼容旧运行记录中的 verified_report_path，结合磁盘实时核对。"""
    from runtime import server as server_mod

    root = current_workspace(server_mod.DATA_DIR).resolve()
    store = server_mod.app.state.runtime_store
    records = store.list_artifacts(workspace=str(root), limit=100)
    seen: set[tuple[str, str]] = {(r["run_id"], r["path"]) for r in records}
    for legacy in store.list_verified_reports(workspace=str(root), limit=100):
        key = (legacy["run_id"], legacy["verified_report_path"])
        if key not in seen:
            records.append({
                "run_id": legacy["run_id"],
                "task_name": legacy["task_name"],
                "path": legacy["verified_report_path"],
                "kind": "verified_report",
            })
            seen.add(key)

    artifacts: list[dict] = []
    for record in records:
        try:
            path = Path(record["path"]).resolve(strict=True)
            relative = path.relative_to(root)
            if not path.is_file():
                continue
            stat = path.stat()
        except (OSError, ValueError):
            continue
        artifacts.append({
            "artifact_id": record.get("artifact_id"),
            "run_id": record["run_id"],
            "task_name": record["task_name"],
            "name": path.name,
            "path": str(path),
            "relative_path": relative.as_posix(),
            "kind": record.get("kind", "verified_report"),
            "size_bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
        })
    return artifacts


MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_IMAGE_UPLOAD_BYTES = 5 * 1024 * 1024
MAX_PREVIEW_CHARS = 65_536
MAX_MEDIA_PREVIEW_BYTES = 8 * 1024 * 1024

_MEDIA_MIME_TYPES = {
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".gif": ("image", "image/gif"),
    ".webp": ("image", "image/webp"),
    ".svg": ("image", "image/svg+xml"),
    ".mp3": ("audio", "audio/mpeg"),
    ".wav": ("audio", "audio/wav"),
    ".ogg": ("audio", "audio/ogg"),
    ".m4a": ("audio", "audio/mp4"),
    ".mp4": ("video", "video/mp4"),
    ".webm": ("video", "video/webm"),
    ".mov": ("video", "video/quicktime"),
}


class WorkspaceUploadRequest(BaseModel):
    """向当前工作区导入本地文件的请求体。"""

    filename: str = Field(min_length=1, max_length=255)
    content_base64: str = Field(min_length=1)
    overwrite: bool = False
    subdirectory: Literal["", ".axu/uploads"] = ""


class ThreadMetaPatchRequest(BaseModel):
    """重命名或置顶会话的请求体。"""

    title: str | None = Field(default=None, max_length=120)
    pinned: bool | None = None


@router.get("/artifacts/preview")
def preview_artifact(path: str = Query(..., min_length=1, max_length=512)) -> dict:
    """只读预览当前工作区内的 Markdown、文本、JSON、CSV、Word、Excel 或 PDF 文件。"""
    from agent.tools import files as files_mod
    from runtime import server as server_mod

    root = current_workspace(server_mod.DATA_DIR).resolve()
    with workspace_scope(root):
        resolved, error = files_mod._resolve_safe(path)
        if error or resolved is None:
            raise HTTPException(status_code=400, detail=error or "路径无效")
        if files_mod._is_sensitive_path(path, resolved):
            raise HTTPException(status_code=403, detail="受保护或敏感文件不允许预览")
        if match_workspace_rule(resolved, root) == "blocked":
            raise HTTPException(status_code=403, detail="该路径命中工作区禁止访问规则")
        if not resolved.is_file():
            raise HTTPException(status_code=404, detail="文件不存在")

        suffix = resolved.suffix.lower()
        rel = resolved.relative_to(root).as_posix()
        if suffix in _MEDIA_MIME_TYPES:
            kind, mime_type = _MEDIA_MIME_TYPES[suffix]
            size_bytes = resolved.stat().st_size
            if size_bytes > MAX_MEDIA_PREVIEW_BYTES:
                raise HTTPException(status_code=413, detail="媒体文件超过 8 MiB 预览上限")
            encoded = base64.b64encode(resolved.read_bytes()).decode("ascii")
            return {
                "name": resolved.name,
                "relative_path": rel,
                "kind": kind,
                "mime_type": mime_type,
                "data_url": f"data:{mime_type};base64,{encoded}",
                "content": "",
                "truncated": False,
            }
        if suffix == ".docx":
            kind, raw = "docx", files_mod.read_docx.func(rel)
        elif suffix == ".xlsx":
            kind, raw = "xlsx", files_mod.read_xlsx.func(rel)
        elif suffix == ".pdf":
            kind, raw = "pdf", files_mod.read_pdf.func(rel)
        elif suffix == ".csv":
            kind, raw = "csv", files_mod.read_csv.func(rel)
        elif suffix == ".json":
            kind, raw = "json", files_mod.read_json.func(rel)
        elif suffix in {".md", ".markdown"}:
            kind, raw = "markdown", files_mod.read_file.func(rel, limit=400)
        else:
            kind, raw = "text", files_mod.read_file.func(rel, limit=400)

    truncated = len(raw) > MAX_PREVIEW_CHARS
    return {
        "name": resolved.name,
        "relative_path": rel,
        "kind": kind,
        "content": raw[:MAX_PREVIEW_CHARS],
        "truncated": truncated,
    }


@router.post("/workspace/upload")
def upload_workspace_file(payload: WorkspaceUploadRequest) -> dict:
    """将用户拖拽或选择的本地文件安全写入当前工作区根目录。"""
    from agent.tools import files as files_mod
    from runtime import server as server_mod

    name = payload.filename.strip()
    if (
        not name
        or "/" in name
        or "\\" in name
        or name in {".", ".."}
        or name.startswith(".")
        or "\x00" in name
    ):
        raise HTTPException(status_code=400, detail="文件名无效，不能包含路径分隔符或以点号开头")

    try:
        raw_bytes = base64.b64decode(payload.content_base64, validate=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="文件内容 Base64 编码无效") from exc
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"单次导入文件不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    suffix = Path(name).suffix.lower()
    is_image = suffix in {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    if payload.subdirectory == ".axu/uploads" and is_image and len(raw_bytes) > MAX_IMAGE_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="单张图片附件不能超过 5 MB")

    root = current_workspace(server_mod.DATA_DIR).resolve()
    rel_target = f"{payload.subdirectory}/{name}" if payload.subdirectory else name
    with workspace_scope(root):
        target, error = files_mod._resolve_safe(rel_target)
        if error or target is None:
            raise HTTPException(status_code=400, detail=error or "目标路径无效")
        if files_mod._is_sensitive_path(name, target):
            raise HTTPException(status_code=403, detail="受保护文件名不允许导入覆盖")
        if match_workspace_rule(target, root) in {"blocked", "read_only"}:
            raise HTTPException(status_code=403, detail="该路径命中工作区只读或禁止访问规则")
        if target.exists() and not payload.overwrite:
            raise HTTPException(status_code=409, detail=f"工作区已存在同名文件：{rel_target}")

        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".upload-{target.name}.tmp")
        try:
            tmp.write_bytes(raw_bytes)
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    return {
        "filename": target.name,
        "relative_path": target.relative_to(root).as_posix(),
        "size_bytes": len(raw_bytes),
    }


@router.get("/capabilities")
def list_capabilities() -> dict:
    """只读返回当前已登记的工具、已启用 Skills 与受控 MCP 服务能力。"""
    from agent.mcp import list_mcp_servers
    from agent.skills import list_skills
    from agent.tools import ALL_TOOLS, TOOL_RISK_LEVELS
    from agent.tools.deepwiki import _SERVER_URL, DEEPWIKI_TOOLS
    from runtime import server as server_mod

    workspace = current_workspace(server_mod.DATA_DIR)
    skills = [
        {
            "name": skill.id,
            "title": skill.name,
            "description": skill.description,
            "source": skill.source,
            "enabled": skill.enabled,
        }
        for skill in list_skills(workspace=workspace)
        if skill.enabled and skill.valid
    ]
    mcp_servers = [
        {
            "name": "deepwiki",
            "transport": "streamable_http",
            "url": _SERVER_URL,
            "enabled": True,
            "source": "builtin",
            "tools": [t.name for t in DEEPWIKI_TOOLS],
        },
        *[
            {
                "name": cfg.name,
                "transport": cfg.transport,
                "url": cfg.url,
                "enabled": cfg.enabled,
                "source": "configured",
                "tools": [t.name for t in cfg.cached_tools],
                "last_probe_status": cfg.last_probe_status,
            }
            for cfg in list_mcp_servers()
        ],
    ]
    return {
        "tools": [
            {
                "name": tool.name,
                "risk_level": TOOL_RISK_LEVELS.get(tool.name, "unknown"),
                "description": (tool.description or "").splitlines()[0].strip(),
            }
            for tool in ALL_TOOLS
        ],
        "skills": skills,
        "mcp_servers": mcp_servers,
    }


@router.get("/runs/{run_id}/events")
def get_run_events(
    run_id: str,
    after_sequence: int = Query(default=0, ge=0),
    scope: HistoryScope = "current",
) -> dict:
    """按序号增量读取一次运行的持久化事件，供重连补发与去重。"""
    from runtime import server as server_mod

    events = server_mod.app.state.runtime_store.list_run_events(
        run_id, after_sequence=after_sequence, workspace=_history_workspace(scope),
    )
    if events is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    return {"run_id": run_id, "after_sequence": after_sequence, "events": events}


@router.get("/runs/{run_id}/checks")
def list_run_checks(run_id: str, scope: HistoryScope = "current") -> list[dict]:
    """读取一次运行的脱敏检查与修复记录。"""
    from runtime import server as server_mod

    checks = server_mod.app.state.runtime_store.get_run_checks(run_id, workspace=_history_workspace(scope))
    if checks is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    from agent.tools.commands import validate_saved_command

    workspace = _history_workspace(scope)
    for check in checks:
        if check["repairable"]:
            _, error = validate_saved_command(check["argv"], check["cwd"], check["timeout_seconds"])
            check["repairable"] = not error and (workspace is None or check["workspace"] == workspace)
    fields = (
        "call_id", "category", "argv", "cwd", "timeout_seconds", "status", "exit_code",
        "output_summary", "repair_round", "repair_rounds", "repair_sessions",
        "repair_backup_ids", "repairable",
    )
    return [{key: check[key] for key in fields} for check in checks]


@router.get("/runs/{run_id}/approvals")
def list_run_approvals(run_id: str, scope: HistoryScope = "current") -> list[dict]:
    """按工作区读取审批决定及实际执行状态，不返回工具参数。"""
    from runtime import server as server_mod

    approvals = server_mod.app.state.runtime_store.get_run_approvals(
        run_id, workspace=_history_workspace(scope),
    )
    if approvals is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    return approvals


@router.get("/runs/{run_id}/calls")
def list_run_calls(run_id: str, scope: HistoryScope = "current") -> list[dict]:
    """读取一次运行中模型和工具的最小调用轨迹。"""
    from runtime import server as server_mod

    calls = server_mod.app.state.runtime_store.get_run_calls(run_id, workspace=_history_workspace(scope))
    if calls is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    return calls


@router.get("/runs/{run_id}/trace")
def get_run_trace(run_id: str, scope: HistoryScope = "current") -> dict:
    """按同一工作区导出任务汇总、逐次调用与审批结果。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    run = store.get_run(run_id, workspace=workspace)
    if run is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    return {
        "run": run,
        "calls": store.get_run_calls(run_id, workspace=workspace),
        "approvals": store.get_run_approvals(run_id, workspace=workspace),
        "context_debug": store.get_run_context_debug(run_id, workspace=workspace),
    }


@router.get("/runs/{run_id}/context")
def get_run_context(run_id: str, scope: HistoryScope = "current") -> dict:
    """查看单次运行的上下文调试快照（系统提示词、记忆注入、压缩与预算）。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    run = store.get_run(run_id, workspace=workspace)
    if run is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")
    return {
        "run_id": run_id,
        "context_debug": store.get_run_context_debug(run_id, workspace=workspace),
    }


@router.get("/runs/{run_id}/takeover")
def get_run_takeover(run_id: str, scope: HistoryScope = "current") -> dict:
    """组装暂停或中断运行的人工接管摘要与恢复前置校验结果。"""
    from runtime import server as server_mod
    from runtime.report_verification import has_report_verification_request
    from runtime.ws import _resume_checkpoint_error

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    run = store.get_run(run_id, workspace=workspace)
    if run is None:
        raise HTTPException(status_code=404, detail="此范围内没有该运行记录")

    approvals = store.get_run_approvals(run_id, workspace=workspace) or []
    checks = store.get_run_checks(run_id, workspace=workspace) or []
    calls = store.get_run_calls(run_id, workspace=workspace) or []
    baseline_warnings = store.get_run_baseline_warnings(run_id, workspace=workspace)
    dev_task = store.get_dev_task_for_run(run_id, workspace=workspace)
    latest_plan = store.get_latest_plan_version(run_id=run_id, workspace=workspace)

    todos: list[dict] = (
        [dict(item) for item in latest_plan["todos"] if isinstance(item, dict)]
        if latest_plan and isinstance(latest_plan.get("todos"), list)
        else []
    )
    checkpoint_auto_error: str | None = None
    checkpoint_takeover_error: str | None = None
    try:
        agent = server_mod.get_agent()
        snapshot = agent.get_state({"configurable": {"thread_id": run["thread_id"]}})
        values = getattr(snapshot, "values", None) or {}
        if not todos and isinstance(values.get("todos"), list):
            todos = [dict(item) for item in values["todos"] if isinstance(item, dict)]
        checkpoint_auto_error = _resume_checkpoint_error(agent, run["thread_id"], run["finished_at"])
        checkpoint_takeover_error = _resume_checkpoint_error(
            agent, run["thread_id"], run["finished_at"], allow_takeover=True,
        )
    except Exception:
        checkpoint_auto_error = "无法读取当前检查点状态。"
        checkpoint_takeover_error = "无法读取当前检查点状态。"

    latest = store.is_latest_thread_run(run_id, run["thread_id"])
    has_pending_group = store.has_pending_repair_group(run_id)
    status_ok = run["status"] in {"paused", "interrupted"} and run["trigger"] == "api"

    block_reason = ""
    if not status_ok:
        block_reason = "仅支持对已暂停或已中断的交互任务发起接管继续。"
    elif not latest:
        block_reason = "该会话已有更新的运行记录，不能从旧记录继续。"
    elif has_pending_group:
        block_reason = "该任务仍有未完成的多文件写入组，请先核对或恢复文件。"
    elif checkpoint_takeover_error:
        block_reason = checkpoint_takeover_error

    can_takeover_resume = not block_reason
    can_auto_resume = (
        can_takeover_resume
        and not baseline_warnings
        and not store.has_repair_session(run_id)
        and not has_report_verification_request(run["instruction"])
        and checkpoint_auto_error is None
    )

    from agent.task_delivery import build_task_recovery_context

    recovery_context = build_task_recovery_context(store, run_id=run_id, workspace=workspace)

    return {
        "run": run,
        "task_id": dev_task["task_id"] if dev_task else None,
        "plan_version": latest_plan["plan_version"] if latest_plan else (dev_task["plan_version"] if dev_task else 0),
        "scope_version": latest_plan["scope_version"] if latest_plan else (dev_task["scope_version"] if dev_task else 0),
        "delivery_blocked": bool(dev_task["delivery_blocked"]) if dev_task else False,
        "delivery_block_reason": dev_task["delivery_block_reason"] if dev_task else "",
        "skipped_required_steps": dev_task["skipped_required_steps"] if dev_task else [],
        "permission_preview": latest_plan["permission_preview"] if latest_plan else None,
        "approvals": approvals,
        "checks": checks,
        "calls": calls,
        "todos": todos,
        "baseline_warnings": baseline_warnings,
        "can_auto_resume": can_auto_resume,
        "can_takeover_resume": can_takeover_resume,
        "resume_block_reason": block_reason or (
            baseline_warnings[0]["reason"] if baseline_warnings else (checkpoint_auto_error or "")
        ),
        "recovery_context": recovery_context,
    }


@router.post("/repair/recover")
def recover_interrupted_repairs(request: Request) -> dict:
    """鉴权并确认工作区后恢复该目录的中断组，向工作台返回逐文件结果。"""
    from runtime import server as server_mod

    if getattr(request.app.state, "desktop_access", None) is None or not request.headers.get("x-agent-workspace"):
        raise HTTPException(status_code=400, detail="恢复修复需要桌面工作区。")
    from agent.tools.edits import recover_repair_change_groups

    workspace = str(current_workspace(server_mod.DATA_DIR))
    return {"groups": recover_repair_change_groups(request.app.state.runtime_store, workspace)}


def _checkpoint_message_text(content: object) -> str:
    """将 Checkpointer 消息正文转成可展示的纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        if parts:
            return "".join(parts)
        return "[包含非文本内容]" if content else ""
    if content is None:
        return ""
    return str(content)


def _serialize_checkpoint_message_list(raw_messages: list) -> list[dict]:
    """把 Checkpointer 消息转为工作台可展示的内容，过滤内部控制消息。"""
    messages: list[dict] = []
    for message in raw_messages:
        if isinstance(message, dict):
            message_type = message.get("type") or message.get("role")
            content = message.get("content")
            name = message.get("name")
            tool_calls = message.get("tool_calls") or []
        else:
            message_type = getattr(message, "type", "")
            content = getattr(message, "content", None)
            name = getattr(message, "name", None)
            tool_calls = getattr(message, "tool_calls", []) or []

        if message_type in ("human", "user"):
            role = "user"
        elif message_type in ("ai", "assistant"):
            role = "assistant"
        elif message_type == "tool":
            role = "tool"
        else:
            continue

        text = _checkpoint_message_text(content)
        if role == "assistant" and (
            name == "context_hint"
            or text in {
                "（提示：写入或外部操作需要对具体工具调用单独授权；未授权的操作不会执行。）",
                "（提示：本轮为只读模式，任何写操作都会被拒绝。）",
            }
        ):
            continue
        if role == "assistant":
            text = THINK_RE.sub("", text)
            if tool_calls:
                calls = []
                for call in tool_calls:
                    if isinstance(call, dict):
                        call_name = call.get("name", "工具")
                        arguments = call.get("args", {})
                    else:
                        call_name = getattr(call, "name", "工具")
                        arguments = getattr(call, "args", {})
                    # 工作台按 Markdown 渲染消息；整段代码格式保留工具名和参数中的下划线。
                    # 参数中的反引号用转义表示，避免提前结束内联代码片段。
                    call_text = f"{call_name}({arguments})".replace("`", r"\u0060")
                    calls.append(f"`{call_text}`")
                text = "调用工具：" + "、".join(calls)
        if not text:
            continue

        item = {"role": role, "content": redact_sensitive_text(text)}
        if role == "tool" and name:
            item["name"] = str(name)
        messages.append(item)

    return messages


def _serialize_checkpoint_messages(thread_id: str) -> dict:
    """读取会话最新状态中的对话消息，不返回系统提示或内部思考内容。"""
    from runtime import server as server_mod

    try:
        agent = server_mod.get_agent()
        snapshot = agent.get_state({"configurable": {"thread_id": thread_id}})
    except Exception as exc:
        logger.exception("读取会话检查点失败：%s", thread_id)
        raise HTTPException(status_code=503, detail="暂时无法读取会话内容") from exc

    raw_messages = (snapshot.values or {}).get("messages", []) if snapshot else []
    messages = _serialize_checkpoint_message_list(raw_messages)

    limit = 500
    return {
        "thread_id": thread_id,
        "messages": messages[-limit:],
        "message_count": len(messages),
        "truncated": len(messages) > limit,
    }


def _summarize_thread_checkpoint(channel_values: dict) -> dict | None:
    """从 Checkpointer channel_values 提取轻量化会话摘要。"""
    messages = _serialize_checkpoint_message_list(channel_values.get("messages", []))
    user_messages = [message for message in messages if message["role"] == "user"]
    if not user_messages:
        return None
    latest_message = next(
        (message for message in reversed(messages) if message["role"] in ("user", "assistant")),
        user_messages[-1],
    )
    return {
        "title": user_messages[0]["content"],
        "preview": latest_message["content"],
        "message_count": len(messages),
    }


def _list_sqlite_thread_heads(
    checkpointer,
    *,
    allowed_thread_ids: list[str] | None = None,
) -> list[tuple[str, str]]:
    """只通过主键索引读取每个会话的最新 checkpoint_id，避免反序列化全库 BLOB。"""
    with checkpointer.cursor(transaction=False) as cur:
        if allowed_thread_ids is not None:
            if not allowed_thread_ids:
                return []
            if len(allowed_thread_ids) <= 400:
                placeholders = ",".join("?" for _ in allowed_thread_ids)
                cur.execute(
                    f"SELECT thread_id, MAX(checkpoint_id) AS latest_id "
                    f"FROM checkpoints WHERE checkpoint_ns = '' AND thread_id IN ({placeholders}) "
                    f"GROUP BY thread_id ORDER BY latest_id DESC",
                    allowed_thread_ids,
                )
                return [(row[0], row[1]) for row in cur.fetchall() if row[0] and row[1]]
        cur.execute(
            "SELECT thread_id, MAX(checkpoint_id) AS latest_id "
            "FROM checkpoints WHERE checkpoint_ns = '' "
            "GROUP BY thread_id ORDER BY latest_id DESC"
        )
        return [(row[0], row[1]) for row in cur.fetchall() if row[0] and row[1]]


def _list_sqlite_checkpoint_threads(
    checkpointer,
    runtime_store,
    *,
    workspace: str | None,
    owners: dict[str, str],
    limit: int,
    offset: int,
) -> tuple[list[dict], bool]:
    """结合轻量化元数据缓存与有限检查点读取，按需返回分页会话列表。"""
    allowed_ids = (
        [tid for tid, owner in owners.items() if owner == workspace]
        if workspace
        else None
    )
    heads = _list_sqlite_thread_heads(checkpointer, allowed_thread_ids=allowed_ids)
    if workspace is not None:
        heads = [
            (tid, cid)
            for tid, cid in heads
            if owners.get(tid, "") == workspace
        ]

    # 限制单次扫描/缓存预热范围：只处理到满足 offset + limit + 1（判定 has_more）为止。
    cached = runtime_store.get_thread_index([tid for tid, _ in heads])
    threads: list[dict] = []
    to_upsert: list[dict] = []
    matched = 0
    has_more = False

    try:
        for thread_id, checkpoint_id in heads:
            entry = cached.get(thread_id)
            if entry is not None and entry["checkpoint_id"] == checkpoint_id:
                summary = (
                    {
                        "title": entry["title"],
                        "preview": entry["preview"],
                        "message_count": entry["message_count"],
                    }
                    if entry["has_user_message"]
                    else None
                )
            else:
                checkpoint_tuple = checkpointer.get_tuple(
                    {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
                )
                if checkpoint_tuple is None:
                    continue
                checkpoint = checkpoint_tuple.checkpoint or {}
                summary = _summarize_thread_checkpoint(checkpoint.get("channel_values", {}))
                latest_id = (
                    (checkpoint_tuple.config or {}).get("configurable", {}).get("checkpoint_id")
                    or checkpoint_id
                )
                if summary is None:
                    to_upsert.append({
                        "thread_id": thread_id,
                        "checkpoint_id": latest_id,
                        "title": "",
                        "preview": "",
                        "message_count": 0,
                        "has_user_message": False,
                    })
                else:
                    to_upsert.append({
                        "thread_id": thread_id,
                        "checkpoint_id": latest_id,
                        **summary,
                        "has_user_message": True,
                    })

            if summary is None:
                continue
            if matched < offset:
                matched += 1
                continue
            if len(threads) >= limit:
                has_more = True
                break
            threads.append({"thread_id": thread_id, **summary})
    finally:
        if to_upsert:
            runtime_store.upsert_thread_index(to_upsert)

    return threads, has_more


@router.get("/threads")
def list_checkpoint_threads(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=10000),
    scope: HistoryScope = "current",
) -> dict:
    """分页列出已保存的会话，支持运行记录表尚无条目的旧会话。"""
    from langgraph.checkpoint.sqlite import SqliteSaver
    from runtime import server as server_mod

    try:
        workspace = _history_workspace(scope)
        runtime_store = server_mod.app.state.runtime_store
        owners = runtime_store.thread_workspaces() if workspace is not None else {}
        if workspace and workspace not in owners.values():
            return {"threads": [], "limit": limit, "offset": offset, "has_more": False}
        agent = server_mod.get_agent()
        checkpointer = getattr(agent, "checkpointer", None)
        list_checkpoints = getattr(checkpointer, "list", None)
        if not callable(list_checkpoints):
            raise HTTPException(status_code=501, detail="当前 Checkpointer 不支持列出会话")

        if isinstance(checkpointer, SqliteSaver) and callable(getattr(checkpointer, "cursor", None)):
            threads, has_more = _list_sqlite_checkpoint_threads(
                checkpointer,
                runtime_store,
                workspace=workspace,
                owners=owners,
                limit=limit,
                offset=offset,
            )
            meta_map = runtime_store.get_thread_meta([t["thread_id"] for t in threads])
            for t in threads:
                meta = meta_map.get(t["thread_id"])
                t["pinned"] = bool(meta["pinned"]) if meta else False
                if meta and meta.get("title"):
                    t["title"] = meta["title"]
            threads.sort(key=lambda item: not item.get("pinned", False))
            return {
                "threads": threads,
                "limit": limit,
                "offset": offset,
                "has_more": has_more,
            }

        threads: list[dict] = []
        seen_thread_ids: set[str] = set()
        matched = 0
        has_more = False
        for checkpoint_tuple in list_checkpoints(None):
            configurable = (checkpoint_tuple.config or {}).get("configurable", {})
            thread_id = configurable.get("thread_id")
            if not isinstance(thread_id, str) or not thread_id or thread_id in seen_thread_ids:
                continue
            seen_thread_ids.add(thread_id)
            if workspace is not None and owners.get(thread_id, "") != workspace:
                continue

            checkpoint = checkpoint_tuple.checkpoint or {}
            summary = _summarize_thread_checkpoint(checkpoint.get("channel_values", {}))
            if summary is None:
                continue

            if matched < offset:
                matched += 1
                continue
            if len(threads) >= limit:
                has_more = True
                break

            threads.append({"thread_id": thread_id, **summary})

        return {
            "threads": threads,
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("列出会话检查点失败")
        raise HTTPException(status_code=503, detail="暂时无法读取会话列表") from exc


@router.get("/threads/search")
def search_threads_route(
    q: str = Query(..., min_length=1, max_length=200),
    limit: int = Query(50, ge=1, le=100),
    scope: HistoryScope = "current",
) -> dict:
    """复用 FTS5 搜索会话标题、instruction 与最终回复。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    threads = server_mod.app.state.runtime_store.search_threads(
        q, workspace=workspace, limit=limit,
    )
    return {"threads": threads, "query": q.strip()}


@router.patch("/threads/{thread_id}")
def update_thread_meta_route(
    thread_id: str,
    payload: ThreadMetaPatchRequest,
    scope: HistoryScope = "current",
) -> dict:
    """重命名或置顶指定会话。"""
    from runtime import server as server_mod

    _check_thread_scope(thread_id, scope)
    updated = server_mod.app.state.runtime_store.update_thread_meta(
        thread_id,
        title=payload.title,
        pinned=payload.pinned,
    )
    return updated


@router.get("/threads/messages")
def get_thread_messages(
    thread_id: str = Query(..., min_length=1, max_length=256),
    scope: HistoryScope = "current",
) -> dict:
    """从 Checkpointer 读取会话对话，并恢复当前工作区的最新计划快照。"""
    _check_thread_scope(thread_id, scope)
    from runtime import server as server_mod

    store = server_mod.app.state.runtime_store
    workspace = _history_workspace(scope)
    snapshot = _serialize_checkpoint_messages(thread_id)
    snapshot["plan"] = store.get_latest_plan_version(
        thread_id=thread_id, workspace=workspace,
    )
    snapshot["plans"] = store.list_thread_plan_snapshots(
        thread_id=thread_id, workspace=workspace,
    )
    return snapshot


@router.delete("/runs/{run_id}")
def delete_agent_run(run_id: str, scope: HistoryScope = "current") -> dict:
    """删除单条运行记录，不删除其会话记忆。"""
    from runtime import server as server_mod

    store = server_mod.app.state.runtime_store
    workspace = _history_workspace(scope)
    if store.is_run_running(run_id, workspace=workspace):
        raise HTTPException(status_code=409, detail="运行中的记录暂时不能删除")
    deleted = store.delete_run(run_id, workspace=workspace)
    return {"run_id": run_id, "deleted": deleted}


@router.delete("/runs")
def clear_agent_runs(scope: HistoryScope = "current") -> dict:
    """清空运行记录；会话 Checkpointer 与定时任务定义保留。"""
    from runtime import server as server_mod

    store = server_mod.app.state.runtime_store
    workspace = _history_workspace(scope)
    if store.has_running_runs(workspace=workspace):
        raise HTTPException(status_code=409, detail="仍有任务运行，暂时不能清空运行记录")
    deleted = store.clear_runs(workspace=workspace)
    return {"deleted": deleted}


@router.delete("/threads")
def delete_thread(
    thread_id: str = Query(..., min_length=1, max_length=256),
    scope: HistoryScope = "current",
) -> dict:
    """删除会话检查点以及关联的全部运行记录。"""
    try:
        lease = THREAD_RUNS.claim(thread_id)
    except RunBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    with lease:
        _check_thread_scope(thread_id, scope)
        return _delete_thread_data(thread_id)


def _delete_thread_data(thread_id: str) -> dict:
    """持有会话占用后再检查并删除，避免检查通过后有新任务进入。"""
    from runtime import server as server_mod

    store = server_mod.app.state.runtime_store
    if store.has_running_run_for_thread(thread_id):
        raise HTTPException(status_code=409, detail="会话仍有运行中的任务，暂时不能删除")

    try:
        agent = server_mod.get_agent()
    except Exception as exc:
        logger.exception("初始化会话存储失败：%s", thread_id)
        raise HTTPException(status_code=503, detail="暂时无法访问会话存储") from exc

    checkpointer = getattr(agent, "checkpointer", None)
    delete_checkpoint = getattr(checkpointer, "delete_thread", None)
    if not callable(delete_checkpoint):
        raise HTTPException(status_code=501, detail="当前 Checkpointer 不支持删除会话")
    try:
        delete_checkpoint(thread_id)
    except Exception as exc:
        logger.exception("删除会话检查点失败：%s", thread_id)
        raise HTTPException(status_code=500, detail="删除会话检查点失败") from exc

    deleted_runs = store.delete_runs_for_thread(thread_id)
    return {"thread_id": thread_id, "deleted_runs": deleted_runs}


@router.get("/logs/search")
def search_logs(
    q: str | None = Query(default=None, max_length=200),
    run_id: str | None = Query(default=None, min_length=1, max_length=128),
    thread_id: str | None = Query(default=None, min_length=1, max_length=256),
    source: Literal["run", "call", "approval", "command", "event"] | None = Query(default=None),
    status: str | None = Query(default=None, max_length=64),
    started_after: float | None = Query(default=None, ge=0),
    started_before: float | None = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    scope: HistoryScope = "current",
) -> dict:
    """按工作区隔离检索脱敏后的运行、调用、审批、命令与事件日志。"""
    from runtime import server as server_mod

    if started_after is not None and started_before is not None and started_after >= started_before:
        raise HTTPException(status_code=422, detail="开始时间必须早于结束时间")
    if thread_id is not None:
        _check_thread_scope(thread_id, scope)
    return server_mod.app.state.runtime_store.search_logs(
        workspace=_history_workspace(scope),
        run_id=run_id,
        thread_id=thread_id,
        source=source,
        status=status,
        query=q,
        started_after=started_after,
        started_before=started_before,
        limit=limit,
        offset=offset,
    )


@router.get("/logs/export")
def export_logs(
    format: Literal["json", "jsonl", "csv"] = Query(default="jsonl"),
    q: str | None = Query(default=None, max_length=200),
    run_id: str | None = Query(default=None, min_length=1, max_length=128),
    thread_id: str | None = Query(default=None, min_length=1, max_length=256),
    source: Literal["run", "call", "approval", "command", "event"] | None = Query(default=None),
    status: str | None = Query(default=None, max_length=64),
    started_after: float | None = Query(default=None, ge=0),
    started_before: float | None = Query(default=None, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
    scope: HistoryScope = "current",
) -> Response:
    """导出工作区隔离且已脱敏的运行日志（支持 json / jsonl / csv）。"""
    from runtime import server as server_mod

    if started_after is not None and started_before is not None and started_after >= started_before:
        raise HTTPException(status_code=422, detail="开始时间必须早于结束时间")
    if thread_id is not None:
        _check_thread_scope(thread_id, scope)

    result = server_mod.app.state.runtime_store.search_logs(
        workspace=_history_workspace(scope),
        run_id=run_id,
        thread_id=thread_id,
        source=source,
        status=status,
        query=q,
        started_after=started_after,
        started_before=started_before,
        limit=limit,
        offset=0,
    )
    items = result["items"]
    if format == "json":
        body = json.dumps(result, ensure_ascii=False, indent=2)
        media_type = "application/json; charset=utf-8"
    elif format == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=["timestamp_iso", "source", "run_id", "thread_id", "status", "summary"],
        )
        writer.writeheader()
        for item in items:
            writer.writerow({
                "timestamp_iso": item["timestamp_iso"],
                "source": item["source"],
                "run_id": item["run_id"],
                "thread_id": item["thread_id"],
                "status": item["status"],
                "summary": item["summary"],
            })
        body = buf.getvalue()
        media_type = "text/csv; charset=utf-8"
    else:
        body = "\n".join(json.dumps(item, ensure_ascii=False) for item in items) + ("\n" if items else "")
        media_type = "application/x-ndjson; charset=utf-8"

    return Response(
        content=body,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="axu-logs.{format}"'},
    )


@router.get("/dev-tasks")
def list_dev_tasks_route(
    scope: HistoryScope = "current",
    limit: int = Query(default=20, ge=1, le=100),
) -> dict:
    """P7.2：按原工作区列出开发任务及其最新同步/交付状态。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    tasks = store.list_dev_tasks(workspace=workspace, limit=limit)
    items: list[dict] = []
    for task in tasks:
        report = store.get_task_report(task["task_id"], workspace=task["workspace"])
        items.append({
            "task_id": task["task_id"],
            "workspace": task["workspace"],
            "title": task["title"],
            "status": task["status"],
            "plan_version": task["plan_version"],
            "scope_version": task["scope_version"],
            "delivery_blocked": task["delivery_blocked"],
            "delivery_block_reason": task["delivery_block_reason"],
            "sync_state": report["sync_state"] if report else ("sync_blocked" if task["delivery_blocked"] else "not_synced"),
            "updated_at": task["updated_at"],
        })
    return {"items": items}


@router.get("/dev-tasks/{task_id}/report")
def get_dev_task_report_route(task_id: str, scope: HistoryScope = "current") -> dict:
    """P7.2：按原工作区与任务编号查看归档报告（清理测试副本后仍可回看）。"""
    from agent.task_delivery import build_and_archive_task_report
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    task = store.get_dev_task(task_id, workspace=workspace)
    if task is None:
        raise HTTPException(status_code=404, detail="当前工作区下没有该开发任务")
    report = store.get_task_report(task_id, workspace=task["workspace"])
    if report is None:
        report = build_and_archive_task_report(store, task_id=task_id, workspace=task["workspace"])
    return report


@router.get("/dev-tasks/{task_id}/screenshots/{shot_id}")
def get_dev_task_screenshot_route(
    task_id: str,
    shot_id: str,
    scope: HistoryScope = "current",
) -> Response:
    """P7.2：读取已归档的目标测试窗口截图（清理测试副本后仍可回看）。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    shot = store.get_task_screenshot(task_id, shot_id, workspace=workspace)
    if shot is None:
        raise HTTPException(status_code=404, detail="未找到该截图证据")
    archived_path = shot.get("archived_path") or ""
    if shot.get("status") != "archived" or not archived_path:
        raise HTTPException(status_code=409, detail=f"截图不可用（状态：{shot.get('status')}，需补采）")
    file_path = Path(archived_path)
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail="归档截图文件已丢失，需补采")
    return Response(content=file_path.read_bytes(), media_type="image/png")


class DevTaskNotesRequest(BaseModel):
    decisions: list[str] | None = None
    contracts: list[str] | None = None
    pitfalls: list[str] | None = None
    replace: bool = False


class DevTaskMilestonesRequest(BaseModel):
    milestones: list[dict] = Field(default_factory=list)


class DevTaskSyncRequest(BaseModel):
    delivery_mode: Literal["worktree", "branch"] = "worktree"
    branch_name: str = ""
    commit_message: str = ""


@router.get("/dev-tasks/{task_id}/notes")
def get_dev_task_notes_route(task_id: str, scope: HistoryScope = "current") -> dict:
    """Phase 12.1：读取开发任务的结构化笔记。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    task = store.get_dev_task(task_id, workspace=workspace)
    if task is None:
        raise HTTPException(status_code=404, detail="当前工作区下没有该开发任务")
    return {"task_id": task_id, "notes": store.get_dev_task_notes(task_id)}


@router.put("/dev-tasks/{task_id}/notes")
def update_dev_task_notes_route(
    task_id: str,
    body: DevTaskNotesRequest,
    scope: HistoryScope = "current",
) -> dict:
    """Phase 12.1：更新开发任务的结构化笔记（设计决策、接口约定、踩坑记录）。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    task = store.get_dev_task(task_id, workspace=workspace)
    if task is None:
        raise HTTPException(status_code=404, detail="当前工作区下没有该开发任务")
    notes = store.update_dev_task_notes(
        task_id,
        decisions=body.decisions,
        contracts=body.contracts,
        pitfalls=body.pitfalls,
        replace=body.replace,
    )
    return {"task_id": task_id, "notes": notes}


@router.get("/dev-tasks/{task_id}/milestones")
def list_dev_task_milestones_route(task_id: str, scope: HistoryScope = "current") -> dict:
    """Phase 12.1：读取开发任务的里程碑列表。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    task = store.get_dev_task(task_id, workspace=workspace)
    if task is None:
        raise HTTPException(status_code=404, detail="当前工作区下没有该开发任务")
    return {"task_id": task_id, "items": store.list_dev_task_milestones(task_id)}


@router.put("/dev-tasks/{task_id}/milestones")
def upsert_dev_task_milestones_route(
    task_id: str,
    body: DevTaskMilestonesRequest,
    scope: HistoryScope = "current",
) -> dict:
    """Phase 12.1：新增或更新开发任务的里程碑状态与范围。"""
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    task = store.get_dev_task(task_id, workspace=workspace)
    if task is None:
        raise HTTPException(status_code=404, detail="当前工作区下没有该开发任务")
    try:
        items = store.upsert_dev_task_milestones(task_id, body.milestones)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"task_id": task_id, "items": items}


@router.post("/dev-tasks/{task_id}/sync")
def sync_dev_task_route(
    task_id: str,
    body: DevTaskSyncRequest | None = None,
    scope: HistoryScope = "current",
) -> dict:
    """P7.3 / P7.4 / Phase 12.2：执行同步前统一核对，支持写回工作树或新建功能分支本地提交。"""
    from agent.task_delivery import deliver_task_on_branch, sync_task_to_source
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    task = store.get_dev_task(task_id, workspace=workspace)
    if task is None:
        raise HTTPException(status_code=404, detail="当前工作区下没有该开发任务")
    if body is not None and body.delivery_mode == "branch":
        return deliver_task_on_branch(
            store,
            task_id=task_id,
            workspace=task["workspace"],
            branch_name=body.branch_name,
            commit_message=body.commit_message,
            user_confirmed_sync=True,
        )
    return sync_task_to_source(store, task_id=task_id, workspace=task["workspace"], user_confirmed_sync=True)


@router.post("/dev-tasks/{task_id}/sync/recover")
def recover_dev_task_sync_route(task_id: str, scope: HistoryScope = "current") -> dict:
    """P7.4：恢复中断的同步批次（已写完未补记则补记，否则安全回滚并保留外部改动）。"""
    from agent.task_delivery import recover_sync_batches
    from runtime import server as server_mod

    workspace = _history_workspace(scope)
    store = server_mod.app.state.runtime_store
    task = store.get_dev_task(task_id, workspace=workspace)
    if task is None:
        raise HTTPException(status_code=404, detail="当前工作区下没有该开发任务")
    return {"items": recover_sync_batches(store, workspace=task["workspace"], task_id=task_id)}

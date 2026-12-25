"""定时任务管理路由：/tasks 与 /jobs。"""

from __future__ import annotations

from typing import Literal

from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .scheduler import confirm_missed_job, list_jobs, list_missed_jobs, trigger_task
from .tasks import ScheduledTask, all_tasks

router = APIRouter()


class ScheduledTaskRequest(BaseModel):
    """POST /tasks 与 PUT /tasks/{name} 的请求体。"""

    name: str
    cron: str = Field(..., description="cron 表达式，如 '0 9 * * *'")
    instruction: str
    allow_write: bool = False
    allow_external_read: bool = False
    enabled: bool = True


@router.get("/tasks")
def list_scheduled_tasks() -> list[dict]:
    """列出持久化的定时任务表。"""
    return [
        {
            "name": t.name,
            "cron": t.cron,
            "instruction": t.instruction,
            "allow_write": t.allow_write,
            "allow_external_read": t.allow_external_read,
            "enabled": t.enabled,
        }
        for t in all_tasks()
    ]


@router.get("/jobs")
def jobs() -> list[dict]:
    """列出调度器已注册的 job 和下次运行时间。"""
    return list_jobs()


class MissedJobConfirmRequest(BaseModel):
    """POST /jobs/missed/{missed_id}/confirm 的请求体。"""

    action: Literal["replay", "dismiss"] = "replay"


@router.get("/jobs/missed")
def missed_jobs() -> list[dict[str, str]]:
    """列出最近记录的错过定时触发（只读，不自动补跑）。"""
    return list_missed_jobs()


@router.post("/jobs/missed/{missed_id}/confirm")
def confirm_missed(
    missed_id: str,
    req: MissedJobConfirmRequest,
    request: Request,
) -> dict[str, str]:
    """人工确认错过触发的处理策略：补跑一次（replay）或忽略（dismiss）。"""
    from runtime import server as server_mod

    if not server_mod.desktop_schedule_authorized(request.app):
        raise HTTPException(status_code=403, detail="桌面托管服务未启用定时任务管理")
    try:
        return confirm_missed_job(missed_id, action=req.action)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/tasks")
def create_task(req: ScheduledTaskRequest, request: Request) -> dict:
    """动态添加一个定时任务。"""
    from runtime import server as server_mod

    if not server_mod.desktop_schedule_authorized(request.app):
        raise HTTPException(status_code=403, detail="桌面托管服务未启用定时任务管理")
    try:
        CronTrigger.from_crontab(req.cron, timezone=server_mod.RUNTIME.timezone)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"无效的 cron 表达式：{exc}") from exc

    task = ScheduledTask(
        name=req.name,
        cron=req.cron,
        instruction=req.instruction,
        allow_write=req.allow_write,
        allow_external_read=req.allow_external_read,
        enabled=req.enabled,
    )
    server_mod.add_task(task)

    if server_mod.RUNTIME.scheduler_enabled:
        server_mod.start_scheduler()
    return {"created": task.name, "cron": task.cron, "enabled": task.enabled}


@router.put("/tasks/{name}")
def update_task(name: str, req: ScheduledTaskRequest, request: Request) -> dict:
    """修改一个已有定时任务（支持更新 cron、指令、权限、启停或重命名）。"""
    from runtime import server as server_mod

    if not server_mod.desktop_schedule_authorized(request.app):
        raise HTTPException(status_code=403, detail="桌面托管服务未启用定时任务管理")
    if not any(t.name == name for t in all_tasks()):
        raise HTTPException(status_code=404, detail=f"未找到定时任务：{name}")
    try:
        CronTrigger.from_crontab(req.cron, timezone=server_mod.RUNTIME.timezone)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"无效的 cron 表达式：{exc}") from exc

    updated = ScheduledTask(
        name=req.name,
        cron=req.cron,
        instruction=req.instruction,
        allow_write=req.allow_write,
        allow_external_read=req.allow_external_read,
        enabled=req.enabled,
    )
    if req.name != name:
        server_mod.remove_task(name)
    server_mod.add_task(updated)
    if server_mod.RUNTIME.scheduler_enabled:
        server_mod.start_scheduler()
    return {"updated": updated.name, "cron": updated.cron, "enabled": updated.enabled}


@router.post("/tasks/{name}/run")
def run_task_now(name: str, request: Request) -> dict[str, str]:
    """手动立即触发一次指定定时任务。"""
    from runtime import server as server_mod

    from agent.workspace import current_workspace

    if not server_mod.desktop_schedule_authorized(request.app):
        raise HTTPException(status_code=403, detail="桌面托管服务未启用定时任务管理")
    try:
        workspace = str(current_workspace(server_mod.DATA_DIR))
        return trigger_task(name, workspace=workspace)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.delete("/tasks/{name}")
def delete_task(name: str, request: Request) -> dict:
    """删除一个定时任务。"""
    from runtime import server as server_mod

    if not server_mod.desktop_schedule_authorized(request.app):
        raise HTTPException(status_code=403, detail="桌面托管服务未启用定时任务管理")
    removed = server_mod.remove_task(name)
    if server_mod.RUNTIME.scheduler_enabled:
        server_mod.start_scheduler()
    return {"removed": name, "ok": removed}

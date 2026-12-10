"""定时任务管理路由：/tasks 与 /jobs。"""

from __future__ import annotations

from typing import Literal

from apscheduler.triggers.cron import CronTrigger
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from .scheduler import confirm_missed_job, list_jobs, list_missed_jobs
from .tasks import ScheduledTask, all_tasks

router = APIRouter()


class ScheduledTaskRequest(BaseModel):
    """POST /tasks 的请求体：新增一个定时任务。"""

    name: str
    cron: str = Field(..., description="cron 表达式，如 '0 9 * * *'")
    instruction: str
    allow_write: bool = False


@router.get("/tasks")
def list_scheduled_tasks() -> list[dict]:
    """列出持久化的定时任务表。"""
    return [
        {
            "name": t.name,
            "cron": t.cron,
            "instruction": t.instruction,
            "allow_write": t.allow_write,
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
    )
    server_mod.add_task(task)

    if server_mod.RUNTIME.scheduler_enabled:
        server_mod.start_scheduler()
    return {"created": task.name, "cron": task.cron}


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

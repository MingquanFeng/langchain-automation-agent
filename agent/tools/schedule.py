"""
定时任务管理工具。

复用 runtime/tasks.py（SQLite 持久化任务表）与 runtime/scheduler.py（APScheduler），
让阿序能在对话中查询、创建、修改、删除和手动触发定时任务。

权限边界：
- list_scheduled_tasks：只读（read_only），始终放行。
- save_scheduled_task / delete_scheduled_task / run_scheduled_task：
  高风险配置变更（capability_config），加入 ALWAYS_PER_CALL_APPROVAL_TOOLS：
  - allow_all（完全允许）：直接执行，无需审批；
  - standard / strict：强制逐次审批，不开放会话级同类放行；
  - readonly：拒绝执行。
"""

from __future__ import annotations

import json
import os

from apscheduler.triggers.cron import CronTrigger
from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from ..config import RUNTIME
from ..context import AgentContext


def _schedule_mutation_error() -> str | None:
    """检查当前进程是否允许修改或触发定时任务（与 runtime.server 策略一致）。"""
    if os.getenv("AUTOMATION_AGENT_TEST_MODE") == "1" or os.getenv("AXU_DISABLE_SCHEDULER") == "1":
        return "当前环境处于测试模式或已禁用定时调度，不允许修改或触发定时任务。"
    return None


@tool(parse_docstring=True)
def list_scheduled_tasks() -> str:
    """查看阿序当前已配置的全部定时任务、启用状态及调度器下次运行时间。"""
    from runtime.scheduler import list_jobs
    from runtime.tasks import all_tasks

    jobs_by_id = {job["id"]: job.get("next_run") for job in list_jobs()}
    items = [
        {
            "name": task.name,
            "cron": task.cron,
            "instruction": task.instruction,
            "allow_write": task.allow_write,
            "enabled": task.enabled,
            "next_run": jobs_by_id.get(task.name),
        }
        for task in all_tasks()
    ]
    return json.dumps(
        {
            "timezone": RUNTIME.timezone,
            "scheduler_enabled": bool(RUNTIME.scheduler_enabled),
            "tasks": items,
        },
        ensure_ascii=False,
        indent=2,
    )


@tool(parse_docstring=True)
def save_scheduled_task(
    name: str,
    cron: str,
    instruction: str,
    allow_write: bool = False,
    enabled: bool = True,
    old_name: str = "",
) -> str:
    """新建、修改、重命名或启停阿序的定时任务，并立即同步到调度器。

    修改已有任务（如改时间、改指令、暂停/启用）也直接调用本工具并传入原任务名即可；
    不存在 update_scheduled_task 工具。
    注意：allow_write 默认为 False（只读执行）。只有任务指令确实需要调用 notify 推送通知
    或写入工作区文件时，才应设为 True。

    Args:
        name: 任务名称（人类可读，同时作为唯一 ID）。
        cron: 标准 5 段 cron 表达式（分 时 日 月 周），如 "0 9 * * *" 表示每天 9:00。
        instruction: 到点时交给阿序执行的自然语言指令。
        allow_write: 是否允许该任务执行写操作或 notify 推送通知，默认 False。
        enabled: 是否启用该任务，默认 True。设为 False 可暂停任务而不删除。
        old_name: 重命名已有任务时填写原任务名；新建或原地修改时留空。
    """
    err = _schedule_mutation_error()
    if err:
        return err

    clean_name = str(name or "").strip()
    clean_cron = str(cron or "").strip()
    clean_instruction = str(instruction or "").strip()
    clean_old_name = str(old_name or "").strip()

    if not clean_name:
        return "保存定时任务失败：任务名称不能为空。"
    if not clean_instruction:
        return "保存定时任务失败：任务指令不能为空。"
    try:
        CronTrigger.from_crontab(clean_cron, timezone=RUNTIME.timezone)
    except (TypeError, ValueError) as exc:
        return f"保存定时任务失败：无效的 5 段 cron 表达式（{clean_cron}）：{exc}"

    from runtime.scheduler import start_scheduler
    from runtime.tasks import ScheduledTask, add_task, all_tasks, remove_task

    if clean_old_name and clean_old_name != clean_name:
        if not any(t.name == clean_old_name for t in all_tasks()):
            return f"保存定时任务失败：未找到待重命名的原任务「{clean_old_name}」。"
        remove_task(clean_old_name)

    task = ScheduledTask(
        name=clean_name,
        cron=clean_cron,
        instruction=clean_instruction,
        allow_write=bool(allow_write),
        enabled=bool(enabled),
    )
    add_task(task)
    if RUNTIME.scheduler_enabled:
        start_scheduler()

    return json.dumps(
        {
            "saved": task.name,
            "cron": task.cron,
            "timezone": RUNTIME.timezone,
            "allow_write": task.allow_write,
            "enabled": task.enabled,
            "synced": bool(RUNTIME.scheduler_enabled),
        },
        ensure_ascii=False,
    )


@tool(parse_docstring=True)
def delete_scheduled_task(name: str) -> str:
    """删除一个已配置的定时任务，并立即从调度器中移除。

    Args:
        name: 要删除的定时任务名称。
    """
    err = _schedule_mutation_error()
    if err:
        return err

    clean_name = str(name or "").strip()
    if not clean_name:
        return "删除定时任务失败：任务名称不能为空。"

    from runtime.scheduler import start_scheduler
    from runtime.tasks import remove_task

    removed = remove_task(clean_name)
    if RUNTIME.scheduler_enabled:
        start_scheduler()
    if not removed:
        return f"未找到名为「{clean_name}」的定时任务，无需删除。"
    return f"已删除定时任务「{clean_name}」，调度器已同步更新。"


@tool(parse_docstring=True)
def run_scheduled_task(
    name: str,
    runtime: ToolRuntime[AgentContext, dict],
) -> str:
    """手动立即触发一次指定定时任务（在后台独立会话中异步执行）。

    Args:
        name: 要立即执行的定时任务名称。
    """
    err = _schedule_mutation_error()
    if err:
        return err

    clean_name = str(name or "").strip()
    if not clean_name:
        return "触发定时任务失败：任务名称不能为空。"

    from runtime.scheduler import trigger_task

    workspace = None
    ctx = getattr(runtime, "context", None)
    if ctx is not None and getattr(ctx, "workspace", None):
        workspace = str(ctx.workspace)

    try:
        result = trigger_task(clean_name, workspace=workspace)
    except KeyError as exc:
        return f"触发定时任务失败：{exc}"
    return json.dumps(result, ensure_ascii=False)


SCHEDULE_TOOLS = [
    list_scheduled_tasks,
    save_scheduled_task,
    delete_scheduled_task,
    run_scheduled_task,
]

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
            "allow_external_read": task.allow_external_read,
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
    allow_external_read: bool = False,
    enabled: bool = True,
    old_name: str = "",
) -> str:
    """新建或覆盖阿序的定时任务，并立即同步到调度器。

    修改已有任务的部分字段（如只改时间或暂停）推荐优先使用 update_scheduled_task。
    注意：allow_write 与 allow_external_read 默认为 False。只有任务确实需要写入/推送通知
    或需要联网抓取网页/搜索时，才应分别设为 True。

    Args:
        name: 任务名称（人类可读，同时作为唯一 ID）。
        cron: 标准 5 段 cron 表达式（分 时 日 月 周），如 "0 9 * * *" 表示每天 9:00。
        instruction: 到点时交给阿序执行的自然语言指令。
        allow_write: 是否允许该任务执行写操作或 notify 推送通知，默认 False。
        allow_external_read: 是否允许该任务调用联网只读工具（fetch_web_page / web_search），默认 False。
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
        allow_external_read=bool(allow_external_read),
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
            "allow_external_read": task.allow_external_read,
            "enabled": task.enabled,
            "synced": bool(RUNTIME.scheduler_enabled),
        },
        ensure_ascii=False,
    )


@tool(parse_docstring=True)
def update_scheduled_task(
    name: str,
    cron: str = "",
    instruction: str = "",
    allow_write: bool | None = None,
    allow_external_read: bool | None = None,
    enabled: bool | None = None,
    new_name: str = "",
) -> str:
    """修改一个已存在的定时任务（原地更新，无需先删后建；未传入的字段保持原值）。

    Args:
        name: 原定时任务名称。
        cron: 新的标准 5 段 cron 表达式；留空表示不修改。
        instruction: 新的任务指令；留空表示不修改。
        allow_write: 是否允许写操作或 notify 推送；不传表示保持原值。
        allow_external_read: 是否允许联网抓取网页或搜索；不传表示保持原值。
        enabled: 是否启用；不传表示保持原值。
        new_name: 如需重命名请填新名称；留空表示不改名。
    """
    err = _schedule_mutation_error()
    if err:
        return err

    clean_name = str(name or "").strip()
    if not clean_name:
        return "修改定时任务失败：原任务名称不能为空。"

    from runtime.scheduler import start_scheduler
    from runtime.tasks import ScheduledTask, add_task, all_tasks, remove_task

    existing = next((t for t in all_tasks() if t.name == clean_name), None)
    if existing is None:
        return f"修改定时任务失败：未找到名为「{clean_name}」的任务。"

    next_name = str(new_name or "").strip() or existing.name
    next_cron = str(cron or "").strip() or existing.cron
    next_instruction = str(instruction or "").strip() or existing.instruction
    next_allow_write = existing.allow_write if allow_write is None else bool(allow_write)
    next_allow_external_read = existing.allow_external_read if allow_external_read is None else bool(allow_external_read)
    next_enabled = existing.enabled if enabled is None else bool(enabled)

    try:
        CronTrigger.from_crontab(next_cron, timezone=RUNTIME.timezone)
    except (TypeError, ValueError) as exc:
        return f"修改定时任务失败：无效的 5 段 cron 表达式（{next_cron}）：{exc}"

    if next_name != existing.name:
        remove_task(existing.name)

    updated = ScheduledTask(
        name=next_name,
        cron=next_cron,
        instruction=next_instruction,
        allow_write=next_allow_write,
        allow_external_read=next_allow_external_read,
        enabled=next_enabled,
    )
    add_task(updated)
    if RUNTIME.scheduler_enabled:
        start_scheduler()

    return json.dumps(
        {
            "updated": updated.name,
            "cron": updated.cron,
            "timezone": RUNTIME.timezone,
            "allow_write": updated.allow_write,
            "allow_external_read": updated.allow_external_read,
            "enabled": updated.enabled,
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
    update_scheduled_task,
    delete_scheduled_task,
    run_scheduled_task,
]

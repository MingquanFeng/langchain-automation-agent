
"""
APScheduler 调度器。

LangGraph 1.x 本地没有内置 cron（实测 langgraph_sdk 也未导出 cron），
所以定时触发由 APScheduler 负责。

对应课件：
课件未覆盖定时任务，需要自行实现。

主要职责：
1. 把 cron 表达式注册成后台定时任务。
2. 到点后调用 runner.run_task() 执行 Agent 任务。
3. 提供 job 列表查询和调度器启停接口。

注意：
LangGraph 1.x 本地没有内置 cron（实测 langgraph_sdk 也未导出 cron），
cron 是 LangGraph Platform（云端）才有的能力。
本地想定时触发只能自己接调度器，这里选的是 APScheduler。
"""

from __future__ import annotations

# logging：标准库的日志模块。
from collections import deque
from contextlib import contextmanager
import logging
import os
from pathlib import Path
import threading
from typing import Iterator, Literal
import uuid

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

from apscheduler.events import EVENT_JOB_MISSED
# BackgroundScheduler：APScheduler 的后台调度器。
# 线程池在后台跑任务，不阻塞主线程（HTTP 服务还能正常响应）。
from apscheduler.schedulers.background import BackgroundScheduler

# CronTrigger：按 cron 表达式触发。
from apscheduler.triggers.cron import CronTrigger

# RUNTIME：应用运行配置，这里取调度器时区。
from agent.config import RUNTIME

# run_task：统一的 Agent 调用入口，见 runner.py。
from .runner import run_task

# ScheduledTask / all_tasks：定时任务的数据结构和任务表。
from .tasks import ScheduledTask, all_tasks

# 模块级 logger，名字会自动带上 "runtime.scheduler"。
from .redaction import redact_sensitive_text

logger = logging.getLogger(__name__)

# 进程内唯一的调度器实例。
# None 表示当前没有启动。
_scheduler: BackgroundScheduler | None = None
_scheduler_lock_fd: int | None = None
_MISSED_JOBS: deque[dict[str, str]] = deque(maxlen=50)


def _scheduler_lock_dir() -> Path:
    from agent import config as config_mod

    base = config_mod.APP_HOME if config_mod.APP_HOME is not None else (config_mod.ROOT / "data")
    base.mkdir(parents=True, exist_ok=True)
    return base


def _try_flock_nb(fd: int) -> bool:
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
    return True


def _release_flock(fd: int) -> None:
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass


def _acquire_scheduler_lock() -> None:
    """获取跨进程调度器文件锁，防止多进程重复启动独立调度器。"""
    global _scheduler_lock_fd
    if _scheduler_lock_fd is not None:
        return
    lock_path = _scheduler_lock_dir() / "scheduler.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    if not _try_flock_nb(fd):
        os.close(fd)
        raise RuntimeError(f"调度器跨进程锁已被占用：{lock_path}")
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode("ascii"))
    _scheduler_lock_fd = fd


def _release_scheduler_lock() -> None:
    global _scheduler_lock_fd
    if _scheduler_lock_fd is None:
        return
    fd = _scheduler_lock_fd
    _scheduler_lock_fd = None
    _release_flock(fd)
    try:
        os.close(fd)
    except OSError:
        pass


@contextmanager
def _task_execution_lock(task_name: str) -> Iterator[bool]:
    """为单个定时任务加跨进程非阻塞文件锁，防止多实例并发重放。"""
    safe_name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in task_name)[:80] or "job"
    lock_dir = _scheduler_lock_dir() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"job-{safe_name}.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    if not _try_flock_nb(fd):
        os.close(fd)
        yield False
        return
    try:
        yield True
    finally:
        _release_flock(fd)
        try:
            os.close(fd)
        except OSError:
            pass


def _on_scheduler_event(event) -> None:
    """记录错过的定时触发，不自动补跑；等待人工确认补跑或忽略。"""
    if event.code == EVENT_JOB_MISSED:
        record = {
            "missed_id": uuid.uuid4().hex[:10],
            "id": str(getattr(event, "job_id", "")),
            "scheduled_run_time": str(getattr(event, "scheduled_run_time", "")),
            "status": "pending",
        }
        _MISSED_JOBS.append(record)
        logger.warning("定时任务错过触发（已跳过，不自动补跑）：%s @ %s", record["id"], record["scheduled_run_time"])


def list_missed_jobs() -> list[dict[str, str]]:
    """返回最近记录的错过定时触发列表（只读）。"""
    return list(_MISSED_JOBS)


def confirm_missed_job(
    missed_id: str,
    *,
    action: Literal["replay", "dismiss"] = "replay",
) -> dict[str, str]:
    """对错过的定时触发执行人工确认：补跑一次（replay）或忽略（dismiss）。"""
    target = next((item for item in _MISSED_JOBS if item.get("missed_id") == missed_id), None)
    if target is None:
        raise KeyError(f"未找到错过触发记录：{missed_id}")
    if target.get("status") != "pending":
        raise ValueError(f"该错过触发已处理（当前状态：{target.get('status')}）。")
    if action == "dismiss":
        target["status"] = "dismissed"
        return dict(target)

    task = next((t for t in all_tasks() if t.name == target["id"] and t.enabled), None)
    if task is None:
        raise LookupError(f"任务 {target['id']} 不存在或已停用，无法补跑。")
    target["status"] = "replayed"
    threading.Thread(
        target=_execute,
        args=(task,),
        name=f"missed-replay-{task.name}",
        daemon=True,
    ).start()
    return dict(target)


def trigger_task(name: str, *, workspace: str | None = None) -> dict[str, str]:
    """手动触发一次指定定时任务（在后台线程异步执行，不阻塞接口返回）。"""
    task = next((t for t in all_tasks() if t.name == name), None)
    if task is None:
        raise KeyError(f"未找到定时任务：{name}")
    threading.Thread(
        target=_execute,
        args=(task,),
        kwargs={"workspace": workspace},
        name=f"manual-run-{task.name}",
        daemon=True,
    ).start()
    return {"started": task.name, "status": "running"}


# ============================================================
# 1. 定时任务执行入口
# ============================================================

def _execute(task: ScheduledTask, *, workspace: str | None = None) -> None:
    """定时任务执行入口。异常不能让它把调度器带崩。

    为什么这里必须吞掉异常：
    APScheduler 里 job 抛异常只会被记进日志，
    不会自动停掉调度器，但会把这次执行标记为失败。
    更糟的是没有兜底时，异常会沿着调度线程往上抛，
    表现为「某天之后所有定时任务都不再执行」。
    所以整个执行过程包在 try 里，
    失败只记日志，不影响后续任务。

    注意：
    这里用的是 run_task() 而不是流式接口，
    所以定时任务拿不到增量输出，
    只有跑完之后的一条最终结果。
    """
    task_label = redact_sensitive_text(task.name)
    with _task_execution_lock(task.name) as acquired:
        if not acquired:
            logger.warning("定时任务 %s 正在由其他进程执行，跳过本次触发。", task_label)
            return
        logger.info("定时任务开始：%s", task_label)
        try:
            result = run_task(
                instruction=task.instruction,
                task_name=task.name,
                trigger="schedule",
                allow_write=task.allow_write,
                allow_external_read=task.allow_external_read,
                # 每次触发新开独立会话，避免定时任务长期复用同一 thread 导致历史消息与上下文无限膨胀。
                thread_id=f"cron-{task.name}-{uuid.uuid4().hex[:8]}",
                workspace=workspace,
            )
            logger.info("定时任务完成：%s -> %s", task_label, redact_sensitive_text(result["output"][:200]))
        except Exception:
            # logger.exception 会连同堆栈一起打出来，方便定位。
            logger.exception("定时任务失败：%s", task_label)


# ============================================================
# 2. 启动调度器
# ============================================================

def start_scheduler(tasks: list[ScheduledTask] | None = None) -> BackgroundScheduler:
    """启动调度器并同步任务；重复调用复用已有实例。

    参数：
        tasks：
            要注册的任务列表。
            不传则取 tasks.py 里的默认任务表。

    返回：
        启动后的 BackgroundScheduler 实例。

    注意：
    POST /tasks、DELETE /tasks/{name} 后原位更新 job，
    不关闭正在执行任务所属的调度器。运行中的任务仍会执行完，
    同一会话另有任务时由 THREAD_RUNS 拒绝并发写入。

    注意：
    CronTrigger.from_crontab() 用的是标准 5 段 cron
    （分 时 日 月 周），不是 Quartz 的 6 段格式。
    """
    global _scheduler

    # 时区来自 RUNTIME.timezone（环境变量 SCHEDULER_TIMEZONE）。
    #
    # 这里必须显式指定，
    # 否则 APScheduler 会用机器本地时区，
    # 服务器时区一变，cron 的触发时刻就跟着漂。
    scheduler = _scheduler or BackgroundScheduler(timezone=RUNTIME.timezone)
    created = _scheduler is None

    # 删除已经停用或从注册表移除的 job；正在执行的调用不会因此被撤销。
    active_tasks = [task for task in (tasks if tasks is not None else all_tasks()) if task.enabled]
    active_names = {task.name for task in active_tasks}
    for job in scheduler.get_jobs():
        if job.id not in active_names:
            scheduler.remove_job(job.id)

    # tasks 为 None 时取默认任务表，
    # 否则用调用方传进来的列表。
    for task in active_tasks:

        scheduler.add_job(
            # 所有任务共用 _execute 这一个执行函数，
            # 靠 args 区分具体是哪个任务。
            _execute,
            trigger=CronTrigger.from_crontab(task.cron, timezone=RUNTIME.timezone),
            args=[task],

            # job 的 id 就是任务名，方便查日志和 /jobs 接口。
            id=task.name,

            # 已存在同名 id 时替换掉旧的，
            # 避免重复注册同一个任务。
            replace_existing=True,

            # 只容忍正常调度抖动。休眠后超过 30 秒的旧触发跳过，
            # 不在用户离开时补执行；进程退出期间的触发本来也不会保留。
            misfire_grace_time=30,

            # 同一个任务同时最多跑一个实例。
            #
            # 防止上一次的执行还没结束，
            # 下一次又起一个 Agent 跑同一个任务。
            max_instances=1,

            # 错过的多次触发合并成一次。
            # 配合上面的 misfire_grace_time 使用。
            coalesce=True,
        )
        logger.info("已注册定时任务：%s (%s)", task.name, task.cron)

    # 首次创建才获取跨进程锁并启动；更新已运行调度器时保留原有 executor 和在途任务。
    if created:
        _acquire_scheduler_lock()
        try:
            scheduler.add_listener(_on_scheduler_event, EVENT_JOB_MISSED)
            scheduler.start()
        except Exception:
            _release_scheduler_lock()
            raise

    # 保存实例，供 stop_scheduler() 和 list_jobs() 使用。
    _scheduler = scheduler
    logger.info("调度器已同步，时区 %s", RUNTIME.timezone)
    return scheduler


# ============================================================
# 3. 停止调度器
# ============================================================

def stop_scheduler() -> None:
    """
    停止调度器并清空实例引用。

    注意：
    shutdown(wait=False) 表示不等待正在跑的任务结束。
    进程仍在时运行线程可能继续；进程退出会终止它，
    历史中的未完成运行在下次启动时标记为 interrupted。
    """
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        _release_scheduler_lock()
        logger.info("调度器已停止")
    else:
        _release_scheduler_lock()


# ============================================================
# 4. 查询已注册的 job
# ============================================================

def list_jobs() -> list[dict]:
    """
    列出调度器已注册的 job 和下次运行时间。

    返回：
        每个元素含 id 和 next_run 两个字段。
        调度器没启动时返回空列表。

    注意：
    这里查的是「调度器实际注册了什么」，
    和 /tasks 接口查的「任务表里定义了什么」是两个不同的视角。
    两者对不上，说明调度器还没重新启动。
    """
    if _scheduler is None:
        return []
    return [
        {
            "id": job.id,
            # next_run_time 为 None 表示这个 job 没有下次运行计划
            # （比如已经被移除或调度器刚启动还没算出来）。
            "next_run": str(job.next_run_time) if job.next_run_time else None,
        }
        for job in _scheduler.get_jobs()
    ]

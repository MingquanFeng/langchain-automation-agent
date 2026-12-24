"""
Run Manager：run 的生命周期管理。

对应桌面版改造计划的**阶段 4**。

职责单一：**run 的生命周期**。不碰 agent、不碰事件格式。

**run_id 与 thread_id 是两回事**，别混：

| | 含义 | 生命周期 | 生成规则 |
|---|---|---|---|
| `run_id` | 一次执行的标识 | 只在本次执行内有效，结束即注销 | `run-{uuid8}`，每次执行唯一 |
| `thread_id` | 会话标识，记忆的隔离键 | 跨多次执行复用 | 由客户端指定；不指定则一次性 |

一个会话（thread）里可以连续跑多个 run，每个 run 有独立的 run_id 和独立的取消标志，
但共享同一份记忆。这正是桌面 Agent 的常态：用户在同一个对话里连问三件事。

**并发限制：单连接单任务，同一会话跨入口互斥。**
每个连接（owner）同时只允许一个活跃 run。收到 run.start 时若已有活跃 run ——
**拒绝并回一条 `run.error`**（说明「上一轮还在运行」），而不是静默取消旧的。
理由：静默取消会让用户以为自己看到的是新一轮的结果。

同一 thread_id 由进程共享的 ThreadRegistry 保护，覆盖其他连接、同步任务和删除操作。
取消后仍持有会话占用，直到同步工作线程真正退出；不同会话可并发执行。
"""

from __future__ import annotations

# asyncio：起后台任务。
import asyncio

# threading：取消标志要跨线程用。
import threading

# time：记录开始时刻。
import time
from pathlib import Path

# uuid：生成 run_id 与一次性 thread_id。
import uuid
import weakref

# dataclass：RunHandle 的数据结构。
from dataclasses import dataclass, field

# Any：typing 的任意类型标注。
from typing import Any, Callable

# AgentContext：运行时上下文。
from agent.config import RUNTIME
from agent.context import AgentContext, TaskPlanAuthorization

# StreamConsumer：真正地执行体（阶段 3）。
from runtime.consumer import StreamConsumer
from runtime.approvals import ApprovalBroker
from runtime.events import BaseEvent, RunError
from runtime.concurrency import THREAD_RUNS, RunBusyError, ThreadLease


# ============================================================
# 1. RunHandle
# ============================================================

@dataclass
class RunHandle:
    """一次执行的登记。

    字段：
        run_id：这次执行的唯一标识。
        owner：发起方（第一版是 WebSocket 连接的 id）——
            单连接单任务的限制就按它判断。
        thread_id：会话 id，决定共享哪份记忆。
        instruction：原始指令。
        task_name：任务名，出现在通知标题里。
        cancel_event：取消标志。消费器每轮检查它。
        started_at：开始时刻（秒级浮点）。
        task：跑消费器的 asyncio 任务。
    """

    run_id: str
    owner: str
    thread_id: str
    instruction: str
    task_name: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    pause_event: threading.Event = field(default_factory=threading.Event)
    disconnect_event: threading.Event = field(default_factory=threading.Event)
    started_at: float = 0.0
    task: asyncio.Task | None = None
    approval_broker: ApprovalBroker | None = None
    consumer: StreamConsumer | None = None
    lease: ThreadLease | None = None
    ctx: Any = None
    queue: asyncio.Queue | None = None
    loop: asyncio.AbstractEventLoop | None = None
    detached: bool = False
    live_sender: Callable[[dict[str, Any]], Any] | None = None
    # 只有真实工作线程退出后才允许注销；取消 asyncio 等待器不满足这个条件。
    worker_finished: threading.Event = field(default_factory=threading.Event)


# ============================================================
# 2. Run Manager
# ============================================================

class RunManager:
    """管理所有活跃 run 的生命周期。

    线程安全：
    登记、注销会被 WebSocket 端点（事件循环线程）调用，
    也可能被别处（信号处理、测试）调用，所以用锁保护。
    """

    def __init__(self) -> None:
        # run_id → RunHandle。只放活跃的 run。
        self._runs: dict[str, RunHandle] = {}

        # 保护 _runs。
        self._lock = threading.Lock()
        # 已结束的 run 也可能还有等待入队的事件。弱引用不延长消费者生命周期，
        # 但连接断开时仍能关闭这些残留投递；仅靠 active() 会漏掉它们。
        self._consumers: dict[str, weakref.WeakSet[StreamConsumer]] = {}
        # 交互会话内按 (owner, thread_id, workspace) 隔离的已授权工具集合；断线即清空。
        self._session_approvals: dict[tuple[str, str, str], set[str]] = {}

    # ---------- 启动 ----------

    def start(
        self,
        *,
        owner: str,
        instruction: str,
        task_name: str,
        thread_id: str | None,
        agent: Any,
        queue: "asyncio.Queue",
        loop: asyncio.AbstractEventLoop,
        ctx: AgentContext,
        on_started: Callable[[RunHandle], None] | None = None,
        on_terminal: Callable[[BaseEvent], None] | None = None,
        on_approval: Callable[[str, str, str, str, float], None] | None = None,
        on_tool_event: Callable[[BaseEvent], None] | None = None,
        resume: bool = False,
    ) -> RunHandle:
        """登记并启动一次执行。

        参数：
            owner：发起方标识（第一版是连接 id）。同一 owner 只允许一个活跃 run。
            instruction：给 Agent 的指令。
            task_name：任务名。
            thread_id：会话 id。不指定则生成一次性的（不留痕）。
            agent：编译好的 Agent。
            queue：事件队列。
            loop：事件循环。
            ctx：运行时上下文。
            on_started：可选的运行登记回调，在消费线程启动前调用。
            on_terminal：可选的结束事件回调，用于保存执行结果。
            on_approval：可选的审批结果回调，批准必须先持久化才执行工具。
            on_tool_event：可选的工具状态回调，用于关联已批准调用。

        返回：
            登记好的 RunHandle。

        抛出：
            RunBusyError：同一 owner 或同一 thread_id 已有活跃 run。

        注意：
            任务跑在**工作线程**里（`run_in_executor`）——
            消费器是同步的，不能占住事件循环。
        """
        with self._lock:
            run_id = f"run-{uuid.uuid4().hex[:8]}"
            # 不指定 thread_id 就用一次性的 —— 跟 runner.run_task() 的规则一致。
            resolved_thread_id = thread_id or f"task-{uuid.uuid4().hex[:8]}"
            # Phase 9.2：owner 互斥收窄为“同 owner 同 thread_id 互斥”，允许同一连接跨会话并行；
            # 全局并发上限仍由 MAX_CONCURRENT_RUNS 控制。
            if any(h.owner == owner and h.thread_id == resolved_thread_id for h in self._runs.values()):
                raise RunBusyError("该会话上一轮还在运行")
            lease = THREAD_RUNS.claim(resolved_thread_id)

            handle = RunHandle(
                run_id=run_id,
                owner=owner,
                thread_id=resolved_thread_id,
                instruction=instruction,
                task_name=task_name,
                cancel_event=threading.Event(),
                started_at=time.time(),
                lease=lease,
            )
            self._runs[run_id] = handle

        if on_started is not None:
            try:
                on_started(handle)
            except Exception:
                # 登记失败时不启动任务，也不能在活跃表中留下孤儿 run。
                handle.worker_finished.set()
                self.finish(run_id)
                raise

        consumer = StreamConsumer(
            agent=agent,
            run_id=run_id,
            queue=queue,
            loop=loop,
            cancel_event=handle.cancel_event,
            pause_event=handle.pause_event,
            disconnect_event=handle.disconnect_event,
            on_terminal=on_terminal,
            on_tool_event=on_tool_event,
        )
        workspace_raw = getattr(ctx, "workspace", None)
        workspace_key = str(Path(workspace_raw).expanduser().resolve()) if workspace_raw else ""
        broker = ApprovalBroker(
            run_id=run_id,
            emit=consumer.emit_event,
            cancel_event=handle.cancel_event,
            pause_event=handle.pause_event,
            outcomes=ctx.approval_results,
            modified_args_out=ctx.approval_modified_args,
            on_outcome=on_approval,
            get_scope_version=lambda: ctx.plan_state.snapshot()["scope_version"],
            is_session_allowed=lambda name: (
                False
                if getattr(ctx, "execution_mode", "standard") == "strict"
                or ctx.plan_state.snapshot()["scope_version"] > 0
                else self.is_session_tool_allowed(owner, resolved_thread_id, workspace_key, name)
            ),
            on_session_grant=lambda name: (
                None
                if getattr(ctx, "execution_mode", "standard") == "strict"
                else self.grant_session_tool(owner, resolved_thread_id, workspace_key, name)
            ),
        )
        handle.approval_broker = broker
        handle.consumer = consumer
        handle.ctx = ctx
        handle.queue = queue
        handle.loop = loop
        with self._lock:
            self._consumers.setdefault(owner, weakref.WeakSet()).add(consumer)
        ctx.approval_handler = broker.request
        ctx.cancel_event = handle.cancel_event
        ctx.pause_event = handle.pause_event
        ctx.run_id = run_id
        ctx.thread_id = resolved_thread_id

        timeout_sec = (
            ctx.max_run_duration_seconds
            if ctx.max_run_duration_seconds is not None
            else RUNTIME.max_run_duration_seconds
        )
        deadline_timer: threading.Timer | None = None
        if timeout_sec and timeout_sec > 0:
            def _on_deadline() -> None:
                is_dev_task = bool(getattr(ctx, "dev_task_id", "")) or (
                    getattr(ctx, "plan_authorization", None) is not None
                )
                if is_dev_task:
                    # 开发任务超时改为保存现场并落 paused，避免长耗时进度直接作废。
                    reason = (
                        f"任务执行超过总时限（{timeout_sec} 秒），已中止当前调用并保存进度，"
                        "可接管或重新授权后继续执行。"
                    )
                    ctx.pause_reason = reason
                    auth = getattr(ctx, "plan_authorization", None)
                    if auth is not None and not getattr(auth, "revoked", False):
                        auth.revoke(reason)
                        ctx.write_blocked_reason = reason
                        store = getattr(ctx, "runtime_store", None)
                        if store is not None and hasattr(store, "revoke_plan_authorization"):
                            store.revoke_plan_authorization(
                                auth.authorization_id, status="revoked", reason=reason,
                            )
                    handle.pause_event.set()
                    ctx.abort_active(set_cancel=False)
                    if handle.approval_broker is not None:
                        handle.approval_broker.pause_pending()
                    return
                ctx.abort_reason = f"任务执行超过总时限（{timeout_sec} 秒），已强制中止。"
                ctx.abort_active()
                if handle.approval_broker is not None:
                    handle.approval_broker.cancel_pending()

            deadline_timer = threading.Timer(float(timeout_sec), _on_deadline)
            deadline_timer.daemon = True
            deadline_timer.start()

        # executor 执行同步消费器；仅工作线程的 finally 能释放会话。
        # 消费器结束时自己会发结束事件（run.end / run.cancelled / run.error），
        # 这里的任务只是等它跑完。
        def work() -> None:
            try:
                consumer.run(instruction, ctx, resolved_thread_id, resume=resume)
            finally:
                if deadline_timer is not None:
                    deadline_timer.cancel()
                handle.worker_finished.set()
                self.finish(run_id)

        async def wait_for_worker(worker) -> None:
            # 外层 task 的取消不能取消 executor future，更不能提前释放会话占用。
            await asyncio.shield(worker)

        try:
            worker = loop.run_in_executor(None, work)
        except Exception as exc:
            # on_started 已登记为 running；若连工作线程都无法启动，必须立即
            # 落一个 failed 终态，不能等下一次服务启动再被动修复成 interrupted。
            if on_terminal is not None:
                try:
                    on_terminal(RunError(
                        run_id=run_id,
                        message=f"执行工作线程启动失败：{type(exc).__name__}: {exc}",
                        recoverable=False,
                    ))
                except Exception:
                    # 调用方仍要收到原始启动异常；终态持久化失败交给其日志处理。
                    pass
            handle.worker_finished.set()
            self.finish(run_id)
            raise
        task = loop.create_task(wait_for_worker(worker))
        handle.task = task
        task.add_done_callback(
            lambda done: self.cancel(run_id, disconnect=True) if done.cancelled() else None
        )

        return handle

    # ---------- 查询 ----------

    def get(self, run_id: str) -> RunHandle | None:
        """按 run_id 查活跃的 run。查不到返回 None。"""
        with self._lock:
            return self._runs.get(run_id)

    def active(self) -> list[RunHandle]:
        """列出所有活跃的 run。"""
        with self._lock:
            return list(self._runs.values())

    def active_for(self, owner: str) -> list[RunHandle]:
        """列出某个 owner 的活跃 run。"""
        with self._lock:
            return [h for h in self._runs.values() if h.owner == owner]

    def detached_runs(self) -> list[RunHandle]:
        """列出已与原 WebSocket 断开、仍在本地后台执行的 run。"""
        with self._lock:
            return [
                h for h in self._runs.values()
                if h.detached and not h.worker_finished.is_set()
            ]

    @staticmethod
    def _is_background_eligible(handle: RunHandle) -> bool:
        """已批准且未撤销的开发计划任务支持断连后继续在后台运行。"""
        if handle.ctx is None:
            return False
        auth = getattr(handle.ctx, "plan_authorization", None)
        return auth is not None and not getattr(auth, "revoked", False)

    def attach(
        self,
        run_id: str,
        owner: str,
        *,
        live_sender: Callable[[dict[str, Any]], Any] | None = None,
    ) -> RunHandle | None:
        """重连后接管已断连但仍在后台运行的 run（或重新绑定当前连接 sender）。"""
        with self._lock:
            handle = self._runs.get(run_id)
            if handle is None or handle.worker_finished.is_set():
                return None
            if not handle.detached and handle.owner != owner:
                return None
            if any(h.owner == owner and h.thread_id == handle.thread_id and h.run_id != run_id for h in self._runs.values()):
                return None
            handle.owner = owner
            handle.detached = False
            handle.live_sender = live_sender
            return handle

    # ---------- 取消与注销 ----------

    def cancel(self, run_id: str, *, disconnect: bool = False) -> bool:
        """请求取消一次执行。

        返回：
            True 表示命中了活跃的 run；False 表示没有这个 run 或它已经结束了。

        注意：
            这是**协作式取消** —— 流循环和每次模型 / 工具尝试前后都会检查。
            正在跑的同步调用等待返回或自身超时，已经发生的副作用不会回滚。
            取消信号最终体现为一条 `run.cancelled` 事件。
            disconnect=True 表示客户端已断开，同时清理队列投递与背压等待。
        """
        handle = self.get(run_id)
        if handle is None:
            return False
        if disconnect:
            handle.disconnect_event.set()
        handle.cancel_event.set()
        if handle.ctx is not None:
            auth = getattr(handle.ctx, "plan_authorization", None)
            if auth is not None and not getattr(auth, "revoked", False):
                reason = "连接断开，开发计划授权已失效。" if disconnect else "用户取消任务，开发计划授权已失效。"
                auth.revoke(reason)
                handle.ctx.write_blocked_reason = reason
                store = getattr(handle.ctx, "runtime_store", None)
                if store is not None and hasattr(store, "revoke_plan_authorization"):
                    store.revoke_plan_authorization(
                        auth.authorization_id, status="cancelled", reason=reason,
                    )
            handle.ctx.abort_active()
        if disconnect and handle.consumer is not None:
            handle.consumer.close()
        if handle.approval_broker is not None:
            handle.approval_broker.cancel_pending()
        return True

    def pause(self, run_id: str) -> bool:
        """请求在安全边界暂停一次执行：等待当前调用完成，不再发起新调用。"""
        handle = self.get(run_id)
        if handle is None:
            return False
        if handle.ctx is not None:
            auth = getattr(handle.ctx, "plan_authorization", None)
            if auth is not None and not getattr(auth, "revoked", False):
                reason = "任务已暂停，开发计划授权已失效，继续前须重新确认。"
                auth.revoke(reason)
                handle.ctx.write_blocked_reason = reason
                store = getattr(handle.ctx, "runtime_store", None)
                if store is not None and hasattr(store, "revoke_plan_authorization"):
                    store.revoke_plan_authorization(
                        auth.authorization_id, status="revoked", reason=reason,
                    )
        handle.pause_event.set()
        if handle.approval_broker is not None:
            handle.approval_broker.pause_pending()
        return True

    def is_session_tool_allowed(
        self,
        owner: str,
        thread_id: str,
        workspace: str,
        tool_name: str,
    ) -> bool:
        """查询当前活跃连接、会话与工作区内是否已授予该工具同类放行。"""
        key = (owner, thread_id, workspace)
        with self._lock:
            return tool_name in self._session_approvals.get(key, ())

    def grant_session_tool(
        self,
        owner: str,
        thread_id: str,
        workspace: str,
        tool_name: str,
    ) -> None:
        """在当前活跃连接、会话与工作区内登记该工具的同类放行。"""
        key = (owner, thread_id, workspace)
        with self._lock:
            self._session_approvals.setdefault(key, set()).add(tool_name)

    def respond_approval(
        self,
        run_id: str,
        owner: str,
        call_id: str,
        approved: bool,
        *,
        scope: str = "once",
        modified_args: dict[str, Any] | None = None,
    ) -> bool:
        """仅允许该 run 的所属连接响应仍待处理的授权请求。"""
        handle = self.get(run_id)
        if handle is None or handle.owner != owner or handle.approval_broker is None:
            return False
        return handle.approval_broker.respond(
            call_id, approved, scope=scope, modified_args=modified_args,
        )

    def adjust_plan(
        self,
        run_id: str,
        owner: str,
        *,
        base_version: int,
        action: str,
        step_id: str | None = None,
        content: str | None = None,
        reason: str | None = None,
    ) -> tuple[bool, str]:
        """仅允许当前 run 所属连接在版本匹配时调整未执行计划，并通知前端刷新。"""
        handle = self.get(run_id)
        if handle is None or handle.owner != owner or handle.worker_finished.is_set():
            return False, "当前运行不存在、已结束或不属于当前连接"
        plan_state = getattr(handle.ctx, "plan_state", None)
        if plan_state is None:
            return False, "当前运行不支持执行计划调整"
        payload, error = plan_state.apply_user_adjustment(
            base_version=base_version,
            action=action,
            step_id=step_id,
            content=content,
            reason=reason,
        )
        if error or payload is None:
            return False, error or "计划调整失败"
        if hasattr(handle.ctx, "persist_plan_version"):
            handle.ctx.persist_plan_version(
                actor="user",
                action=action,
                summary=payload.get("summary", ""),
            )
        payload["permission_preview"] = handle.ctx.plan_permission_preview()
        if handle.queue is not None and handle.loop is not None:
            from .events import PlanUpdated

            event = PlanUpdated(run_id=run_id, **payload)
            handle.loop.call_soon_threadsafe(handle.queue.put_nowait, event)
        return True, ""

    def approve_plan(
        self,
        run_id: str,
        owner: str,
        *,
        scope_version: int,
    ) -> tuple[bool, str]:
        """P3.1：批准当前运行的开发计划范围，绑定任务、工作区、路径、命令与脚本摘要、目标和预算。"""
        handle = self.get(run_id)
        if handle is None or handle.owner != owner or handle.worker_finished.is_set():
            return False, "当前运行不存在、已结束或不属于当前连接"
        ctx = handle.ctx
        plan_state = getattr(ctx, "plan_state", None)
        if plan_state is None:
            return False, "当前运行不支持计划授权"
        snap = plan_state.snapshot()
        if snap["scope_version"] <= 0 or not snap["todos"]:
            return False, "当前没有可批准的开发计划"
        if scope_version != snap["scope_version"]:
            return False, f"计划范围已变更为 v{snap['scope_version']}，不能批准旧范围 v{scope_version}。"
        if snap.get("delivery_blocked"):
            return False, snap.get("delivery_block_reason") or "当前计划存在被跳过的必验步骤，须修改需求并重新确认后再批准。"
        existing_auth = getattr(ctx, "plan_authorization", None)
        if (
            existing_auth is not None
            and not getattr(existing_auth, "revoked", False)
            and existing_auth.scope_version == scope_version
        ):
            return False, f"计划范围 v{scope_version} 已处于授权状态，请勿重复批准。"

        preview = ctx.plan_permission_preview()
        task_id = getattr(ctx, "dev_task_id", "") or ""
        if not task_id and hasattr(ctx, "persist_plan_version"):
            task_id = ctx.persist_plan_version(
                actor="user",
                action="approve_plan",
                summary=f"准备批准计划范围 v{scope_version}",
            ) or ""
        if not task_id:
            task_id = f"task-{run_id}"
            ctx.dev_task_id = task_id

        from agent.isolated_copy import cleanup_isolated_workspace_copy, create_isolated_workspace_copy
        from agent.tools.files import SANDBOX
        from agent.workspace import current_workspace

        effective_ws = str(getattr(ctx, "workspace", None) or current_workspace(SANDBOX))
        auth = TaskPlanAuthorization.from_plan(
            task_id=task_id,
            workspace=effective_ws,
            plan_version=snap["plan_version"],
            scope_version=snap["scope_version"],
            todos=snap["todos"],
            budget=preview.get("budget") or {},
        )
        isolated_copy = None
        if effective_ws and Path(effective_ws).is_dir():
            try:
                isolated_copy = create_isolated_workspace_copy(
                    effective_ws,
                    task_id=auth.task_id,
                    authorization_id=auth.authorization_id,
                )
            except Exception as exc:
                return False, f"创建隔离工作区副本失败：{exc}"
            # P3.3：无法可靠建立 OS 沙箱隔离时暂停任务并明确说明原因，绝不降级放行。
            runtime_env = getattr(isolated_copy, "runtime_env", None)
            if runtime_env is not None and not runtime_env.sandbox_ready:
                reason = runtime_env.isolation_error or "无法可靠建立 OS 进程沙箱隔离，任务已暂停。"
                cleanup_isolated_workspace_copy(isolated_copy)
                ctx.pause_reason = reason
                handle.pause_event.set()
                if handle.approval_broker is not None:
                    handle.approval_broker.pause_pending()
                return False, reason
        ctx.plan_authorization = auth
        ctx.isolated_copy = isolated_copy
        ctx.write_blocked_reason = ""
        ctx.pause_reason = ""
        plan_state.bind_authorized_scope(scope_version=auth.scope_version)

        store = getattr(ctx, "runtime_store", None)
        if store is not None and hasattr(store, "record_plan_authorization"):
            store.record_plan_authorization(
                authorization_id=auth.authorization_id,
                task_id=auth.task_id,
                run_id=run_id,
                thread_id=handle.thread_id,
                workspace=auth.workspace,
                scope_version=auth.scope_version,
                plan_version=auth.plan_version,
                write_paths=list(auth.write_paths),
                commands=list(auth.allowed_commands),
                acceptance_targets=list(auth.acceptance_targets),
                budget=auth.budget,
                copy_root=isolated_copy.copy_root if isolated_copy is not None else "",
                source_baseline=isolated_copy.baseline_summary() if isolated_copy is not None else {},
                approved_at=auth.approved_at,
            )

        updated_preview = ctx.plan_permission_preview()
        if handle.queue is not None and handle.loop is not None:
            from .events import PlanUpdated

            event = PlanUpdated(
                run_id=run_id,
                plan_version=snap["plan_version"],
                scope_version=snap["scope_version"],
                permission_preview=updated_preview,
                todos=snap["todos"],
                actor="user",
                action="approve_plan",
                summary=f"已批准开发计划范围 v{auth.scope_version}（{auth.authorization_id}）",
                delivery_blocked=bool(snap.get("delivery_blocked")),
                delivery_block_reason=str(snap.get("delivery_block_reason") or ""),
                skipped_required_steps=list(snap.get("skipped_required_steps") or []),
            )
            handle.loop.call_soon_threadsafe(handle.queue.put_nowait, event)
        return True, ""

    def revoke_plan(
        self,
        run_id: str,
        owner: str,
        *,
        reason: str | None = None,
    ) -> tuple[bool, str]:
        """P3.4：撤销当前运行的开发计划授权，禁止后续写入、停止本次进程并记录现场。"""
        handle = self.get(run_id)
        if handle is None or handle.owner != owner or handle.worker_finished.is_set():
            return False, "当前运行不存在、已结束或不属于当前连接"
        ctx = handle.ctx
        auth = getattr(ctx, "plan_authorization", None)
        if auth is None or getattr(auth, "revoked", False):
            return False, "当前没有可撤销的活跃计划授权"

        revoke_reason = (reason or "").strip() or "用户撤销开发计划授权，后续写入已禁止。"
        auth.revoke(revoke_reason)
        ctx.write_blocked_reason = revoke_reason
        ctx.pause_reason = revoke_reason
        # 立即停止本次活跃子进程并唤醒/拒绝挂起审批，保留已完成的副本现场。
        if hasattr(ctx, "abort_active"):
            ctx.abort_active(set_cancel=False)
        handle.pause_event.set()
        if handle.approval_broker is not None:
            handle.approval_broker.pause_pending()

        store = getattr(ctx, "runtime_store", None)
        if store is not None and hasattr(store, "revoke_plan_authorization"):
            store.revoke_plan_authorization(
                auth.authorization_id,
                status="revoked",
                reason=revoke_reason,
            )

        plan_state = getattr(ctx, "plan_state", None)
        snap = plan_state.snapshot() if plan_state is not None else {}
        updated_preview = ctx.plan_permission_preview() if hasattr(ctx, "plan_permission_preview") else None
        if handle.queue is not None and handle.loop is not None and snap:
            from .events import PlanUpdated

            event = PlanUpdated(
                run_id=run_id,
                plan_version=snap.get("plan_version", 0),
                scope_version=snap.get("scope_version", 0),
                permission_preview=updated_preview,
                todos=snap.get("todos") or [],
                actor="user",
                action="revoke_plan",
                summary=f"已撤销开发计划授权（{auth.authorization_id}）：{revoke_reason}",
                delivery_blocked=bool(snap.get("delivery_blocked")),
                delivery_block_reason=str(snap.get("delivery_block_reason") or ""),
                skipped_required_steps=list(snap.get("skipped_required_steps") or []),
            )
            handle.loop.call_soon_threadsafe(handle.queue.put_nowait, event)
        return True, ""

    def disconnect(self, owner: str) -> list[RunHandle]:
        """关闭连接的所有消费者；已授权复杂开发任务断连后转入后台继续运行。"""
        detached_handles: list[RunHandle] = []
        keep_consumer_ids: set[int] = set()
        for handle in self.active_for(owner):
            if self._is_background_eligible(handle):
                with self._lock:
                    handle.detached = True
                    handle.owner = f"bg:{handle.run_id}"
                    handle.live_sender = None
                detached_handles.append(handle)
                if handle.consumer is not None:
                    keep_consumer_ids.add(id(handle.consumer))
            else:
                self.cancel(handle.run_id, disconnect=True)
        with self._lock:
            consumers = list(self._consumers.pop(owner, ()))
            for key in [k for k in self._session_approvals if k[0] == owner]:
                self._session_approvals.pop(key, None)
        for consumer in consumers:
            if id(consumer) not in keep_consumer_ids:
                consumer.close()
        return detached_handles

    def finish(self, run_id: str) -> None:
        """注销已退出的 run；仍执行中的任务不会提前释放会话占用。"""
        with self._lock:
            handle = self._runs.get(run_id)
            if handle is None or not handle.worker_finished.is_set():
                return
            handle = self._runs.pop(run_id, None)
            # 与移除活跃登记处于同一临界区，防止新任务见到半释放状态。
            if handle.lease is not None:
                handle.lease.release()
        if handle.ctx is not None:
            auth = getattr(handle.ctx, "plan_authorization", None)
            if auth is not None and not getattr(auth, "revoked", False):
                auth.revoke("本次运行已结束，开发计划授权自动失效。")
                store = getattr(handle.ctx, "runtime_store", None)
                if store is not None and hasattr(store, "revoke_plan_authorization"):
                    store.revoke_plan_authorization(
                        auth.authorization_id,
                        status="expired",
                        reason="本次运行已结束，开发计划授权自动失效。",
                    )
        if handle.approval_broker is not None:
            handle.approval_broker.cancel_pending()

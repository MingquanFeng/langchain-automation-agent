"""桌面工作台 WebSocket 事件流端点与执行调度。"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from langchain_core.messages import AIMessage, ToolMessage
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from agent.config import MODEL, RUNTIME
from agent.context import AgentContext, PlanState, RepairSession
from agent.tools.risk import TOOL_RISK_LEVELS
from agent.workspace import workspace_scope

from .events import BaseEvent, ExperienceSuggestion, RunError, RunPaused, RunProgress, RunStart, ToolEnd, ToolError, ToolStart
from .report_verification import has_report_verification_request
from .runs import RunBusyError, RunManager
from .storage import ThreadWorkspaceConflict
from .workspaces import resolve_workspace

logger = logging.getLogger(__name__)
router = APIRouter()

DESKTOP_ORIGINS = ("tauri://localhost", "http://tauri.localhost", "https://tauri.localhost")
DESKTOP_WS_PROTOCOL = "automation-agent.v1"
WS_QUEUE_SIZE = 256


class WSCommand(BaseModel):
    """WebSocket 命令使用严格类型，拒绝未声明字段。"""

    model_config = ConfigDict(strict=True, extra="forbid")


class StartCommand(WSCommand):
    type: Literal["run.start"]
    instruction: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50_000)]
    task_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)] | None = None
    thread_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    workspace: Annotated[str, StringConstraints(min_length=1, max_length=4096)] | None = None
    allow_write: bool = False
    execution_mode: Literal["standard", "readonly", "strict", "allow_all"] = "standard"
    repair_source_run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    repair_source_call_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    regenerate_of: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None
    attachments: list[Annotated[str, StringConstraints(min_length=1, max_length=512)]] | None = None


class CancelCommand(WSCommand):
    type: Literal["cancel"]
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None


class PauseCommand(WSCommand):
    type: Literal["pause"]
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)] | None = None


class ResumeCommand(WSCommand):
    """显式续跑暂停或中断记录，不携带旧授权。"""

    type: Literal["run.resume"]
    source_run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    thread_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    workspace: Annotated[str, StringConstraints(min_length=1, max_length=4096)] | None = None
    instruction: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)] | None = None
    takeover: bool = False
    plan_todos: list[dict] | None = None
    plan_version: int | None = None
    scope_version: int | None = None
    reconfirm_requirement: bool = False
    reauthorize_plan: bool = False


class ApprovalCommand(WSCommand):
    type: Literal["approval.respond"]
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    call_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    approved: bool
    scope: Literal["once", "session"] = "once"
    modified_args: dict[str, Any] | None = None


class PlanAdjustCommand(WSCommand):
    type: Literal["plan.adjust"]
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    base_version: int
    action: Literal["skip_step", "edit_step", "terminate_remaining", "reconfirm_requirement"]
    step_id: Annotated[str, StringConstraints(min_length=1, max_length=128)] | None = None
    content: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)] | None = None


class PlanApproveCommand(WSCommand):
    """P3.1：按当前 scope_version 批准一次开发计划。"""

    type: Literal["plan.approve"]
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    scope_version: int


class PlanRevokeCommand(WSCommand):
    """P3.4：撤销当前运行的开发计划授权，禁止后续写入并停止本次进程。"""

    type: Literal["plan.revoke"]
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)] | None = None


class AttachCommand(WSCommand):
    """重连后接管仍在本地后台运行的已授权复杂开发任务。"""

    type: Literal["run.attach"]
    run_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]


class TaskCleanupCommand(WSCommand):
    """P5.4：预算耗尽或任务暂停/结束后清理关联的隔离副本目录。"""

    type: Literal["task.cleanup"]
    task_id: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    workspace: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None


WS_COMMAND_TYPES = {
    "run.start": StartCommand,
    "run.resume": ResumeCommand,
    "cancel": CancelCommand,
    "pause": PauseCommand,
    "approval.respond": ApprovalCommand,
    "plan.adjust": PlanAdjustCommand,
    "plan.approve": PlanApproveCommand,
    "plan.revoke": PlanRevokeCommand,
    "run.attach": AttachCommand,
    "task.cleanup": TaskCleanupCommand,
}


@router.websocket("/ws")
async def websocket_events(websocket: WebSocket) -> None:
    """桌面版的事件流端点；使用单一发送队列避免帧交错。"""
    access = getattr(websocket.app.state, "desktop_access", None)
    if access is not None:
        origin = websocket.headers.get("origin")
        protocols = websocket.scope.get("subprotocols", [])
        bearer_protocols = [
            protocol.removeprefix("bearer.")
            for protocol in protocols
            if protocol.startswith("bearer.")
        ]
        credential = bearer_protocols[0] if len(bearer_protocols) == 1 else ""
        if (
            (origin is not None and origin not in DESKTOP_ORIGINS)
            or DESKTOP_WS_PROTOCOL not in protocols
            or not access.accepts(credential)
        ):
            await websocket.close(code=1008)
            return
    await websocket.accept(subprotocol=DESKTOP_WS_PROTOCOL if access is not None else None)

    manager: RunManager = websocket.app.state.run_manager
    conn_id = uuid.uuid4().hex[:8]
    queue: asyncio.Queue[BaseEvent] = asyncio.Queue(maxsize=WS_QUEUE_SIZE)

    seq_by_run: dict[str, int] = {}
    ws_send_lock = asyncio.Lock()
    ws_alive = [True]

    async def send_to_this_ws(payload: dict) -> None:
        if not ws_alive[0]:
            return
        async with ws_send_lock:
            if not ws_alive[0]:
                return
            await websocket.send_json(payload)

    detached_handles: list = []

    async def pump() -> None:
        from runtime import server as server_mod

        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                if not ws_alive[0] and queue.empty():
                    if not any(not h.worker_finished.is_set() for h in detached_handles):
                        return
                continue
            if event.run_id:
                if event.sequence is None:
                    seq = seq_by_run.get(event.run_id, 0) + 1
                    seq_by_run[event.run_id] = seq
                    event.sequence = seq
                else:
                    seq_by_run[event.run_id] = max(seq_by_run.get(event.run_id, 0), event.sequence)
            payload = event.model_dump()
            if event.run_id and event.sequence is not None and event.type != "model.text":
                try:
                    store = getattr(server_mod.app.state, "runtime_store", None)
                    if store is not None:
                        store.record_run_event(event.run_id, event.sequence, event.type, payload)
                except Exception:
                    logger.debug("事件持久化跳过：%s", event.run_id)
            target_sender = send_to_this_ws
            if event.run_id:
                handle = manager.get(event.run_id)
                if handle is not None:
                    if handle.detached:
                        target_sender = None
                    elif handle.live_sender is not None:
                        target_sender = handle.live_sender
            if target_sender is not None:
                try:
                    await target_sender(payload)
                except Exception:
                    logger.debug("事件实时发送跳过（连接可能已断开）：%s", event.run_id)
            # Phase 9.3：复杂开发任务成功交付后异步生成经验草稿（绝不自动写入长期记忆）。
            if (
                event.type == "run.end"
                and not getattr(event, "delivery_blocked", False)
                and event.run_id
                and target_sender is not None
            ):
                handle = manager.get(event.run_id)
                ctx = getattr(handle, "ctx", None) if handle is not None else None
                if ctx is not None and getattr(ctx, "dev_task_id", ""):
                    from agent.config import has_fast_model_configured

                    if has_fast_model_configured():
                        inst = str(getattr(handle, "instruction", "") or "")
                        out = str(getattr(event, "output", "") or "")
                        tid = str(getattr(handle, "thread_id", "") or "")
                        rid = event.run_id

                        async def _emit_experience_draft(r_id=rid, t_id=tid, i_text=inst, o_text=out):
                            from agent.memory import generate_experience_draft

                            draft = await asyncio.to_thread(generate_experience_draft, i_text, o_text)
                            if draft:
                                await queue.put(ExperienceSuggestion(run_id=r_id, thread_id=t_id, suggestion=draft))

                        asyncio.create_task(_emit_experience_draft())
            if (
                not ws_alive[0]
                and queue.empty()
                and not any(not h.worker_finished.is_set() for h in detached_handles)
            ):
                return

    pump_task = asyncio.create_task(pump())

    try:
        while True:
            frame = await websocket.receive()
            if frame["type"] == "websocket.disconnect":
                raise WebSocketDisconnect(frame["code"])
            raw = frame.get("text")
            if raw is None or len(raw) > 262_144:
                await queue.put(RunError(run_id="", message="命令必须是长度受限的 JSON 文本", recoverable=True))
                continue
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                await queue.put(RunError(run_id="", message="消息不是合法 JSON", recoverable=True))
                continue
            if not isinstance(payload, dict):
                await queue.put(RunError(run_id="", message="消息必须是 JSON 对象", recoverable=True))
                continue
            await _handle_ws_command(
                manager=manager,
                queue=queue,
                conn_id=conn_id,
                payload=payload,
                managed=access is not None,
                live_sender=send_to_this_ws,
            )
    except WebSocketDisconnect:
        logger.info("WebSocket 断开：%s", conn_id)
    finally:
        ws_alive[0] = False
        detached_handles.extend(manager.disconnect(conn_id))
        if not detached_handles:
            pump_task.cancel()


async def _handle_ws_command(
    *,
    manager: RunManager,
    queue: asyncio.Queue,
    conn_id: str,
    payload: dict,
    managed: bool,
    live_sender=None,
) -> None:
    """校验并分发单条 WebSocket 客户端命令。"""
    kind = payload.get("type")
    if kind in {"run.start", "run.resume"}:
        target_tid = payload.get("thread_id")
        if isinstance(target_tid, str) and target_tid:
            if any(h.thread_id == target_tid for h in manager.active_for(conn_id)):
                await queue.put(RunError(run_id="", message="该会话上一轮还在运行", recoverable=True))
                return
    model = WS_COMMAND_TYPES.get(kind) if isinstance(kind, str) else None
    if model is None:
        await queue.put(RunError(run_id="", message="未知命令", recoverable=True))
        return
    try:
        command = model.model_validate(payload)
    except ValidationError as exc:
        fields = sorted({
            error["loc"][0] for error in exc.errors(include_input=False)
            if error["loc"] and error["loc"][0] in model.model_fields
        })
        invalid = "、".join(fields) or "存在未知字段"
        await queue.put(RunError(
            run_id="", message=f"{kind} 命令无效：{invalid}",
            recoverable=kind not in {"run.start", "run.resume"},
        ))
        return

    if isinstance(command, StartCommand):
        if managed and command.allow_write:
            await queue.put(RunError(run_id="", message="桌面模式不支持整轮授权，请逐次审批"))
            return
        await _handle_run_start(manager=manager, queue=queue, conn_id=conn_id, command=command, managed=managed)
    elif isinstance(command, ResumeCommand):
        await _handle_run_resume(manager=manager, queue=queue, conn_id=conn_id, command=command, managed=managed)
    elif isinstance(command, CancelCommand):
        await _handle_ws_cancel(manager=manager, queue=queue, conn_id=conn_id, run_id=command.run_id)
    elif isinstance(command, PauseCommand):
        await _handle_ws_pause(manager=manager, queue=queue, conn_id=conn_id, run_id=command.run_id)
    elif isinstance(command, ApprovalCommand):
        if not manager.respond_approval(
            command.run_id,
            conn_id,
            command.call_id,
            command.approved,
            scope=command.scope,
            modified_args=command.modified_args,
        ):
            await queue.put(RunError(run_id=command.run_id, message="授权请求不存在、已处理、计划范围已变更、参数不合法或不属于当前连接", recoverable=True))
    elif isinstance(command, PlanAdjustCommand):
        ok, message = manager.adjust_plan(
            command.run_id,
            conn_id,
            base_version=command.base_version,
            action=command.action,
            step_id=command.step_id,
            content=command.content,
            reason=command.reason,
        )
        if not ok:
            await queue.put(RunError(run_id=command.run_id, message=message, recoverable=True))
    elif isinstance(command, PlanApproveCommand):
        ok, message = manager.approve_plan(
            command.run_id,
            conn_id,
            scope_version=command.scope_version,
        )
        if not ok:
            await queue.put(RunError(run_id=command.run_id, message=message, recoverable=True))
    elif isinstance(command, PlanRevokeCommand):
        ok, message = manager.revoke_plan(
            command.run_id,
            conn_id,
            reason=command.reason,
        )
        if not ok:
            await queue.put(RunError(run_id=command.run_id, message=message, recoverable=True))
    elif isinstance(command, AttachCommand):
        handle = manager.attach(command.run_id, conn_id, live_sender=live_sender)
        if handle is None:
            await queue.put(RunError(
                run_id=command.run_id,
                message="该任务已结束、不存在或已被其他连接占用。",
                recoverable=True,
            ))
        else:
            await queue.put(RunProgress(
                run_id=handle.run_id,
                note="已重新接管后台运行中的开发任务。",
            ))
    elif isinstance(command, TaskCleanupCommand):
        from runtime import server as server_mod
        from agent.isolated_copy import cleanup_isolated_workspace_copy

        store = server_mod.app.state.runtime_store
        ws = str(resolve_workspace(command.workspace, managed=managed)) if managed or command.workspace else None
        task = store.get_dev_task(command.task_id, workspace=ws)
        if task is None:
            await queue.put(RunError(run_id="", message="未找到可清理的开发任务。", recoverable=True))
        else:
            cleaned = 0
            latest_run_id = task.get("latest_run_id") or ""
            # 清理该任务关联的隔离副本目录（仅限副本，不触碰原工作区）
            with store._connect() as conn:
                rows = conn.execute(
                    "SELECT copy_root FROM plan_authorizations WHERE task_id = ? AND copy_root != ''",
                    (command.task_id,),
                ).fetchall()
            for r in rows:
                copy_path = Path(r["copy_root"])
                if copy_path.is_dir():
                    cleanup_isolated_workspace_copy(copy_path)
                    cleaned += 1
            await queue.put(RunProgress(run_id=latest_run_id, note=f"已清理任务 {command.task_id} 的 {cleaned} 个隔离副本。"))


async def _launch_ws_run(
    *,
    manager: RunManager,
    queue: asyncio.Queue,
    conn_id: str,
    agent,
    store,
    instruction: str,
    task_name: str,
    thread_id: str | None,
    workspace: str | None,
    allow_write: bool,
    execution_mode: Literal["standard", "readonly", "strict", "allow_all"] = "standard",
    repair_session: RepairSession | None = None,
    resume_source_run_id: str | None = None,
    resume: bool = False,
    dev_task_id: str | None = None,
    plan_todos: list[dict] | None = None,
    plan_version: int | None = None,
    scope_version: int | None = None,
    skipped_required_steps: list[dict] | None = None,
    delivery_blocked: bool = False,
    delivery_block_reason: str = "",
    authorized_scope: dict[str, Any] | None = None,
    authorized_scope_version: int = 0,
    reauthorize_plan: bool = False,
    reauthorize_copy_root: str = "",
    reauthorize_source_baseline: dict[str, Any] | None = None,
    attachments: list[str] | None = None,
) -> None:
    """统一组装 WebSocket run 的上下文、审计回调并启动执行。"""
    ctx = AgentContext(
        task_name=task_name,
        trigger="api",
        allow_write=allow_write,
        execution_mode=execution_mode,
        workspace=workspace,
        notify_channel=RUNTIME.notify_channel,
        repair_session=repair_session,
        verify_after_edit=True,
        on_call_record=store.record_run_call,
        runtime_store=store,
        thread_id=thread_id or "",
        dev_task_id=dev_task_id or "",
        attachments=list(attachments or []),
    )
    if plan_todos:
        ctx.plan_state.restore(
            plan_todos,
            version=plan_version or 0,
            scope_version=scope_version,
            skipped_required_steps=skipped_required_steps,
            delivery_blocked=delivery_blocked,
            delivery_block_reason=delivery_block_reason,
            authorized_scope=authorized_scope,
            authorized_scope_version=authorized_scope_version,
        )
    if dev_task_id and hasattr(store, "get_dev_task"):
        saved_task = store.get_dev_task(dev_task_id, workspace=workspace)
        if saved_task is not None:
            limits = dict(saved_task.get("budget_limits") or {})
            if saved_task.get("budget_exhausted"):
                from agent.verification import renew_exhausted_budget_limits

                limits = renew_exhausted_budget_limits(
                    limits,
                    used_model_calls=int(saved_task.get("used_model_calls") or 0),
                    used_tool_calls=int(saved_task.get("used_tool_calls") or 0),
                    used_tokens=saved_task.get("used_tokens"),
                    used_duration_ms=int(saved_task.get("used_duration_ms") or 0),
                )
            ctx.task_baseline_usage = {
                "used_model_calls": saved_task.get("used_model_calls", 0),
                "used_tool_calls": saved_task.get("used_tool_calls", 0),
                "used_tokens": saved_task.get("used_tokens"),
                "used_duration_ms": saved_task.get("used_duration_ms", 0),
                "used_cost_usd": saved_task.get("used_cost_usd"),
                "cost_known": saved_task.get("cost_known", False),
                "budget_limits": limits,
            }
        if hasattr(store, "list_acceptance_checks"):
            for chk in store.list_acceptance_checks(dev_task_id, workspace=workspace):
                ctx.plan_state.record_acceptance_evidence(
                    acceptance_id=chk["acceptance_id"],
                    step_id=chk["step_id"],
                    required=chk["required"],
                    code_digest=chk["code_digest"],
                    cwd=chk["cwd"],
                    argv=chk["argv"],
                    exit_code=chk["exit_code"],
                    status=chk["status"],
                    summary=chk["summary"],
                    checked_at=chk["checked_at"],
                )
    if reauthorize_plan and dev_task_id:
        from agent.context import TaskPlanAuthorization
        from agent.isolated_copy import IsolatedWorkspaceCopy, prepare_isolated_runtime_env
        from agent.workspace import load_workspace_rules

        snap = ctx.plan_state.snapshot()
        preview = ctx.plan_permission_preview()
        reauth_ws = workspace or ((saved_task or {}).get("workspace") if "saved_task" in locals() and saved_task else "") or ""
        auth = TaskPlanAuthorization.from_plan(
            task_id=dev_task_id,
            workspace=reauth_ws,
            plan_version=snap["plan_version"],
            scope_version=snap["scope_version"],
            todos=snap["todos"],
            budget=preview.get("budget") or {},
        )
        copy_obj = None
        if reauthorize_copy_root and Path(reauthorize_copy_root).is_dir():
            baseline = reauthorize_source_baseline or {}
            copy_obj = IsolatedWorkspaceCopy(
                copy_id=f"copy-resume-{uuid.uuid4().hex[:8]}",
                task_id=dev_task_id,
                authorization_id=auth.authorization_id,
                source_workspace=reauth_ws,
                copy_root=reauthorize_copy_root,
                inherited_rules=load_workspace_rules(Path(reauth_ws)) if reauth_ws else load_workspace_rules(Path(".")),
                # baseline_summary() 持久化字段为 file_digests；兼容测试夹具中的 file_hashes。
                copied_files=dict(baseline.get("file_digests") or baseline.get("file_hashes") or {}),
                git_baseline=dict(baseline.get("git_baseline") or {}),
            )
            copy_obj.runtime_env = prepare_isolated_runtime_env(copy_obj)
        ctx.plan_authorization = auth
        ctx.isolated_copy = copy_obj
        ctx.plan_state.bind_authorized_scope(scope_version=auth.scope_version)
    try:
        handle = manager.start(
            owner=conn_id,
            instruction=instruction,
            task_name=task_name,
            thread_id=thread_id,
            agent=agent,
            queue=queue,
            loop=asyncio.get_running_loop(),
            ctx=ctx,
            resume=resume,
            on_started=lambda run: store.start_run(
                run_id=run.run_id,
                thread_id=run.thread_id,
                task_name=run.task_name,
                trigger=ctx.trigger,
                instruction=run.instruction,
                started_at=run.started_at,
                workspace=workspace,
                model_provider=MODEL.provider,
                model_name=MODEL.model,
                repair_source_run_id=repair_session.source_run_id if repair_session else None,
                repair_source_call_id=repair_session.source_call_id if repair_session else None,
                resume_source_run_id=resume_source_run_id,
                dev_task_id=dev_task_id,
            ),
            on_terminal=lambda event: _record_terminal_event(store, event, ctx),
            on_approval=lambda run_id, call_id, name, outcome, decided_at: (
                store.record_approval(
                    run_id,
                    call_id,
                    name,
                    TOOL_RISK_LEVELS[name],
                    outcome,
                    decided_at,
                    basis="manual_approval",
                    scope_version=ctx.plan_state.snapshot()["scope_version"],
                )
            ),
            on_tool_event=lambda event: _record_approved_tool_event(store, event),
        )
    except (RunBusyError, ThreadWorkspaceConflict) as exc:
        await queue.put(RunError(run_id="", message=str(exc)))
        return
    except Exception:
        logger.exception("无法登记 Agent 运行记录")
        await queue.put(RunError(run_id="", message="无法保存运行记录；本次任务未启动。"))
        return

    if reauthorize_plan and dev_task_id and ctx.plan_authorization is not None and hasattr(store, "record_plan_authorization"):
        auth = ctx.plan_authorization
        copy_obj = getattr(ctx, "isolated_copy", None)
        store.record_plan_authorization(
            authorization_id=auth.authorization_id,
            task_id=auth.task_id,
            run_id=handle.run_id,
            thread_id=handle.thread_id,
            workspace=auth.workspace,
            scope_version=auth.scope_version,
            plan_version=auth.plan_version,
            write_paths=list(auth.write_paths),
            commands=list(auth.allowed_commands),
            acceptance_targets=list(auth.acceptance_targets),
            budget=auth.budget,
            copy_root=copy_obj.copy_root if copy_obj is not None else "",
            source_baseline=copy_obj.baseline_summary() if copy_obj is not None else (reauthorize_source_baseline or {}),
            approved_at=auth.approved_at,
        )

    await queue.put(RunStart(
        run_id=handle.run_id,
        task_name=handle.task_name,
        thread_id=handle.thread_id,
        instruction=handle.instruction,
        permission_preview=ctx.plan_permission_preview() if ctx.plan_state.todos else None,
    ))


async def _handle_run_start(
    *,
    manager: RunManager,
    queue: asyncio.Queue,
    conn_id: str,
    command: StartCommand,
    managed: bool,
) -> None:
    """启动一次执行。"""
    from runtime import server as server_mod

    try:
        workspace_path = resolve_workspace(command.workspace, managed=managed)
    except ValueError as exc:
        await queue.put(RunError(run_id="", message=str(exc)))
        return
    workspace = str(workspace_path) if managed else None
    store = server_mod.app.state.runtime_store
    instruction = command.instruction
    task_name = command.task_name or instruction[:30]

    # Phase 8.1：重新生成仅允许对当前会话最后一轮触发，运行中禁止。
    if command.regenerate_of:
        if not command.thread_id:
            await queue.put(RunError(run_id="", message="重新生成必须指定当前会话 thread_id"))
            return
        if store.has_running_run_for_thread(command.thread_id):
            await queue.put(RunError(run_id="", message="当前会话仍在运行中，无法重新生成"))
            return
        if not store.is_latest_thread_run(command.regenerate_of, command.thread_id):
            await queue.put(RunError(run_id="", message="仅允许对当前会话最后一轮重新生成"))
            return
        await queue.put(RunProgress(
            run_id="",
            note="正在重新生成最后一轮回复（注意：不会撤销上一轮已发生的副作用）。",
        ))

    # Phase 8.2：校验图片附件（工作区边界、数量 <=4、单张 <=5 MB、仅限常见图片格式）。
    validated_attachments: list[str] = []
    if command.attachments:
        if len(command.attachments) > 4:
            await queue.put(RunError(run_id="", message="单轮最多附带 4 张图片"))
            return
        from agent.tools import files as files_mod
        allowed_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
        with workspace_scope(workspace_path):
            for raw_rel in command.attachments:
                rel = raw_rel.strip()
                if not rel or Path(rel).is_absolute():
                    await queue.put(RunError(run_id="", message=f"附件路径必须为工作区内相对路径：{raw_rel}"))
                    return
                target, err = files_mod._resolve_safe(rel)
                if err or target is None or not target.is_file():
                    await queue.put(RunError(run_id="", message=f"附件不存在或超出工作区范围：{raw_rel}"))
                    return
                if target.suffix.lower() not in allowed_exts:
                    await queue.put(RunError(run_id="", message=f"仅支持图片附件（png/jpg/jpeg/webp/gif）：{raw_rel}"))
                    return
                if target.stat().st_size > 5 * 1024 * 1024:
                    await queue.put(RunError(run_id="", message=f"单张图片不能超过 5 MB：{raw_rel}"))
                    return
                validated_attachments.append(target.relative_to(workspace_path.resolve()).as_posix())
        # Checkpointer 仅存路径引用，不存 base64。
        refs = "、".join(validated_attachments)
        if refs not in instruction:
            instruction = f"{instruction}\n\n[附带图片：{refs}]"

    repair_session = None
    if command.repair_source_run_id or command.repair_source_call_id:
        if not (command.repair_source_run_id and command.repair_source_call_id and command.thread_id):
            await queue.put(RunError(run_id="", message="修复来源必须包含同一会话中的 run_id、call_id 和 thread_id"))
            return
        source = store.get_failed_command_for_thread(
            run_id=command.repair_source_run_id,
            call_id=command.repair_source_call_id,
            thread_id=command.thread_id,
            workspace=workspace,
        )
        if source is None:
            await queue.put(RunError(run_id="", message="找不到当前会话中的失败检查记录"))
            return
        from agent.tools.commands import validate_saved_command

        if workspace is None:
            _, validation_error = validate_saved_command(source["argv"], source["cwd"], source["timeout_seconds"])
        else:
            with workspace_scope(workspace_path):
                _, validation_error = validate_saved_command(source["argv"], source["cwd"], source["timeout_seconds"])
        if validation_error:
            await queue.put(RunError(run_id="", message="原检查参数无法在当前项目中精确恢复，不能启动修复。"))
            return
        repair_session = RepairSession(
            **source, source_run_id=command.repair_source_run_id,
            source_call_id=command.repair_source_call_id,
        )
        instruction = (
            "修复以下失败开发检查。先分析诊断，再以最小改动修复与失败直接相关的源码或测试文件；"
            "不得修改无关源码来绕过失败。若检查脚本主动制造失败或没有可定位的修复目标，停止并说明原因。"
            "每轮相关文件有多处修改时，只调用一次 edit_files 并合并展示所有差异；"
            "单处修改可调用 edit_file。编辑与原命令复验分别等待批准，严格串行。"
            "每轮只复跑一次原命令，最多 3 次复验。"
            "检查通过后立即汇总；第三次仍失败时停止并说明剩余问题。\n\n"
            f"原命令：{source['argv']}\ncwd：{source['cwd']}\n超时：{source['timeout_seconds']} 秒\n"
            f"失败输出：\n{source['output_summary']}"
        )
        task_name = "修复失败检查"

    try:
        agent = await asyncio.to_thread(server_mod.get_agent)
    except Exception as exc:
        logger.error("Agent 初始化失败（%s）；请检查模型配置和 API Key。", type(exc).__name__)
        await queue.put(RunError(
            run_id="",
            message="Agent 初始化失败。请检查桌面应用支持目录中的 .env，确认 LLM_API_KEY、模型供应商和模型名称。",
        ))
        return

    # 同一会话的新消息延续当前开发任务；只恢复计划与授权边界，不继承上轮的执行授权。
    latest_plan = None
    dev_task = None
    if command.thread_id and repair_session is None:
        latest_plan = store.get_latest_plan_version(thread_id=command.thread_id, workspace=workspace)
        if latest_plan:
            dev_task = store.get_dev_task(latest_plan["task_id"], workspace=workspace)

    await _launch_ws_run(
        manager=manager,
        queue=queue,
        conn_id=conn_id,
        agent=agent,
        store=store,
        instruction=instruction,
        task_name=task_name,
        thread_id=command.thread_id,
        workspace=workspace,
        allow_write=command.allow_write,
        execution_mode=command.execution_mode,
        repair_session=repair_session,
        dev_task_id=dev_task["task_id"] if dev_task else None,
        plan_todos=latest_plan["todos"] if latest_plan else None,
        plan_version=latest_plan["plan_version"] if latest_plan else None,
        scope_version=latest_plan["scope_version"] if latest_plan else None,
        skipped_required_steps=dev_task["skipped_required_steps"] if dev_task else None,
        delivery_blocked=bool(dev_task["delivery_blocked"]) if dev_task else False,
        delivery_block_reason=dev_task["delivery_block_reason"] if dev_task else "",
        authorized_scope=dev_task["authorized_scope"] if dev_task else None,
        authorized_scope_version=dev_task["authorized_scope_version"] if dev_task else 0,
        attachments=validated_attachments,
    )


def _unanswered_tool_calls(messages: list[Any]) -> list[dict[str, Any]]:
    """找出最近一轮模型调用中尚未落库 ToolMessage 的 tool_call。"""
    answered = {
        m.tool_call_id for m in messages if isinstance(m, ToolMessage) and getattr(m, "tool_call_id", None)
    }
    for message in reversed(messages):
        if isinstance(message, AIMessage):
            return [
                tc for tc in (message.tool_calls or [])
                if tc.get("id") and tc["id"] not in answered
            ]
        if not isinstance(message, ToolMessage):
            break
    return []


def _resume_checkpoint_error(
    agent, thread_id: str, source_finished_at: str | None, *, allow_takeover: bool = False,
) -> str | None:
    """校验检查点时间；自动续跑允许停在只读工具节点或无未决工具的模型节点，接管续跑允许闭合检查点。"""
    snapshot = agent.get_state({"configurable": {"thread_id": thread_id}})
    try:
        if (not snapshot.created_at or not source_finished_at
                or datetime.fromisoformat(snapshot.created_at) > datetime.fromisoformat(source_finished_at)):
            return "检查点晚于中断记录，不能续跑旧任务。"
    except (TypeError, ValueError):
        return "检查点时间无法核对，不能续跑旧任务。"
    if allow_takeover:
        return None
    next_nodes = tuple(snapshot.next)
    messages = (snapshot.values or {}).get("messages", [])
    if not next_nodes:
        return "检查点没有可安全续跑的只读工具步骤。"
    if next_nodes != ("tools",):
        if _unanswered_tool_calls(messages):
            return "检查点中仍有未闭合的工具调用，不能自动续跑。"
        return None
    if not messages or not isinstance(messages[-1], AIMessage):
        return "检查点中的待执行工具调用不完整。"
    calls = messages[-1].tool_calls
    if not calls or any(TOOL_RISK_LEVELS.get(call.get("name")) != "read_only" for call in calls):
        return "待执行步骤包含写入、通知、命令或未知工具，不能自动重放。"
    return None


def _seal_paused_tool_calls(agent, thread_id: str) -> None:
    """人工接管补充新指令前，为尚未执行的待处理 tool_call 补齐占位结果，避免重放或协议错误。"""
    config = {"configurable": {"thread_id": thread_id}}
    snapshot = agent.get_state(config)
    messages = list((getattr(snapshot, "values", None) or {}).get("messages", []))
    missing = [
        ToolMessage(
            content="任务在执行此工具前已暂停或中断，未执行该操作。",
            name=str(tc.get("name") or ""),
            tool_call_id=tc["id"],
            status="error",
        )
        for tc in _unanswered_tool_calls(messages)
    ]
    if missing:
        agent.update_state(config, {"messages": missing})


async def _handle_run_resume(
    *, manager: RunManager, queue: asyncio.Queue, conn_id: str,
    command: ResumeCommand, managed: bool,
) -> None:
    """显式续跑安全检查点或人工接管；新 run 使用新的上下文和逐次审批。"""
    from runtime import server as server_mod

    try:
        workspace_path = resolve_workspace(command.workspace, managed=managed)
    except ValueError as exc:
        await queue.put(RunError(run_id="", message=str(exc)))
        return
    workspace = str(workspace_path) if managed else None
    store = server_mod.app.state.runtime_store
    source = store.get_run(command.source_run_id, workspace=workspace)
    if (
        source is None
        or source["status"] not in {"interrupted", "paused"}
        or source["thread_id"] != command.thread_id
        or source["trigger"] != "api"
    ):
        await queue.put(RunError(run_id="", message="找不到当前工作目录和会话中的可续跑暂停或中断记录。"))
        return
    if store.has_pending_repair_group(command.source_run_id):
        await queue.put(RunError(run_id="", message="该任务仍有未完成的多文件写入组，请先核对或恢复文件后再继续。"))
        return

    takeover = bool(command.instruction) or command.takeover
    baseline_warnings = store.get_run_baseline_warnings(command.source_run_id, workspace=workspace)
    if not takeover:
        if baseline_warnings:
            await queue.put(RunError(
                run_id="",
                message="工作区文件自暂停或中断后已在外部被修改，请先人工接管核对并补充指令后再继续。",
            ))
            return
        if store.has_repair_session(command.source_run_id) or has_report_verification_request(source["instruction"]):
            await queue.put(RunError(run_id="", message="该任务含修复或成果核验状态，不能从旧检查点自动续跑；请核对结果后人工接管或重新发起。"))
            return
    dev_task = store.get_dev_task_for_run(command.source_run_id, workspace=workspace)
    latest_plan = store.get_latest_plan_version(run_id=command.source_run_id, workspace=workspace)
    dev_task_id = dev_task["task_id"] if dev_task else None
    authorized_scope = dev_task["authorized_scope"] if dev_task else None
    authorized_scope_version = dev_task["authorized_scope_version"] if dev_task else 0
    saved_skipped = list(dev_task["skipped_required_steps"]) if dev_task else []
    saved_blocked = bool(dev_task["delivery_blocked"]) if dev_task else False
    saved_block_reason = dev_task["delivery_block_reason"] if dev_task else ""

    if command.reconfirm_requirement and (not takeover or not command.instruction):
        await queue.put(RunError(
            run_id="",
            message="重新确认交付前必须通过人工接管明确修改需求并提供说明。",
        ))
        return

    plan_todos = command.plan_todos
    if plan_todos and authorized_scope:
        expansion_error = PlanState.check_scope_expansion(authorized_scope, plan_todos)
        if expansion_error:
            await queue.put(RunError(run_id="", message=expansion_error))
            return

    resolved_plan_version = (
        command.plan_version
        if command.plan_version is not None
        else (latest_plan["plan_version"] if latest_plan else (dev_task["plan_version"] if dev_task else None))
    )
    resolved_scope_version = (
        command.scope_version
        if command.scope_version is not None
        else (latest_plan["scope_version"] if latest_plan else (dev_task["scope_version"] if dev_task else None))
    )
    if command.reconfirm_requirement:
        resolved_scope_version = (resolved_scope_version or 0) + 1
        next_plan_version = (resolved_plan_version or 0) + 1
        for item in saved_skipped:
            if not item.get("reconfirmed_at_version"):
                item["reconfirmed_at_version"] = next_plan_version
                item["reconfirm_note"] = command.instruction or ""
        saved_blocked = False
        saved_block_reason = ""
        resolved_plan_version = next_plan_version

    if not plan_todos and latest_plan and latest_plan.get("todos"):
        plan_todos = [dict(item) for item in latest_plan["todos"] if isinstance(item, dict)]

    try:
        agent = await asyncio.to_thread(server_mod.get_agent)
        error = await asyncio.to_thread(
            _resume_checkpoint_error,
            agent,
            command.thread_id,
            source["finished_at"],
            allow_takeover=takeover,
        )
        if not error and takeover:
            await asyncio.to_thread(_seal_paused_tool_calls, agent, command.thread_id)
        if not error and not plan_todos:
            snapshot = await asyncio.to_thread(agent.get_state, {"configurable": {"thread_id": command.thread_id}})
            saved_todos = (getattr(snapshot, "values", None) or {}).get("todos")
            if isinstance(saved_todos, list):
                plan_todos = [dict(item) for item in saved_todos if isinstance(item, dict)]
    except Exception:
        logger.exception("读取续跑检查点失败：%s", command.source_run_id)
        await queue.put(RunError(run_id="", message="无法核对检查点，任务未续跑。"))
        return
    if error:
        await queue.put(RunError(run_id="", message=error))
        return

    recovery_note = ""
    reauth_copy_root = ""
    reauth_baseline: dict[str, Any] | None = None
    if command.reauthorize_plan and dev_task_id:
        from agent.task_delivery import verify_before_reauthorize_resume

        check_res = await asyncio.to_thread(
            verify_before_reauthorize_resume,
            store,
            task_id=dev_task_id,
            run_id=command.source_run_id,
            workspace=workspace or source.get("workspace") or "",
        )
        if not check_res.get("ok"):
            await queue.put(RunError(run_id="", message=check_res.get("reason") or "恢复前核对失败，无法重新授权。"))
            return
        recovery_note = check_res.get("summary_prompt") or ""
        latest_auth = store.get_latest_plan_authorization(dev_task_id, workspace=workspace)
        if latest_auth is not None:
            reauth_copy_root = latest_auth.get("copy_root") or ""
            reauth_baseline = latest_auth.get("source_baseline") or {}

    base_instruction = command.instruction or (
        "继续完成未竟任务，先核对当前状态与已完成步骤。" if takeover else source["instruction"]
    )
    if recovery_note:
        base_instruction = f"{base_instruction}{recovery_note}"

    await _launch_ws_run(
        manager=manager,
        queue=queue,
        conn_id=conn_id,
        agent=agent,
        store=store,
        instruction=base_instruction,
        task_name=source["task_name"],
        thread_id=command.thread_id,
        workspace=workspace,
        allow_write=False,
        resume_source_run_id=command.source_run_id,
        resume=not takeover,
        dev_task_id=dev_task_id,
        plan_todos=plan_todos,
        plan_version=resolved_plan_version,
        scope_version=resolved_scope_version,
        skipped_required_steps=saved_skipped,
        delivery_blocked=saved_blocked,
        delivery_block_reason=saved_block_reason,
        authorized_scope=authorized_scope,
        authorized_scope_version=authorized_scope_version,
        reauthorize_plan=bool(command.reauthorize_plan and dev_task_id),
        reauthorize_copy_root=reauth_copy_root,
        reauthorize_source_baseline=reauth_baseline,
    )


def _record_approved_tool_event(store, event: BaseEvent) -> None:
    """将工具回执关联到已批准调用，并记录结构化编辑产生的备份 ID。"""
    if not isinstance(event, (ToolStart, ToolEnd, ToolError)):
        return
    if isinstance(event, ToolStart):
        status, duration_ms, backup_ids = "running", None, None
    elif isinstance(event, ToolError):
        status, duration_ms, backup_ids = "failed", event.duration_ms, None
    else:
        status = "succeeded" if event.ok else "failed"
        duration_ms = event.duration_ms
        backup_ids = None
        if event.name in {"edit_file", "edit_files", "restore_file_backup"}:
            backup_ids = list(dict.fromkeys(event.backup_ids or []))
    store.record_approved_tool_result(
        event.run_id, event.call_id, status=status,
        duration_ms=duration_ms, backup_ids=backup_ids,
    )


def _record_terminal_event(store, event: BaseEvent, ctx: AgentContext | None = None) -> None:
    """把 WebSocket run 的最终事件同步到本地运行记录。"""
    verification = None
    if event.type == "run.end":
        verification = getattr(event, "report_verification", None)
        status = "failed" if verification is not None and verification.status == "failed" else "succeeded"
        output = getattr(event, "output", "")
        error = verification.message if status == "failed" else None
    elif event.type == "run.cancelled":
        status = "cancelled"
        output = ""
        error = getattr(event, "reason", "") or None
    elif event.type == "run.paused":
        status = "paused"
        output = ""
        error = getattr(event, "reason", "") or None
    else:
        status = "failed"
        output = ""
        error = getattr(event, "message", "运行失败")
    try:
        repair_status = getattr(event, "repair_status", None)
        if repair_status:
            store.update_repair_session(event.run_id, status=repair_status)
        store.finish_run(
            event.run_id,
            status=status,
            output=output,
            error=error,
            duration_ms=getattr(event, "duration_ms", None),
            message_count=getattr(event, "messages", None),
            verified_report_path=(verification.path if verification is not None
                                  and verification.status == "passed" else None),
            metrics=ctx.metrics.snapshot() if ctx is not None else None,
            context_debug=ctx.context_debug if ctx is not None and ctx.context_debug else None,
        )
        if ctx is not None:
            plan_snap = ctx.plan_state.snapshot()
            todos = plan_snap.get("todos") or []
            if todos:
                store.replace_task_items(event.run_id, todos)
                if plan_snap.get("plan_version", 0) > 0 and not ctx.dev_task_id:
                    ctx.persist_plan_version(actor="model", action="run_terminal", summary="运行结束同步计划")
            if ctx.dev_task_id:
                snap_metrics = ctx.metrics.snapshot()
                in_tok = snap_metrics.get("input_tokens")
                out_tok = snap_metrics.get("output_tokens")
                run_cost = None
                run_cost_known = False
                if int(snap_metrics.get("model_calls") or 0) == 0:
                    run_cost = 0.0
                    run_cost_known = True
                elif isinstance(in_tok, int) and isinstance(out_tok, int):
                    from runtime.storage import estimate_run_cost

                    est = estimate_run_cost(
                        provider=MODEL.provider,
                        model=MODEL.model,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                    )
                    if est is not None:
                        run_cost = est
                        run_cost_known = True
                budget_info = ctx.task_budget_summary() if hasattr(ctx, "task_budget_summary") else {}
                run_elapsed_ms = getattr(event, "duration_ms", None)
                if not isinstance(run_elapsed_ms, int):
                    run_elapsed_ms = max(
                        0,
                        int((time.time() - float(getattr(ctx, "run_started_at", time.time()) or time.time())) * 1000),
                    )
                wait_ms = max(0, int(getattr(ctx, "approval_wait_ms", 0) or 0))
                active_min_ms = int(snap_metrics.get("model_duration_ms") or 0) + int(snap_metrics.get("tool_duration_ms") or 0)
                run_elapsed_ms = max(active_min_ms, max(0, run_elapsed_ms - wait_ms))
                if hasattr(store, "accumulate_dev_task_usage"):
                    store.accumulate_dev_task_usage(
                        ctx.dev_task_id,
                        model_calls=int(snap_metrics.get("model_calls") or 0),
                        tool_calls=int(snap_metrics.get("tool_calls") or 0),
                        tokens=snap_metrics.get("total_tokens"),
                        duration_ms=run_elapsed_ms,
                        cost_usd=run_cost,
                        cost_known=run_cost_known,
                        budget_limits={
                            k: budget_info.get(k)
                            for k in (
                                "max_model_calls",
                                "max_tool_calls",
                                "max_run_tokens",
                                "max_run_duration_seconds",
                                "max_run_cost_usd",
                                "calibrated_from",
                            )
                            if k in budget_info
                        } or None,
                        exhausted=bool(getattr(ctx, "budget_exhausted_reason", "")),
                        exhausted_reason=str(getattr(ctx, "budget_exhausted_reason", "") or ""),
                    )
                task_status = "blocked" if plan_snap.get("delivery_blocked") else status
                store.update_dev_task_status(
                    ctx.dev_task_id,
                    status=task_status,
                    delivery_blocked=bool(plan_snap.get("delivery_blocked")),
                    delivery_block_reason=str(plan_snap.get("delivery_block_reason") or ""),
                )
                if getattr(ctx, "workspace", None):
                    from agent.task_delivery import build_and_archive_task_report
                    from agent.verification import reconcile_final_reply_with_report

                    report = build_and_archive_task_report(
                        store,
                        task_id=ctx.dev_task_id,
                        workspace=str(ctx.workspace),
                        code_review=str(getattr(ctx, "last_code_review", "") or ""),
                    )
                    if event.type == "run.end":
                        reconciled, changed = reconcile_final_reply_with_report(output, report)
                        if changed:
                            event.output = reconciled
                            store.finish_run(
                                event.run_id,
                                status=status,
                                output=reconciled,
                                error=error,
                                duration_ms=getattr(event, "duration_ms", None),
                                message_count=getattr(event, "messages", None),
                                verified_report_path=(verification.path if verification is not None
                                                      and verification.status == "passed" else None),
                                metrics=ctx.metrics.snapshot() if ctx is not None else None,
                                context_debug=ctx.context_debug if ctx is not None and ctx.context_debug else None,
                            )
        if verification is not None and verification.status == "passed" and ctx is not None:
            ws_root = Path(ctx.workspace).resolve() if ctx.workspace else None
            artifact_targets = list(verification.paths) or ([verification.path] if verification.path else [])
            seen_artifacts: set[str] = set()
            for raw_art in artifact_targets:
                if not raw_art:
                    continue
                art_path = Path(raw_art).resolve()
                art_key = str(art_path)
                if art_key in seen_artifacts or not art_path.is_file():
                    continue
                seen_artifacts.add(art_key)
                rel_path = (
                    art_path.relative_to(ws_root).as_posix()
                    if ws_root and art_path.is_relative_to(ws_root)
                    else art_path.name
                )
                size_bytes = art_path.stat().st_size
                store.record_artifact(
                    run_id=event.run_id,
                    thread_id=getattr(ctx, "thread_id", "") or "",
                    workspace=str(ws_root or ""),
                    task_name=ctx.task_name or "桌面任务",
                    path=art_key,
                    relative_path=rel_path,
                    kind="verified_report",
                    size_bytes=size_bytes,
                )
    except Exception:
        logger.exception("无法保存 Agent 运行结果：%s", event.run_id)


async def _handle_ws_cancel(
    *,
    manager: RunManager,
    queue: asyncio.Queue,
    conn_id: str,
    run_id: str | None = None,
) -> None:
    """取消指定 run_id（或当前连接上最近的活跃 run）。"""
    active = manager.active_for(conn_id)
    target = next((h for h in active if h.run_id == run_id), None) if run_id else (active[-1] if active else None)
    if target is None:
        await queue.put(RunError(run_id=run_id or "", message="没有正在运行的任务"))
        return
    await queue.put(RunProgress(
        run_id=target.run_id,
        note="已请求取消，正在等待当前调用退出；已完成的操作不会回滚。",
    ))
    manager.cancel(target.run_id)


async def _handle_ws_pause(
    *,
    manager: RunManager,
    queue: asyncio.Queue,
    conn_id: str,
    run_id: str | None = None,
) -> None:
    """请求在安全边界暂停指定 run_id（或当前连接上最近的活跃 run）。"""
    active = manager.active_for(conn_id)
    target = next((h for h in active if h.run_id == run_id), None) if run_id else (active[-1] if active else None)
    if target is None:
        await queue.put(RunError(run_id=run_id or "", message="没有正在运行的任务"))
        return
    await queue.put(RunProgress(
        run_id=target.run_id,
        note="已请求暂停，正在等待当前调用完成并在安全边界停下。",
    ))
    manager.pause(target.run_id)

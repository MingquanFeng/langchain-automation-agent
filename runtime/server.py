"""FastAPI 服务入口：应用装配、生命周期、桌面凭证鉴权与路由挂载。"""

from __future__ import annotations

import asyncio
import logging
import os
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass
from secrets import compare_digest
from urllib.parse import unquote

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.cors import CORSMiddleware

from agent.config import DATA_DIR, MODEL, RUNTIME
from agent.preview_manager import PREVIEW_MANAGER
from agent.redaction import install_log_redaction
from agent.workspace import (
    current_workspace,
    current_workspace_rules,
    normalize_workspace_rules,
    save_workspace_rules,
    workspace_scope,
)

from .routes_capabilities import router as capabilities_router
from .routes_history import (
    _serialize_checkpoint_message_list,
    router as history_router,
)
from .routes_memories import router as memories_router
from .routes_tasks import (
    ScheduledTaskRequest,
    create_task,
    delete_task,
    router as tasks_router,
)
from .runner import get_agent, reload_agent
from .runs import RunManager
from .scheduler import start_scheduler, stop_scheduler
from .storage import get_runtime_store
from .tasks import add_task, configure_persistence, remove_task
from .workspaces import resolve_workspace
from .ws import (
    DESKTOP_ORIGINS,
    DESKTOP_WS_PROTOCOL,
    WS_QUEUE_SIZE,
    _record_approved_tool_event,
    _record_terminal_event,
    router as ws_router,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, repr=False)
class DesktopAccess:
    """保存单次 sidecar 启动的访问凭证和健康检查标记。"""

    token: str
    readiness: str

    def accepts(self, candidate: str) -> bool:
        """以恒定时间比较凭证，非 ASCII 输入直接拒绝。"""
        return candidate.isascii() and compare_digest(candidate, self.token)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期钩子：初始化运行库、恢复中断状态、按需启停调度器。"""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    install_log_redaction("uvicorn", "uvicorn.error", "uvicorn.access")
    store = get_runtime_store()
    store.initialize()
    store.mark_interrupted_runs()
    try:
        from agent.task_delivery import recover_sync_batches

        recover_sync_batches(store)
    except Exception:
        logger.exception("启动时恢复未完成同步批次失败")
    configure_persistence(store)
    app.state.runtime_store = store

    if RUNTIME.scheduler_enabled and desktop_schedule_authorized(app):
        start_scheduler()
        logger.info("定时任务已启动")

    app.state.run_manager = RunManager()

    warmup_task: asyncio.Task[None] | None = None
    if getattr(app.state, "desktop_access", None) is not None:
        async def _warmup_agent() -> None:
            try:
                await asyncio.to_thread(get_agent)
            except Exception as exc:
                logger.info("后台预热 Agent 跳过：%s", type(exc).__name__)

        warmup_task = asyncio.create_task(_warmup_agent())

    yield
    if warmup_task is not None and not warmup_task.done():
        warmup_task.cancel()
        try:
            await warmup_task
        except BaseException:
            pass
    for handle in app.state.run_manager.active():
        app.state.run_manager.cancel(handle.run_id, disconnect=True)
    stop_scheduler()
    PREVIEW_MANAGER.stop_all_previews()
    app.state.desktop_access = None


app = FastAPI(title="阿序 · Axu", version="0.1.0", lifespan=lifespan)
app.state.desktop_access = None


def desktop_schedule_authorized(app_obj: FastAPI) -> bool:
    """独立服务默认允许调度；桌面托管服务需经显式后台调度授权，测试模式强制关闭。"""
    if os.getenv("AUTOMATION_AGENT_TEST_MODE") == "1" or os.getenv("AXU_DISABLE_SCHEDULER") == "1":
        return False
    return (
        getattr(app_obj.state, "desktop_access", None) is None
        or os.getenv("AUTOMATION_AGENT_DESKTOP_SCHEDULE") == "1"
    )


@app.middleware("http")
async def authorize_desktop_http(request: Request, call_next):
    """保护托管服务的 HTTP 接口，健康检查仅提供启动状态。"""
    access = getattr(request.app.state, "desktop_access", None)
    if access is None or (request.method == "GET" and request.url.path == "/health"):
        return await call_next(request)

    header = request.headers.get("authorization", "")
    scheme, _, credential = header.partition(" ")
    if scheme.lower() != "bearer" or not access.accepts(credential):
        return JSONResponse(
            {
                "detail": "需要桌面服务凭证",
                "error": {"code": "AUTH_REQUIRED", "message": "需要桌面服务凭证", "status": 401},
            },
            status_code=401,
            headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
        )
    requested_workspace = request.headers.get("x-agent-workspace")
    if requested_workspace is not None:
        requested_workspace = unquote(requested_workspace)
    try:
        workspace = resolve_workspace(requested_workspace, managed=True)
    except ValueError as exc:
        msg = str(exc)
        return JSONResponse(
            {"detail": msg, "error": {"code": "INVALID_WORKSPACE", "message": msg, "status": 400}},
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )
    with workspace_scope(workspace):
        response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=DESKTOP_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["*"],
)


_HTTP_ERROR_CODES = {
    400: "BAD_REQUEST",
    401: "AUTH_REQUIRED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


@app.exception_handler(HTTPException)
async def unified_http_exception_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    """统一 HTTP 业务错误码封装，同时保留 detail 字段兼容旧调用方。"""
    detail = exc.detail
    message = detail if isinstance(detail, str) else str(detail)
    code = _HTTP_ERROR_CODES.get(exc.status_code, f"HTTP_{exc.status_code}")
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": detail, "error": {"code": code, "message": message, "status": exc.status_code}},
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def unified_validation_exception_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """统一参数校验失败的业务错误码。"""
    return JSONResponse(
        status_code=422,
        content={
            "detail": exc.errors(),
            "error": {"code": "VALIDATION_ERROR", "message": "请求参数校验失败", "status": 422},
        },
    )


@app.get("/health")
def health(request: Request) -> dict:
    """健康检查：桌面托管模式下附带本次启动 readiness 标记。"""
    access = getattr(request.app.state, "desktop_access", None)
    if access is not None:
        return {
            "status": "ok",
            "scheduler": bool(RUNTIME.scheduler_enabled and desktop_schedule_authorized(request.app)),
            "readiness": access.readiness,
        }
    return {"status": "ok", "scheduler": RUNTIME.scheduler_enabled}


class WorkspaceRulesRequest(BaseModel):
    """当前工作区的细粒度目录规则与项目说明请求体。"""

    blocked_paths: list[str] = Field(default_factory=list)
    read_only_paths: list[str] = Field(default_factory=list)
    instructions: str = ""


def _serialize_workspace_rules(rules) -> dict:
    return {
        "blocked_paths": list(rules.blocked_paths),
        "read_only_paths": list(rules.read_only_paths),
        "instructions": rules.instructions,
    }


@app.get("/workspaces/rules")
def get_workspace_rules() -> dict:
    """读取当前工作区的目录边界与项目规则。"""
    return _serialize_workspace_rules(current_workspace_rules())


@app.put("/workspaces/rules")
def update_workspace_rules(payload: WorkspaceRulesRequest) -> dict:
    """保存当前工作区的目录边界与项目规则。"""
    workspace = current_workspace(DATA_DIR.resolve())
    try:
        normalized = normalize_workspace_rules(
            blocked_paths=payload.blocked_paths,
            read_only_paths=payload.read_only_paths,
            instructions=payload.instructions,
        )
        saved = save_workspace_rules(workspace, normalized)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_workspace_rules(saved)


@app.post("/model/check")
async def check_active_model() -> dict[str, str]:
    """对当前运行中的模型做一次连接和工具调用探测；错误不含原始供应商响应。"""
    return await asyncio.to_thread(MODEL.probe)


@app.post("/model/reload")
async def reload_active_model() -> dict[str, str]:
    """热重载模型配置并重建空闲中的 Agent 单例；有活跃任务时拒绝切换。"""
    run_manager = getattr(app.state, "run_manager", None)
    if run_manager is not None and run_manager.active():
        raise HTTPException(
            status_code=409,
            detail="当前有任务正在运行，请等待完成或取消后再热切换模型配置。",
        )
    await asyncio.to_thread(reload_agent)
    return {
        "status": "ok",
        "provider": MODEL.provider,
        "model": MODEL.model,
    }


@app.get("/previews")
def list_previews_route(workspace: str | None = None) -> dict[str, Any]:
    """列出当前由 Runtime 托管的常驻本地预览服务。"""
    return {"items": PREVIEW_MANAGER.list_previews(workspace=workspace)}


@app.post("/previews/stop")
def stop_preview_route(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """停止指定的常驻本地预览服务。"""
    data = payload or {}
    return PREVIEW_MANAGER.stop_preview(
        workspace=data.get("workspace"),
        service_id=data.get("service_id"),
    )


@app.post("/previews/open")
def open_preview_route(payload: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
    """使用系统默认浏览器打开指定的本地预览或 HTTP(S) 链接。"""
    data = payload or {}
    raw_url = str(data.get("url") or "").strip()
    if not (raw_url.startswith("http://") or raw_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="仅支持打开 http:// 或 https:// 链接。")
    opened = webbrowser.open(raw_url, new=2)
    return {"opened": bool(opened), "url": raw_url}


app.include_router(tasks_router)
app.include_router(memories_router)
app.include_router(history_router)
app.include_router(capabilities_router)
app.include_router(ws_router)

__all__ = [
    "DATA_DIR",
    "DESKTOP_ORIGINS",
    "DESKTOP_WS_PROTOCOL",
    "DesktopAccess",
    "RUNTIME",
    "ScheduledTaskRequest",
    "WS_QUEUE_SIZE",
    "_record_approved_tool_event",
    "_record_terminal_event",
    "_serialize_checkpoint_message_list",
    "add_task",
    "app",
    "create_task",
    "delete_task",
    "get_agent",
    "get_runtime_store",
    "remove_task",
    "start_scheduler",
]

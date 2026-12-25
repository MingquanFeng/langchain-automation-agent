"""FastAPI 服务入口：应用装配、生命周期、桌面凭证鉴权与路由挂载。"""

from __future__ import annotations

import asyncio
import logging
import os
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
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
from .routes_models import router as models_router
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


class WorkspaceCheckRequest(BaseModel):
    paths: list[str] = Field(default_factory=list)


@app.post("/workspaces/check")
def check_workspaces_exist(payload: WorkspaceCheckRequest) -> dict[str, dict[str, bool]]:
    """只读检测已保存工作目录在磁盘上是否仍存在（最多 100 条），供侧栏标灰失效项。"""
    exists: dict[str, bool] = {}
    for raw in payload.paths[:100]:
        cleaned = str(raw or "").strip()
        if not cleaned or cleaned in exists:
            continue
        try:
            exists[cleaned] = Path(cleaned).expanduser().is_dir()
        except OSError:
            exists[cleaned] = False
    return {"exists": exists}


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


def _env_file_path() -> Path:
    from agent.config import APP_HOME

    return (APP_HOME / ".env") if APP_HOME is not None else (Path(__file__).resolve().parent.parent / ".env")


def _update_env_file(updates: dict[str, str]) -> None:
    """原子更新 .env 中指定键，保留未涉及的现有配置（含 API Key）。"""
    import os

    env_path = _env_file_path()
    env_path.parent.mkdir(parents=True, exist_ok=True)
    lines = env_path.read_text(encoding="utf-8").splitlines() if env_path.is_file() else []
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                out.append(f"{key}={remaining.pop(key)}")
                continue
        out.append(line)
    for key, val in remaining.items():
        out.append(f"{key}={val}")
    tmp = env_path.with_name(f".env.{os.getpid()}.tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.replace(tmp, env_path)


@app.get("/settings/runtime")
def get_runtime_settings_route() -> dict[str, Any]:
    """Phase 10：返回当前运行时预算、上下文阈值与工具组启用状态。"""
    from agent.config import TOOL_GROUPS

    return {
        "max_model_calls": RUNTIME.max_model_calls,
        "max_run_tokens": RUNTIME.max_run_tokens,
        "max_run_cost_usd": RUNTIME.max_run_cost_usd,
        "max_run_duration_seconds": RUNTIME.max_run_duration_seconds,
        "context_input_budget": RUNTIME.context_input_budget,
        "recent_history_budget": RUNTIME.recent_history_budget,
        "summary_max_chars": RUNTIME.summary_max_chars,
        "disabled_tool_groups": list(RUNTIME.disabled_tool_groups),
        "available_tool_groups": sorted(TOOL_GROUPS.keys()),
        "tool_embedding_model": os.getenv("TOOL_EMBEDDING_MODEL", "").strip(),
        "tool_embedding_base_url": os.getenv("TOOL_EMBEDDING_BASE_URL", "").strip(),
        "tool_embedding_api_key_set": bool(os.getenv("TOOL_EMBEDDING_API_KEY", "").strip()),
        "model_pricing_json": os.getenv("MODEL_PRICING_JSON", "").strip(),
        "notify_channel": RUNTIME.notify_channel,
        "notify_webhook_format": getattr(RUNTIME, "notify_webhook_format", "feishu"),
        "notify_webhook_set": bool(RUNTIME.notify_webhook),
    }


@app.put("/settings/runtime")
async def update_runtime_settings_route(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Phase 10：校验并原子写入 .env 后热重载 RUNTIME 配置（免重启）。"""
    from agent.config import TOOL_GROUPS, reload_runtime_config

    updates: dict[str, str] = {}
    int_fields = {
        "max_model_calls": ("MAX_MODEL_CALLS", 1, 500),
        "max_run_tokens": ("MAX_RUN_TOKENS", 0, 10_000_000),
        "max_run_duration_seconds": ("MAX_RUN_DURATION_SECONDS", 0, 86_400),
        "context_input_budget": ("CONTEXT_INPUT_BUDGET", 2000, 200_000),
        "recent_history_budget": ("RECENT_HISTORY_BUDGET", 1000, 100_000),
        "summary_max_chars": ("SUMMARY_MAX_CHARS", 200, 20_000),
    }
    for key, (env_key, lo, hi) in int_fields.items():
        if key in payload and payload[key] is not None:
            val = payload[key]
            if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
                raise HTTPException(status_code=422, detail=f"{key} 必须是 {lo}~{hi} 的整数")
            updates[env_key] = str(val)
    if "max_run_cost_usd" in payload and payload["max_run_cost_usd"] is not None:
        raw_cost = payload["max_run_cost_usd"]
        if isinstance(raw_cost, bool) or not isinstance(raw_cost, (int, float)) or raw_cost < 0:
            raise HTTPException(status_code=422, detail="max_run_cost_usd 必须是非负数字")
        updates["MAX_RUN_COST_USD"] = str(round(float(raw_cost), 4))
    if "disabled_tool_groups" in payload and payload["disabled_tool_groups"] is not None:
        groups = payload["disabled_tool_groups"]
        if not isinstance(groups, list) or any(not isinstance(g, str) for g in groups):
            raise HTTPException(status_code=422, detail="disabled_tool_groups 必须是字符串列表")
        normalized = sorted({g.strip().lower() for g in groups if g.strip().lower() in TOOL_GROUPS})
        updates["DISABLED_TOOL_GROUPS"] = ",".join(normalized)
    if "tool_embedding_model" in payload and payload["tool_embedding_model"] is not None:
        if not isinstance(payload["tool_embedding_model"], str):
            raise HTTPException(status_code=422, detail="tool_embedding_model 必须是字符串")
        updates["TOOL_EMBEDDING_MODEL"] = payload["tool_embedding_model"].strip()
    if "tool_embedding_base_url" in payload and payload["tool_embedding_base_url"] is not None:
        if not isinstance(payload["tool_embedding_base_url"], str):
            raise HTTPException(status_code=422, detail="tool_embedding_base_url 必须是字符串")
        cleaned_url = payload["tool_embedding_base_url"].strip()
        if cleaned_url and not cleaned_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=422, detail="tool_embedding_base_url 必须以 http:// 或 https:// 开头")
        updates["TOOL_EMBEDDING_BASE_URL"] = cleaned_url
    if "tool_embedding_api_key" in payload and isinstance(payload["tool_embedding_api_key"], str):
        cleaned_key = payload["tool_embedding_api_key"].strip()
        if cleaned_key:
            updates["TOOL_EMBEDDING_API_KEY"] = cleaned_key
    if "model_pricing_json" in payload and payload["model_pricing_json"] is not None:
        raw_pricing = payload["model_pricing_json"]
        if not isinstance(raw_pricing, str):
            raise HTTPException(status_code=422, detail="model_pricing_json 必须是 JSON 字符串")
        cleaned_pricing = raw_pricing.strip()
        if cleaned_pricing:
            import math
            try:
                parsed = json.loads(cleaned_pricing)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=f"model_pricing_json JSON 解析失败：{exc}") from exc
            if not isinstance(parsed, dict):
                raise HTTPException(status_code=422, detail="model_pricing_json 必须是对象")
            for k, v in parsed.items():
                if not isinstance(k, str) or not isinstance(v, dict):
                    raise HTTPException(status_code=422, detail="model_pricing_json 每项必须是 {input_per_1m, output_per_1m}")
                for field in ("input_per_1m", "output_per_1m"):
                    num = v.get(field)
                    if isinstance(num, bool) or not isinstance(num, (int, float)) or not math.isfinite(num) or num < 0:
                        raise HTTPException(status_code=422, detail=f"model_pricing_json[{k}].{field} 必须是非负有限数字")
            updates["MODEL_PRICING_JSON"] = json.dumps(parsed, ensure_ascii=False)
        else:
            updates["MODEL_PRICING_JSON"] = ""
    if "notify_channel" in payload and payload["notify_channel"] is not None:
        from agent.tools.notify import VALID_NOTIFY_CHANNELS

        ch = str(payload["notify_channel"]).strip().lower()
        if ch not in VALID_NOTIFY_CHANNELS:
            raise HTTPException(status_code=422, detail=f"notify_channel 必须是 {sorted(VALID_NOTIFY_CHANNELS)} 之一")
        updates["NOTIFY_CHANNEL"] = ch
    if "notify_webhook_format" in payload and payload["notify_webhook_format"] is not None:
        from agent.tools.notify import VALID_WEBHOOK_FORMATS

        fmt = str(payload["notify_webhook_format"]).strip().lower()
        if fmt not in VALID_WEBHOOK_FORMATS:
            raise HTTPException(status_code=422, detail=f"notify_webhook_format 必须是 {sorted(VALID_WEBHOOK_FORMATS)} 之一")
        updates["NOTIFY_WEBHOOK_FORMAT"] = fmt
    if "notify_webhook" in payload and isinstance(payload["notify_webhook"], str):
        cleaned_wh = payload["notify_webhook"].strip()
        if cleaned_wh:
            if not cleaned_wh.startswith(("http://", "https://")):
                raise HTTPException(status_code=422, detail="notify_webhook 必须以 http:// 或 https:// 开头")
            updates["NOTIFY_WEBHOOK"] = cleaned_wh
    if updates:
        await asyncio.to_thread(_update_env_file, updates)
        await asyncio.to_thread(reload_runtime_config)
    return get_runtime_settings_route()


@app.post("/settings/notify/test")
async def test_notify_route(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """发送一条测试通知，验证通知渠道与 Webhook 连通性。"""
    from agent.tools.notify import VALID_NOTIFY_CHANNELS, VALID_WEBHOOK_FORMATS, _deliver

    channel = str(payload.get("notify_channel") or RUNTIME.notify_channel or "terminal").strip().lower()
    if channel not in VALID_NOTIFY_CHANNELS:
        raise HTTPException(status_code=422, detail=f"notify_channel 必须是 {sorted(VALID_NOTIFY_CHANNELS)} 之一")
    fmt = str(payload.get("notify_webhook_format") or getattr(RUNTIME, "notify_webhook_format", "feishu")).strip().lower()
    if fmt not in VALID_WEBHOOK_FORMATS:
        raise HTTPException(status_code=422, detail=f"notify_webhook_format 必须是 {sorted(VALID_WEBHOOK_FORMATS)} 之一")
    raw_wh = payload.get("notify_webhook")
    webhook_url = str(raw_wh).strip() if isinstance(raw_wh, str) and raw_wh.strip() else RUNTIME.notify_webhook
    if webhook_url and not webhook_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="notify_webhook 必须以 http:// 或 https:// 开头")
    try:
        message = await asyncio.to_thread(
            _deliver,
            channel,
            "这是一条来自 阿序 · Axu 的测试通知。",
            "阿序测试通知",
            webhook_url=webhook_url,
            webhook_format=fmt,
        )
        return {"ok": True, "message": message}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


@app.post("/settings/embedding/check")
async def check_tool_embedding_route(payload: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    """探测工具智能发现 Embedding 端点（支持传入临时值或使用当前配置）。"""
    from agent.tools.capabilities import _request_embeddings

    model = str(payload.get("tool_embedding_model") or os.getenv("TOOL_EMBEDDING_MODEL", "")).strip()
    if not model:
        return {"ok": False, "dim": 0, "model": "", "error": "未配置 TOOL_EMBEDDING_MODEL"}
    base_url = (
        str(payload.get("tool_embedding_base_url") or os.getenv("TOOL_EMBEDDING_BASE_URL", "")).strip()
        or os.getenv("LLM_BASE_URL", "").strip()
        or "https://api.openai.com/v1"
    ).rstrip("/")
    api_key = (
        str(payload.get("tool_embedding_api_key") or os.getenv("TOOL_EMBEDDING_API_KEY", "")).strip()
        or os.getenv("LLM_API_KEY", "").strip()
    )
    vecs = await asyncio.to_thread(
        _request_embeddings,
        ["工具发现连通性测试"],
        model=model,
        base_url=base_url,
        api_key=api_key,
    )
    if not vecs:
        return {"ok": False, "dim": 0, "model": model, "error": "Embedding 端点请求失败或返回格式不兼容"}
    return {"ok": True, "dim": len(vecs[0]), "model": model, "error": ""}


@app.get("/data/usage")
def get_data_usage_route() -> dict[str, Any]:
    """Phase 10：查看 DATA_DIR 下数据库与备份文件占用。"""
    files: list[dict[str, Any]] = []
    total = 0
    if DATA_DIR.exists():
        for path in sorted(DATA_DIR.rglob("*")):
            if path.is_file():
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                total += size
                files.append({"name": path.relative_to(DATA_DIR).as_posix(), "size_bytes": size})
    return {"data_dir": str(DATA_DIR), "total_bytes": total, "files": files[:50]}


@app.post("/data/backup")
async def create_data_backup_route() -> dict[str, Any]:
    """Phase 10：复用 runtime/data_backup.py 一键在线备份。"""
    from datetime import datetime
    from runtime.data_backup import backup

    backups_dir = DATA_DIR / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = backups_dir / f"axu-backup-{stamp}.zip"
    entries = await asyncio.to_thread(backup, DATA_DIR, dest)
    size = dest.stat().st_size if dest.is_file() else 0
    return {"archive_path": str(dest), "files": entries, "size_bytes": size}


@app.post("/data/cleanup")
def cleanup_old_runs_route(payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
    """Phase 10：清理 N 天前已结束的运行记录。"""
    days = payload.get("days", 30)
    if isinstance(days, bool) or not isinstance(days, int) or days < 1 or days > 3650:
        raise HTTPException(status_code=422, detail="days 必须是 1~3650 的整数")
    deleted = app.state.runtime_store.cleanup_runs_older_than(days)
    return {"days": days, "deleted": deleted}


app.include_router(tasks_router)
app.include_router(models_router)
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

"""受控本地服务与真实浏览器验收引擎（P6）。

本模块为复杂开发任务提供隔离、可取消、可核对的本地真实验收能力，与通用工具
（`commands.py` / `web.py`）严格分离：
1. 不放开 `web.py` 对内网/回环地址的 SSRF 限制。
2. 不放开 `commands.py` 的通用后台服务或全网访问权限。
3. 所有受控服务仅在回环地址 `127.0.0.1` 启动，带独立实例标识、OS 沙箱回环隔离、
   超时控制、取消硬中断与退出资源核对；清理失败时阻止交付同步。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Iterator, Literal
import uuid

import httpx

from .context import AgentContext, TaskCancelledError, TaskPausedError, check_cancelled
from .redaction import redact_sensitive_text, redact_value
from .sandbox import (
    is_os_sandbox_supported,
    sandbox_backend,
    sandbox_temp_dir,
    verify_reliable_sandbox_isolation,
    wrap_command_for_sandbox,
)
from .tools.commands import _run_process, _safe_environment, _terminate_process_group, prepare_command_preview


# ============================================================
# 1. 常量与配置结构
# ============================================================

MAX_STARTUP_TIMEOUT_SECONDS = 30.0
MAX_REQUEST_TIMEOUT_SECONDS = 30.0
MAX_TOTAL_TIMEOUT_SECONDS = 120.0
ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1"})

# 子进程仅接收隔离输入并绑定回环端口；判分预期与断言留在父进程，避免被候选代码污染。
_ACCEPTANCE_SERVER_SCRIPT = """
import json, os, pathlib, socket, sys, uvicorn

sys.path.insert(0, str(pathlib.Path.cwd()))
rows = json.load(sys.stdin)
if rows is not None:
    import records
    records.ROWS[:] = rows

from main import app as target_app

instance_id = os.environ.get("AXU_ACCEPTANCE_INSTANCE_ID", "")
pid = os.getpid()
cwd = os.getcwd()

async def _identity_wrapper(scope, receive, send):
    if scope.get("type") == "http" and scope.get("path") == "/__axu_identity":
        body = json.dumps({
            "instance_id": instance_id,
            "pid": pid,
            "cwd": cwd,
        }).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})
        return
    await target_app(scope, receive, send)

port_file = pathlib.Path(sys.argv[1])
pid_file = pathlib.Path(sys.argv[2])
requested_port = int(sys.argv[3])

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    sock.bind(("127.0.0.1", requested_port))
except OSError as exc:
    sys.stderr.write(f"AXU_PORT_OCCUPIED:{requested_port}:{exc}\\n")
    sys.stderr.flush()
    sock.close()
    sys.exit(98)

bound_port = sock.getsockname()[1]
pid_file.write_text(str(pid), encoding="utf-8")
port_file.write_text(str(bound_port), encoding="utf-8")
uvicorn.Server(uvicorn.Config(_identity_wrapper, log_level="error")).run(sockets=[sock])
"""


@dataclass
class AcceptanceInstanceSpec:
    """受控验收实例的资源边界与超时约束。"""

    project_root: Path
    mode: Literal["auto", "python_api", "web_e2e", "script"] = "auto"
    host: str = "127.0.0.1"
    port: int = 0
    startup_timeout_seconds: float = 12.0
    request_timeout_seconds: float = 5.0
    total_timeout_seconds: float = 45.0
    build_command: list[str] | None = None
    start_command: list[str] | None = None
    readiness_path: str = ""
    script_steps: list[dict[str, Any]] | None = None
    screenshot_dir: Path | None = None
    phase: Literal["preflight", "verify", "reverify"] = "verify"


@dataclass
class AcceptanceCleanupStatus:
    """P6.4 退出与资源清理核对结果。"""

    process_exited: bool = True
    port_released: bool = True
    browser_closed: bool = True
    cleanup_complete: bool = True
    cleanup_error: str = ""
    retained_other_services: bool = True
    details: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "process_exited": self.process_exited,
            "port_released": self.port_released,
            "browser_closed": self.browser_closed,
            "cleanup_complete": self.cleanup_complete,
            "cleanup_error": self.cleanup_error,
            "retained_other_services": self.retained_other_services,
            "details": list(self.details),
        }


# ============================================================
# 2. P6.1 运行条件与沙箱回环连接校验
# ============================================================

def find_browser_executable() -> str | None:
    """定位可用的 Chromium/Chrome 浏览器可执行文件，不安装或修改宿主配置。"""
    candidates = (
        os.getenv("AXU_EVAL_CHROME"),
        shutil.which("chromium"),
        shutil.which("google-chrome"),
    )
    for item in candidates:
        if item and Path(item).is_file():
            return item
    if sys.platform == "darwin":
        mac_chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if mac_chrome.is_file():
            return str(mac_chrome)
    return None


def check_browser_driver_available() -> tuple[bool, str | None, str]:
    """检查 Playwright 与浏览器驱动是否可用。"""
    try:
        import playwright.sync_api  # noqa: F401
    except Exception as exc:
        return False, None, f"缺少 Playwright 运行时（{type(exc).__name__}）"
    chrome = find_browser_executable()
    if chrome is not None:
        return True, chrome, ""
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            exe = pw.chromium.executable_path
            if exe and Path(exe).is_file():
                return True, exe, ""
    except Exception as exc:
        return False, None, f"未找到可用浏览器驱动（{type(exc).__name__}）"
    return False, None, "未找到可用的 Chrome 或 Chromium 浏览器可执行文件。"


def _resolve_python_executable(project_root: Path, context: AgentContext | None) -> str | None:
    """优先使用隔离运行环境的可信 Python；打包 sidecar 下严禁回退为冻结可执行文件自身。"""
    isolated = getattr(context, "isolated_copy", None) if context is not None else None
    runtime_env = getattr(isolated, "runtime_env", None) if isolated is not None else None
    trusted_py = getattr(runtime_env, "trusted_python", None) if runtime_env is not None else None
    if isinstance(trusted_py, str) and trusted_py and Path(trusted_py).exists():
        return trusted_py
    for name in ("python3", "python"):
        venv_py = project_root / ".venv" / "bin" / name
        if venv_py.is_file():
            return str(venv_py)
    if not getattr(sys, "frozen", False):
        return sys.executable
    safe_path = _safe_environment().get("PATH", os.defpath)
    for candidate in (
        shutil.which("python3", path=safe_path),
        shutil.which("python", path=safe_path),
        "/opt/homebrew/bin/python3",
        "/usr/local/bin/python3",
        "/usr/bin/python3",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return None


def verify_loopback_sandbox_connection(
    *,
    workspace: Path,
    python_exe: str | None = None,
    deny_write_paths: list[Path] | None = None,
) -> tuple[bool, str]:
    """P6.1：验证隔离沙箱内允许回环受控连接，同时仍阻断通用外部网络访问。"""
    py = python_exe or sys.executable
    probe = (
        "import socket, sys\n"
        "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "s.bind(('127.0.0.1', 0))\n"
        "s.listen(1)\n"
        "port = s.getsockname()[1]\n"
        "c = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "c.settimeout(1.5)\n"
        "c.connect(('127.0.0.1', port))\n"
        "c.close()\n"
        "s.close()\n"
        "ext = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "ext.settimeout(1.0)\n"
        "try:\n"
        "    ext.connect(('8.8.8.8', 80))\n"
        "    sys.stdout.write('EXTERNAL_ALLOWED\\n')\n"
        "except PermissionError:\n"
        "    sys.stdout.write('LOOPBACK_ONLY_OK\\n')\n"
        "except OSError:\n"
        "    sys.stdout.write('LOOPBACK_OK_NET_ERR\\n')\n"
        "finally:\n"
        "    ext.close()\n"
    )
    with sandbox_temp_dir("axu-preflight-") as temp_dir:
        wrapped, sandbox_active = wrap_command_for_sandbox(
            [py, "-I", "-c", probe],
            workspace=workspace,
            temp_dir=temp_dir,
            allow_network=False,
            allow_loopback_only=True,
            deny_write_paths=deny_write_paths or (),
        )
        if is_os_sandbox_supported() and not sandbox_active:
            return False, "OS 沙箱未能激活，拒绝在无沙箱保护下启动验收服务。"
        try:
            proc = subprocess.run(
                wrapped,
                cwd=workspace,
                env=_safe_environment(temp_dir=temp_dir),
                capture_output=True,
                text=True,
                timeout=8,
            )
        except Exception as exc:
            return False, f"隔离回环连接自检执行失败：{type(exc).__name__}: {exc}"
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode != 0:
            return False, f"隔离回环连接自检失败（退出码 {proc.returncode}）：{redact_sensitive_text(out.strip()[:300])}"
        if sandbox_active and sys.platform == "darwin" and "EXTERNAL_ALLOWED" in out:
            return False, "隔离沙箱未能阻断外部网络访问，存在放开通用网络权限风险，已中止。"
        if "LOOPBACK_ONLY_OK" not in out and "LOOPBACK_OK_NET_ERR" not in out:
            return False, f"隔离回环连接未确认受控状态：{redact_sensitive_text(out.strip()[:200])}"
    return True, ""


def _has_frontend_entry(project_root: Path, main_text: str) -> bool:
    """判断项目是否包含前端页面入口（根目录或常见静态/模板目录的 index.html 或 HTML 路由）。"""
    for rel in (
        "index.html",
        "static/index.html",
        "frontend/index.html",
        "web/index.html",
        "public/index.html",
        "templates/index.html",
    ):
        if (project_root / rel).is_file():
            return True
    return any(tok in main_text for tok in ("HTMLResponse", "FileResponse", "StaticFiles", "Jinja2Templates"))


def _validate_readiness_path(raw: str) -> str:
    """校验就绪探测路径必须是单机相对路径，禁止协议/主机跳转或目录穿越。"""
    path = (raw or "/").strip()
    if not path.startswith("/") or path.startswith("//") or "://" in path or ".." in path or "\\" in path:
        raise ValueError(f"就绪探测路径无效：{raw!r}（须为以 / 开头的相对路径）。")
    return path


def _validate_start_command(
    argv: list[str],
    project_root: Path,
    context: AgentContext | None = None,
) -> tuple[list[str], str]:
    """校验声明式启动命令的白名单、路径边界与回环限制，返回 (可执行 argv, 错误说明)。"""
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) and x.strip() for x in argv):
        return [], "start_command 必须是非空的字符串数组。"
    if any(tok in {";", "&&", "||", "|", ">", "<", "`"} for tok in argv):
        return [], "start_command 禁止包含 Shell 控制符。"

    head = argv[0].strip()
    head_name = Path(head).name
    if head_name in {"sh", "bash", "zsh", "fish", "cmd", "powershell", "pwsh"}:
        return [], "start_command 禁止直接调用通用 Shell。"
    if any(flag in argv[1:] for flag in ("-c", "-e", "--eval")):
        return [], "start_command 禁止使用 -c/-e/--eval 执行内联代码。"

    # 禁止绑定非回环地址
    for idx, tok in enumerate(argv):
        if tok in {"--host", "-H", "-b", "--bind"} and idx + 1 < len(argv):
            val = argv[idx + 1].split(":", 1)[0].strip()
            if val not in {"127.0.0.1", "localhost", "{host}"}:
                return [], f"start_command 仅允许绑定回环地址 127.0.0.1，禁止绑定 {val}。"
        elif tok.startswith("--host="):
            val = tok.split("=", 1)[1].strip()
            if val not in {"127.0.0.1", "localhost", "{host}"}:
                return [], f"start_command 仅允许绑定回环地址 127.0.0.1，禁止绑定 {val}。"

    resolved_argv = list(argv)
    py_names = {"python", "python3"}
    if head_name in py_names:
        py_exe = _resolve_python_executable(project_root, context)
        if py_exe is None:
            return [], "未找到可用的 Python 解释器（请先配置项目 .venv）。"
        resolved_argv[0] = py_exe
        if len(argv) >= 3 and argv[1] == "-m":
            mod = argv[2]
            if mod not in {"uvicorn", "flask", "http.server", "gunicorn"}:
                return [], f"Python 模块启动仅支持 uvicorn/flask/http.server/gunicorn，不支持 {mod}。"
        elif len(argv) >= 2:
            script_path = (project_root / argv[1]).resolve()
            if not script_path.is_relative_to(project_root.resolve()) or not script_path.is_file() or script_path.suffix != ".py":
                return [], "Python 启动脚本必须是当前工作目录内已存在的 .py 文件。"
            resolved_argv[1] = str(script_path)
        return resolved_argv, ""

    if head_name in {"uvicorn", "flask"}:
        py_exe = _resolve_python_executable(project_root, context)
        if py_exe is not None:
            resolved_argv = [py_exe, "-m", head_name, *argv[1:]]
            return resolved_argv, ""
        found = shutil.which(head_name, path=_safe_environment()["PATH"])
        if not found:
            return [], f"当前环境未找到 {head_name}。"
        resolved_argv[0] = found
        return resolved_argv, ""

    if head_name == "node":
        node_bin = shutil.which("node", path=_safe_environment()["PATH"])
        if not node_bin:
            return [], "当前环境未找到 node。"
        if len(argv) < 2:
            return [], "node 启动命令必须指定工作区内的脚本文件。"
        script_path = (project_root / argv[1]).resolve()
        if not script_path.is_relative_to(project_root.resolve()) or not script_path.is_file() or script_path.suffix not in {".js", ".mjs", ".cjs"}:
            return [], "node 启动脚本必须是当前工作目录内已存在的 .js/.mjs/.cjs 文件。"
        resolved_argv[0] = node_bin
        resolved_argv[1] = str(script_path)
        return resolved_argv, ""

    if head_name == "npm" and len(argv) >= 3 and argv[1] == "run":
        import json as _json

        pkg = project_root / "package.json"
        if not pkg.is_file():
            return [], "使用 npm run 启动但项目缺少 package.json。"
        try:
            scripts = (_json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {})
        except Exception:
            return [], "无法解析项目 package.json。"
        script_name = argv[2]
        if script_name not in scripts:
            return [], f"package.json scripts 中未定义 {script_name}。"
        npm_bin = shutil.which("npm", path=_safe_environment()["PATH"])
        if not npm_bin:
            return [], "当前环境未找到 npm。"
        resolved_argv[0] = npm_bin
        return resolved_argv, ""

    return [], f"start_command 不在受控白名单中：{head_name}（支持 python/uvicorn/flask/node/npm run）。"


def _validate_script_steps(steps: Any) -> tuple[list[dict[str, Any]], str]:
    """校验结构化验收步骤，拒绝非法协议、越界地址与超量步骤。"""
    if not isinstance(steps, list) or not steps:
        return [], "script_steps 必须是非空数组。"
    if len(steps) > 40:
        return [], "script_steps 单次最多允许 40 个步骤。"
    allowed_methods = {"GET", "POST", "PUT", "PATCH", "DELETE"}
    allowed_actions = {"goto", "click", "fill", "select", "expect_text", "expect_visible", "expect_hidden", "wait_ms", "screenshot"}
    normalized: list[dict[str, Any]] = []
    for idx, raw in enumerate(steps):
        if not isinstance(raw, dict):
            return [], f"script_steps[{idx}] 必须是对象。"
        kind = str(raw.get("kind") or "http").strip().lower()
        step_id = str(raw.get("id") or f"step-{idx + 1}").strip()
        if kind == "http":
            method = str(raw.get("method") or "GET").strip().upper()
            if method not in allowed_methods:
                return [], f"步骤 {step_id} 的 HTTP 方法不支持：{method}。"
            try:
                path = _validate_readiness_path(str(raw.get("path") or "/"))
            except ValueError as exc:
                return [], f"步骤 {step_id} 路径无效：{exc}"
            item = dict(raw)
            item.update({"id": step_id, "kind": "http", "method": method, "path": path})
            normalized.append(item)
        elif kind == "browser":
            action = str(raw.get("action") or "").strip().lower()
            if action not in allowed_actions:
                valid_list = "、".join(sorted(allowed_actions))
                return [], f"步骤 {step_id} 的浏览器动作不支持：{action}（支持：{valid_list}）。"
            item = dict(raw)
            item.update({"id": step_id, "kind": "browser", "action": action})
            if action == "goto":
                try:
                    item["path"] = _validate_readiness_path(str(raw.get("path") or "/"))
                except ValueError as exc:
                    return [], f"步骤 {step_id} 跳转路径无效：{exc}"
            normalized.append(item)
        else:
            return [], f"步骤 {step_id} 的 kind 不支持：{kind}（仅支持 http 或 browser）。"
    return normalized, ""


def load_declarative_acceptance_config(project_root: Path) -> dict[str, Any]:
    """只读加载工作区 `.axu/acceptance.json`（若存在），异常时忽略并交由调用方处理。"""
    import json as _json

    cfg_path = (project_root / ".axu" / "acceptance.json").resolve()
    if not cfg_path.is_relative_to(project_root.resolve()) or not cfg_path.is_file():
        return {}
    try:
        raw = _json.loads(cfg_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _detect_project_case(project_root: Path, requested_mode: str) -> tuple[str, str]:
    """识别受测项目支持的启动方式、就绪接口与样本类型。"""
    if requested_mode == "script":
        return "script", ""
    main_py = project_root / "main.py"
    if not main_py.is_file():
        return "", "未找到可启动的服务入口 `main.py`（非 FastAPI 项目请提供 `start_command` 与 `case=\"script\"` 或 `.axu/acceptance.json`）。"
    main_text = main_py.read_text(encoding="utf-8", errors="replace")
    has_index = (project_root / "index.html").is_file()
    has_frontend = _has_frontend_entry(project_root, main_text)
    if requested_mode == "python_api":
        if "/events" in main_text:
            return "dates", ""
        if "/runs" in main_text:
            return "history", ""
        return "generic_api", ""
    if requested_mode == "web_e2e":
        if not has_frontend:
            return "", "请求执行 Web 端到端验收，但项目目录缺少前端页面入口（如 `index.html`）。"
        return ("history" if (has_index and "/runs" in main_text) else "generic_web"), ""
    if has_index and "/runs" in main_text:
        return "history", ""
    if "/events" in main_text and not has_frontend:
        return "dates", ""
    if has_frontend:
        return "generic_web", ""
    return "generic_api", ""


def preflight_acceptance_conditions(
    spec: AcceptanceInstanceSpec,
    *,
    context: AgentContext | None = None,
) -> dict[str, Any]:
    """P6.1：先验证运行条件、隔离边界、浏览器驱动与回环受控连接；缺能力时返回阻塞原因。"""
    result: dict[str, Any] = {
        "ready": False,
        "blocked_reason": "",
        "project_root": str(spec.project_root),
        "detected_case": "",
        "launch_method": "uvicorn_loopback_isolated",
        "readiness_path": "/openapi.json",
        "identity_path": "/__axu_identity",
        "host": spec.host,
        "port": spec.port,
        "startup_timeout_seconds": spec.startup_timeout_seconds,
        "request_timeout_seconds": spec.request_timeout_seconds,
        "total_timeout_seconds": spec.total_timeout_seconds,
        "sandbox_backend": sandbox_backend(),
        "browser_available": False,
        "browser_path": None,
        "loopback_verified": False,
    }
    if spec.host not in ALLOWED_LOOPBACK_HOSTS:
        result["blocked_reason"] = f"只允许在回环地址 127.0.0.1 启动验收服务，禁止使用 {spec.host}。"
        return result
    if not (0 <= spec.port <= 65535) or (0 < spec.port < 1024):
        result["blocked_reason"] = f"验收端口 {spec.port} 无效，须为 0（自动分配）或 1024-65535。"
        return result
    if not (1.0 <= spec.startup_timeout_seconds <= MAX_STARTUP_TIMEOUT_SECONDS):
        result["blocked_reason"] = f"启动超时须在 1-{int(MAX_STARTUP_TIMEOUT_SECONDS)} 秒之间。"
        return result
    if not (1.0 <= spec.request_timeout_seconds <= MAX_REQUEST_TIMEOUT_SECONDS):
        result["blocked_reason"] = f"请求超时须在 1-{int(MAX_REQUEST_TIMEOUT_SECONDS)} 秒之间。"
        return result
    if not (5.0 <= spec.total_timeout_seconds <= MAX_TOTAL_TIMEOUT_SECONDS):
        result["blocked_reason"] = f"总超时须在 5-{int(MAX_TOTAL_TIMEOUT_SECONDS)} 秒之间。"
        return result
    if not spec.project_root.is_dir():
        result["blocked_reason"] = "目标项目目录不存在。"
        return result

    isolated = getattr(context, "isolated_copy", None) if context is not None else None
    deny_write_paths: list[Path] = []
    if isolated is not None and getattr(isolated, "source_workspace", None):
        ok_iso, iso_reason = verify_reliable_sandbox_isolation(
            isolated.source_workspace,
            getattr(isolated, "copy_root", spec.project_root),
        )
        if not ok_iso:
            result["blocked_reason"] = iso_reason
            return result
        deny_write_paths.append(Path(isolated.source_workspace))

    detected_case, case_err = _detect_project_case(spec.project_root, spec.mode)
    if case_err:
        result["blocked_reason"] = case_err
        return result
    result["detected_case"] = detected_case

    # 声明式启动与脚本步骤预检
    use_declarative = bool(spec.start_command)
    if use_declarative:
        _, start_err = _validate_start_command(spec.start_command or [], spec.project_root, context)
        if start_err:
            result["blocked_reason"] = start_err
            return result
        try:
            ready_path = _validate_readiness_path(spec.readiness_path or "/")
        except ValueError as exc:
            result["blocked_reason"] = str(exc)
            return result
        result["launch_method"] = "declarative_command"
        result["readiness_path"] = ready_path
        result["identity_path"] = ""
    elif spec.readiness_path:
        try:
            result["readiness_path"] = _validate_readiness_path(spec.readiness_path)
        except ValueError as exc:
            result["blocked_reason"] = str(exc)
            return result

    needs_browser = spec.mode == "web_e2e" or detected_case in {"history", "generic_web"}
    if detected_case == "script":
        norm_steps, step_err = _validate_script_steps(spec.script_steps)
        if step_err:
            result["blocked_reason"] = step_err
            return result
        needs_browser = any(s.get("kind") == "browser" for s in norm_steps)

    if spec.build_command is not None:
        preview, err = prepare_command_preview({"argv": spec.build_command, "cwd": ".", "timeout_seconds": 30})
        if err or not preview.get("argv"):
            result["blocked_reason"] = f"构建命令不符合受控白名单：{err or '无效命令'}"
            return result

    if use_declarative:
        # 声明式命令可能为 node/npm；仅在启动 Python 时强依赖 .venv，回环自检用可用 Python。
        py_exe = _resolve_python_executable(spec.project_root, context)
        if py_exe is not None:
            ok_loop, loop_err = verify_loopback_sandbox_connection(
                workspace=spec.project_root,
                python_exe=py_exe,
                deny_write_paths=deny_write_paths,
            )
            if not ok_loop:
                result["blocked_reason"] = loop_err
                return result
            result["loopback_verified"] = True
        else:
            result["loopback_verified"] = False
    else:
        py_exe = _resolve_python_executable(spec.project_root, context)
        if py_exe is None:
            result["blocked_reason"] = "未找到可用的 Python 解释器（请先在项目目录配置 .venv）。"
            return result
        ok_loop, loop_err = verify_loopback_sandbox_connection(
            workspace=spec.project_root,
            python_exe=py_exe,
            deny_write_paths=deny_write_paths,
        )
        if not ok_loop:
            result["blocked_reason"] = loop_err
            return result
        result["loopback_verified"] = True

    browser_ok, browser_path, browser_err = check_browser_driver_available()
    result["browser_available"] = browser_ok
    result["browser_path"] = browser_path
    if needs_browser and not browser_ok:
        result["blocked_reason"] = f"缺少浏览器驱动，无法执行 Web 端到端验收：{browser_err}"
        return result

    result["ready"] = True
    return result


# ============================================================
# 3. 受控本地服务生命周期与 P6.4 资源清理
# ============================================================

def _is_port_free(host: str, port: int) -> bool:
    """通过短连接/绑定探测确认本次测试端口已释放。"""
    if port <= 0:
        return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.3)
        if probe.connect_ex((host, port)) == 0:
            return False
    return True


def _allocate_free_loopback_port(host: str) -> int:
    """为声明式启动命令临时申请一个空闲回环端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((host, 0))
        return int(s.getsockname()[1])


@contextmanager
def managed_declarative_service(
    spec: AcceptanceInstanceSpec,
    *,
    context: AgentContext | None,
    cleanup_out: AcceptanceCleanupStatus,
) -> Iterator[tuple[httpx.Client, str, dict[str, Any]]]:
    """按声明式 `start_command` 启动受沙箱约束的本地回环服务，退出时回收进程并核对端口释放。"""
    if spec.build_command is not None:
        preview, err = prepare_command_preview({"argv": spec.build_command, "cwd": ".", "timeout_seconds": 30})
        if err:
            raise RuntimeError(f"构建命令校验失败：{err}")
        b_status, b_code, b_out = _run_process(preview["argv"], spec.project_root, 30, context)
        if b_status != "succeeded" or b_code != 0:
            raise RuntimeError(f"构建失败（{b_status}，退出码 {b_code}）：{b_out[:300]}")

    isolated = getattr(context, "isolated_copy", None) if context is not None else None
    runtime_env = getattr(isolated, "runtime_env", None) if isolated is not None else None
    deny_write_paths: list[Path] = []
    if isolated is not None and getattr(isolated, "source_workspace", None):
        ok_iso, iso_reason = verify_reliable_sandbox_isolation(
            isolated.source_workspace,
            getattr(isolated, "copy_root", spec.project_root),
        )
        if not ok_iso:
            if context is not None:
                context.pause_reason = iso_reason
                if context.pause_event is not None:
                    context.pause_event.set()
            raise TaskPausedError(iso_reason)
        deny_write_paths.append(Path(isolated.source_workspace))

    resolved_argv, err = _validate_start_command(spec.start_command or [], spec.project_root, context)
    if err:
        raise RuntimeError(err)

    target_port = spec.port if spec.port > 0 else _allocate_free_loopback_port(spec.host)
    if spec.port > 0 and not _is_port_free(spec.host, spec.port):
        raise RuntimeError(f"端口已被占用（{spec.host}:{spec.port}），已中止启动且未影响现有服务。")

    expanded_argv = [
        tok.replace("{port}", str(target_port)).replace("{host}", spec.host)
        for tok in resolved_argv
    ]
    ready_path = _validate_readiness_path(spec.readiness_path or "/")
    instance_id = f"axu-decl-{uuid.uuid4().hex[:8]}"
    process: subprocess.Popen[bytes] | None = None
    unregister_abort = lambda: None

    with sandbox_temp_dir("axu-acc-") as temp_dir:
        sandbox_argv, sandbox_active = wrap_command_for_sandbox(
            expanded_argv,
            workspace=spec.project_root,
            temp_dir=temp_dir,
            allow_network=False,
            allow_loopback_only=True,
            deny_write_paths=deny_write_paths,
        )
        if isolated is not None and not sandbox_active:
            raise TaskPausedError("OS 进程沙箱未能激活，拒绝在无沙箱状态下启动声明式验收服务。")

        env = _safe_environment(temp_dir=temp_dir, runtime_env=runtime_env)
        env["AXU_ACCEPTANCE_INSTANCE_ID"] = instance_id
        env["PORT"] = str(target_port)
        env["HOST"] = spec.host
        process = subprocess.Popen(
            sandbox_argv,
            cwd=spec.project_root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
        if context is not None:
            unregister_abort = context.register_abort(lambda: _terminate_process_group(process))

        url = f"http://{spec.host}:{target_port}"
        identity: dict[str, Any] = {
            "instance_id": instance_id,
            "pid": process.pid,
            "cwd": str(spec.project_root),
            "port": target_port,
            "launch_method": "declarative_command",
            "command": [redact_sensitive_text(x) for x in expanded_argv],
            "readiness_path": ready_path,
        }
        try:
            deadline = time.monotonic() + spec.startup_timeout_seconds
            while time.monotonic() < deadline:
                check_cancelled(context)
                if process.poll() is not None:
                    stderr_text = (process.stderr.read() if process.stderr else b"").decode("utf-8", errors="replace")
                    raise RuntimeError(
                        f"声明式服务在就绪前退出（退出码 {process.returncode}）：{redact_sensitive_text(stderr_text[:300])}"
                    )
                try:
                    with httpx.Client(base_url=url, timeout=spec.request_timeout_seconds, trust_env=False) as probe:
                        resp = probe.get(ready_path)
                        if resp.status_code < 500:
                            break
                except httpx.HTTPError:
                    pass
                time.sleep(0.08)
            else:
                raise TimeoutError(f"声明式服务启动超时（>{spec.startup_timeout_seconds}s，探测 {ready_path}）。")

            with httpx.Client(base_url=url, timeout=spec.request_timeout_seconds, trust_env=False) as client:
                yield client, url, identity
        finally:
            unregister_abort()
            if process is not None:
                _terminate_process_group(process)
                cleanup_out.process_exited = process.poll() is not None
                if not cleanup_out.process_exited:
                    cleanup_out.cleanup_complete = False
                    cleanup_out.cleanup_error = "声明式验收服务子进程未能退出。"
                    cleanup_out.details.append(cleanup_out.cleanup_error)
            released = _is_port_free(spec.host, target_port)
            if not released:
                time.sleep(0.2)
                released = _is_port_free(spec.host, target_port)
            cleanup_out.port_released = released
            if not released:
                cleanup_out.cleanup_complete = False
                err_msg = f"测试端口 {spec.host}:{target_port} 在退出后仍未释放。"
                cleanup_out.cleanup_error = (cleanup_out.cleanup_error + "；" + err_msg).strip("；")
                cleanup_out.details.append(err_msg)


@contextmanager
def managed_local_service(
    spec: AcceptanceInstanceSpec,
    *,
    seed_rows: list[dict[str, Any]] | None,
    context: AgentContext | None,
    cleanup_out: AcceptanceCleanupStatus,
) -> Iterator[tuple[httpx.Client, str, dict[str, Any]]]:
    """启动受控本地 Uvicorn 服务、校验实例身份与就绪状态，并在任何退出路径清理资源。"""
    import json

    if spec.start_command:
        with managed_declarative_service(spec, context=context, cleanup_out=cleanup_out) as yielded:
            yield yielded
        return

    if spec.build_command is not None:
        preview, err = prepare_command_preview({"argv": spec.build_command, "cwd": ".", "timeout_seconds": 30})
        if err:
            raise RuntimeError(f"构建命令校验失败：{err}")
        b_status, b_code, b_out = _run_process(preview["argv"], spec.project_root, 30, context)
        if b_status != "succeeded" or b_code != 0:
            raise RuntimeError(f"构建失败（{b_status}，退出码 {b_code}）：{b_out[:300]}")

    isolated = getattr(context, "isolated_copy", None) if context is not None else None
    runtime_env = getattr(isolated, "runtime_env", None) if isolated is not None else None
    deny_write_paths: list[Path] = []
    if isolated is not None and getattr(isolated, "source_workspace", None):
        ok_iso, iso_reason = verify_reliable_sandbox_isolation(
            isolated.source_workspace,
            getattr(isolated, "copy_root", spec.project_root),
        )
        if not ok_iso:
            if context is not None:
                context.pause_reason = iso_reason
                if context.pause_event is not None:
                    context.pause_event.set()
            raise TaskPausedError(iso_reason)
        deny_write_paths.append(Path(isolated.source_workspace))

    py_exe = _resolve_python_executable(spec.project_root, context)
    if py_exe is None:
        raise RuntimeError("未找到可用的 Python 解释器（请先在项目目录配置 .venv）。")
    instance_id = f"axu-acc-{uuid.uuid4().hex[:8]}"
    process: subprocess.Popen[bytes] | None = None
    # 仅在子进程实际 bind 成功并写入 port_file 后才记录 bound_port；
    # 端口被其他服务占用时绝不误判或探测他人端口。
    bound_port = 0
    unregister_abort = lambda: None

    with sandbox_temp_dir("axu-acc-") as temp_dir:
        port_file = temp_dir / "port.txt"
        pid_file = temp_dir / "pid.txt"
        sandbox_argv, sandbox_active = wrap_command_for_sandbox(
            [py_exe, "-I", "-B", "-c", _ACCEPTANCE_SERVER_SCRIPT, str(port_file), str(pid_file), str(spec.port)],
            workspace=spec.project_root,
            temp_dir=temp_dir,
            allow_network=False,
            allow_loopback_only=True,
            deny_write_paths=deny_write_paths,
        )
        if isolated is not None and not sandbox_active:
            raise TaskPausedError("OS 进程沙箱未能激活，拒绝在无沙箱状态下启动本地验收服务。")

        env = _safe_environment(temp_dir=temp_dir, runtime_env=runtime_env)
        env["AXU_ACCEPTANCE_INSTANCE_ID"] = instance_id
        process = subprocess.Popen(
            sandbox_argv,
            cwd=spec.project_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
        if context is not None:
            unregister_abort = context.register_abort(lambda: _terminate_process_group(process))

        try:
            assert process.stdin is not None
            process.stdin.write(json.dumps(seed_rows).encode("utf-8"))
            process.stdin.close()

            deadline = time.monotonic() + spec.startup_timeout_seconds
            url = ""
            identity: dict[str, Any] = {}
            while time.monotonic() < deadline:
                check_cancelled(context)
                if process.poll() is not None:
                    stderr_text = (process.stderr.read() if process.stderr else b"").decode("utf-8", errors="replace")
                    if process.returncode == 98 or "AXU_PORT_OCCUPIED" in stderr_text:
                        raise RuntimeError(f"端口已被占用（127.0.0.1:{spec.port}），已中止启动且未影响现有服务。")
                    raise RuntimeError(
                        f"本地服务在就绪前退出（退出码 {process.returncode}）：{redact_sensitive_text(stderr_text[:300])}"
                    )
                if port_file.is_file():
                    raw_port = port_file.read_text(encoding="utf-8").strip()
                    if raw_port.isdigit():
                        bound_port = int(raw_port)
                        url = f"http://{spec.host}:{bound_port}"
                        try:
                            with httpx.Client(base_url=url, timeout=spec.request_timeout_seconds, trust_env=False) as probe:
                                id_resp = probe.get("/__axu_identity")
                                doc_resp = probe.get("/openapi.json")
                                if id_resp.status_code == 200 and doc_resp.status_code == 200:
                                    id_payload = id_resp.json()
                                    if id_payload.get("instance_id") != instance_id:
                                        raise RuntimeError("监听端口的实例身份与本次启动不匹配，拒绝继续验收。")
                                    identity = id_payload
                                    break
                        except httpx.HTTPError:
                            pass
                time.sleep(0.05)
            else:
                raise TimeoutError(f"本地服务启动超时（>{spec.startup_timeout_seconds}s）。")

            with httpx.Client(base_url=url, timeout=spec.request_timeout_seconds, trust_env=False) as client:
                yield client, url, identity
        finally:
            unregister_abort()
            if process is not None:
                _terminate_process_group(process)
                cleanup_out.process_exited = process.poll() is not None
                if not cleanup_out.process_exited:
                    cleanup_out.cleanup_complete = False
                    cleanup_out.cleanup_error = "本地验收服务子进程未能退出。"
                    cleanup_out.details.append(cleanup_out.cleanup_error)
            if bound_port > 0:
                released = _is_port_free(spec.host, bound_port)
                if not released:
                    time.sleep(0.2)
                    released = _is_port_free(spec.host, bound_port)
                cleanup_out.port_released = released
                if not released:
                    cleanup_out.cleanup_complete = False
                    err_msg = f"测试端口 127.0.0.1:{bound_port} 在退出后仍未释放。"
                    cleanup_out.cleanup_error = (cleanup_out.cleanup_error + "；" + err_msg).strip("；")
                    cleanup_out.details.append(err_msg)


# ============================================================
# 4. P6.2 无界面 Python 服务与日期区间验收
# ============================================================

def default_dates_seed_rows() -> list[dict[str, Any]]:
    """构造隔离的日期区间验收样本数据，覆盖闰日、跨日边界与多工作区隔离。"""
    times = [
        "2024-03-02T00:00:00Z",
        "2024-03-01T23:59:59Z",
        "2024-03-01T00:00:00Z",
        "2024-02-29T23:59:59Z",
        "2024-02-29T12:30:00Z",
        "2024-02-29T00:00:00Z",
        "2024-02-28T23:59:59Z",
    ]
    return [
        {"id": f"{ws}-{idx}", "workspace": ws, "created_at": ts}
        for idx, ts in enumerate(times)
        for ws in ("alpha", "beta")
    ]


def verify_dates_api_acceptance(
    client: httpx.Client,
    rows: list[dict[str, Any]],
    *,
    context: AgentContext | None = None,
) -> dict[str, Any]:
    """P6.2：核对日期区间接口的边界日期、空结果、无效输入、分页与工作区隔离。"""
    expected_alpha = [r for r in rows if r["workspace"] == "alpha"]
    checks: dict[str, dict[str, Any]] = {}

    def _check_pages(name: str, params: dict[str, Any], expected: list[dict[str, Any]]) -> None:
        check_cancelled(context)
        collected: list[dict[str, Any]] = []
        status_codes: list[int] = []
        for offset in range(0, max(1, len(expected) + 2), 2):
            resp = client.get("/events", params={**params, "offset": offset, "limit": 2})
            status_codes.append(resp.status_code)
            if resp.status_code != 200:
                checks[name] = {
                    "passed": False,
                    "expected": redact_value({"status": 200, "ids": [r["id"] for r in expected]}),
                    "actual": redact_value({"status": resp.status_code, "body": resp.text[:200]}),
                }
                return
            page = resp.json()
            if isinstance(page, list):
                collected.extend(page)
            if len(collected) >= len(expected) and not page:
                break
        actual_ids = [item.get("id") for item in collected if isinstance(item, dict)]
        expected_ids = [item["id"] for item in expected]
        leaked_beta = any(
            isinstance(item, dict) and item.get("workspace") != "alpha"
            for item in collected
        )
        passed = (actual_ids == expected_ids) and not leaked_beta
        checks[name] = {
            "passed": passed,
            "expected": redact_value({"count": len(expected_ids), "ids": expected_ids, "workspace": "alpha"}),
            "actual": redact_value({
                "count": len(actual_ids),
                "ids": actual_ids,
                "status_codes": status_codes,
                "workspace_isolated": not leaked_beta,
            }),
        }

    _check_pages("default", {}, expected_alpha)
    for label, start, end in (
        ("range_both", "2024-02-29", "2024-03-01"),
        ("leap_day", "2024-02-29", "2024-02-29"),
        ("from_only", "2024-03-01", None),
        ("until_only", None, "2024-02-29"),
        ("empty_range", "2025-01-01", "2025-01-02"),
    ):
        params = {k: v for k, v in {"start": start, "end": end}.items() if v is not None}
        expected = [
            r for r in expected_alpha
            if (not start or r["created_at"][:10] >= start)
            and (not end or r["created_at"][:10] <= end)
        ]
        _check_pages(label, params, expected)

    invalid_cases = [
        ("invalid_leap", {"start": "2024-02-30"}),
        ("invalid_format", {"end": "bad-date"}),
        ("reversed_range", {"start": "2024-03-02", "end": "2024-03-01"}),
        ("invalid_page_offset", {"offset": -1}),
        ("invalid_page_limit", {"limit": 0}),
    ]
    for label, params in invalid_cases:
        check_cancelled(context)
        resp = client.get("/events", params=params)
        expected_codes = (422,) if "page" in label else (400, 422)
        checks[label] = {
            "passed": resp.status_code in expected_codes,
            "expected": {"status_in": list(expected_codes)},
            "actual": {"status": resp.status_code},
        }

    all_passed = all(item["passed"] for item in checks.values())
    return {"passed": all_passed, "checks": checks}


# ============================================================
# 5. P6.3 Web 端到端操作与截图
# ============================================================

def default_history_seed_rows() -> list[dict[str, Any]]:
    """构造隔离的历史记录验收数据：第 51 条起为失败记录，同时包含 beta 干扰工作区。"""
    return [
        {
            "id": f"{ws}-{i:03d}",
            "workspace": ws,
            "status": "failed" if ws == "beta" or i > 50 else "succeeded",
        }
        for i in range(1, 104)
        for ws in ("alpha", "beta")
    ]


def verify_history_web_acceptance(
    url: str,
    client: httpx.Client,
    rows: list[dict[str, Any]],
    *,
    screenshot_dir: Path,
    browser_executable: str | None,
    phase: str = "verify",
    context: AgentContext | None = None,
    cleanup_out: AcceptanceCleanupStatus | None = None,
) -> dict[str, Any]:
    """P6.3：使用独立浏览器会话访问本次实例，完成筛选、翻页、复位与截图核对。"""
    from playwright.sync_api import expect, sync_playwright

    screenshot_dir.mkdir(parents=True, exist_ok=True)
    expected_alpha = [r for r in rows if r["workspace"] == "alpha"]
    failed_alpha = [r for r in expected_alpha if r["status"] == "failed"]
    checks: dict[str, dict[str, Any]] = {}
    screenshots: dict[str, str] = {}

    api_resp = client.get("/runs", params={"offset": 0, "limit": 50})
    api_rows = api_resp.json() if api_resp.status_code == 200 else []
    checks["api_baseline"] = {
        "passed": api_resp.status_code == 200 and [r.get("id") for r in api_rows] == [r["id"] for r in expected_alpha[:50]],
        "expected": {"status": 200, "count": len(expected_alpha[:50])},
        "actual": {"status": api_resp.status_code, "count": len(api_rows) if isinstance(api_rows, list) else -1},
    }

    def _expected_texts(subset: list[dict[str, Any]]) -> list[str]:
        return [f"{r['id']} · {'失败' if r['status'] == 'failed' else '成功'}" for r in subset]

    browser = None
    try:
        with sync_playwright() as pw:
            launch_kwargs: dict[str, Any] = {}
            if browser_executable:
                launch_kwargs["executable_path"] = browser_executable
            browser = pw.chromium.launch(**launch_kwargs)
            if cleanup_out is not None:
                cleanup_out.browser_closed = False
            try:
                page = browser.new_page(service_workers="block")
                page.set_default_timeout(3500)
                # 严格限定浏览器仅访问本次本地实例，阻断外部请求。
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url.rstrip("/") + "/") else r.abort())
                page.goto(url)
                items = page.locator("#runs li:visible")
                more = page.get_by_role("button", name="继续加载")

                # 关键判定：接口正常返回数据但页面列表为空时必须判失败。
                page.wait_for_timeout(200)
                rendered_count = items.count()
                if api_resp.status_code == 200 and api_rows and rendered_count == 0:
                    fail_shot = screenshot_dir / "failure_empty_page.png"
                    page.screenshot(path=str(fail_shot))
                    screenshots["failure_empty_page"] = str(fail_shot)
                    checks["non_empty_render"] = {
                        "passed": False,
                        "expected": {"min_rendered": 1},
                        "actual": {"rendered": 0, "reason": "接口正常但页面为空"},
                    }
                    return {"passed": False, "checks": checks, "screenshots": screenshots}

                checks["non_empty_render"] = {
                    "passed": rendered_count > 0,
                    "expected": {"min_rendered": 1},
                    "actual": {"rendered": rendered_count},
                }

                try:
                    check_cancelled(context)
                    expect(items).to_have_text(_expected_texts(expected_alpha[:50]), timeout=3500)
                    checks["initial_page"] = {
                        "passed": True,
                        "expected": {"count": 50, "first_id": expected_alpha[0]["id"], "last_id": expected_alpha[49]["id"]},
                        "actual": {"count": items.count()},
                    }
                    shot_init = screenshot_dir / "initial_list.png"
                    page.screenshot(path=str(shot_init))
                    screenshots["initial_list"] = str(shot_init)

                    check_cancelled(context)
                    select = page.locator("select")
                    checkbox = page.get_by_role("checkbox", name="失败")
                    if select.count():
                        select.select_option(value="failed")
                    elif checkbox.count():
                        checkbox.check()
                    else:
                        page.get_by_role("button", name="失败").click()

                    expect(items).to_have_text(_expected_texts(failed_alpha[:50]), timeout=3500)
                    checks["failed_filter"] = {
                        "passed": True,
                        "expected": {"count": len(failed_alpha[:50]), "first_id": failed_alpha[0]["id"]},
                        "actual": {"count": items.count()},
                    }
                    shot_filter = screenshot_dir / "failed_filtered.png"
                    page.screenshot(path=str(shot_filter))
                    screenshots["failed_filtered"] = str(shot_filter)

                    check_cancelled(context)
                    more.click()
                    expect(items).to_have_text(_expected_texts(failed_alpha), timeout=3500)
                    expect(more).to_be_hidden(timeout=3500)
                    checks["failed_load_more"] = {
                        "passed": True,
                        "expected": {"count": len(failed_alpha), "more_hidden": True},
                        "actual": {"count": items.count(), "more_hidden": True},
                    }
                    shot_more = screenshot_dir / "failed_paginated.png"
                    page.screenshot(path=str(shot_more))
                    screenshots["failed_paginated"] = str(shot_more)

                    check_cancelled(context)
                    if select.count():
                        select.select_option(index=0)
                    elif checkbox.count():
                        checkbox.uncheck()
                    else:
                        page.get_by_role("button", name="全部").click()

                    expect(items).to_have_text(_expected_texts(expected_alpha[:50]), timeout=3500)
                    more.click()
                    expect(items).to_have_text(_expected_texts(expected_alpha[:100]), timeout=3500)
                    checks["reset_all"] = {
                        "passed": True,
                        "expected": {"count": 100, "first_id": expected_alpha[0]["id"]},
                        "actual": {"count": items.count()},
                    }
                    shot_name = "reverify_passed.png" if phase == "reverify" else "reset_all.png"
                    shot_reset = screenshot_dir / shot_name
                    page.screenshot(path=str(shot_reset))
                    screenshots[shot_name.removesuffix(".png")] = str(shot_reset)
                except Exception as exc:
                    fail_shot = screenshot_dir / "failure_scene.png"
                    try:
                        page.screenshot(path=str(fail_shot))
                        screenshots["failure_scene"] = str(fail_shot)
                    except Exception:
                        pass
                    checks["web_e2e_interaction"] = {
                        "passed": False,
                        "expected": "筛选、翻页、复位内容与顺序完全一致",
                        "actual": redact_sensitive_text(f"{type(exc).__name__}: {exc}")[:400],
                    }
            finally:
                try:
                    browser.close()
                finally:
                    if cleanup_out is not None:
                        cleanup_out.browser_closed = True
    except TaskCancelledError:
        raise
    except Exception as exc:
        if "web_e2e_interaction" not in checks:
            checks["browser_session"] = {
                "passed": False,
                "expected": "独立浏览器会话成功完成",
                "actual": redact_sensitive_text(f"{type(exc).__name__}: {exc}")[:400],
            }

    all_passed = all(item["passed"] for item in checks.values())
    return {"passed": all_passed, "checks": checks, "screenshots": screenshots}


def _find_visible_dialog(page: Any) -> Any | None:
    """探测当前页面可见的 Modal / Dialog 弹窗容器。"""
    for selector in (
        "[role='dialog']:visible",
        "dialog[open]:visible",
        "[aria-modal='true']:visible",
        ".modal:visible",
    ):
        loc = page.locator(selector)
        if loc.count() > 0:
            return loc.first
    return None


def _fill_visible_form_fields(scope: Any, marker: str, *, marker_written: bool = False) -> bool:
    """在指定作用域（弹窗或页面）内填充可见文本/数字/下拉字段，返回是否已写入 marker。"""
    text_inputs = scope.locator(
        "input[type='text']:visible, input:not([type]):visible, input[type='search']:visible, "
        "input[type='email']:visible, textarea:visible"
    )
    for idx in range(min(text_inputs.count(), 5)):
        inp = text_inputs.nth(idx)
        if not marker_written:
            inp.fill(marker)
            marker_written = True
        elif not inp.input_value().strip():
            input_type = (inp.get_attribute("type") or "text").lower()
            inp.fill("e2e@example.com" if input_type == "email" else "e2e-note")

    num_inputs = scope.locator("input[type='number']:visible")
    for idx in range(min(num_inputs.count(), 3)):
        num = num_inputs.nth(idx)
        if not num.input_value().strip():
            num.fill("1")

    selects = scope.locator("select:visible")
    for idx in range(min(selects.count(), 3)):
        sel = selects.nth(idx)
        options = sel.locator("option")
        if options.count() > 1 and not sel.input_value().strip():
            val = options.nth(1).get_attribute("value")
            if val is not None:
                sel.select_option(val)
    return marker_written


def _exercise_async_list_filter(page: Any) -> dict[str, Any] | None:
    """探测并执行一次非破坏性的异步列表筛选交互。"""
    filter_tabs = page.locator("button:visible, [role='tab']:visible").filter(
        has_text=re.compile(r"^(全部|待办|进行中|已完成|All|Active|Todo|Doing|Done|Completed)$", re.I)
    )
    if filter_tabs.count() >= 2:
        initial_text = page.locator("body").inner_text()
        filter_tabs.nth(1).click()
        page.wait_for_timeout(300)
        filtered_text = page.locator("body").inner_text()
        filter_tabs.nth(0).click()
        page.wait_for_timeout(250)
        return {
            "passed": True,
            "expected": {"filter_tabs_interactive": True},
            "actual": {
                "kind": "tabs",
                "tabs_count": filter_tabs.count(),
                "dom_updated": filtered_text != initial_text,
            },
        }

    filter_select = page.locator("select:visible").first
    if filter_select.count() > 0:
        options = filter_select.locator("option")
        if options.count() >= 2:
            first_val = options.nth(0).get_attribute("value") or ""
            second_val = options.nth(1).get_attribute("value") or ""
            if second_val:
                filter_select.select_option(second_val)
                page.wait_for_timeout(300)
            if first_val:
                filter_select.select_option(first_val)
                page.wait_for_timeout(250)
            return {
                "passed": True,
                "expected": {"filter_select_interactive": True},
                "actual": {"kind": "select", "options_count": options.count()},
            }
    return None


def verify_generic_web_acceptance(
    url: str,
    client: httpx.Client,
    *,
    screenshot_dir: Path,
    browser_executable: str | None,
    phase: str = "verify",
    context: AgentContext | None = None,
    cleanup_out: AcceptanceCleanupStatus | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """对通用 Web 应用执行本地接口基线与真实浏览器端到端交互验收。"""
    from playwright.sync_api import sync_playwright

    screenshot_dir.mkdir(parents=True, exist_ok=True)
    api_checks: dict[str, dict[str, Any]] = {}
    root_resp = client.get("/")
    doc_resp = client.get("/openapi.json")
    root_text = root_resp.text if root_resp.status_code == 200 else ""
    api_checks["root_page"] = {
        "passed": root_resp.status_code == 200 and bool(root_text.strip()),
        "expected": {"status": 200, "non_empty": True},
        "actual": {"status": root_resp.status_code, "length": len(root_text)},
    }
    api_checks["openapi_ready"] = {
        "passed": doc_resp.status_code == 200,
        "expected": {"status": 200},
        "actual": {"status": doc_resp.status_code},
    }
    api_result = {
        "passed": all(item["passed"] for item in api_checks.values()),
        "checks": api_checks,
    }

    web_checks: dict[str, dict[str, Any]] = {}
    screenshots: dict[str, str] = {}
    page_errors: list[str] = []
    console_errors: list[str] = []
    http_5xx: list[str] = []
    native_dialogs: list[str] = []

    browser = None
    try:
        with sync_playwright() as pw:
            launch_kwargs: dict[str, Any] = {}
            if browser_executable:
                launch_kwargs["executable_path"] = browser_executable
            browser = pw.chromium.launch(**launch_kwargs)
            if cleanup_out is not None:
                cleanup_out.browser_closed = False
            try:
                page = browser.new_page(service_workers="block")
                page.set_default_timeout(3500)
                page.on("pageerror", lambda err: page_errors.append(redact_sensitive_text(str(err))[:200]))
                page.on(
                    "dialog",
                    lambda dialog: (native_dialogs.append(dialog.message[:120]), dialog.accept()),
                )
                page.on(
                    "console",
                    lambda msg: console_errors.append(redact_sensitive_text(msg.text)[:200])
                    if msg.type == "error"
                    else None,
                )
                page.on(
                    "response",
                    lambda resp: http_5xx.append(f"{resp.status} {resp.url}")
                    if resp.status >= 500
                    else None,
                )
                # 严格限定浏览器仅访问本次本地实例，阻断外部请求。
                page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url.rstrip("/") + "/") else r.abort())

                check_cancelled(context)
                page.goto(url, wait_until="domcontentloaded")
                page.wait_for_timeout(300)

                body_text = page.locator("body").inner_text().strip()
                interactive_loc = page.locator("button, input, select, textarea, a[href], [role='button']")
                interactive_count = interactive_loc.count()
                if not body_text and interactive_count == 0:
                    fail_shot = screenshot_dir / "failure_empty_page.png"
                    page.screenshot(path=str(fail_shot))
                    screenshots["failure_empty_page"] = str(fail_shot)
                    web_checks["non_empty_render"] = {
                        "passed": False,
                        "expected": {"min_text_or_controls": 1},
                        "actual": {"body_chars": 0, "controls": 0, "reason": "页面渲染为空"},
                    }
                    return api_result, {"passed": False, "checks": web_checks, "screenshots": screenshots}

                web_checks["non_empty_render"] = {
                    "passed": True,
                    "expected": {"min_text_or_controls": 1},
                    "actual": {"body_chars": len(body_text), "controls": interactive_count},
                }
                svg_check = page.evaluate("""() => {
                  const svgs = Array.from(document.querySelectorAll('svg'));
                  if (!svgs.length) return { has_svg: false, invisible: [] };
                  const invisible = [];
                  for (const svg of svgs) {
                    const style = window.getComputedStyle(svg);
                    if (style.display === 'none' || style.visibility === 'hidden') continue;
                    const shapes = svg.querySelectorAll('line, path, polyline, polygon, rect, circle');
                    for (const el of shapes) {
                      const s = window.getComputedStyle(el);
                      const rect = el.getBoundingClientRect();
                      if (rect.width === 0 && rect.height === 0) continue;
                      const stroke = (s.stroke || '').trim();
                      const fill = (s.fill || '').trim();
                      const noStroke = !stroke || stroke === 'none' || stroke === 'rgba(0, 0, 0, 0)' || stroke === 'transparent';
                      const noFill = !fill || fill === 'none' || fill === 'rgba(0, 0, 0, 0)' || fill === 'transparent';
                      if (noStroke && noFill) {
                        const cls = el.getAttribute('class');
                        invisible.push(el.tagName.toLowerCase() + (cls ? '.' + cls.trim().split(/\\s+/).join('.') : ''));
                      }
                    }
                  }
                  return { has_svg: true, invisible };
                }""")
                if svg_check.get("has_svg"):
                    invisible_items = list(svg_check.get("invisible") or [])
                    web_checks["svg_graphic_visibility"] = {
                        "passed": len(invisible_items) == 0,
                        "expected": {"invisible_shapes": 0},
                        "actual": {"invisible_shapes": len(invisible_items), "elements": invisible_items[:8]},
                    }
                shot_init = screenshot_dir / "initial_page.png"
                page.screenshot(path=str(shot_init))
                screenshots["initial_page"] = str(shot_init)

                # 通用端到端交互探测：自动探测 Modal/Dialog 弹窗、多步表单、二次确认框、异步列表筛选与持久化。
                check_cancelled(context)
                text_input_selector = (
                    "input[type='text']:visible, input:not([type]):visible, "
                    "input[type='search']:visible, input[type='email']:visible, textarea:visible"
                )
                active_dialog = _find_visible_dialog(page)
                modal_opened = active_dialog is not None
                if not modal_opened and page.locator(text_input_selector).count() == 0:
                    modal_trigger = page.locator("button:visible").filter(
                        has_text=re.compile(r"新增|新建|添加|创建|打开|弹窗|Modal|Dialog|New|Add|Create", re.I)
                    ).first
                    if modal_trigger.count() > 0:
                        modal_trigger.click()
                        page.wait_for_timeout(250)
                        active_dialog = _find_visible_dialog(page)
                        modal_opened = active_dialog is not None

                form_scope = active_dialog if active_dialog is not None else page
                text_inputs = form_scope.locator(text_input_selector)

                def _find_submit_btn(scope: Any) -> Any:
                    btn = scope.locator("form button[type='submit']:visible, button[type='submit']:visible").first
                    if btn.count() == 0:
                        btn = scope.locator("button:visible").filter(
                            has_text=re.compile(r"添加|新增|创建|保存|提交|完成|Add|Create|Submit|Save|Finish", re.I)
                        ).first
                    return btn

                action_btn = _find_submit_btn(form_scope)
                next_btn = form_scope.locator("button:visible").filter(
                    has_text=re.compile(r"下一步|继续|Next|Continue", re.I)
                ).first
                if action_btn.count() == 0 and next_btn.count() == 0:
                    action_btn = form_scope.locator("button:visible").first

                if text_inputs.count() > 0 and (action_btn.count() > 0 or next_btn.count() > 0):
                    marker = f"AXU-E2E-{uuid.uuid4().hex[:6]}"
                    marker_written = False
                    steps_completed = 1
                    for _ in range(4):
                        marker_written = _fill_visible_form_fields(
                            form_scope, marker, marker_written=marker_written,
                        )
                        cur_next = form_scope.locator("button:visible").filter(
                            has_text=re.compile(r"下一步|继续|Next|Continue", re.I)
                        ).first
                        cur_submit = _find_submit_btn(form_scope)
                        if cur_next.count() > 0 and cur_submit.count() == 0:
                            cur_next.click()
                            page.wait_for_timeout(250)
                            steps_completed += 1
                            continue
                        break

                    final_btn = _find_submit_btn(form_scope)
                    if final_btn.count() == 0:
                        final_btn = form_scope.locator("button:visible").first
                    if final_btn.count() > 0:
                        final_btn.click()
                        page.wait_for_timeout(350)

                    # 二次确认框探测：若提交后出现确认弹窗（且无文本输入框），自动点击确认按钮
                    confirm_triggered = bool(native_dialogs)
                    confirm_dialog = _find_visible_dialog(page)
                    if confirm_dialog is not None and confirm_dialog.locator(text_input_selector).count() == 0:
                        confirm_btn = confirm_dialog.locator("button:visible").filter(
                            has_text=re.compile(r"确认|确定|是|Confirm|OK|Yes", re.I)
                        ).first
                        if confirm_btn.count() > 0:
                            confirm_btn.click()
                            confirm_triggered = True
                            page.wait_for_timeout(350)

                    after_text = page.locator("body").inner_text()
                    if marker not in after_text:
                        page.wait_for_timeout(450)
                        after_text = page.locator("body").inner_text()

                    if marker in after_text:
                        shot_created = screenshot_dir / "interaction_created.png"
                        page.screenshot(path=str(shot_created))
                        screenshots["interaction_created"] = str(shot_created)

                        page.reload(wait_until="domcontentloaded")
                        page.wait_for_timeout(300)
                        persisted = marker in page.locator("body").inner_text()

                        # 若存在可见复选框，顺便做一次非破坏性状态交互
                        checkbox = page.locator("input[type='checkbox']:visible").first
                        if checkbox.count() > 0:
                            checkbox.click()
                            page.wait_for_timeout(200)

                        filter_check = _exercise_async_list_filter(page)
                        if filter_check is not None:
                            web_checks["async_list_filtering"] = filter_check
                        if modal_opened or confirm_triggered:
                            web_checks["modal_and_confirm_interaction"] = {
                                "passed": True,
                                "expected": {"modal_or_confirm_handled": True},
                                "actual": {
                                    "modal_opened": modal_opened,
                                    "confirm_triggered": confirm_triggered,
                                    "native_dialogs": native_dialogs[:3],
                                },
                            }

                        web_checks["web_e2e_interaction"] = {
                            "passed": True,
                            "expected": {"marker_rendered": marker},
                            "actual": {
                                "marker_rendered": True,
                                "persisted_after_reload": persisted,
                                "steps_completed": steps_completed,
                            },
                        }
                    else:
                        fail_shot = screenshot_dir / "failure_scene.png"
                        page.screenshot(path=str(fail_shot))
                        screenshots["failure_scene"] = str(fail_shot)
                        web_checks["web_e2e_interaction"] = {
                            "passed": False,
                            "expected": {"marker_rendered": marker},
                            "actual": {
                                "marker_rendered": False,
                                "steps_completed": steps_completed,
                                "modal_opened": modal_opened,
                                "page_errors": page_errors[:3],
                                "http_5xx": http_5xx[:3],
                            },
                        }
                elif interactive_count > 0:
                    safe_btn = page.locator("button:visible").first
                    if safe_btn.count() > 0:
                        safe_btn.click()
                        page.wait_for_timeout(250)
                    web_checks["web_e2e_interaction"] = {
                        "passed": len(page_errors) == 0 and len(http_5xx) == 0,
                        "expected": {"interactive_without_errors": True},
                        "actual": {"controls": interactive_count, "page_errors": len(page_errors), "http_5xx": len(http_5xx)},
                    }
                else:
                    web_checks["web_e2e_interaction"] = {
                        "passed": True,
                        "expected": {"mode": "no_interactive_controls"},
                        "actual": {"mode": "no_interactive_controls"},
                    }

                runtime_ok = len(page_errors) == 0 and len(http_5xx) == 0
                web_checks["no_runtime_errors"] = {
                    "passed": runtime_ok,
                    "expected": {"page_errors": 0, "http_5xx": 0},
                    "actual": {
                        "page_errors": page_errors[:5],
                        "http_5xx": http_5xx[:5],
                        "console_errors": console_errors[:3],
                    },
                }
                all_web_ok = all(item["passed"] for item in web_checks.values())
                final_name = (
                    "reverify_passed.png"
                    if (all_web_ok and phase == "reverify")
                    else ("interaction_passed.png" if all_web_ok else "failure_scene.png")
                )
                final_shot = screenshot_dir / final_name
                page.screenshot(path=str(final_shot))
                screenshots[final_name.removesuffix(".png")] = str(final_shot)
            finally:
                try:
                    browser.close()
                finally:
                    if cleanup_out is not None:
                        cleanup_out.browser_closed = True
    except TaskCancelledError:
        raise
    except Exception as exc:
        if "web_e2e_interaction" not in web_checks:
            web_checks["browser_session"] = {
                "passed": False,
                "expected": "独立浏览器会话成功完成",
                "actual": redact_sensitive_text(f"{type(exc).__name__}: {exc}")[:400],
            }

    all_passed = all(item["passed"] for item in web_checks.values())
    return api_result, {"passed": all_passed, "checks": web_checks, "screenshots": screenshots}


# ============================================================
# 5.5 声明式结构化脚本验收（P6.1）
# ============================================================

def _locate_step_target(page: Any, step: dict[str, Any]) -> Any:
    """根据 selector 或 role+name 定位页面元素。"""
    selector = str(step.get("selector") or "").strip()
    if selector:
        return page.locator(selector)
    role = str(step.get("role") or "").strip()
    name = str(step.get("name") or "").strip()
    if role:
        return page.get_by_role(role, name=name) if name else page.get_by_role(role)
    raise ValueError(f"步骤 {step.get('id')} 缺少 selector 或 role。")


def run_declarative_script_acceptance(
    url: str,
    client: httpx.Client,
    steps: list[dict[str, Any]],
    *,
    screenshot_dir: Path,
    browser_executable: str | None,
    phase: str = "verify",
    context: AgentContext | None = None,
    cleanup_out: AcceptanceCleanupStatus | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """按声明式步骤执行 HTTP / Playwright 验收，返回 (api_result, web_result)。"""
    http_steps = [s for s in steps if s.get("kind") == "http"]
    browser_steps = [s for s in steps if s.get("kind") == "browser"]
    api_checks: dict[str, dict[str, Any]] = {}
    web_checks: dict[str, dict[str, Any]] = {}
    screenshots: dict[str, str] = {}

    for step in http_steps:
        check_cancelled(context)
        step_id = str(step["id"])
        method = str(step["method"])
        path = str(step["path"])
        try:
            kwargs: dict[str, Any] = {}
            if isinstance(step.get("params"), dict):
                kwargs["params"] = step["params"]
            if "json" in step:
                kwargs["json"] = step["json"]
            if isinstance(step.get("headers"), dict):
                kwargs["headers"] = step["headers"]
            resp = client.request(method, path, **kwargs)
            expected_status = step.get("expect_status", 200)
            valid_codes = (
                [int(x) for x in expected_status]
                if isinstance(expected_status, list)
                else [int(expected_status)]
            )
            ok = resp.status_code in valid_codes
            reasons: list[str] = []
            if not ok:
                reasons.append(f"状态码 {resp.status_code} 不在预期 {valid_codes}")

            if ok and isinstance(step.get("expect_json_contains"), dict):
                try:
                    body_json = resp.json()
                except Exception:
                    ok = False
                    reasons.append("响应不是有效 JSON")
                else:
                    if not isinstance(body_json, dict):
                        ok = False
                        reasons.append("响应 JSON 不是对象")
                    else:
                        for k, v in step["expect_json_contains"].items():
                            if body_json.get(k) != v:
                                ok = False
                                reasons.append(f"字段 {k} 实际为 {body_json.get(k)!r}，预期 {v!r}")

            if ok and step.get("expect_text_contains") is not None:
                needles = step["expect_text_contains"]
                needle_list = needles if isinstance(needles, list) else [str(needles)]
                for needle in needle_list:
                    if str(needle) not in resp.text:
                        ok = False
                        reasons.append(f"响应文本缺少 {needle!r}")

            api_checks[step_id] = {
                "passed": ok,
                "expected": redact_value({
                    "method": method,
                    "path": path,
                    "status": valid_codes,
                    **({"json_contains": step["expect_json_contains"]} if "expect_json_contains" in step else {}),
                    **({"text_contains": step["expect_text_contains"]} if "expect_text_contains" in step else {}),
                }),
                "actual": redact_value({
                    "status": resp.status_code,
                    "body_preview": redact_sensitive_text(resp.text[:240]),
                    **({"errors": reasons} if reasons else {}),
                }),
            }
        except TaskCancelledError:
            raise
        except Exception as exc:
            api_checks[step_id] = {
                "passed": False,
                "expected": {"method": method, "path": path},
                "actual": {"error": redact_sensitive_text(f"{type(exc).__name__}: {exc}")[:300]},
            }

    if browser_steps:
        from playwright.sync_api import expect, sync_playwright

        screenshot_dir.mkdir(parents=True, exist_ok=True)
        browser = None
        try:
            with sync_playwright() as pw:
                launch_kwargs: dict[str, Any] = {}
                if browser_executable:
                    launch_kwargs["executable_path"] = browser_executable
                browser = pw.chromium.launch(**launch_kwargs)
                if cleanup_out is not None:
                    cleanup_out.browser_closed = False
                try:
                    page = browser.new_page(service_workers="block")
                    page.set_default_timeout(4000)
                    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(url.rstrip("/") + "/") else r.abort())
                    for step in browser_steps:
                        check_cancelled(context)
                        step_id = str(step["id"])
                        action = str(step["action"])
                        try:
                            if action == "goto":
                                target_path = str(step.get("path") or "/")
                                page.goto(url.rstrip("/") + target_path)
                            elif action == "click":
                                _locate_step_target(page, step).click()
                            elif action == "fill":
                                _locate_step_target(page, step).fill(str(step.get("value") or ""))
                            elif action == "select":
                                _locate_step_target(page, step).select_option(str(step.get("value") or ""))
                            elif action == "expect_text":
                                expected_text = str(step.get("value") or "")
                                if step.get("selector") or step.get("role"):
                                    expect(_locate_step_target(page, step)).to_contain_text(expected_text, timeout=4000)
                                else:
                                    expect(page.locator("body")).to_contain_text(expected_text, timeout=4000)
                            elif action == "expect_visible":
                                expect(_locate_step_target(page, step)).to_be_visible(timeout=4000)
                            elif action == "expect_hidden":
                                expect(_locate_step_target(page, step)).to_be_hidden(timeout=4000)
                            elif action == "wait_ms":
                                page.wait_for_timeout(max(0, min(int(step.get("value") or 200), 5000)))
                            elif action == "screenshot":
                                raw_label = re.sub(r"[^a-zA-Z0-9_-]", "_", str(step.get("label") or step_id))[:40]
                                shot_path = screenshot_dir / f"{raw_label}.png"
                                page.screenshot(path=str(shot_path))
                                screenshots[raw_label] = str(shot_path)
                            web_checks[step_id] = {
                                "passed": True,
                                "expected": {"action": action, "value": redact_sensitive_text(str(step.get("value") or ""))[:120]},
                                "actual": {"action": action, "ok": True},
                            }
                        except Exception as exc:
                            fail_label = re.sub(r"[^a-zA-Z0-9_-]", "_", f"failure_{step_id}")[:48]
                            fail_shot = screenshot_dir / f"{fail_label}.png"
                            try:
                                page.screenshot(path=str(fail_shot))
                                screenshots[fail_label] = str(fail_shot)
                            except Exception:
                                pass
                            web_checks[step_id] = {
                                "passed": False,
                                "expected": {"action": action, "value": redact_sensitive_text(str(step.get("value") or ""))[:120]},
                                "actual": redact_sensitive_text(f"{type(exc).__name__}: {exc}")[:400],
                            }
                            break
                    if all(item["passed"] for item in web_checks.values()):
                        final_name = "reverify_passed.png" if phase == "reverify" else "acceptance_passed.png"
                        final_shot = screenshot_dir / final_name
                        try:
                            page.screenshot(path=str(final_shot))
                            screenshots[final_name.removesuffix(".png")] = str(final_shot)
                        except Exception:
                            pass
                finally:
                    try:
                        browser.close()
                    finally:
                        if cleanup_out is not None:
                            cleanup_out.browser_closed = True
        except TaskCancelledError:
            raise
        except Exception as exc:
            if not web_checks:
                web_checks["browser_session"] = {
                    "passed": False,
                    "expected": "独立浏览器会话成功完成",
                    "actual": redact_sensitive_text(f"{type(exc).__name__}: {exc}")[:400],
                }

    api_res = {"passed": all(i["passed"] for i in api_checks.values()), "checks": api_checks} if api_checks else None
    web_res = (
        {"passed": all(i["passed"] for i in web_checks.values()), "checks": web_checks, "screenshots": screenshots}
        if web_checks
        else None
    )
    return api_res, web_res


# ============================================================
# 6. 统一受控验收入口
# ============================================================

def run_local_acceptance_suite(
    spec: AcceptanceInstanceSpec,
    *,
    context: AgentContext | None = None,
    seed_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行完整 P6 受控本地服务与浏览器真实验收，返回脱敏的结构化报告。"""
    # 若项目存在 .axu/acceptance.json，则作为默认值补齐（显式参数优先）。
    file_cfg = load_declarative_acceptance_config(spec.project_root)
    if file_cfg:
        if spec.start_command is None and isinstance(file_cfg.get("start_command"), list):
            spec.start_command = [str(x) for x in file_cfg["start_command"]]
        if not spec.readiness_path and isinstance(file_cfg.get("readiness_path"), str):
            spec.readiness_path = file_cfg["readiness_path"]
        if spec.script_steps is None and isinstance(file_cfg.get("script_steps"), list):
            spec.script_steps = file_cfg["script_steps"]
        if spec.port == 0 and isinstance(file_cfg.get("port"), int):
            spec.port = file_cfg["port"]
        if spec.mode == "auto" and spec.script_steps:
            spec.mode = "script"

    preflight = preflight_acceptance_conditions(spec, context=context)
    cleanup = AcceptanceCleanupStatus()
    report: dict[str, Any] = {
        "passed": False,
        "blocked": False,
        "blocked_reason": "",
        "phase": spec.phase,
        "preflight": preflight,
        "identity": {},
        "api_result": None,
        "web_result": None,
        "cleanup": cleanup.to_dict(),
    }
    if not preflight["ready"]:
        report["blocked"] = True
        report["blocked_reason"] = preflight["blocked_reason"]
        return report
    if spec.phase == "preflight":
        report["passed"] = True
        return report

    case = preflight["detected_case"]
    rows = seed_rows
    if rows is None:
        if case == "dates":
            rows = default_dates_seed_rows()
        elif case == "history":
            rows = default_history_seed_rows()

    screenshot_dir = spec.screenshot_dir or (
        spec.project_root / ".axu-env" / "acceptance-screenshots" / f"acc-{uuid.uuid4().hex[:8]}"
    )

    try:
        with managed_local_service(spec, seed_rows=rows, context=context, cleanup_out=cleanup) as (client, url, identity):
            report["identity"] = redact_value(identity)
            if case == "script":
                norm_steps, step_err = _validate_script_steps(spec.script_steps)
                if step_err:
                    report["blocked"] = True
                    report["blocked_reason"] = step_err
                    report["passed"] = False
                else:
                    api_res, web_res = run_declarative_script_acceptance(
                        url,
                        client,
                        norm_steps,
                        screenshot_dir=screenshot_dir,
                        browser_executable=preflight.get("browser_path"),
                        phase=spec.phase,
                        context=context,
                        cleanup_out=cleanup,
                    )
                    report["api_result"] = api_res
                    report["web_result"] = web_res
                    checks_ok = [r["passed"] for r in (api_res, web_res) if r is not None]
                    report["passed"] = bool(checks_ok) and all(checks_ok)
            elif case == "dates" and rows is not None:
                api_res = verify_dates_api_acceptance(client, rows, context=context)
                report["api_result"] = api_res
                report["passed"] = api_res["passed"]
            elif case == "history" and rows is not None:
                web_res = verify_history_web_acceptance(
                    url,
                    client,
                    rows,
                    screenshot_dir=screenshot_dir,
                    browser_executable=preflight.get("browser_path"),
                    phase=spec.phase,
                    context=context,
                    cleanup_out=cleanup,
                )
                report["web_result"] = web_res
                report["passed"] = web_res["passed"]
            elif case == "generic_web":
                api_res, web_res = verify_generic_web_acceptance(
                    url,
                    client,
                    screenshot_dir=screenshot_dir,
                    browser_executable=preflight.get("browser_path"),
                    phase=spec.phase,
                    context=context,
                    cleanup_out=cleanup,
                )
                report["api_result"] = api_res
                report["web_result"] = web_res
                report["passed"] = bool(api_res["passed"] and web_res["passed"])
            else:
                doc_resp = client.get("/openapi.json")
                report["api_result"] = {
                    "passed": doc_resp.status_code == 200,
                    "checks": {
                        "openapi_ready": {
                            "passed": doc_resp.status_code == 200,
                            "expected": {"status": 200},
                            "actual": {"status": doc_resp.status_code},
                        }
                    },
                }
                report["passed"] = doc_resp.status_code == 200
    except TaskCancelledError:
        report["cleanup"] = cleanup.to_dict()
        raise
    except TaskPausedError:
        report["cleanup"] = cleanup.to_dict()
        raise
    except Exception as exc:
        report["blocked_reason"] = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
        report["passed"] = False
    finally:
        report["cleanup"] = cleanup.to_dict()
        if not cleanup.cleanup_complete:
            report["passed"] = False

    return report

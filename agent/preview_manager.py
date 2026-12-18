"""受控本地常驻预览服务管理器（MVP）。

将「单次真实验收（run_local_acceptance，用完即停）」与「常驻本地预览」分离：
1. 仅允许在 127.0.0.1 回环地址启动，并复用 OS 沙箱回环隔离。
2. 进程生命周期由 Runtime 托管，支持显式启停、状态查询与退出统一回收。
3. 不允许对临时隔离副本目录启动常驻预览，且在同步回原目录前执行互斥检查。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any
import uuid

import httpx

from .acceptance_runner import (
    ALLOWED_LOOPBACK_HOSTS,
    MAX_STARTUP_TIMEOUT_SECONDS,
    _is_port_free,
    _resolve_python_executable,
)
from .context import AgentContext
from .redaction import redact_sensitive_text
from .sandbox import is_os_sandbox_supported, wrap_command_for_sandbox
from .tools.commands import _safe_environment, _terminate_process_group


_PREVIEW_SERVER_SCRIPT = """
import pathlib, socket, sys, uvicorn

sys.path.insert(0, str(pathlib.Path.cwd()))
from main import app as target_app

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
pid_file.write_text(str(os.getpid()) if "os" in globals() else str(__import__("os").getpid()), encoding="utf-8")
port_file.write_text(str(bound_port), encoding="utf-8")
uvicorn.Server(uvicorn.Config(target_app, log_level="info")).run(sockets=[sock])
"""


@dataclass
class PreviewInstance:
    """运行中的受控本地预览服务实例。"""

    service_id: str
    workspace: str
    host: str
    port: int
    url: str
    pid: int
    started_at: str
    temp_dir: Path
    log_path: Path
    process: subprocess.Popen[bytes]
    sandbox_active: bool = False

    def is_alive(self) -> bool:
        return self.process.poll() is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "service_id": self.service_id,
            "workspace": self.workspace,
            "host": self.host,
            "port": self.port,
            "url": self.url,
            "pid": self.pid,
            "started_at": self.started_at,
            "alive": self.is_alive(),
            "sandbox_active": self.sandbox_active,
        }


class PreviewServiceManager:
    """进程内受控常驻预览服务管理器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._instances: dict[str, PreviewInstance] = {}

    @staticmethod
    def _norm_workspace(workspace: str | Path) -> str:
        return str(Path(workspace).expanduser().resolve())

    def _cleanup_dead_locked(self) -> None:
        dead_keys = [key for key, inst in self._instances.items() if not inst.is_alive()]
        for key in dead_keys:
            inst = self._instances.pop(key)
            shutil.rmtree(inst.temp_dir, ignore_errors=True)

    def _stop_instance(self, inst: PreviewInstance) -> dict[str, Any]:
        _terminate_process_group(inst.process)
        process_exited = inst.process.poll() is not None
        port_released = _is_port_free(inst.host, inst.port)
        if not port_released:
            time.sleep(0.2)
            port_released = _is_port_free(inst.host, inst.port)
        shutil.rmtree(inst.temp_dir, ignore_errors=True)
        return {
            "stopped": True,
            "service_id": inst.service_id,
            "workspace": inst.workspace,
            "port": inst.port,
            "url": inst.url,
            "process_exited": process_exited,
            "port_released": port_released,
        }

    def list_previews(self, workspace: str | Path | None = None) -> list[dict[str, Any]]:
        """列出当前存活的常驻预览实例（自动清理已退出条目）。"""
        target_ws = self._norm_workspace(workspace) if workspace else None
        with self._lock:
            self._cleanup_dead_locked()
            items = []
            for inst in self._instances.values():
                if target_ws is not None and inst.workspace != target_ws:
                    continue
                items.append(inst.to_dict())
            return items

    def has_active_preview(self, workspace: str | Path) -> dict[str, Any] | None:
        """检查指定工作区是否存在正在运行的预览服务。"""
        items = self.list_previews(workspace=workspace)
        return items[0] if items else None

    def start_preview(
        self,
        project_root: Path,
        *,
        port: int = 0,
        startup_timeout_seconds: float = 12.0,
        context: AgentContext | None = None,
    ) -> dict[str, Any]:
        """在 127.0.0.1 沙箱隔离下启动常驻本地预览服务。"""
        resolved_root = project_root.expanduser().resolve()
        ws_key = str(resolved_root)

        if not resolved_root.is_dir():
            raise ValueError("目标项目目录不存在。")
        if not (resolved_root / "main.py").is_file():
            raise ValueError("未找到可启动的服务入口 `main.py`。")
        if not (0 <= port <= 65535) or (0 < port < 1024):
            raise ValueError(f"预览端口 {port} 无效，须为 0（自动分配）或 1024-65535。")
        if not (1.0 <= startup_timeout_seconds <= MAX_STARTUP_TIMEOUT_SECONDS):
            raise ValueError(f"启动超时须在 1-{int(MAX_STARTUP_TIMEOUT_SECONDS)} 秒之间。")

        isolated = getattr(context, "isolated_copy", None) if context is not None else None
        if isolated is not None and getattr(isolated, "copy_root", None):
            copy_root = Path(isolated.copy_root).expanduser().resolve()
            if resolved_root == copy_root or resolved_root.is_relative_to(copy_root):
                raise ValueError("不允许对临时隔离副本启动常驻预览，请先同步或针对原工作区启动。")

        with self._lock:
            self._cleanup_dead_locked()
            existing = self._instances.get(ws_key)
            if existing is not None and existing.is_alive():
                payload = existing.to_dict()
                payload["already_running"] = True
                return payload

        py_exe = _resolve_python_executable(resolved_root, context)
        if py_exe is None:
            raise RuntimeError("未找到可用的 Python 解释器（请先在项目目录配置 .venv）。")

        temp_dir = Path(tempfile.mkdtemp(prefix="axu-preview-"))
        port_file = temp_dir / "port.txt"
        pid_file = temp_dir / "pid.txt"
        log_path = temp_dir / "preview.log"
        host = next(iter(ALLOWED_LOOPBACK_HOSTS))
        service_id = f"axu-prv-{uuid.uuid4().hex[:8]}"

        sandbox_argv, sandbox_active = wrap_command_for_sandbox(
            [py_exe, "-I", "-B", "-c", _PREVIEW_SERVER_SCRIPT, str(port_file), str(pid_file), str(port)],
            workspace=resolved_root,
            temp_dir=temp_dir,
            allow_network=False,
            allow_loopback_only=True,
        )
        if is_os_sandbox_supported() and not sandbox_active:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise RuntimeError("OS 沙箱未能激活，拒绝在无沙箱状态下启动常驻预览服务。")

        env = _safe_environment(temp_dir=temp_dir)
        log_file = log_path.open("wb")
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(
                sandbox_argv,
                cwd=resolved_root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=os.name == "posix",
            )
        except Exception:
            log_file.close()
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise
        finally:
            # 子进程已继承文件描述符，父进程及时关闭句柄
            log_file.close()

        bound_port = 0
        url = ""
        deadline = time.monotonic() + startup_timeout_seconds
        try:
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    log_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
                    if process.returncode == 98 or "AXU_PORT_OCCUPIED" in log_text:
                        raise RuntimeError(f"端口已被占用（127.0.0.1:{port}），已中止启动且未影响现有服务。")
                    raise RuntimeError(
                        f"本地预览服务在就绪前退出（退出码 {process.returncode}）：{redact_sensitive_text(log_text[-400:])}"
                    )
                if port_file.is_file():
                    raw_port = port_file.read_text(encoding="utf-8").strip()
                    if raw_port.isdigit():
                        bound_port = int(raw_port)
                        url = f"http://{host}:{bound_port}"
                        try:
                            with httpx.Client(base_url=url, timeout=2.0, trust_env=False) as probe:
                                doc_resp = probe.get("/openapi.json")
                                if doc_resp.status_code < 500:
                                    break
                                root_resp = probe.get("/")
                                if root_resp.status_code < 500:
                                    break
                        except httpx.HTTPError:
                            pass
                time.sleep(0.08)
            else:
                raise TimeoutError(f"本地预览服务启动超时（>{startup_timeout_seconds}s）。")
        except Exception:
            _terminate_process_group(process)
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

        child_pid = process.pid
        if pid_file.is_file():
            raw_pid = pid_file.read_text(encoding="utf-8").strip()
            if raw_pid.isdigit():
                child_pid = int(raw_pid)

        inst = PreviewInstance(
            service_id=service_id,
            workspace=ws_key,
            host=host,
            port=bound_port,
            url=url,
            pid=child_pid,
            started_at=datetime.now(timezone.utc).isoformat(),
            temp_dir=temp_dir,
            log_path=log_path,
            process=process,
            sandbox_active=sandbox_active,
        )
        with self._lock:
            self._cleanup_dead_locked()
            self._instances[ws_key] = inst
        payload = inst.to_dict()
        payload["already_running"] = False
        return payload

    def stop_preview(
        self,
        *,
        workspace: str | Path | None = None,
        service_id: str | None = None,
    ) -> dict[str, Any]:
        """停止指定工作区或 service_id 的常驻预览服务。"""
        target_ws = self._norm_workspace(workspace) if workspace else None
        inst: PreviewInstance | None = None
        with self._lock:
            self._cleanup_dead_locked()
            if target_ws and target_ws in self._instances:
                inst = self._instances.pop(target_ws)
            elif service_id:
                for key, item in list(self._instances.items()):
                    if item.service_id == service_id:
                        inst = self._instances.pop(key)
                        break
        if inst is None:
            return {"stopped": False, "reason": "未找到运行中的本地预览服务。", "process_exited": True, "port_released": True}
        return self._stop_instance(inst)

    def stop_all_previews(self) -> list[dict[str, Any]]:
        """停止全部托管的常驻预览服务（Runtime 关闭时调用）。"""
        with self._lock:
            instances = list(self._instances.values())
            self._instances.clear()
        return [self._stop_instance(inst) for inst in instances]


PREVIEW_MANAGER = PreviewServiceManager()

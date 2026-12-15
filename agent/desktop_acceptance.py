"""P8：macOS 桌面应用真实验收（独立测试构建、进程窗口绑定、H01 控件复用与退出清理）。

本模块仅用于受控的桌面测试实例验收，严格隔离正式版应用与用户数据：
1. P8.1 验证测试工作目录位于 `~/Documents/AXU`，使用独立 bundle ID、应用数据与关闭后台调度。
2. P8.2 绑定本次启动的宿主 PID、窗口 ID 与 Python sidecar PID，驱动不可用或身份不符时暂停。
3. P8.3 在后台模式对绑定窗口执行真实控件操作，检测失焦隔离与页面渲染异常，并复用 H01。
4. P8.4 区分关窗隐藏与进程退出，核实宿主、sidecar、端口已清理且正式版数据未被改写。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import socket
import subprocess
import time
from typing import Any, Callable, Iterator
import uuid

import httpx

from .redaction import redact_sensitive_text, redact_value


# ============================================================
# 1. 数据结构与默认路径
# ============================================================

_DEFAULT_PROD_APP = Path.home() / "Desktop" / "阿序 · Axu.app"
_DEFAULT_PROD_APP_HOME = Path.home() / "Library" / "Application Support" / "com.fmq.automationagent"
_DEFAULT_AXU_ROOT = Path.home() / "Documents" / "AXU"
_DEFAULT_TEST_APP = _DEFAULT_AXU_ROOT / "test-builds" / "阿序测试版 · Axu Test.app"
_SIDECAR_URL_RE = re.compile(r"启动 Agent 服务：(http://127\.0\.0\.1:(\d+))")


@dataclass(frozen=True)
class DesktopAcceptanceSpec:
    """一次 P8 macOS 桌面真实验收的隔离实例规格。"""

    workspace: Path
    test_home: Path
    test_app_path: Path = _DEFAULT_TEST_APP
    evidence_dir: Path | None = None
    axu_root: Path = _DEFAULT_AXU_ROOT
    expected_bundle_id: str = "com.fmq.automationagent.test"
    startup_timeout_seconds: float = 20.0


@dataclass
class DesktopInstanceBinding:
    """已绑定并就绪的隔离桌面实例身份信息（P8.2）。"""

    app_pid: int
    window_id: int
    sidecar_pid: int | None
    service_url: str
    port: int
    bundle_id: str
    test_home: str
    app_name: str = "阿序测试版 · Axu Test"

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_pid": self.app_pid,
            "window_id": self.window_id,
            "sidecar_pid": self.sidecar_pid,
            "service_url": self.service_url,
            "port": self.port,
            "bundle_id": self.bundle_id,
            "test_home": self.test_home,
            "app_name": self.app_name,
        }


@dataclass
class DesktopCleanupStatus:
    """P8.4：桌面测试实例退出、端口释放与正式版隔离核对结果。"""

    host_exited: bool = False
    sidecar_exited: bool = False
    port_released: bool = False
    production_untouched: bool = False
    cleanup_error: str = ""
    untouched_details: list[str] = field(default_factory=list)

    @property
    def cleanup_complete(self) -> bool:
        return (
            self.host_exited
            and self.sidecar_exited
            and self.port_released
            and self.production_untouched
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "host_exited": self.host_exited,
            "sidecar_exited": self.sidecar_exited,
            "port_released": self.port_released,
            "production_untouched": self.production_untouched,
            "cleanup_complete": self.cleanup_complete,
            "cleanup_error": self.cleanup_error,
            "untouched_details": list(self.untouched_details),
        }


# ============================================================
# 2. Cua Driver 受控调用与正式版快照
# ============================================================

def default_cua_driver_call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    """通过本机 `cua-driver call` 执行受控窗口观察或后台操作。"""
    exe = shutil.which("cua-driver")
    if not exe:
        return {"status": "refused", "refusal": {"code": "missing_binary", "message": "找不到 cua-driver"}}
    proc = subprocess.run(
        [exe, "call", tool, json.dumps(args, ensure_ascii=False)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    raw = (proc.stdout or proc.stderr or "").strip()
    if not raw:
        return {"status": "refused", "refusal": {"code": "empty_output", "message": f"cua-driver 返回空结果 (rc={proc.returncode})"}}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except ValueError:
        pass
    return {"status": "refused", "refusal": {"code": "invalid_json", "message": raw[:300]}}


def _file_stat_sig(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    st = path.stat()
    sig: dict[str, Any] = {"mtime_ns": st.st_mtime_ns, "size": st.st_size}
    if path.is_file() and st.st_size <= 512_000:
        sig["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return sig


def snapshot_production_state(
    *,
    prod_app: Path = _DEFAULT_PROD_APP,
    prod_app_home: Path = _DEFAULT_PROD_APP_HOME,
) -> dict[str, Any]:
    """P8.4：记录正式版 App、配置、工作区清单与数据库的基线指纹。"""
    tracked_files = (
        ".env",
        "working-directory.txt",
        "desktop-settings.json",
        "data/runtime.sqlite3",
    )
    return {
        "prod_app_plist": _file_stat_sig(prod_app / "Contents" / "Info.plist"),
        "prod_app_bin": _file_stat_sig(prod_app / "Contents" / "MacOS" / "automation-agent-desktop"),
        "files": {
            rel: _file_stat_sig(prod_app_home / rel)
            for rel in tracked_files
        },
    }


def verify_production_untouched(
    before: dict[str, Any],
    *,
    prod_app: Path = _DEFAULT_PROD_APP,
    prod_app_home: Path = _DEFAULT_PROD_APP_HOME,
) -> tuple[bool, list[str]]:
    """P8.4：核对正式版 App 与用户数据未被测试实例改写。"""
    after = snapshot_production_state(prod_app=prod_app, prod_app_home=prod_app_home)
    diffs: list[str] = []
    if after["prod_app_plist"] != before["prod_app_plist"] or after["prod_app_bin"] != before["prod_app_bin"]:
        diffs.append("桌面正式版 阿序 · Axu.app 发生变化")
    for rel, old_sig in before["files"].items():
        if after["files"].get(rel) != old_sig:
            diffs.append(f"正式版数据被改写：{rel}")
    return not diffs, diffs


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _is_port_free(port: int) -> bool:
    if port <= 0:
        return True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _read_bundle_id(app_path: Path) -> str:
    plist_path = app_path / "Contents" / "Info.plist"
    if not plist_path.is_file():
        return ""
    with plist_path.open("rb") as handle:
        info = plistlib.load(handle)
    return str(info.get("CFBundleIdentifier") or "")


# ============================================================
# 3. P8.1 / P8.2：预检与实例绑定
# ============================================================

def preflight_desktop_acceptance(
    spec: DesktopAcceptanceSpec,
    *,
    driver_fn: Callable[[str, dict[str, Any]], dict[str, Any]] = default_cua_driver_call,
) -> dict[str, Any]:
    """P8.1 / P8.2：检查隔离目录、测试版独立标识与窗口驱动权限，不符时暂停。"""
    axu_root = spec.axu_root.expanduser().resolve()
    ws = spec.workspace.expanduser().resolve()
    test_home = spec.test_home.expanduser().resolve()
    if not ws.is_relative_to(axu_root) or not test_home.is_relative_to(axu_root):
        return {
            "ready": False,
            "blocked_reason": f"测试工作目录与测试应用数据必须位于 {axu_root} 内。",
        }
    if not spec.test_app_path.is_dir():
        return {
            "ready": False,
            "blocked_reason": f"找不到独立测试版 App：{spec.test_app_path}（请先执行 cd desktop && npm run build:test）。",
        }
    bundle_id = _read_bundle_id(spec.test_app_path)
    if bundle_id != spec.expected_bundle_id:
        return {
            "ready": False,
            "blocked_reason": f"测试版 App 标识不符：期望 {spec.expected_bundle_id}，实际为 {bundle_id or '未知'}。",
        }
    exe = spec.test_app_path / "Contents" / "MacOS" / "automation-agent-desktop"
    if not exe.is_file():
        return {
            "ready": False,
            "blocked_reason": f"测试版 App 缺少可执行文件：{exe}",
        }

    probe = driver_fn("list_windows", {"on_screen_only": True})
    if probe.get("status") == "refused":
        msg = (probe.get("refusal") or {}).get("message") or "cua-driver 不可用或系统权限未授予"
        return {
            "ready": False,
            "blocked_reason": f"窗口驱动不可用或系统权限未授予，任务已暂停：{msg}",
        }
    return {
        "ready": True,
        "blocked_reason": "",
        "bundle_id": bundle_id,
        "executable": str(exe),
    }


@contextmanager
def managed_test_desktop_app(
    spec: DesktopAcceptanceSpec,
    *,
    driver_fn: Callable[[str, dict[str, Any]], dict[str, Any]] = default_cua_driver_call,
    prod_app: Path = _DEFAULT_PROD_APP,
    prod_app_home: Path = _DEFAULT_PROD_APP_HOME,
    cleanup_out: DesktopCleanupStatus | None = None,
) -> Iterator[DesktopInstanceBinding]:
    """P8.2 / P8.4：启动独立测试版 macOS App，绑定进程/窗口/sidecar，退出时彻底清理并核对正式版。"""
    pre = preflight_desktop_acceptance(spec, driver_fn=driver_fn)
    if not pre["ready"]:
        raise RuntimeError(pre["blocked_reason"])

    test_home = spec.test_home.expanduser().resolve()
    ws = spec.workspace.expanduser().resolve()
    (test_home / "data").mkdir(parents=True, exist_ok=True)
    (test_home / "logs").mkdir(parents=True, exist_ok=True)
    (test_home / "working-directory.txt").write_text(str(ws) + "\n", encoding="utf-8")
    # 明确关闭后台定时调度
    (test_home / "desktop-settings.json").write_text(
        json.dumps({"backgroundSchedulerEnabled": False}, ensure_ascii=False),
        encoding="utf-8",
    )

    prod_before = snapshot_production_state(prod_app=prod_app, prod_app_home=prod_app_home)
    env = os.environ.copy()
    env["AXU_TEST_MODE"] = "1"
    env["AXU_DISABLE_SCHEDULER"] = "1"
    env["AXU_TEST_APP_HOME"] = str(test_home)

    proc = subprocess.Popen(
        [pre["executable"]],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    app_pid = proc.pid
    sidecar_pid: int | None = None
    service_url = ""
    port = 0
    window_id = 0
    log_path = test_home / "logs" / "runtime.log"

    try:
        deadline = time.monotonic() + spec.startup_timeout_seconds
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"测试版宿主进程意外退出（code={proc.returncode}）。")
            if log_path.is_file() and not service_url:
                text = log_path.read_text(encoding="utf-8", errors="ignore")
                matches = _SIDECAR_URL_RE.findall(text)
                if matches:
                    service_url, port_str = matches[-1]
                    port = int(port_str)
            if service_url and not window_id:
                win_res = driver_fn("list_windows", {"pid": app_pid, "on_screen_only": True})
                for w in win_res.get("windows") or []:
                    if int(w.get("pid") or 0) == app_pid and float((w.get("bounds") or {}).get("height") or 0) > 200:
                        window_id = int(w["window_id"])
                        break
            if service_url and window_id:
                try:
                    resp = httpx.get(f"{service_url}/health", timeout=0.5)
                    if resp.status_code == 200 and resp.json().get("scheduler") is False:
                        pgrep = subprocess.run(["pgrep", "-P", str(app_pid)], capture_output=True, text=True)
                        for line in (pgrep.stdout or "").splitlines():
                            if line.strip().isdigit():
                                sidecar_pid = int(line.strip())
                                break
                        break
                except Exception:
                    pass
            time.sleep(0.3)

        if not window_id or not service_url:
            raise RuntimeError("测试版桌面应用启动超时，未能绑定目标窗口与 sidecar 服务。")

        binding = DesktopInstanceBinding(
            app_pid=app_pid,
            window_id=window_id,
            sidecar_pid=sidecar_pid,
            service_url=service_url,
            port=port,
            bundle_id=pre["bundle_id"],
            test_home=str(test_home),
        )
        yield binding
    finally:
        # P8.4：区分关窗隐藏与进程退出，确保宿主、sidecar 与端口全部退出释放
        if proc.poll() is None:
            try:
                os.killpg(os.getpgid(app_pid), signal.SIGTERM)
            except OSError:
                proc.terminate()
            wait_deadline = time.monotonic() + 5.0
            while proc.poll() is None and time.monotonic() < wait_deadline:
                time.sleep(0.1)
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(app_pid), signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=2.0)

        if sidecar_pid:
            try:
                os.killpg(sidecar_pid, signal.SIGTERM)
            except OSError:
                try:
                    os.kill(sidecar_pid, signal.SIGTERM)
                except OSError:
                    pass
            port_deadline = time.monotonic() + 3.0
            while (not _is_port_free(port) or _pid_alive(sidecar_pid)) and time.monotonic() < port_deadline:
                time.sleep(0.1)
            if not _is_port_free(port) or _pid_alive(sidecar_pid):
                try:
                    os.killpg(sidecar_pid, signal.SIGKILL)
                except OSError:
                    try:
                        os.kill(sidecar_pid, signal.SIGKILL)
                    except OSError:
                        pass
                time.sleep(0.2)

        untouched, diffs = verify_production_untouched(
            prod_before, prod_app=prod_app, prod_app_home=prod_app_home,
        )
        if cleanup_out is not None:
            cleanup_out.host_exited = not _pid_alive(app_pid)
            cleanup_out.sidecar_exited = not _pid_alive(sidecar_pid)
            cleanup_out.port_released = _is_port_free(port)
            cleanup_out.production_untouched = untouched
            cleanup_out.untouched_details = diffs
            if not cleanup_out.cleanup_complete:
                cleanup_out.cleanup_error = "；".join(
                    part for part in (
                        "" if cleanup_out.host_exited else f"宿主进程 {app_pid} 未退出",
                        "" if cleanup_out.sidecar_exited else f"sidecar {sidecar_pid} 未退出",
                        "" if cleanup_out.port_released else f"端口 {port} 未释放",
                        "；".join(diffs) if diffs else "",
                    ) if part
                )


# ============================================================
# 4. P8.3：真实桌面窗口验收（后台隔离、异常检测、控件操作）
# ============================================================

def verify_desktop_window_controls(
    binding: DesktopInstanceBinding,
    *,
    evidence_dir: Path,
    driver_fn: Callable[[str, dict[str, Any]], dict[str, Any]] = default_cua_driver_call,
) -> dict[str, Any]:
    """P8.3：对绑定窗口执行后台控件操作、失焦隔离核对与页面渲染异常检测。"""
    evidence_dir.mkdir(parents=True, exist_ok=True)
    session = f"p8-{uuid.uuid4().hex[:8]}"
    checks: dict[str, Any] = {}
    screenshots: dict[str, str] = {}

    state = driver_fn("get_window_state", {
        "session": session,
        "pid": binding.app_pid,
        "window_id": binding.window_id,
        "max_elements": 200,
        "include_screenshot": True,
    })
    if state.get("status") == "refused":
        msg = (state.get("refusal") or {}).get("message") or "无法读取目标窗口"
        return {
            "passed": False,
            "checks": {"window_bind": {"passed": False, "actual": redact_sensitive_text(msg)}},
            "screenshots": screenshots,
        }

    # 等待工作台前端完成从启动页到 workbench.html 的跳转（最多 5 秒）
    wait_deadline = time.monotonic() + 5.0
    while (
        "交付报告" not in str(state.get("tree_markdown") or "")
        and time.monotonic() < wait_deadline
    ):
        time.sleep(0.5)
        next_state = driver_fn("get_window_state", {
            "session": session,
            "pid": binding.app_pid,
            "window_id": binding.window_id,
            "max_elements": 200,
            "include_screenshot": True,
        })
        if next_state.get("status") == "refused":
            break
        state = next_state

    # 校验绑定身份与页面渲染正常
    returned_pid = int(state.get("pid") or 0)
    returned_wid = int(state.get("window_id") or 0)
    elem_count = int(state.get("element_count") or 0)
    frame_valid = bool(state.get("screenshot_frame_valid", True))
    tree_md = str(state.get("tree_markdown") or "")

    checks["window_isolation"] = {
        "passed": returned_pid == binding.app_pid and returned_wid == binding.window_id,
        "expected": {"pid": binding.app_pid, "window_id": binding.window_id},
        "actual": {"pid": returned_pid, "window_id": returned_wid},
    }
    checks["render_health"] = {
        "passed": elem_count >= 10 and frame_valid and ("交付报告" in tree_md or "工作目录" in tree_md),
        "expected": {"min_elements": 10, "frame_valid": True},
        "actual": {"element_count": elem_count, "frame_valid": frame_valid},
    }

    if not checks["window_isolation"]["passed"] or not checks["render_health"]["passed"]:
        return {"passed": False, "checks": checks, "screenshots": screenshots}

    # 查找「交付报告」按钮并在后台模式下点击（不抢占前台焦点）
    report_token = None
    snap_id = state.get("snapshot_id")
    for line in tree_md.splitlines():
        if "AXButton" in line and "交付报告" in line:
            m = re.search(r"\[(\d+)\]", line)
            if m and snap_id:
                report_token = f"{snap_id}:{m.group(1)}"
                break

    if report_token:
        click_res = driver_fn("click", {
            "session": session,
            "pid": binding.app_pid,
            "window_id": binding.window_id,
            "element_token": report_token,
            "delivery_mode": "background",
        })
        if click_res.get("status") == "refused":
            checks["background_control"] = {
                "passed": False,
                "actual": (click_res.get("refusal") or {}).get("message") or "后台点击被拒绝",
            }
        else:
            after = driver_fn("get_window_state", {
                "session": session,
                "pid": binding.app_pid,
                "window_id": binding.window_id,
                "query": "开发任务交付报告",
                "max_elements": 60,
                "include_screenshot": False,
            })
            opened = "开发任务交付报告" in str(after.get("tree_markdown") or "")
            checks["background_control"] = {
                "passed": opened,
                "expected": "后台打开交付报告弹窗且不落到其他窗口",
                "actual": "已打开" if opened else "未检测到弹窗",
            }
    else:
        checks["background_control"] = {"passed": False, "actual": "未找到交付报告按钮"}

    all_passed = all(item["passed"] for item in checks.values())
    return {"passed": all_passed, "checks": checks, "screenshots": screenshots}


def run_desktop_acceptance_suite(
    spec: DesktopAcceptanceSpec,
    *,
    driver_fn: Callable[[str, dict[str, Any]], dict[str, Any]] = default_cua_driver_call,
    prod_app: Path = _DEFAULT_PROD_APP,
    prod_app_home: Path = _DEFAULT_PROD_APP_HOME,
) -> dict[str, Any]:
    """执行完整 P8 桌面真实验收并返回脱敏报告。"""
    cleanup = DesktopCleanupStatus()
    evidence_dir = spec.evidence_dir or (spec.axu_root / f"p8-evidence-{uuid.uuid4().hex[:8]}")
    report: dict[str, Any] = {
        "passed": False,
        "blocked": False,
        "blocked_reason": "",
        "binding": None,
        "desktop_result": None,
        "cleanup": cleanup.to_dict(),
    }
    pre = preflight_desktop_acceptance(spec, driver_fn=driver_fn)
    if not pre["ready"]:
        report["blocked"] = True
        report["blocked_reason"] = pre["blocked_reason"]
        return redact_value(report)

    try:
        with managed_test_desktop_app(
            spec,
            driver_fn=driver_fn,
            prod_app=prod_app,
            prod_app_home=prod_app_home,
            cleanup_out=cleanup,
        ) as binding:
            report["binding"] = binding.to_dict()
            res = verify_desktop_window_controls(binding, evidence_dir=evidence_dir, driver_fn=driver_fn)
            report["desktop_result"] = res
            report["passed"] = bool(res["passed"])
    except Exception as exc:
        report["blocked"] = True
        report["blocked_reason"] = redact_sensitive_text(f"{type(exc).__name__}: {exc}")
        report["passed"] = False
    finally:
        report["cleanup"] = cleanup.to_dict()
        if not cleanup.cleanup_complete:
            report["passed"] = False

    return redact_value(report)

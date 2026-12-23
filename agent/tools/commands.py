"""受控的本地开发命令工具。

本模块不是通用 Shell：只接受参数数组，并且只允许项目检查、测试、构建与
格式检查的白名单命令。所有调用仍由风险中间件逐次审批。
"""

from __future__ import annotations

from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from ..context import (
    AgentContext,
    TaskCancelledError,
    TaskPausedError,
    check_cancelled,
    get_current_context,
    resolve_runtime_store,
)
from ..isolated_copy import REPRO_DIRNAME
from ..redaction import redact_sensitive_text
from ..sandbox import (
    is_os_sandbox_supported,
    sandbox_temp_dir,
    verify_reliable_sandbox_isolation,
    wrap_command_for_sandbox,
)
from . import files as files_mod


DEFAULT_TIMEOUT_SECONDS = 60
MAX_TIMEOUT_SECONDS = 300
EXTENDED_MAX_TIMEOUT_SECONDS = 1800
MAX_REPRO_SCRIPT_BYTES = 64 * 1024
MAX_OUTPUT_BYTES = 64 * 1024
_ALLOWED_NPM_SCRIPTS = frozenset({"test", "lint", "build", "check", "format:check", "format-check"})
_NPM_CI_ALLOWED_FLAGS = frozenset({"--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline", "--offline"})
_NPM_INSTALL_ALLOWED_FLAGS = frozenset({
    "--ignore-scripts", "--no-audit", "--no-fund", "--prefer-offline", "--offline", "--package-lock-only",
})
_PNPM_INSTALL_ALLOWED_FLAGS = frozenset({"--frozen-lockfile", "--ignore-scripts", "--offline", "--prefer-offline"})
_CARGO_SUBCOMMANDS = frozenset({"check", "test", "build", "clippy"})
_GO_SUBCOMMANDS = frozenset({"test", "vet", "build"})
_GO_BLOCKED_FLAGS = frozenset({"-exec", "-toolexec", "-overlay", "-o", "-c"})
_NODE_REPRO_BLOCKED_FLAGS = frozenset({
    "-e", "--eval", "-p", "--print", "-c", "--check", "--import", "-r", "--require", "--loader", "--experimental-loader",
})
_RUFF_BLOCKED_FLAGS = frozenset({"--fix", "--fix-only", "--unsafe-fixes", "--add-noqa"})
_MYPY_BLOCKED_FLAGS = frozenset({"--python-executable", "--install-types", "--non-interactive"})
_TSC_BLOCKED_FLAGS = frozenset({"--watch", "-w", "--outDir", "--outFile", "--declarationDir"})
_ESLINT_BLOCKED_FLAGS = frozenset({"--fix", "--fix-dry-run", "--fix-type", "--output-file", "-o"})
_DECLARED_CHECK_BLOCKED_BINS = frozenset({
    "sh", "bash", "zsh", "dash", "fish", "ksh", "csh", "pwsh", "powershell", "cmd",
    "python", "python3", "node", "deno", "bun", "ruby", "perl", "php",
    "env", "sudo", "su", "xargs", "curl", "wget", "rm", "mv", "cp", "chmod", "chown",
})
_DECLARED_CHECK_BIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_NODE_BIN_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "/usr/local/go/bin")
_PACKAGE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
_PACKAGE_VERSION = re.compile(r"[0-9][A-Za-z0-9.!+_-]{0,63}")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PEP508_REQ_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}"
    r"(?:\[[A-Za-z0-9._,-]+\])?"
    r"(?:\s*(?:===|==|~=|!=|>=|<=|>|<)\s*[A-Za-z0-9.*+!_-]+(?:\s*,\s*(?:===|==|~=|!=|>=|<=|>|<)\s*[A-Za-z0-9.*+!_-]+)*)?$"
)
_ENV_SETUP_CATEGORIES = frozenset({"python_env_local", "python_env_setup", "python_dependency", "node_dependency"})
_NETWORK_COMMAND_CATEGORIES = frozenset({"python_env_setup", "python_dependency", "node_dependency"})
_NON_VERIFICATION_COMMAND_CATEGORIES = _ENV_SETUP_CATEGORIES | {"repro_script"}
_COMMAND_ALLOW_NETWORK: ContextVar[bool] = ContextVar("_command_allow_network", default=False)


class CommandValidationError(ValueError):
    """命令不属于受控开发白名单。"""


def _active_isolated_copy(context: AgentContext | None = None) -> Any:
    """获取当前上下文绑定的隔离工作区副本（如有）。"""
    ctx = context if context is not None else get_current_context()
    return getattr(ctx, "isolated_copy", None) if ctx is not None else None


def _workspace_root() -> Path:
    """返回规范化的工作目录；命令及 cwd 永远不能走出这里。"""
    return files_mod.workspace_root()


def _resolve_cwd(cwd: str) -> Path:
    root = _workspace_root()
    candidate = (root / (cwd or ".")).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_dir():
        raise CommandValidationError("cwd 必须是当前工作目录内已存在的目录。")
    return candidate


def _nearest_project_root(cwd: Path, root: Path, markers: tuple[str, ...]) -> Path | None:
    """从实际 cwd 向上找最近项目标记，搜索范围不超出工作区根目录。"""
    current = cwd
    while current.is_relative_to(root):
        if any((current / marker).is_file() for marker in markers):
            return current
        if current == root:
            break
        current = current.parent
    return None


def _manifest_scripts(project_root: Path) -> dict[str, str]:
    """读取最近 package.json 的脚本内容，格式异常时安全地返回空映射。"""
    manifest = project_root / "package.json"
    if not manifest.is_file():
        return {}
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict):
        return {}
    scripts = payload.get("scripts")
    return {name: value for name, value in scripts.items() if isinstance(value, str)} if isinstance(scripts, dict) else {}


def _nearest_python_project_root(cwd: Path, root: Path) -> Path | None:
    """识别 cwd 所属的最近 Python 项目，兼容只有 .venv 的空项目或旧项目。"""
    markers = ("pyproject.toml", "pytest.ini", "setup.py", "tests")
    current = cwd
    while current.is_relative_to(root):
        if (
            any((current / marker).exists() for marker in markers)
            or any(current.glob("requirements*.txt"))
            or (current / ".venv" / "pyvenv.cfg").is_file()
        ):
            return current
        if current == root:
            break
        current = current.parent
    return None


def _is_trusted_python_target(resolved: Path, project_root: Path, name: str) -> bool:
    """确认软链接目标位于工作区之外的真实 Python 解释器目录，防止指向工作区内恶意脚本。"""
    if resolved.is_relative_to(project_root) or resolved.is_relative_to(_workspace_root()):
        return False
    if not resolved.is_file() or not os.access(resolved, os.X_OK):
        return False
    if not resolved.name.startswith("python"):
        return False
    installed = shutil.which(name, path=_safe_environment()["PATH"])
    if installed is not None:
        try:
            if resolved == Path(installed).resolve(strict=True):
                return True
        except OSError:
            pass
    home = Path.home()
    trusted_roots = (
        Path("/usr/bin"),
        Path("/usr/local"),
        Path("/opt/homebrew"),
        Path("/opt/miniconda3"),
        Path("/opt/anaconda3"),
        Path("/Library/Frameworks/Python.framework"),
        Path("/Applications/Xcode.app"),
        home / ".pyenv" / "versions",
        home / ".local" / "share" / "uv" / "python",
        home / "miniconda3",
        home / "anaconda3",
        home / "miniforge3",
        home / "mambaforge",
    )
    return any(resolved.is_relative_to(root) for root in trusted_roots)


def _pyvenv_cfg_has_trusted_home(project_root: Path, name: str) -> bool:
    """核验 .venv/pyvenv.cfg 的 home/executable 指向工作区外可信 Python 目录（兼容 --copies）。"""
    cfg_path = project_root / ".venv" / "pyvenv.cfg"
    if not cfg_path.is_file() or cfg_path.is_symlink():
        return False
    try:
        lines = cfg_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return False
    values: dict[str, str] = {}
    for line in lines:
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip().lower()] = v.strip()
    raw_ref = values.get("executable") or values.get("home") or ""
    if not raw_ref:
        return False
    try:
        ref = Path(raw_ref).expanduser().resolve(strict=True)
    except OSError:
        return False
    if ref.is_relative_to(project_root) or ref.is_relative_to(_workspace_root()):
        return False
    if ref.is_dir():
        cand = ref / name
        if not cand.is_file():
            cand = ref / "python3"
        if not cand.is_file():
            return False
        return _is_trusted_python_target(cand.resolve(), project_root, name)
    return _is_trusted_python_target(ref, project_root, name)


def _project_venv_python(project_root: Path | None, name: str) -> Path | None:
    """仅选用项目可信虚拟环境解释器（POSIX 校验符号链接或 --copies，Windows 校验 Scripts/python.exe）。"""
    if project_root is None or not (project_root / ".venv" / "pyvenv.cfg").is_file():
        return None
    if os.name == "nt":
        venv_scripts = project_root / ".venv" / "Scripts"
        if venv_scripts.is_symlink():
            return None
        exe_name = "python.exe" if name in {"python", "python3"} else f"{name}.exe"
        candidate = venv_scripts / exe_name
        if not candidate.is_file() or candidate.is_symlink():
            return None
        return candidate

    venv_bin = project_root / ".venv" / "bin"
    if venv_bin.is_symlink():
        return None
    candidate = venv_bin / name
    if candidate.is_symlink():
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            return None
        if _is_trusted_python_target(resolved, project_root, name):
            return candidate
        return None
    if candidate.is_file() and os.access(candidate, os.X_OK):
        if _pyvenv_cfg_has_trusted_home(project_root, name):
            return candidate
    return None


def _validate_path_args(
    args: list[str],
    resolved_cwd: Path,
    root: Path,
    *,
    label: str,
    blocked_flags: frozenset[str] = frozenset(),
) -> None:
    """校验命令参数中的路径不越界，并拦截显式禁止的写/执行标志。"""
    for arg in args:
        if arg.startswith("-"):
            flag_name = arg.split("=", 1)[0]
            if flag_name in blocked_flags:
                raise CommandValidationError(f"{label} 不允许使用参数 {flag_name}。")
            continue
        candidate = (resolved_cwd / arg).resolve()
        if not candidate.is_relative_to(root):
            raise CommandValidationError(f"{label} 路径必须位于当前工作目录内。")


def _load_project_declared_checks(root: Path) -> list[list[str]]:
    """读取项目 `.axu/checks.json` 中声明的扩展只读检查白名单。"""
    config_path = root / ".axu" / "checks.json"
    if not config_path.is_file() or config_path.is_symlink():
        return []
    try:
        if config_path.stat().st_size > 32 * 1024:
            return []
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    if not isinstance(payload, dict):
        return []

    raw_items: list[object] = []
    if isinstance(payload.get("checks"), list):
        for entry in payload["checks"]:
            if isinstance(entry, dict) and isinstance(entry.get("argv"), list):
                raw_items.append(entry["argv"])
    if isinstance(payload.get("allowed_commands"), list):
        raw_items.extend(payload["allowed_commands"])

    declared: list[list[str]] = []
    for item in raw_items:
        if not isinstance(item, list) or not (1 <= len(item) <= 16):
            continue
        if any(not isinstance(part, str) or not part or "\x00" in part or "\n" in part or "\r" in part for part in item):
            continue
        exe = item[0]
        if not _DECLARED_CHECK_BIN_RE.fullmatch(exe) or exe in _DECLARED_CHECK_BLOCKED_BINS:
            continue
        declared.append(list(item))
    return declared


def _validate_install_args(
    args: list[str],
    resolved_cwd: Path,
    root: Path,
    *,
    label: str,
) -> list[str]:
    """校验 pip / uv pip install 参数：只允许安全选项、工作区内需求文件与 PEP 508 包规格。"""
    if not args:
        raise CommandValidationError(f"{label} 需要至少一个安装包或 -r 需求文件参数。")
    validated: list[str] = []
    idx = 0
    while idx < len(args):
        arg = args[idx]
        if arg in {"--upgrade", "-U", "--no-deps", "--reinstall"}:
            validated.append(arg)
            idx += 1
            continue
        if arg in {"-r", "--requirement", "-e", "--editable"}:
            if idx + 1 >= len(args):
                raise CommandValidationError(f"{label} 的参数 {arg} 缺少目标路径。")
            target_arg = args[idx + 1]
            candidate = (resolved_cwd / target_arg).resolve()
            if not candidate.is_relative_to(root):
                raise CommandValidationError(f"{label} 路径必须位于当前工作目录内。")
            if arg in {"-r", "--requirement"} and not candidate.is_file():
                raise CommandValidationError(f"{label} 需求文件不存在：{target_arg}")
            if arg in {"-e", "--editable"} and not candidate.is_dir():
                raise CommandValidationError(f"{label} 可编辑安装目录不存在：{target_arg}")
            validated.extend([arg, target_arg])
            idx += 2
            continue
        if arg.startswith("-"):
            raise CommandValidationError(f"{label} 不允许使用参数 {arg}。")
        if "://" in arg or "@" in arg or "/" in arg or "\\" in arg or ".." in arg:
            raise CommandValidationError(f"{label} 只允许常规 PyPI 包规格或工作区内 -r/-e，不允许 URL 或路径安装。")
        if _PEP508_REQ_RE.fullmatch(arg) is None:
            raise CommandValidationError(f"{label} 包含无效的依赖规格：{arg}")
        validated.append(arg)
        idx += 1
    return validated


def _host_python_for_venv() -> str | None:
    """选择用于创建 .venv 的可信宿主 Python 解释器（PyInstaller 打包环境跳过 frozen sidecar）。"""
    env_path = _safe_environment()["PATH"]
    candidates: list[str | None] = []
    if not getattr(sys, "frozen", False):
        candidates.append(sys.executable)
    candidates.extend([
        shutil.which("python3", path=env_path),
        shutil.which("python", path=env_path),
    ])
    for candidate in candidates:
        if not candidate:
            continue
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def _effective_max_timeout_seconds(
    argv: Any,
    cwd: str,
    context: AgentContext | None = None,
) -> int:
    """返回本次命令允许的最大超时秒数：默认 300s；仅当已批准计划显式声明更长超时时放宽至 <=1800s。"""
    ctx = context if context is not None else get_current_context()
    auth = getattr(ctx, "plan_authorization", None) if ctx is not None else None
    if auth is None or getattr(auth, "revoked", True):
        return MAX_TIMEOUT_SECONDS
    plan_state = getattr(ctx, "plan_state", None)
    if plan_state is not None:
        snap = plan_state.snapshot()
        if snap.get("scope_version", 0) <= 0 or snap.get("scope_version") != getattr(auth, "scope_version", -1):
            return MAX_TIMEOUT_SECONDS
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        return MAX_TIMEOUT_SECONDS
    try:
        root = _workspace_root()
        resolved_cwd = _resolve_cwd(cwd)
        rel_cwd = str(resolved_cwd.relative_to(root).as_posix())
        if rel_cwd == ".":
            rel_cwd = "."
    except Exception:
        return MAX_TIMEOUT_SECONDS

    def _strip_iso(cmd_argv: list[str]) -> list[str]:
        out = list(cmd_argv)
        if len(out) >= 3 and out[1] == "-I":
            out.pop(1)
        if out and Path(out[0]).name.startswith("python") and len(out) >= 3 and out[1:3] == ["-m", "pytest"]:
            return ["pytest", *out[3:]]
        return out

    req_norm = _strip_iso(argv)
    best = MAX_TIMEOUT_SECONDS
    for item in (getattr(auth, "allowed_commands", None) or ()):
        if not isinstance(item, dict):
            continue
        item_argv = item.get("argv")
        item_cwd = str(item.get("cwd") or ".")
        if item_cwd in {"", "./"}:
            item_cwd = "."
        if not isinstance(item_argv, list) or item_cwd != rel_cwd:
            continue
        if item_argv == argv or _strip_iso([str(x) for x in item_argv]) == req_norm:
            declared = item.get("timeout_seconds")
            if isinstance(declared, int) and not isinstance(declared, bool):
                best = max(best, min(declared, EXTENDED_MAX_TIMEOUT_SECONDS))
    return best


def _validate_repro_script(
    script_arg: str,
    extra_args: list[str],
    resolved_cwd: Path,
    root: Path,
    *,
    allowed_suffixes: frozenset[str],
    blocked_flags: frozenset[str],
) -> Path:
    """校验沙箱复现脚本必须位于 `.axu-repro/` 目录内、非符号链接且满足大小与 OS 沙箱约束。"""
    if not is_os_sandbox_supported():
        raise CommandValidationError("当前环境不支持 OS 进程沙箱，禁止运行复现脚本。")
    repro_root = root / REPRO_DIRNAME
    if repro_root.is_symlink():
        raise CommandValidationError(f"{REPRO_DIRNAME} 目录不能是符号链接。")
    raw_candidate = resolved_cwd / script_arg
    if raw_candidate.is_symlink():
        raise CommandValidationError("复现脚本不能是符号链接。")
    candidate = raw_candidate.resolve()
    if not candidate.is_relative_to(repro_root.resolve()):
        raise CommandValidationError(f"复现脚本必须位于当前工作目录的 `{REPRO_DIRNAME}/` 子目录内。")
    cur = candidate
    while cur != root and cur.is_relative_to(root):
        if cur.is_symlink():
            raise CommandValidationError("复现脚本路径中不能包含符号链接。")
        cur = cur.parent
    if not candidate.is_file() or candidate.suffix.lower() not in allowed_suffixes:
        allowed_str = "/".join(sorted(allowed_suffixes))
        raise CommandValidationError(f"复现脚本必须是 `{REPRO_DIRNAME}/` 内已存在的 {allowed_str} 普通文件。")
    if candidate.stat().st_size > MAX_REPRO_SCRIPT_BYTES:
        raise CommandValidationError("复现脚本不能超过 64 KiB。")
    _validate_path_args(extra_args, resolved_cwd, root, label="复现脚本", blocked_flags=blocked_flags)
    return candidate


def _validate_argv(
    argv: list[str],
    cwd: str,
    timeout_seconds: int,
    *,
    context: AgentContext | None = None,
) -> tuple[list[str], Path, str]:
    """校验结构化命令并返回规范化 argv、cwd 与命令类别。"""
    if not isinstance(argv, list) or not argv or any(not isinstance(item, str) or not item for item in argv):
        raise CommandValidationError("argv 必须是非空字符串数组，不能传 Shell 命令文本。")
    if len(argv) > 32:
        raise CommandValidationError("命令参数数量超过上限（最多 32 个）；请复用已有测试命令（如 python3 -m pytest -q）。")
    if any("\x00" in item or "\n" in item or "\r" in item for item in argv):
        raise CommandValidationError("命令参数包含不允许的控制字符（空字符或换行）；请勿在 argv 中内嵌多行脚本，请直接运行 pytest 或 .axu-repro/*.py。")
    max_timeout = _effective_max_timeout_seconds(argv, cwd, context)
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or not 1 <= timeout_seconds <= max_timeout:
        raise CommandValidationError(f"timeout_seconds 必须在 1-{max_timeout} 秒之间。")

    resolved_cwd = _resolve_cwd(cwd)
    root = _workspace_root()
    command = argv[0]

    if command == "git":
        allowed = {
            ("status",), ("status", "--short"), ("diff",), ("diff", "--check"),
            ("log",), ("log", "--oneline"),
        }
        if tuple(argv[1:]) not in allowed:
            raise CommandValidationError("只允许 git status、git diff、git diff --check、git log 或 git log --oneline。")
        return argv, resolved_cwd, "git_check"

    python_project = _nearest_python_project_root(resolved_cwd, root)
    venv_commands = {name: _project_venv_python(python_project, name) for name in ("python", "python3")}
    # P3.3：隔离副本排除了 .venv，但允许以只读方式复用原目录经校验的可信虚拟环境解释器与锁定依赖。
    isolated_copy = _active_isolated_copy()
    runtime_env = getattr(isolated_copy, "runtime_env", None) if isolated_copy is not None else None
    trusted_py = getattr(runtime_env, "trusted_python", None) if runtime_env is not None else None
    if trusted_py and Path(trusted_py).exists():
        for name in ("python", "python3"):
            if venv_commands[name] is None:
                venv_commands[name] = Path(trusted_py)
    venv_paths = {str(path) for path in venv_commands.values() if path is not None}
    if python_project is not None and command not in venv_paths and ("/" in command or "\\" in command):
        candidate_norm = Path(os.path.normpath(str(resolved_cwd / command)))
        bin_dir = "Scripts" if os.name == "nt" else "bin"
        for name in ("python", "python3"):
            exe_name = f"{name}.exe" if os.name == "nt" else name
            expected_path = Path(os.path.normpath(str(python_project / ".venv" / bin_dir / exe_name)))
            resolved_venv_py = venv_commands.get(name) or venv_commands.get("python3") or venv_commands.get("python")
            if candidate_norm == expected_path and resolved_venv_py is not None:
                command = str(resolved_venv_py)
                argv = [command, *argv[1:]]
                break
    if command in {"pytest", sys.executable, "python", "python3"} | venv_paths:
        if command == "pytest":
            venv_py = venv_commands.get("python3") or venv_commands.get("python")
            if venv_py is not None:
                command = str(venv_py)
                argv = [command, "-m", "pytest", *argv[1:]]
        else:
            raw_suffix = argv[2:] if len(argv) > 1 and argv[1] == "-I" else argv[1:]
            # python -m venv .venv 必须在创建前校验，不替换成尚未存在的 .venv 解释器
            if len(raw_suffix) >= 2 and raw_suffix[:2] == ["-m", "venv"]:
                venv_args = raw_suffix[2:]
                venv_flags: list[str] = []
                pos_args: list[str] = []
                for item in venv_args:
                    if item in {"--clear", "--copies"}:
                        if item not in venv_flags:
                            venv_flags.append(item)
                    else:
                        pos_args.append(item)
                if pos_args != [".venv"]:
                    raise CommandValidationError("python -m venv 只允许在当前项目创建 `.venv`（可带 `--clear` / `--copies`）。")
                target_venv = resolved_cwd / ".venv"
                if target_venv.is_symlink() or (target_venv / "bin").is_symlink() or (target_venv / "Scripts").is_symlink():
                    raise CommandValidationError("项目虚拟环境目录不能是符号链接。")
                host_py = _host_python_for_venv()
                if host_py is None:
                    raise CommandValidationError("当前环境未找到可用的 Python 解释器以创建 .venv。")
                return [host_py, "-I", "-m", "venv", *venv_flags, ".venv"], resolved_cwd, "python_env_local"
            if command in venv_commands and venv_commands[command] is not None:
                command = str(venv_commands[command])
                argv = [command, *argv[1:]]
        # 审计库保存的是补入 -I 的真实 argv；修复入口只能原样复跑它。
        # 仍只允许恰好位于解释器后、pytest 模块前的这一项隔离参数。
        isolated = command != "pytest" and len(argv) > 1 and argv[1] == "-I"
        suffix = argv[2:] if isolated else argv[1:]
        is_pytest = command == "pytest" or (len(suffix) >= 2 and suffix[:2] == ["-m", "pytest"])
        is_ruff_mod = len(suffix) >= 2 and suffix[:2] == ["-m", "ruff"]
        is_mypy_mod = len(suffix) >= 2 and suffix[:2] == ["-m", "mypy"]
        is_pip_install = (
            (len(suffix) >= 3 and suffix[:3] == ["-m", "pip", "install"])
            or (len(suffix) >= 5 and suffix[:5] == ["-m", "pip", "--isolated", "install", "--require-virtualenv"])
        )
        if command != "pytest" and not is_pytest and not is_ruff_mod and not is_mypy_mod and not is_pip_install:
            if suffix and not suffix[0].startswith("-"):
                repro_candidate = (resolved_cwd / suffix[0]).resolve()
                if repro_candidate.is_relative_to((root / REPRO_DIRNAME).resolve()) or suffix[0].replace("\\", "/").lstrip("./").startswith(f"{REPRO_DIRNAME}/"):
                    script_file = _validate_repro_script(
                        suffix[0],
                        suffix[1:],
                        resolved_cwd,
                        root,
                        allowed_suffixes=frozenset({".py"}),
                        blocked_flags=frozenset({"-c", "-e", "--eval"}),
                    )
                    repro_py = (
                        str(venv_commands.get("python3") or venv_commands.get("python"))
                        if (venv_commands.get("python3") or venv_commands.get("python")) is not None
                        else (_host_python_for_venv() or command)
                    )
                    rel_script = str(script_file.relative_to(resolved_cwd)) if script_file.is_relative_to(resolved_cwd) else str(script_file)
                    return [repro_py, "-B", rel_script, *suffix[1:]], resolved_cwd, "repro_script"
            raise CommandValidationError("Python 仅允许 pytest、ruff、mypy、venv、.venv pip install 或 .axu-repro/*.py 复现脚本。")
        if is_pip_install:
            venv_py = _project_venv_python(python_project, "python" if os.name == "nt" else "python3")
            if venv_py is None:
                raise CommandValidationError("当前项目没有可用的 .venv；请先运行 `python3 -m venv .venv` 或 `uv venv .venv`。")
            if suffix[:5] == ["-m", "pip", "--isolated", "install", "--require-virtualenv"]:
                raw_install_args = [
                    item for item in suffix[5:]
                    if item not in {"--no-input", "--disable-pip-version-check"}
                ]
            else:
                raw_install_args = suffix[3:]
            install_args = _validate_install_args(raw_install_args, resolved_cwd, root, label="pip install")
            normalized = [
                str(venv_py), "-I", "-m", "pip", "--isolated", "install",
                "--require-virtualenv", "--no-input", "--disable-pip-version-check",
                *install_args,
            ]
            return normalized, resolved_cwd, "python_dependency"
        if python_project is None:
            raise CommandValidationError("当前工作目录未识别为 Python 项目，不能运行 Python 检查。")
        if is_ruff_mod:
            ruff_args = suffix[2:]
            if not ruff_args or (ruff_args[0] != "check" and ruff_args[:2] != ["format", "--check"]):
                raise CommandValidationError("ruff 仅允许 `ruff check` 或 `ruff format --check`。")
            _validate_path_args(ruff_args[1:], resolved_cwd, root, label="ruff", blocked_flags=_RUFF_BLOCKED_FLAGS)
            normalized = argv if isolated else [command, "-I", *argv[1:]]
            return normalized, resolved_cwd, "python_lint"
        if is_mypy_mod:
            _validate_path_args(suffix[2:], resolved_cwd, root, label="mypy", blocked_flags=_MYPY_BLOCKED_FLAGS)
            normalized = argv if isolated else [command, "-I", *argv[1:]]
            return normalized, resolved_cwd, "python_typecheck"
        path_args = suffix if command == "pytest" else suffix[2:]
        _validate_path_args(path_args, resolved_cwd, root, label="pytest")
        # `python -m pytest` 默认把 cwd 放在 sys.path[0]。Agent 若先获批
        # 写入同名 pytest.py，就能借测试白名单执行任意代码。隔离模式忽略 cwd
        # 与 PYTHONPATH，仍保留已安装的 pytest 和项目测试路径。
        normalized = argv if command == "pytest" or isolated else [command, "-I", *argv[1:]]
        return normalized, resolved_cwd, "python_test"

    if command == "uv" and len(argv) >= 2:
        subcommand = argv[1]
        if subcommand == "venv":
            uv_args = argv[2:]
            norm_args: list[str] = ["uv", "venv"]
            target_seen = False
            idx = 0
            while idx < len(uv_args):
                arg = uv_args[idx]
                if arg in {"--clear", "--seed", "--no-seed"}:
                    norm_args.append(arg)
                    idx += 1
                elif arg == "--python":
                    if idx + 1 >= len(uv_args) or _SAFE_IDENT_RE.fullmatch(uv_args[idx + 1]) is None:
                        raise CommandValidationError("uv venv --python 只允许指定版本或解释器名称。")
                    norm_args.extend([arg, uv_args[idx + 1]])
                    idx += 2
                elif arg.startswith("--python="):
                    val = arg.split("=", 1)[1]
                    if _SAFE_IDENT_RE.fullmatch(val) is None:
                        raise CommandValidationError("uv venv --python 只允许指定版本或解释器名称。")
                    norm_args.append(arg)
                    idx += 1
                elif arg == ".venv" and not target_seen:
                    target_seen = True
                    norm_args.append(".venv")
                    idx += 1
                else:
                    raise CommandValidationError("uv venv 只允许在当前项目创建 `.venv`（支持 --python/--clear/--seed）。")
            if not target_seen:
                norm_args.append(".venv")
            target_venv = resolved_cwd / ".venv"
            if target_venv.is_symlink() or (target_venv / "bin").is_symlink() or (target_venv / "Scripts").is_symlink():
                raise CommandValidationError("项目虚拟环境目录不能是符号链接。")
            return norm_args, resolved_cwd, "python_env_setup"

        if subcommand == "sync":
            if _nearest_project_root(resolved_cwd, root, ("pyproject.toml",)) is None:
                raise CommandValidationError("当前目录未找到 pyproject.toml，不能运行 uv sync。")
            sync_args = argv[2:]
            idx = 0
            while idx < len(sync_args):
                arg = sync_args[idx]
                if arg in {"--frozen", "--locked", "--no-dev", "--dev", "--all-extras", "--no-install-project", "--no-editable", "--reinstall", "--upgrade"}:
                    idx += 1
                elif arg in {"--extra", "--group", "--python"}:
                    if idx + 1 >= len(sync_args) or _SAFE_IDENT_RE.fullmatch(sync_args[idx + 1]) is None:
                        raise CommandValidationError(f"uv sync 参数 {arg} 缺少合法标识符。")
                    idx += 2
                else:
                    raise CommandValidationError(f"uv sync 不允许使用参数 {arg}。")
            return argv, resolved_cwd, "python_dependency"

        if subcommand == "pip" and len(argv) >= 3 and argv[2] == "install":
            venv_py = _project_venv_python(python_project, "python" if os.name == "nt" else "python3")
            if venv_py is None:
                raise CommandValidationError("当前项目没有可用的 .venv；请先运行 `uv venv .venv` 或 `python3 -m venv .venv`。")
            raw_uv_pip_args = argv[3:]
            # 若调用方再次校验已归一化的 ["--python", str(venv_py), ...]，剥离后重新校验
            if len(raw_uv_pip_args) >= 2 and raw_uv_pip_args[0] == "--python" and raw_uv_pip_args[1] == str(venv_py):
                raw_uv_pip_args = raw_uv_pip_args[2:]
            install_args = _validate_install_args(raw_uv_pip_args, resolved_cwd, root, label="uv pip install")
            return ["uv", "pip", "install", "--python", str(venv_py), *install_args], resolved_cwd, "python_dependency"

        raise CommandValidationError("uv 仅允许 venv、sync 或 pip install。")

    if command == "ruff":
        if python_project is None:
            raise CommandValidationError("当前工作目录未识别为 Python 项目，不能运行 ruff。")
        ruff_args = argv[1:]
        if not ruff_args or (ruff_args[0] != "check" and ruff_args[:2] != ["format", "--check"]):
            raise CommandValidationError("ruff 仅允许 `ruff check` 或 `ruff format --check`。")
        _validate_path_args(ruff_args[1:], resolved_cwd, root, label="ruff", blocked_flags=_RUFF_BLOCKED_FLAGS)
        return argv, resolved_cwd, "python_lint"

    if command == "mypy":
        if python_project is None:
            raise CommandValidationError("当前工作目录未识别为 Python 项目，不能运行 mypy。")
        _validate_path_args(argv[1:], resolved_cwd, root, label="mypy", blocked_flags=_MYPY_BLOCKED_FLAGS)
        return argv, resolved_cwd, "python_typecheck"

    if command == "tsc" or (command == "npx" and len(argv) >= 2 and argv[1] == "tsc"):
        if _nearest_project_root(resolved_cwd, root, ("package.json", "tsconfig.json")) is None:
            raise CommandValidationError("当前工作目录未识别为 TypeScript/Node 项目，不能运行 tsc。")
        tsc_args = argv[2:] if command == "npx" else argv[1:]
        if "--noEmit" not in tsc_args:
            raise CommandValidationError("tsc 仅允许只读类型检查，必须包含 --noEmit。")
        _validate_path_args(tsc_args, resolved_cwd, root, label="tsc", blocked_flags=_TSC_BLOCKED_FLAGS)
        return argv, resolved_cwd, "node_typecheck"

    if command == "eslint" or (command == "npx" and len(argv) >= 2 and argv[1] == "eslint"):
        if _nearest_project_root(resolved_cwd, root, ("package.json",)) is None:
            raise CommandValidationError("当前工作目录未识别为 Node 项目，不能运行 eslint。")
        eslint_args = argv[2:] if command == "npx" else argv[1:]
        _validate_path_args(eslint_args, resolved_cwd, root, label="eslint", blocked_flags=_ESLINT_BLOCKED_FLAGS)
        return argv, resolved_cwd, "node_lint"

    if command == "node":
        if len(argv) < 2 or argv[1].startswith("-"):
            raise CommandValidationError("node 仅允许运行 `.axu-repro/` 目录内的受控复现脚本，不支持内联或交互模式。")
        script_file = _validate_repro_script(
            argv[1],
            argv[2:],
            resolved_cwd,
            root,
            allowed_suffixes=frozenset({".js", ".mjs", ".cjs"}),
            blocked_flags=_NODE_REPRO_BLOCKED_FLAGS,
        )
        rel_script = str(script_file.relative_to(resolved_cwd)) if script_file.is_relative_to(resolved_cwd) else str(script_file)
        return ["node", rel_script, *argv[2:]], resolved_cwd, "repro_script"

    if command == "npm" and len(argv) >= 2:
        if len(argv) == 3 and argv[1] == "run":
            script = argv[2]
            project_root = _nearest_project_root(resolved_cwd, root, ("package.json",))
            if project_root is None or script not in _ALLOWED_NPM_SCRIPTS or script not in _manifest_scripts(project_root):
                raise CommandValidationError("npm 只允许 package.json 中的 test、lint、build、check 或格式检查脚本。")
            return argv, resolved_cwd, "node_script"
        if argv[1] in {"ci", "install"}:
            project_root = _nearest_project_root(resolved_cwd, root, ("package.json",))
            if project_root is None:
                raise CommandValidationError("当前工作目录未识别为 Node 项目（缺少 package.json）。")
            if (project_root / "node_modules").is_symlink():
                raise CommandValidationError("项目 node_modules 目录不能是符号链接。")
            flags = argv[2:]
            if argv[1] == "ci":
                if not ((project_root / "package-lock.json").is_file() or (project_root / "npm-shrinkwrap.json").is_file()):
                    raise CommandValidationError("npm ci 需要项目存在 package-lock.json 或 npm-shrinkwrap.json。")
                if any(flag not in _NPM_CI_ALLOWED_FLAGS for flag in flags):
                    raise CommandValidationError("npm ci 只允许携带 --ignore-scripts/--no-audit/--no-fund/--prefer-offline/--offline，不允许指定包名或任意选项。")
                return argv, resolved_cwd, "node_dependency"
            if not (project_root / "package-lock.json").is_file():
                raise CommandValidationError("npm install 仅允许在存在 package-lock.json 时按锁文件安装。")
            if "--ignore-scripts" not in flags or any(flag not in _NPM_INSTALL_ALLOWED_FLAGS for flag in flags):
                raise CommandValidationError("npm install 必须显式包含 --ignore-scripts 且禁止携带包名、URL 或非白名单参数。")
            return argv, resolved_cwd, "node_dependency"
        raise CommandValidationError("npm 只允许 package.json 检查脚本（run test/lint/build/check）或按锁文件的 npm ci / npm install --ignore-scripts。")

    if command == "pnpm" and len(argv) >= 2:
        if argv[1] != "install":
            raise CommandValidationError("pnpm 仅允许按锁文件执行 `pnpm install --frozen-lockfile`。")
        project_root = _nearest_project_root(resolved_cwd, root, ("package.json",))
        if project_root is None or not (project_root / "pnpm-lock.yaml").is_file():
            raise CommandValidationError("pnpm install 需要项目同时存在 package.json 与 pnpm-lock.yaml。")
        if (project_root / "node_modules").is_symlink():
            raise CommandValidationError("项目 node_modules 目录不能是符号链接。")
        flags = argv[2:]
        if "--frozen-lockfile" not in flags or any(flag not in _PNPM_INSTALL_ALLOWED_FLAGS for flag in flags):
            raise CommandValidationError("pnpm install 必须显式包含 --frozen-lockfile 且禁止传入包名或非白名单选项。")
        return argv, resolved_cwd, "node_dependency"

    if command == "go" and len(argv) >= 2:
        if _nearest_project_root(resolved_cwd, root, ("go.mod",)) is None:
            raise CommandValidationError("当前工作目录未识别为 Go 项目（缺少 go.mod），不能运行 go 命令。")
        subcommand = argv[1]
        if subcommand not in _GO_SUBCOMMANDS:
            raise CommandValidationError("go 命令只允许 test、vet 或 build。")
        for arg in argv[2:]:
            if arg.startswith("-"):
                flag_name = arg.split("=", 1)[0]
                if flag_name in _GO_BLOCKED_FLAGS:
                    raise CommandValidationError(f"go {subcommand} 不允许使用参数 {flag_name}。")
                continue
            pkg_target = arg[:-4] if arg.endswith("/...") else ("." if arg == "..." else arg)
            if pkg_target == "./...":
                pkg_target = "."
            candidate = (resolved_cwd / pkg_target).resolve()
            if not candidate.is_relative_to(root):
                raise CommandValidationError(f"go {subcommand} 目标路径必须位于当前工作目录内。")
        return argv, resolved_cwd, "go_check"

    if command == "alembic" and len(argv) >= 2:
        if _nearest_project_root(resolved_cwd, root, ("alembic.ini",)) is None:
            raise CommandValidationError("当前工作目录未找到 alembic.ini，无法演练数据库迁移。")
        sub = argv[1]
        rest = argv[2:]
        if sub in {"current", "history"} and len(rest) <= 2:
            return argv, resolved_cwd, "migration_rehearsal"
        allowed_targets = {
            ("upgrade", "head"),
            ("upgrade", "+1"),
            ("downgrade", "-1"),
            ("downgrade", "base"),
        }
        if not rest or (sub, rest[0]) not in allowed_targets:
            raise CommandValidationError("alembic 仅允许 current、history 或 upgrade head/+1、downgrade -1/base。")
        extra = rest[1:]
        lower_joined = " ".join(extra).lower()
        if any(bad in lower_joined for bad in ("prod", "production")):
            raise CommandValidationError("禁止对生产库执行 alembic 迁移演练。")
        has_sql_dry_run = "--sql" in extra
        has_isolated_db = False
        for idx, token in enumerate(extra):
            if token == "-x" and idx + 1 < len(extra) and extra[idx + 1].startswith("db="):
                db_val = extra[idx + 1][3:].strip()
                if db_val.startswith("sqlite:///"):
                    db_val = db_val[len("sqlite:///"):]
                db_path = (resolved_cwd / db_val).resolve() if db_val else None
                if (
                    db_path is not None
                    and db_path.is_relative_to(root)
                    and (".axu-repro" in db_path.parts or "tmp" in db_path.name.lower() or "test" in db_path.name.lower())
                ):
                    has_isolated_db = True
        if not (has_sql_dry_run or has_isolated_db):
            raise CommandValidationError(
                "禁止直接对原库执行迁移演练：请使用 --sql 离线演练，或通过 -x db=.axu-repro/test.sqlite 指定隔离测试库。"
            )
        return argv, resolved_cwd, "migration_rehearsal"

    if command == "cargo" and len(argv) >= 2:
        if _nearest_project_root(resolved_cwd, root, ("Cargo.toml",)) is None:
            raise CommandValidationError("当前工作目录未识别为 Rust 项目，不能运行 Cargo。")
        subcommand = argv[1]
        if subcommand in _CARGO_SUBCOMMANDS and all(item != "--release" or subcommand == "build" for item in argv[2:]):
            return argv, resolved_cwd, "rust_check"
        if subcommand == "fmt" and argv[2:] == ["--check"]:
            return argv, resolved_cwd, "rust_format_check"
        raise CommandValidationError("Cargo 只允许 check、test、build、clippy 或 fmt --check。")

    for declared in _load_project_declared_checks(root):
        if len(argv) >= len(declared) and argv[:len(declared)] == declared:
            _validate_path_args(
                argv[len(declared):], resolved_cwd, root,
                label=declared[0],
                blocked_flags=frozenset({"-c", "-e", "--eval", "--fix", "--fix-only"}),
            )
            return argv, resolved_cwd, "project_check"

    raise CommandValidationError("命令未在当前项目的开发白名单中。")


def prepare_command_preview(
    args: dict[str, Any],
    *,
    context: AgentContext | None = None,
) -> tuple[dict[str, Any], str]:
    """在请求审批前校验命令，并返回不含凭据的展示参数。"""
    argv = args.get("argv")
    cwd = args.get("cwd", ".")
    timeout_seconds = args.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    try:
        normalized, resolved_cwd, category = _validate_argv(argv, cwd, timeout_seconds, context=context)
    except CommandValidationError as exc:
        return {"argv": []}, str(exc)
    required_executables = {
        "node_script": ("node", "npm"),
        "node_dependency": ("node", normalized[0]),
        "node_typecheck": (normalized[0],),
        "node_lint": (normalized[0],),
        "python_lint": () if normalized[0] != "ruff" else ("ruff",),
        "python_typecheck": () if normalized[0] != "mypy" else ("mypy",),
        "python_env_setup": ("uv",),
        "python_dependency": ("uv",) if normalized[0] == "uv" else (),
        "rust_check": ("cargo",),
        "rust_format_check": ("cargo",),
        "go_check": ("go",),
        "migration_rehearsal": ("alembic",),
        "repro_script": ("node",) if Path(normalized[0]).name == "node" else (),
        "project_check": (normalized[0],),
    }.get(category, ())
    environment_path = _safe_environment()["PATH"]
    for executable in required_executables:
        if shutil.which(executable, path=environment_path) is None:
            return {"argv": []}, f"当前环境未找到 {executable}，请安装并配置后再运行检查。"
    preview = {
        "argv": [redact_sensitive_text(item) for item in normalized],
        "cwd": str(resolved_cwd.relative_to(_workspace_root())) or ".",
        "timeout_seconds": timeout_seconds,
        "category": category,
        "allow_network": category in _NETWORK_COMMAND_CATEGORIES,
        "sandbox": (
            "macos_sandbox_exec" if sys.platform == "darwin"
            else ("linux_bwrap" if is_os_sandbox_supported() else "none")
        ),
    }
    if category == "node_script":
        project_root = _nearest_project_root(resolved_cwd, _workspace_root(), ("package.json",))
        if project_root is not None:
            scripts = _manifest_scripts(project_root)
            script_names = (f"pre{argv[2]}", argv[2], f"post{argv[2]}")
            script_text = "\n".join(f"{name}: {scripts[name]}" for name in script_names if name in scripts)
            preview["project_script"] = redact_sensitive_text(script_text[:2048]) + ("\n[脚本预览已截断]" if len(script_text) > 2048 else "")
    elif category == "repro_script":
        script_arg = normalized[1] if Path(normalized[0]).name == "node" else normalized[2]
        script_file = (resolved_cwd / script_arg).resolve()
        rel_path = script_file.relative_to(_workspace_root()).as_posix()
        raw_content = script_file.read_text(encoding="utf-8", errors="replace")
        preview["repro_script_path"] = rel_path
        preview["script_content"] = (
            redact_sensitive_text(raw_content[:4096])
            + ("\n[脚本预览已截断]" if len(raw_content) > 4096 else "")
        )
    return preview, ""


def prepare_install_preview(args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """只为当前 Python 项目的可信 .venv 构造固定的 PyPI wheel 安装命令。"""
    package = args.get("package")
    version = args.get("version")
    cwd = args.get("cwd", ".")
    timeout_seconds = args.get("timeout_seconds", MAX_TIMEOUT_SECONDS)
    if not isinstance(package, str) or _PACKAGE_NAME.fullmatch(package) is None:
        return {"argv": []}, "package 只能是 PyPI 包名。"
    if not isinstance(version, str) or _PACKAGE_VERSION.fullmatch(version) is None:
        return {"argv": []}, "version 必须是明确的包版本。"
    if not isinstance(timeout_seconds, int) or isinstance(timeout_seconds, bool) or not 1 <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
        return {"argv": []}, f"timeout_seconds 必须在 1-{MAX_TIMEOUT_SECONDS} 秒之间。"
    try:
        resolved_cwd = _resolve_cwd(cwd)
    except CommandValidationError as exc:
        return {"argv": []}, str(exc)
    project_root = _nearest_python_project_root(resolved_cwd, _workspace_root())
    if project_root is None:
        return {"argv": []}, "当前工作目录未识别为 Python 项目。"
    venv = project_root / ".venv"
    venv_sub = "Scripts" if os.name == "nt" else "bin"
    if venv.is_symlink() or (venv / venv_sub).is_symlink():
        return {"argv": []}, "项目虚拟环境目录不能是符号链接。"
    interpreter = _project_venv_python(project_root, "python" if os.name == "nt" else "python3")
    if interpreter is None:
        return {"argv": []}, "当前项目没有可用的 .venv 虚拟环境解释器；请先由用户创建虚拟环境（python -m venv .venv）。"
    argv = [
        str(interpreter), "-I", "-m", "pip", "--isolated", "install",
        "--require-virtualenv", "--no-input", "--no-cache-dir",
        "--disable-pip-version-check", "--only-binary=:all:",
        "--index-url", "https://pypi.org/simple", f"{package}=={version}",
    ]
    return {
        "argv": argv,
        "cwd": str(resolved_cwd.relative_to(_workspace_root())) or ".",
        "timeout_seconds": timeout_seconds,
        "category": "python_dependency",
        "package": package,
        "version": version,
        "sandbox": (
            "macos_sandbox_exec" if sys.platform == "darwin"
            else ("linux_bwrap" if is_os_sandbox_supported() else "none")
        ),
    }, ""


def validate_saved_command(argv: list[str], cwd: str, timeout_seconds: int) -> tuple[dict[str, Any], str]:
    """重验审计命令，并确认归一化参数与保存值完全一致。"""
    raw_argv = list(argv)
    if len(raw_argv) >= 4 and raw_argv[1:4] == ["-I", "-m", "pytest"]:
        raw_argv.pop(1)
    preview, error = prepare_command_preview({
        "argv": raw_argv, "cwd": cwd, "timeout_seconds": timeout_seconds,
    })
    if error:
        return preview, error
    if preview["argv"] != argv or preview["cwd"] != cwd or preview["timeout_seconds"] != timeout_seconds:
        return preview, "保存的检查参数与当前白名单校验结果不一致。"
    return preview, ""


def _safe_environment(
    temp_dir: Path | None = None,
    runtime_env: Any = None,
) -> dict[str, str]:
    """只继承运行常见开发命令所需环境，不传递 API Key 等应用变量。"""
    # Tauri sidecar 的 PATH 可能不含 Homebrew Node 或 rustup Cargo；只补标准安装目录，
    # 不扫描项目目录或任意用户自定义脚本路径。
    if runtime_env is None:
        isolated = _active_isolated_copy()
        runtime_env = getattr(isolated, "runtime_env", None) if isolated is not None else None

    extra_bins: list[str] = []
    source_nm = getattr(runtime_env, "source_node_modules", None) if runtime_env is not None else None
    if isinstance(source_nm, str) and source_nm:
        nm_bin = Path(source_nm) / ".bin"
        if nm_bin.is_dir() and not nm_bin.is_symlink():
            extra_bins.append(str(nm_bin))

    std_bins = [path for path in _NODE_BIN_DIRS if Path(path).is_dir()]
    home = os.environ.get("HOME", "")
    pyenv_shims = Path(home) / ".pyenv" / "shims" if home else None
    pyenv_paths = [str(pyenv_shims)] if pyenv_shims is not None and pyenv_shims.is_dir() else []
    local_bin = Path(home) / ".local" / "bin" if home else None
    local_paths = [str(local_bin)] if local_bin is not None and local_bin.is_dir() else []
    cargo_bin = Path(home) / ".cargo" / "bin" if home else None
    cargo_paths = [str(cargo_bin)] if cargo_bin is not None and (cargo_bin / "cargo").is_file() else []
    go_bin = Path(home) / "go" / "bin" if home else None
    go_paths = [str(go_bin)] if go_bin is not None and go_bin.is_dir() else []
    path_parts = [*extra_bins, *pyenv_paths, *local_paths, *std_bins, *cargo_paths, *go_paths, os.environ.get("PATH", os.defpath)]
    environment = {"PATH": os.pathsep.join(path_parts), "HOME": home}
    if temp_dir is not None:
        environment["TMPDIR"] = str(temp_dir)
        environment["UV_CACHE_DIR"] = str(temp_dir / "uv-cache")
        environment["PIP_CACHE_DIR"] = str(temp_dir / "pip-cache")
        environment["NPM_CONFIG_CACHE"] = str(temp_dir / "npm-cache")
        environment["PNPM_HOME"] = str(temp_dir / "pnpm-home")
        environment["npm_config_store_dir"] = str(temp_dir / "pnpm-store")
        environment["XDG_CACHE_HOME"] = str(temp_dir / "xdg-cache")
        environment["GOCACHE"] = str(temp_dir / "go-cache")
    for name in ("LANG", "LC_ALL", "LC_CTYPE", "TERM"):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    # P3.3：注入隔离测试库、测试配置与只读依赖路径变量，绝不泄露原目录密钥。
    env_vars = getattr(runtime_env, "env_vars", None) if runtime_env is not None else None
    if isinstance(env_vars, dict):
        for key, value in env_vars.items():
            if isinstance(key, str) and isinstance(value, str):
                environment[key] = value
    return environment


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """先温和终止再兜底强杀，防止测试/构建留下子进程。"""
    if process.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        else:
            process.terminate()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except OSError:
            pass


# 在 Python -I 隔离模式下先完成 os/sys/pytest 的安全加载，再把项目根目录、src 目录（如存在）
# 和当前工作目录追加到 sys.path 末尾（使用 append 而非 insert(0)，避免项目同名文件遮蔽标准库或 pytest）。
_PYTEST_ISOLATED_BOOTSTRAP = (
    "import os, sys, pytest; "
    "proj = os.environ.get('AXU_PROJECT_ROOT', ''); "
    "roots = [proj, os.path.join(proj, 'src') if proj else '', os.getcwd()]; "
    "[sys.path.append(p) for p in roots if p and os.path.isdir(p) and p not in sys.path]; "
    "raise SystemExit(pytest.main(sys.argv[1:]))"
)


def _effective_subprocess_argv(argv: list[str], cwd: Path, workspace_root: Path) -> tuple[list[str], dict[str, str]]:
    """把 `python -I -m pytest ...` 转为安全隔离引导参数，并返回需注入的额外环境变量。"""
    if len(argv) >= 4 and argv[1:4] == ["-I", "-m", "pytest"]:
        return (
            [argv[0], "-I", "-c", _PYTEST_ISOLATED_BOOTSTRAP, *argv[4:]],
            {"AXU_PROJECT_ROOT": str(workspace_root)},
        )
    return list(argv), {}


def _run_process(
    argv: list[str],
    cwd: Path,
    timeout_seconds: int,
    context: AgentContext | None,
) -> tuple[str, int | None, str]:
    """运行命令并有界收集输出，返回 status、退出码和脱敏后的输出。"""
    isolated_copy = _active_isolated_copy(context)
    runtime_env = getattr(isolated_copy, "runtime_env", None) if isolated_copy is not None else None
    deny_write_paths: list[Path] = []
    if isolated_copy is not None and getattr(isolated_copy, "source_workspace", None):
        # P3.3：隔离副本内执行任何脚本前必须确认 OS 沙箱可用且能可靠隔离原目录；
        # 无法可靠隔离时立即暂停并明确说明原因，严禁降级为无沙箱执行。
        ok, reason = verify_reliable_sandbox_isolation(
            isolated_copy.source_workspace,
            getattr(isolated_copy, "copy_root", _workspace_root()),
        )
        if not ok:
            if context is not None:
                context.pause_reason = reason
                if context.pause_event is not None:
                    context.pause_event.set()
            raise TaskPausedError(reason)
        deny_write_paths.append(Path(isolated_copy.source_workspace))

    with sandbox_temp_dir("axu-cmd-") as temp_dir:
        ws_root = _workspace_root()
        effective_argv, extra_env = _effective_subprocess_argv(argv, cwd, ws_root)
        sandbox_argv, sandbox_active = wrap_command_for_sandbox(
            effective_argv,
            workspace=ws_root,
            temp_dir=temp_dir,
            allow_network=_COMMAND_ALLOW_NETWORK.get(),
            deny_write_paths=deny_write_paths,
        )
        if isolated_copy is not None and not sandbox_active:
            reason = "OS 进程沙箱未能激活，无法可靠限制脚本对原目录的写入，任务已暂停。"
            if context is not None:
                context.pause_reason = reason
                if context.pause_event is not None:
                    context.pause_event.set()
            raise TaskPausedError(reason)
        proc_env = _safe_environment(temp_dir=temp_dir, runtime_env=runtime_env)
        if extra_env:
            proc_env.update(extra_env)
        process = subprocess.Popen(
            sandbox_argv,
            cwd=cwd,
            env=proc_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=os.name == "posix",
        )
        chunks: list[bytes] = []
        captured = 0
        truncated = False

        def drain() -> None:
            nonlocal captured, truncated
            assert process.stdout is not None
            while chunk := process.stdout.read(4096):
                remaining = MAX_OUTPUT_BYTES - captured
                if remaining > 0:
                    chunks.append(chunk[:remaining])
                    captured += min(len(chunk), remaining)
                if len(chunk) > remaining:
                    truncated = True

        reader = threading.Thread(target=drain, name="command-output-reader", daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout_seconds
        status = "succeeded"
        unregister_abort = (
            context.register_abort(lambda: _terminate_process_group(process))
            if context is not None
            else (lambda: None)
        )
        try:
            while process.poll() is None:
                check_cancelled(context)
                if time.monotonic() >= deadline:
                    status = "timed_out"
                    _terminate_process_group(process)
                    break
                time.sleep(0.05)
            check_cancelled(context)
        except TaskCancelledError:
            status = "cancelled"
            _terminate_process_group(process)
            raise
        finally:
            unregister_abort()
            if process.poll() is None:
                _terminate_process_group(process)
            reader.join(timeout=2)

        exit_code = process.poll()
        output = redact_sensitive_text(b"".join(chunks).decode("utf-8", errors="replace"))
        if truncated:
            output += "\n[输出已截断至 64 KiB]"
        if status == "succeeded" and exit_code != 0:
            status = "failed"
        return status, exit_code, output


def _run_audited_command(
    *,
    context: AgentContext | None,
    call_id: str,
    category: str,
    preview: dict[str, Any],
    argv: list[str],
    cwd: Path,
    timeout_seconds: int,
    cancel_note: str,
    error_prefix: str,
    track_repair: bool = False,
    allow_network: bool = False,
) -> tuple[str | None, str | None, int | None, str]:
    """统一登记审计记录、运行子进程、处理取消/OSError 并收敛审计终态。"""
    audit_store = resolve_runtime_store(context)
    repair = getattr(context, "repair_session", None) if track_repair else None
    extra = (
        {
            "repair_run_id": str(getattr(context, "run_id", "") or ""),
            "repair_source_run_id": getattr(repair, "source_run_id", None),
            "repair_source_call_id": getattr(repair, "source_call_id", None),
            "repair_round": getattr(repair, "attempts", 0) + 1,
        }
        if repair is not None
        else {}
    )
    audit_id = audit_store.start_command_execution(
        run_id=str(getattr(context, "run_id", "") or ""),
        call_id=call_id,
        category=category,
        argv=json.dumps(preview["argv"], ensure_ascii=False),
        cwd=preview["cwd"],
        timeout_seconds=timeout_seconds,
        workspace=str(files_mod.workspace_root()),
        **extra,
    )
    token = _COMMAND_ALLOW_NETWORK.set(allow_network)
    from ..verification import classify_check_outcome, compute_code_and_config_digest

    ws_root = files_mod.workspace_root()
    before_digest, _ = compute_code_and_config_digest(ws_root)
    try:
        status, exit_code, output = _run_process(argv, cwd, timeout_seconds, context)
    except TaskCancelledError:
        audit_store.finish_command_execution(
            audit_id, status="cancelled", exit_code=None, output_summary=cancel_note,
        )
        if track_repair and context is not None:
            context.command_results[call_id] = {"status": "cancelled", "exit_code": None}
            context.command_check_details[call_id] = {
                "status": "cancelled",
                "exit_code": None,
                "before_digest": before_digest,
                "after_digest": before_digest,
                "output": cancel_note,
                "argv": list(preview["argv"]),
                "cwd": preview["cwd"],
                "category": category,
            }
        raise
    except TaskPausedError as exc:
        audit_store.finish_command_execution(
            audit_id, status="paused", exit_code=None, output_summary=str(exc),
        )
        if track_repair and context is not None:
            context.command_results[call_id] = {"status": "paused", "exit_code": None}
            context.command_check_details[call_id] = {
                "status": "paused",
                "exit_code": None,
                "before_digest": before_digest,
                "after_digest": before_digest,
                "output": str(exc),
                "argv": list(preview["argv"]),
                "cwd": preview["cwd"],
                "category": category,
            }
        raise
    except OSError as exc:
        message = redact_sensitive_text(f"{error_prefix}：{type(exc).__name__}: {exc}")
        audit_store.finish_command_execution(
            audit_id, status="failed", exit_code=None, output_summary=message,
        )
        if track_repair and context is not None:
            context.command_results[call_id] = {"status": "failed", "exit_code": None}
            context.command_check_details[call_id] = {
                "status": "failed",
                "exit_code": None,
                "before_digest": before_digest,
                "after_digest": before_digest,
                "output": message,
                "argv": list(preview["argv"]),
                "cwd": preview["cwd"],
                "category": category,
            }
        return message, None, None, ""
    finally:
        _COMMAND_ALLOW_NETWORK.reset(token)

    after_digest, _ = compute_code_and_config_digest(ws_root)
    classified_status, classified_reason = classify_check_outcome(
        argv=preview["argv"],
        raw_status=status,
        exit_code=exit_code,
        output=output,
        before_digest=before_digest,
        after_digest=after_digest,
    )
    audit_status = (
        "failed" if classified_status in {"skipped_or_empty", "stale"} else status
    )
    final_output = f"{output}\n[检查判定] {classified_reason}".strip() if classified_reason else output
    audit_store.finish_command_execution(
        audit_id, status=audit_status, exit_code=exit_code, output_summary=final_output,
    )
    if track_repair and context is not None:
        compat_status = (
            classified_status
            if classified_status in {"skipped_or_empty", "stale"}
            else status
        )
        context.command_results[call_id] = {"status": compat_status, "exit_code": exit_code}
        context.command_check_details[call_id] = {
            "status": classified_status,
            "raw_status": status,
            "reason": classified_reason,
            "exit_code": exit_code,
            "before_digest": before_digest,
            "after_digest": after_digest,
            "output": final_output,
            "argv": list(preview["argv"]),
            "cwd": preview["cwd"],
            "category": category,
        }
    return None, classified_status, exit_code, final_output


_LOG_SUMMARY_LINE_RE = re.compile(
    r"(?i)(^FAILED\b|^ERROR\b|AssertionError|^E\s+|^\s*Expected:|^\s*Received:|Traceback|error\[E|error TS\d+|"
    r"\bFAIL\b|ERR!|test result:|short test summary|\d+\s+(passed|failed|error|errors))"
)


def _persist_command_log(call_id: str, output: str) -> str:
    """将长命令的完整原始输出落盘至应用数据目录 command_logs，避免在桌面模式下污染用户工作区 git 状态。"""
    from .. import config as config_mod

    try:
        base_dir = (config_mod.APP_HOME / "data") if config_mod.APP_HOME is not None else config_mod.DATA_DIR
        log_dir = base_dir / "command_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", call_id or f"cmd-{int(time.time())}")[:64]
        log_path = log_dir / f"{safe_id}.log"
        log_path.write_text(output, encoding="utf-8")
        return str(log_path)
    except Exception:
        return ""


def _summarize_command_output(output: str) -> str:
    """对长测试/构建日志提取失败用例、报错栈与汇总行，保留尾部原文。"""
    if not output:
        return "（无输出）"
    lines = output.splitlines()
    if len(output) <= 2000 and len(lines) <= 40:
        return output
    key_lines: list[str] = []
    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        if _LOG_SUMMARY_LINE_RE.search(stripped):
            key_lines.append(f"L{lineno}: {stripped[:240]}")
        if len(key_lines) >= 60:
            break
    tail = "\n".join(lines[-30:])
    if len(tail) > 2000:
        tail = tail[-2000:]
    summary_block = "\n".join(key_lines) if key_lines else "（未匹配到显式失败/汇总行，请查看下方尾部日志）"
    if len(summary_block) > 4000:
        summary_block = summary_block[:4000] + "\n…[摘要已截断]"
    return f"[结构化日志摘要 · 共 {len(lines)} 行]\n{summary_block}\n\n[尾部日志]\n{tail}"


@tool(parse_docstring=True)
def run_command(
    argv: list[str],
    runtime: ToolRuntime[AgentContext],
    cwd: str = ".",
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> str:
    """在当前项目内运行已批准的开发检查、虚拟环境创建或依赖安装命令，不能执行任意 Shell。

    npm 脚本、pytest 测试、Cargo 构建、uv/venv 创建与依赖安装都会在审批后运行；每次运行仍须单独审批。

    Args:
        argv: 参数数组，例如 ["python", "-m", "pytest", "tests", "-q"]、["npm", "ci"]、["pnpm", "install", "--frozen-lockfile"]、["go", "test", "./..."] 或 ["python3", ".axu-repro/repro.py"]；不要传 shell 字符串。
        cwd: 当前工作目录内的相对目录，默认项目根目录。
        timeout_seconds: 超时秒数，默认 60，常规上限 300（大型测试/构建套件可在开发计划 required_commands 中声明并经审批放宽至最高 1800）。
    """
    context = getattr(runtime, "context", None)
    call_id = str(getattr(runtime, "tool_call_id", "") or "")
    preview, error = prepare_command_preview(
        {"argv": argv, "cwd": cwd, "timeout_seconds": timeout_seconds},
        context=context,
    )
    if error:
        return f"命令未执行：{error}"

    normalized_argv, resolved_cwd, _ = _validate_argv(argv, cwd, timeout_seconds, context=context)
    category = str(preview.get("category") or "")
    is_non_verification = category in _NON_VERIFICATION_COMMAND_CATEGORIES
    err_message, status, exit_code, output = _run_audited_command(
        context=context,
        call_id=call_id,
        category=category,
        preview=preview,
        argv=normalized_argv,
        cwd=resolved_cwd,
        timeout_seconds=timeout_seconds,
        cancel_note="用户取消命令",
        error_prefix="无法启动命令",
        track_repair=not is_non_verification,
        allow_network=bool(preview.get("allow_network", False)),
    )
    if err_message is not None:
        return err_message

    label = {
        "succeeded": "完成",
        "passed": "完成",
        "failed": "失败",
        "timed_out": "超时",
        "skipped_or_empty": "未通过（跳过或无实际用例）",
        "stale": "已失效（期间源码或配置变更）",
    }.get(status, "失败")
    # 模型只看到工具结果，不一定能看到审批预览。把实际执行参数一并返回，
    # 避免它按原始请求解释自动加入 -I 后的模块查找行为。
    execution = json.dumps(preview["argv"], ensure_ascii=False)
    isolation = (
        "\n隔离说明：Python -I 忽略当前目录、PYTHONPATH 和用户 site-packages；"
        "工作目录中的 pytest.py 不参与模块启动遮蔽（pytest 启动后已将项目根目录安全追加到 sys.path 末尾）。"
        if "-I" in normalized_argv else ""
    )
    formatted_output = _summarize_command_output(output)
    log_note = ""
    if status != "passed" and output and (len(output) > 2000 or len(output.splitlines()) > 40):
        saved_log = _persist_command_log(call_id, output)
        if saved_log:
            log_note = f"\n完整原始日志已落盘：{saved_log}"
    return (
        f"命令{label}（退出码 {exit_code}）：\n"
        f"实际执行参数：{execution}\n工作目录：{preview['cwd']}{isolation}{log_note}\n"
        f"输出：\n{formatted_output}"
    )


@tool(parse_docstring=True)
def install_python_dependency(
    package: str,
    version: str,
    runtime: ToolRuntime[AgentContext],
    cwd: str = ".",
    timeout_seconds: int = MAX_TIMEOUT_SECONDS,
) -> str:
    """经单次审批，将 PyPI 指定版本的 wheel 安装到当前项目 .venv。

    不接受 Shell、requirements 文件、自定义源、源码包或安装选项。
    调用本工具就会先向用户展示实际解释器、安装命令和版本；无需用 run_command 探测。

    Args:
        package: PyPI 包名，例如 pytest。
        version: 明确版本，例如 9.2.0。
        cwd: 当前工作目录内的 Python 项目目录，默认项目根目录。
        timeout_seconds: 安装超时秒数，范围 1-300，默认 300。
    """
    preview, error = prepare_install_preview({
        "package": package, "version": version, "cwd": cwd,
        "timeout_seconds": timeout_seconds,
    })
    if error:
        return f"依赖未安装：{error}"

    context = getattr(runtime, "context", None)
    call_id = str(getattr(runtime, "tool_call_id", "") or "")
    err_message, status, exit_code, output = _run_audited_command(
        context=context,
        call_id=call_id,
        category="python_dependency",
        preview=preview,
        argv=preview["argv"],
        cwd=_resolve_cwd(cwd),
        timeout_seconds=timeout_seconds,
        cancel_note="用户取消安装",
        error_prefix="无法启动安装",
        track_repair=False,
        allow_network=True,
    )
    if err_message is not None:
        return err_message

    label = {
        "succeeded": "完成",
        "passed": "完成",
        "failed": "失败",
        "timed_out": "超时",
        "skipped_or_empty": "未通过（跳过或无实际用例）",
        "stale": "已失效（期间源码或配置变更）",
    }.get(status, "失败")
    return (
        f"安装{label}（退出码 {exit_code}）：\n"
        f"实际执行参数：{json.dumps(preview['argv'], ensure_ascii=False)}\n"
        f"工作目录：{preview['cwd']}\n输出：\n{output or '（无输出）'}"
    )


COMMAND_TOOLS = [run_command, install_python_dependency]

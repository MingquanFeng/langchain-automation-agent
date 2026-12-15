"""受控子进程 OS 沙箱辅助模块（macOS sandbox-exec / Linux bwrap）。

为 run_command、install_python_dependency 与 Stdio MCP 子进程提供统一的
目录写入边界、敏感路径禁读与默认禁网约束；未安装对应沙箱工具或 Windows 平台安全降级。
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Iterable, Iterator

from . import config as config_mod


SANDBOX_EXEC_BIN = "/usr/bin/sandbox-exec"

BWRAP_BIN = "bwrap"

# 常见个人凭据与浏览器敏感目录（相对于用户主目录）
_HOME_SENSITIVE_SUBPATHS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".docker",
    ".config/google-chrome",
    ".mozilla/firefox",
    "Library/Keychains",
    "Library/Cookies",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
)


def sandbox_backend() -> str:
    """返回当前平台可用的 OS 沙箱后端：macos-sandbox-exec / linux-bwrap / none。"""
    if sys.platform == "darwin" and Path(SANDBOX_EXEC_BIN).is_file():
        return "macos-sandbox-exec"
    if sys.platform.startswith("linux") and shutil.which(BWRAP_BIN):
        return "linux-bwrap"
    return "none"


def is_os_sandbox_supported() -> bool:
    """当前平台是否支持 OS 级进程隔离（macOS sandbox-exec 或 Linux bwrap）。"""
    return sandbox_backend() != "none"


def _sbpl_quote(value: str) -> str:
    """转义 SBPL 字符串字面量中的反斜杠与双引号。"""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _resolve_existing_or_norm(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return Path(str(path))


def default_deny_read_paths(workspace: Path | None = None) -> tuple[Path, ...]:
    """收集不应被受控子进程读取的用户凭据目录与应用数据目录。"""
    candidates: list[Path] = []
    home = Path.home()
    for rel in _HOME_SENSITIVE_SUBPATHS:
        candidates.append(home / rel)
    if config_mod.APP_HOME is not None:
        candidates.append(config_mod.APP_HOME)
    candidates.append(config_mod.ROOT / "data")

    ws_resolved = _resolve_existing_or_norm(workspace) if workspace is not None else None
    result: list[Path] = []
    seen: set[Path] = set()
    for raw in candidates:
        resolved = _resolve_existing_or_norm(raw)
        if resolved in seen:
            continue
        # 若测试或运行把工作区设在 data/ 下，避免祖先目录规则误伤当前工作区本身。
        if ws_resolved is not None and (ws_resolved == resolved or ws_resolved.is_relative_to(resolved)):
            continue
        seen.add(resolved)
        result.append(resolved)
    return tuple(result)


def verify_reliable_sandbox_isolation(
    source_workspace: str | Path,
    copy_root: str | Path,
) -> tuple[bool, str]:
    """核对当前平台是否具备可靠的 OS 进程沙箱来限制脚本写入原目录。"""
    backend = sandbox_backend()
    if backend == "none":
        return (
            False,
            "当前平台缺少可用的 OS 进程沙箱（macOS sandbox-exec 或 Linux bwrap），"
            "无法可靠阻止脚本写入原目录，任务已暂停。",
        )
    try:
        src = Path(source_workspace).expanduser().resolve()
        dst = Path(copy_root).expanduser().resolve()
    except OSError as exc:
        return False, f"无法解析原目录或隔离副本路径（{exc}），无法建立可靠隔离，任务已暂停。"
    if not dst.is_dir():
        return False, "隔离副本目录不存在，无法建立可靠隔离环境，任务已暂停。"
    if dst == src or dst.is_relative_to(src) or src.is_relative_to(dst):
        return False, "隔离副本目录与原工作目录存在重合或包含关系，无法可靠阻止脚本写入原目录，任务已暂停。"
    return True, ""


def build_macos_sandbox_profile(
    *,
    workspace: Path | None,
    temp_dir: Path,
    allow_network: bool = False,
    allow_loopback_only: bool = False,
    deny_read_paths: Iterable[Path] = (),
    deny_write_paths: Iterable[Path] = (),
) -> str:
    """构造 macOS sandbox-exec SBPL 策略：限工作区/临时目录写、禁写原目录、禁读敏感目录、按需禁网或仅放行回环。"""
    lines = ["(version 1)", "(allow default)"]
    if not allow_network:
        lines.append("(deny network*)")
        if allow_loopback_only:
            lines.extend([
                '(allow network-bind (local ip "localhost:*"))',
                '(allow network-inbound (local ip "localhost:*"))',
                '(allow network-outbound (remote ip "localhost:*"))',
            ])

    # 显式收紧全盘写权限，仅开放当前工作区、本次专用临时目录及基础设备节点。
    lines.append('(deny file-write* (subpath "/"))')
    write_subpaths: list[Path] = [_resolve_existing_or_norm(temp_dir)]
    if workspace is not None:
        write_subpaths.insert(0, _resolve_existing_or_norm(workspace))

    allow_rules = [f'    (subpath "{_sbpl_quote(str(p))}")' for p in write_subpaths]
    allow_rules.extend([
        '    (literal "/dev/null")',
        '    (literal "/dev/zero")',
        '    (literal "/dev/dtracehelper")',
    ])
    lines.append("(allow file-write*\n" + "\n".join(allow_rules) + "\n)")

    # SBPL 采用后匹配优先生效；显式禁写原工作目录等受保护路径，防止脚本越界写回原目录。
    all_deny_writes: list[Path] = []
    for extra_w in deny_write_paths:
        resolved_w = _resolve_existing_or_norm(extra_w)
        if resolved_w not in all_deny_writes:
            all_deny_writes.append(resolved_w)
    if all_deny_writes:
        write_deny_rules = "\n".join(f'    (subpath "{_sbpl_quote(str(p))}")' for p in all_deny_writes)
        lines.append(f"(deny file-write*\n{write_deny_rules}\n)")

    all_deny_reads: list[Path] = list(default_deny_read_paths(workspace))
    ws_resolved = _resolve_existing_or_norm(workspace) if workspace is not None else None
    for extra in deny_read_paths:
        resolved = _resolve_existing_or_norm(extra)
        if ws_resolved is not None and (ws_resolved == resolved or ws_resolved.is_relative_to(resolved)):
            continue
        if resolved not in all_deny_reads:
            all_deny_reads.append(resolved)

    if all_deny_reads:
        read_rules = "\n".join(f'    (subpath "{_sbpl_quote(str(p))}")' for p in all_deny_reads)
        lines.append(f"(deny file-read*\n{read_rules}\n)")

    return "\n".join(lines) + "\n"


def build_linux_bwrap_args(
    argv: list[str],
    *,
    workspace: Path | None,
    temp_dir: Path,
    allow_network: bool = False,
    allow_loopback_only: bool = False,
    deny_read_paths: Iterable[Path] = (),
    deny_write_paths: Iterable[Path] = (),
    bwrap_bin: str | None = None,
) -> list[str]:
    """构造 Linux Bubblewrap (bwrap) 沙箱命令：根只读、工作区/临时目录可写、原目录显式只读、屏蔽敏感目录、按需断网。"""
    binary = bwrap_bin or shutil.which(BWRAP_BIN) or BWRAP_BIN
    args = [
        binary,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
    ]
    if workspace is not None:
        ws = str(_resolve_existing_or_norm(workspace))
        args.extend(["--bind", ws, ws])
    td = str(_resolve_existing_or_norm(temp_dir))
    args.extend(["--bind", td, td])

    ws_resolved = _resolve_existing_or_norm(workspace) if workspace is not None else None
    for extra_w in deny_write_paths:
        resolved_w = _resolve_existing_or_norm(extra_w)
        if ws_resolved is not None and (ws_resolved == resolved_w or ws_resolved.is_relative_to(resolved_w)):
            continue
        if resolved_w.exists():
            args.extend(["--ro-bind", str(resolved_w), str(resolved_w)])

    masked: list[Path] = []
    for candidate in [*default_deny_read_paths(workspace), *deny_read_paths]:
        resolved = _resolve_existing_or_norm(candidate)
        if ws_resolved is not None and (ws_resolved == resolved or ws_resolved.is_relative_to(resolved)):
            continue
        if resolved not in masked and resolved.is_dir():
            masked.append(resolved)
    for path in masked:
        args.extend(["--tmpfs", str(path)])

    if not allow_network and not allow_loopback_only:
        args.append("--unshare-net")
    args.extend(["--die-with-parent", "--", *argv])
    return args


def wrap_command_for_sandbox(
    argv: list[str],
    *,
    workspace: Path | None,
    temp_dir: Path,
    allow_network: bool = False,
    allow_loopback_only: bool = False,
    deny_read_paths: Iterable[Path] = (),
    deny_write_paths: Iterable[Path] = (),
) -> tuple[list[str], bool]:
    """在支持的平台上用 OS 沙箱包装命令；返回 (实际 argv, 是否已启用 OS 沙箱)。"""
    if not is_os_sandbox_supported():
        return list(argv), False
    backend = sandbox_backend()
    if backend == "macos-sandbox-exec":
        profile = build_macos_sandbox_profile(
            workspace=workspace,
            temp_dir=temp_dir,
            allow_network=allow_network,
            allow_loopback_only=allow_loopback_only,
            deny_read_paths=deny_read_paths,
            deny_write_paths=deny_write_paths,
        )
        return [SANDBOX_EXEC_BIN, "-p", profile, *argv], True
    if backend == "linux-bwrap":
        return build_linux_bwrap_args(
            argv,
            workspace=workspace,
            temp_dir=temp_dir,
            allow_network=allow_network,
            allow_loopback_only=allow_loopback_only,
            deny_read_paths=deny_read_paths,
            deny_write_paths=deny_write_paths,
        ), True
    return list(argv), False


@contextmanager
def sandbox_temp_dir(prefix: str = "axu-sb-") -> Iterator[Path]:
    """为单次受控子进程创建并自动清理专用临时目录。"""
    path = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)

"""
本地文件读写工具。

对应课件 05 章（courseware/langChain/尚硅谷-05-Tools.pdf）：@tool 装饰器定义工具，docstring 即给模型的工具说明。

主要职责：
1. 提供 Agent 工作目录内的目录树、文件搜索、内容搜索、读取、写入和 JSON 能力。
2. 用沙箱把所有读写限制在配置的工作目录内，防止 Agent 越界。
3. 对大文件、二进制文件和运行时自己的记忆库做保护，避免撑爆上下文。
4. 阻止读取 `.env` 和常见密钥文件，避免凭据进入模型上下文。
5. 列举时跳过常见版本控制、依赖和构建产物目录，避免扫描仓库中的无关文件。

注意：
    被 @tool 装饰的函数，它的 docstring 会被当作「工具描述」发给模型，
    相当于提示词的一部分。所以这些 docstring 只写模型需要知道的功能性说明，
    深度解释放在周围的 # 注释里 —— 改 docstring 等于改模型行为。

    这几个工具都开了 parse_docstring=True（课件 05 章 3.1）：
    docstring 里「Args:」段会被解析成每个参数的 description，
    塞进发给模型的 JSON Schema。模型因此能直接看到
    「pattern 是干什么的」「offset 从第几行开始」，
    而不是靠参数名猜。不开的话整段 docstring 会原样进 description，
    参数仍然是没说明的白板。
"""

from __future__ import annotations

from typing import Any

# datetime：标准库，取文件的修改时间并格式化成可读文本。
from datetime import datetime, timezone

# dataclass：保存一次目录扫描中被过滤和被截断的统计信息。
from dataclasses import dataclass, field
import csv
import io

# json：标准库，处理 JSON 序列化与反序列化。
import json
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib

# os：标准库，os.replace 用于原子替换文件。
import os
import shutil
import uuid

# stat：原子覆盖已有文件时保留原权限位，避免编辑脚本后丢失可执行权限。
import stat

# Path：标准库的路径对象，负责路径拼接、规范化、目录创建。
from pathlib import Path

# tool：LangChain 提供的装饰器，把普通函数变成模型可调用的工具。
#
# 装饰之后：
# 1. 函数名变成工具名（例如 write_file）。
# 2. 函数的 docstring 变成工具描述。
# 3. 函数的类型注解变成参数的 JSON Schema。
# 4. 函数体多出 .invoke() 等调用方式。
from langchain_core.tools import tool

from ..context import check_current_cancelled
from ..knowledge import search_knowledge_index
from ..workspace import current_workspace, match_workspace_rule

# DATA_DIR：项目的数据目录，定义在 agent/config.py。
#
# 所有工具都只能在这个目录里操作。
from ..config import DATA_DIR


# ============================================================
# 1. 沙箱与保护参数
# ============================================================

# SANDBOX：允许 Agent 触碰的根目录。
#
# resolve() 会把路径规范化（消掉 ..、软链接等），
# 之后再做包含关系判断，避免用 ../ 绕出去。
SANDBOX = DATA_DIR.resolve()


def workspace_root() -> Path:
    """返回当前运行绑定的沙箱根目录；普通调用仍使用配置默认目录。"""
    return current_workspace(SANDBOX).resolve()

# MAX_READ_BYTES：单次读取的字节上限。
#
# 没有这个上限，Agent 一句「看下这个文件」就能把几十 MB 塞进上下文，
# 直接撑爆模型的上下文窗口（MiniMax 会报 context window exceeds limit）。
#
# 200KB 大约是几万字，足够读完一份报告或一段代码；
# 再大的文件应该用 offset / limit 分段读。
MAX_READ_BYTES = 200_000
MAX_COPY_BYTES = 10 * 1024 * 1024
MAX_DIR_COPY_FILES = 500
MAX_DIR_COPY_BYTES = 50 * 1024 * 1024

# CSV 解析要先读取整个文件，才能准确给出总行数和列宽错误。
# 沿用普通文本读取的 200KB 输入上限，再限制单次输出，避免表格灌满模型上下文。
MAX_CSV_ROWS = 20
MAX_CSV_COLUMNS = 30
MAX_CSV_CELL_CHARS = 200
MAX_CSV_OUTPUT_CHARS = 12_000

# DEFAULT_READ_LINES：read_file 不指定 limit 时返回多少行。
#
# 为什么按行也限一手：
#    MAX_READ_BYTES 挡的是「单个巨文件」，
#    行数挡的是「文件不大但行数极多」的情况。
#    两个维度一起卡，才不会出现「一行 200KB」这种把上下文一次吃掉的读取。
DEFAULT_READ_LINES = 200

# MAX_LIST_ROWS：list_files 最多列出多少个文件。
#
# 目录里堆了几千个文件时，全列出来既撑上下文又淹没有用信息。
# 截断后告诉模型总共多少个，让它自己缩小 pattern。
MAX_LIST_ROWS = 200

# 目录树和搜索工具的硬上限。调用方可缩小结果，不能通过参数无限放大输出。
MAX_TREE_DEPTH = 8
MAX_TREE_ENTRIES = 500
MAX_SEARCH_RESULTS = 200

# 正文搜索每个文件最多读取 200KB，与 read_file 的单次读取边界一致。
# 单行预览再截到 300 字符，避免压缩后的巨型 JSON 一行占满上下文。
MAX_SEARCH_LINE_CHARS = 300

# 列举项目仓库时跳过常见版本控制、依赖和构建产物目录。
# 这些目录仍在工作区边界内，但不会被默认递归扫描。
LIST_IGNORED_DIR_NAMES = frozenset({
    ".git",
    ".next",
    ".turbo",
    ".cache",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "coverage",
    "target",
})

# BLOCKED_NAMES：禁止读取的文件名。
#
# 这些是运行时自己的 SQLite 产物及临时附属文件。
# 读了既没意义 —— Agent 看不懂二进制，
# 又会触发上面那个撑爆上下文的坑。
BLOCKED_NAMES = {
    name + suffix
    for name in ("memory.sqlite", "store.sqlite", "runtime.sqlite3")
    for suffix in ("", "-wal", "-shm", "-journal")
}

# 常见凭据文件名和私钥扩展名。读取和列举均会隐藏这些路径。
SENSITIVE_FILE_NAMES = frozenset({
    ".envrc",
    ".netrc",
    ".npmrc",
    ".pypirc",
    "credentials.json",
    "service-account.json",
    "service_account.json",
    "token.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "secrets.toml",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
})
SENSITIVE_FILE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx"})
SENSITIVE_DIR_NAMES = frozenset({".ssh", ".aws"})
SAFE_ENV_TEMPLATE_NAMES = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
})

# TMP_SUFFIX：原子写时用的临时文件后缀。
#
# 写文件先落到「xxx.md.tmp」，再 os.replace 覆盖正式文件。
# 临时文件在完成前是存在的，所以列表工具要把它们滤掉。
TMP_SUFFIX = ".tmp"


# ============================================================
# 2. 内部辅助函数
# ============================================================

def _resolve(path: str) -> Path:
    """
    把相对路径解析到沙箱内，越界则抛错。

    参数：
        path：相对工作目录的路径，也可以是工作目录内的绝对路径。

    返回：
        规范化后的绝对 Path，保证落在 SANDBOX 之内。

    为什么用 resolve() 再判断：
        直接判断字符串里有没有 ".." 是不够的，
        绝对路径、软链接都能绕出去。
        先规范化再判断包含关系才是可靠的。
    """
    sandbox = workspace_root()
    target = (sandbox / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()
    if not target.is_relative_to(sandbox):
        raise ValueError(f"路径超出允许范围（仅允许 {sandbox}）：{path}")
    return target


def _resolve_safe(path: str) -> tuple[Path | None, str]:
    """
    沙箱解析的安全版本：越界不抛异常，返回一句给模型看的说明。

    参数：
        path：相对工作目录的路径。

    返回：
        (目标路径, 错误说明)
        成功时错误说明为空串；越界时路径为 None、说明非空。

    为什么工具层不直接抛异常：
        沙箱越界基本是模型自己把路径拼错了，不是系统故障。
        抛异常会被 ToolRetryMiddleware 接住重试
        （默认 retry_on=(Exception,)，实测同一个错参数会被重试 3 次、
        空耗约 3 秒），而模型最后收到的还是
        「failed after 3 attempts with ValueError: ... Please try again.」
        这种没告诉它该怎么改的英文提示，它很可能再拿同一个错路径试一轮。

        返回一句中文说明，模型能立刻换成工作目录内的相对路径。
        这跟 _read_text 对二进制文件、对超大文件的处理是同一套哲学：
        给模型一句能照做的说明，而不是把整轮推理打断。

    注意：
        Python 调用方想拿到异常，仍然可以直接用 _resolve()。
    """
    try:
        return _resolve(path), ""
    except ValueError as exc:
        return None, (
            f"{exc}。"
            "请改用工作目录内的相对路径，例如 'out/report.md'、'notes.md'；"
            "先用 list_files 看看有哪些文件可用。"
        )


def _is_hidden(target: Path) -> bool:
    """
    判断这个文件要不要对模型隐藏。

    隐藏两类：
    1. 运行时 SQLite 数据库及其附属文件——读了没意义，还撑上下文。
    2. 原子写的临时文件（xxx.md.tmp）—— 写了一半的中间态，
       让模型看到只会困惑（内容是残缺的）。
    """
    return target.name in BLOCKED_NAMES or target.name.endswith(TMP_SUFFIX)


def _is_sensitive_file(target: Path) -> bool:
    """判断文件名或所在目录是否属于常见密钥、凭据存放位置。"""
    name = target.name.lower()
    if name in SAFE_ENV_TEMPLATE_NAMES:
        return False
    if name == ".env" or name.startswith(".env.") or name == ".envrc":
        return True
    if name in SENSITIVE_FILE_NAMES:
        return True
    if target.suffix.lower() in SENSITIVE_FILE_SUFFIXES:
        return True

    try:
        relative_parts = target.relative_to(workspace_root()).parts[:-1]
    except ValueError:
        return True
    return any(part.lower() in SENSITIVE_DIR_NAMES for part in relative_parts)


def _is_sensitive_path(path: str, resolved: Path) -> bool:
    """同时检查用户给出的路径和解析后的目标，避免用软链接绕过保护。"""
    requested = Path(path)
    if not requested.is_absolute():
        requested = workspace_root() / requested
    return _is_sensitive_file(requested) or _is_sensitive_file(resolved)


@dataclass
class _ScanStats:
    """一次扫描的过滤与覆盖统计，供多个只读工具统一生成结果说明。"""

    skipped_dirs: set[str] = field(default_factory=set)
    skipped_sensitive: bool = False
    scanned_files: int = 0
    truncated_files: int = 0
    truncated_paths: list[str] = field(default_factory=list)
    binary_files: int = 0


def _check_workspace_rule(target: Path, *, write: bool = False) -> str:
    """按当前工作区规则检查路径是否禁止访问或只读。"""
    rule = match_workspace_rule(target, workspace_root())
    if rule == "blocked":
        return "根据工作区规则，不能访问该路径。"
    if write and rule == "read_only":
        return "根据工作区规则，该路径为只读，不能修改。"
    return ""


def _scan_root(path: str) -> tuple[Path | None, str]:
    """校验扫描根目录，并拒绝敏感目录、普通文件和越界路径。"""
    root, err = _resolve_safe(path)
    if root is None:
        return None, err
    if _is_sensitive_path(path, root) or root.name.lower() in SENSITIVE_DIR_NAMES:
        return None, "出于安全原因，不能扫描敏感配置或密钥目录。"
    rule_err = _check_workspace_rule(root)
    if rule_err:
        return None, rule_err
    if not root.exists():
        return None, f"目录不存在：{path}"
    if not root.is_dir():
        return None, f"{path} 是文件，不是目录。"
    return root, ""


def _walk_visible(root: Path, stats: _ScanStats):
    """遍历可见目录，原地剪掉隐藏目录、依赖产物、敏感目录和软链接目录。"""
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        kept_dirs = []
        for name in sorted(dirnames):
            candidate = Path(current) / name
            excluded = (
                name.startswith(".")
                or name in LIST_IGNORED_DIR_NAMES
                or name.lower() in SENSITIVE_DIR_NAMES
                or candidate.is_symlink()
                or bool(_check_workspace_rule(candidate))
            )
            if not excluded:
                try:
                    resolved = candidate.resolve()
                    excluded = not (
                        resolved.is_relative_to(root)
                        and resolved.is_relative_to(workspace_root())
                    )
                except (OSError, RuntimeError):
                    excluded = True
            if excluded:
                stats.skipped_dirs.add(name)
                if name.lower() in SENSITIVE_DIR_NAMES:
                    stats.skipped_sensitive = True
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        # 返回 os.walk 自己的 dirnames 列表，调用方可清空它来限制遍历深度。
        yield Path(current), dirnames, sorted(filenames)


def _is_visible_file(root: Path, candidate: Path, stats: _ScanStats) -> bool:
    """判断普通文件是否可见、未越界且不属于敏感或运行时隐藏文件。"""
    if _is_hidden(candidate):
        return False
    try:
        if not candidate.is_file():
            return False
        resolved = candidate.resolve()
        if not (resolved.is_relative_to(root) and resolved.is_relative_to(workspace_root())):
            return False
    except (OSError, RuntimeError):
        return False
    if _is_sensitive_file(candidate) or _is_sensitive_file(resolved):
        stats.skipped_sensitive = True
        return False
    if _check_workspace_rule(candidate) or _check_workspace_rule(resolved):
        return False
    return True


def _iter_visible_files(root: Path, stats: _ScanStats):
    """产生扫描根目录内可读取的普通文件，不跟随越界软链接。"""
    for current, _, filenames in _walk_visible(root, stats):
        check_current_cancelled()
        for filename in filenames:
            candidate = current / filename
            if _is_visible_file(root, candidate, stats):
                yield candidate


def _describe_visible(paths: list[Path]) -> list[str]:
    """格式化文件描述，跳过扫描后被并发删除的文件。"""
    lines = []
    for path in paths:
        try:
            lines.append(_describe(path))
        except FileNotFoundError:
            continue
    return lines


def _list_matching_files(
    root: Path,
    pattern: str,
) -> tuple[list[Path], set[str], bool]:
    """列出匹配文件，并在遍历时剪掉常见生成目录。"""
    matches: list[Path] = []
    stats = _ScanStats()

    for candidate in _iter_visible_files(root, stats):
        relative = candidate.relative_to(root)
        if relative.match(pattern):
            matches.append(candidate)

    matches.sort()
    return matches, stats.skipped_dirs, stats.skipped_sensitive


def _list_filter_note(skipped_dirs: set[str], skipped_sensitive: bool) -> str:
    """说明列举时应用的过滤规则，避免把过滤结果误认为全量结果。"""
    notes = []
    if skipped_dirs:
        notes.append(f"已跳过目录：{', '.join(sorted(skipped_dirs))}")
    if skipped_sensitive:
        notes.append("出于安全原因，已隐藏敏感配置或密钥文件")
    return f"\n\n（{'；'.join(notes)}。）" if notes else ""


def _scan_filter_note(stats: _ScanStats) -> str:
    """为扫描工具复用既有过滤说明，并交代扫描覆盖范围与大文件截断路径。"""
    note = _list_filter_note(stats.skipped_dirs, stats.skipped_sensitive)
    extras = []
    if stats.scanned_files:
        extras.append(f"共扫描 {stats.scanned_files} 个文本文件")
    if stats.truncated_files:
        preview_paths = "、".join(stats.truncated_paths[:5])
        suffix = f"（{preview_paths}{' 等' if len(stats.truncated_paths) > 5 else ''}）" if preview_paths else ""
        extras.append(
            f"有 {stats.truncated_files} 个大文件只搜索了前 {MAX_READ_BYTES} 字节{suffix}，尾部请用 code_outline 或 read_file(offset=...) 按需读取"
        )
    if stats.binary_files:
        extras.append(f"已跳过 {stats.binary_files} 个二进制文件")
    if not extras:
        return note
    extra = "；".join(extras)
    if not note:
        return f"\n\n（{extra}。）"
    return note[:-2] + f"；{extra}。）"


def _describe(target: Path) -> str:
    """
    把一个文件描述成一行「相对路径  (字节数, 修改时间)」。

    为什么带修改时间：
        模型要判断「哪些文件很久没动了」时，光有文件名和大小是没有依据的 ——
        只能靠猜。给出修改时间，它才能真的按时间做筛选。
        （runtime/tasks.py 里的「数据目录巡检」任务就是干这个的。）

    为什么用本地时间而不是 ISO 格式带时区：
        模型读的是给人看的清单，本地时间更直观；
        跨时区比较不是这个工具的用途。
    """
    stat = target.stat()
    mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
    return f"{target.relative_to(workspace_root())}  ({stat.st_size} bytes, {mtime})"


def _read_text(target: Path) -> str:
    """
    读文本，带上限和二进制检测。

    返回的是可以直接放进上下文的内容，
    所以遇到超限或二进制时会返回一句说明文字，
    而不是抛异常 —— 抛异常会打断 Agent 的推理，
    一句说明能让模型换个思路。
    """
    size = target.stat().st_size

    # 只读前 MAX_READ_BYTES 字节，避免大文件把内存和上下文一起撑爆。
    with target.open("rb") as handle:
        raw = handle.read(MAX_READ_BYTES)

    # 二进制判定：只看开头 8KB 里有没有 NUL 字节。
    #
    # NUL 字节（\x00）几乎只出现在二进制文件里，
    # UTF-8 文本不会出现，所以这个判据够用且开销极小。
    if b"\x00" in raw[:8192]:
        return f"{target.name} 是二进制文件（{size} 字节），无法作为文本读取。"

    # errors="replace"：遇到非法字节序列时替换成替代字符，
    # 而不是抛 UnicodeDecodeError 让整个读取失败。
    text = raw.decode("utf-8", errors="replace")

    if size > MAX_READ_BYTES:
        return (
            f"{text}\n\n"
            f"（文件共 {size} 字节，已截断到前 {MAX_READ_BYTES} 字节。"
            f"需要更多内容请分段读取。）"
        )
    return text


MAX_READ_WINDOW_CHARS = 64_000
MAX_LINE_SCAN_BYTES = 20 * 1024 * 1024


def _read_lines(target: Path, offset: int, limit: int) -> str:
    """按需流式读取文件的有界行窗口，支持越过 200KB 读取大文件尾部且安全解码 UTF-8 中文。

    参数：
        target：已确认在沙箱内的文件路径。
        offset：起始行号，从 0 开始。
        limit：最多返回多少行；<= 0 表示使用默认行数上限。

    返回：
        选中的有界窗口内容 + 覆盖范围与续读提示。
    """
    size = target.stat().st_size
    with target.open("rb") as head_handle:
        head = head_handle.read(8192)
    if b"\x00" in head:
        return f"{target.name} 是二进制文件（{size} 字节），无法作为文本读取。"

    start = max(0, offset)
    want = DEFAULT_READ_LINES if limit <= 0 else limit
    selected: list[str] = []
    window_chars = 0
    window_char_capped = False
    line_count_capped = False
    total = 0
    scanned_bytes = 0

    with target.open("r", encoding="utf-8", errors="replace") as handle:
        for idx, raw_line in enumerate(handle):
            if idx % 1000 == 0:
                check_current_cancelled()
            line = raw_line.rstrip("\r\n")
            total = idx + 1
            scanned_bytes += len(raw_line.encode("utf-8", errors="replace"))

            if idx >= start and not window_char_capped and len(selected) < want:
                # 单行超长（例如压缩单行大文件）时按字符窗口截断，防止撑爆上下文。
                remaining_budget = MAX_READ_WINDOW_CHARS - window_chars
                if remaining_budget <= 0:
                    window_char_capped = True
                elif len(line) > remaining_budget:
                    selected.append(line[:remaining_budget] + "…[单行已按窗口上限截断]")
                    window_chars = MAX_READ_WINDOW_CHARS
                    window_char_capped = True
                else:
                    selected.append(line)
                    window_chars += len(line) + 1

            # 超过安全扫描字节上限且已经拿到窗口时停止继续统计剩余总行数。
            if scanned_bytes >= MAX_LINE_SCAN_BYTES and (len(selected) >= want or window_char_capped or idx >= start):
                line_count_capped = True
                break

    if start >= total:
        return (
            f"（offset={offset} 超出文件范围：文件共 {total} 行，"
            f"没有更多内容可读。）"
        )

    end = start + len(selected)
    body = "\n".join(selected)
    notes: list[str] = []
    if window_char_capped:
        notes.append(f"单次读取已截断（达到有界窗口上限 {MAX_READ_WINDOW_CHARS} 字符）")
    if line_count_capped:
        notes.append(f"第 {start + 1}-{end} 行（文件共 {size} 字节，已超过 {MAX_LINE_SCAN_BYTES} 字节行计数上限）")
        notes.append(f"用 read_file 传 offset={end} 继续读")
    else:
        notes.append(f"第 {start + 1}-{end} 行，共 {total} 行")
        if end < total:
            notes.append(f"还有 {total - end} 行，用 read_file 传 offset={end} 继续读")

    return f"{body}\n\n（" + "；".join(notes) + "）"


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    """原子写入二进制文件（同目录临时文件 + os.replace，失败清理）。"""
    tmp = target.with_name(target.name + TMP_SUFFIX)
    try:
        existing_mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
        tmp.write_bytes(data)
        if existing_mode is not None:
            os.chmod(tmp, existing_mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _atomic_write(target: Path, text: str) -> None:
    """
    原子写：先写同目录临时文件，再用 os.replace 覆盖正式文件。

    为什么：
        直接 write_text 在写到一半时进程被杀、磁盘写满、或者被 Ctrl-C，
        会留下一个半截文件。而 Agent 下次读到它会当成正常内容，
        基于残缺数据往下推理 —— 这种错误极难排查。

        os.replace 在同一文件系统内是原子的：
        要么还是旧内容，要么就是完整的新内容，不存在中间态。
    """
    tmp = target.with_name(target.name + TMP_SUFFIX)
    try:
        existing_mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else None
        tmp.write_text(text, encoding="utf-8")
        if existing_mode is not None:
            os.chmod(tmp, existing_mode)
        os.replace(tmp, target)
    except BaseException:
        # 失败时清掉半截临时文件，别留在目录里误导模型。
        tmp.unlink(missing_ok=True)
        raise


# ============================================================
# 3. 给模型调用的工具
# ============================================================

@tool(parse_docstring=True)
def directory_tree(
    path: str = ".",
    max_depth: int = 3,
    max_entries: int = MAX_LIST_ROWS,
) -> str:
    """展示工作目录内的目录树，并过滤隐藏目录、依赖产物和敏感文件。

    Args:
        path: 要查看的目录，相对于工作目录。默认查看整个工作目录。
        max_depth: 最深展示层级，范围 1-8。1 只展示指定目录的直接子项。
        max_entries: 最多返回多少个目录和文件，范围 1-500。

    Returns:
        缩进后的目录和文件列表；目录以 [D] 标识，文件以 [F] 标识。
    """
    root, err = _scan_root(path)
    if root is None:
        return err
    if not 1 <= max_depth <= MAX_TREE_DEPTH:
        return f"max_depth 必须在 1-{MAX_TREE_DEPTH} 之间。"
    if not 1 <= max_entries <= MAX_TREE_ENTRIES:
        return f"max_entries 必须在 1-{MAX_TREE_ENTRIES} 之间。"

    stats = _ScanStats()
    sandbox = workspace_root()
    label = "." if root == sandbox else str(root.relative_to(sandbox))
    lines = [f"[D] {label}/"]
    truncated = False

    for current, dirnames, filenames in _walk_visible(root, stats):
        depth = len(current.relative_to(root).parts)
        entries = [
            (name, True) for name in dirnames
        ] + [
            (name, False) for name in filenames
        ]
        entries.sort(key=lambda item: (not item[1], item[0].casefold()))

        for name, is_dir in entries:
            candidate = current / name
            if not is_dir and not _is_visible_file(root, candidate, stats):
                continue

            entry_depth = depth + 1
            if entry_depth > max_depth:
                continue
            marker = "[D]" if is_dir else "[F]"
            suffix = "/" if is_dir else ""
            lines.append(f"{'  ' * entry_depth}{marker} {name}{suffix}")
            if len(lines) - 1 >= max_entries:
                truncated = True
                break

        if truncated:
            break
        if depth + 1 >= max_depth:
            dirnames[:] = []

    if len(lines) == 1:
        lines.append("  （目录为空或内容均已过滤）")
    if truncated:
        lines.append(f"\n（已达到 {max_entries} 项上限，请缩小 path 或 max_depth。）")
    return "\n".join(lines) + _scan_filter_note(stats)


@tool(parse_docstring=True)
def search_files(query: str, path: str = ".", max_results: int = 100) -> str:
    """按名称片段搜索工作目录内的文件，匹配不区分大小写。

    Args:
        query: 文件名或相对路径中要查找的文字，例如 'config'、'report.md'。
        path: 搜索起点，相对于工作目录。默认搜索整个工作目录。
        max_results: 最多返回多少个匹配文件，范围 1-200。

    Returns:
        匹配文件的相对路径、大小和修改时间。
    """
    needle = query.strip()
    if not needle:
        return "query 不能为空。"
    if len(needle) > 200:
        return "query 不能超过 200 个字符。"
    if not 1 <= max_results <= MAX_SEARCH_RESULTS:
        return f"max_results 必须在 1-{MAX_SEARCH_RESULTS} 之间。"
    root, err = _scan_root(path)
    if root is None:
        return err

    stats = _ScanStats()
    folded = needle.casefold()
    matches = []
    has_more = False
    for candidate in _iter_visible_files(root, stats):
        relative = str(candidate.relative_to(root))
        if folded not in relative.casefold():
            continue
        if len(matches) >= max_results:
            has_more = True
            break
        matches.append(candidate)

    if not matches:
        return f"没有找到名称包含 {query!r} 的文件。" + _scan_filter_note(stats)
    lines = _describe_visible(matches)
    if not lines:
        return f"没有找到名称包含 {query!r} 的文件。" + _scan_filter_note(stats)
    output = "\n".join(lines)
    if has_more:
        output += f"\n\n（匹配超过 {max_results} 个，只返回前 {max_results} 个。）"
    return output + _scan_filter_note(stats)


@tool(parse_docstring=True)
def search_text(
    query: str,
    path: str = ".",
    pattern: str = "*",
    case_sensitive: bool = False,
    max_results: int = 100,
) -> str:
    """在工作目录的文本文件中搜索字面量，并返回文件、行号和内容预览。

    Args:
        query: 要查找的原文，不作为正则表达式解释。
        path: 搜索起点，相对于工作目录。默认搜索整个工作目录。
        pattern: 文件 glob，例如 '*.py' 或 'src/*.ts'。默认搜索全部文件。
        case_sensitive: 是否区分大小写，默认不区分。
        max_results: 最多返回多少处匹配，范围 1-200。

    Returns:
        每行一处「相对路径:行号: 内容预览」，并说明过滤和截断情况。
    """
    needle = query if case_sensitive else query.casefold()
    if not query:
        return "query 不能为空。"
    if len(query) > 500:
        return "query 不能超过 500 个字符。"
    if not 1 <= max_results <= MAX_SEARCH_RESULTS:
        return f"max_results 必须在 1-{MAX_SEARCH_RESULTS} 之间。"
    root, err = _scan_root(path)
    if root is None:
        return err

    stats = _ScanStats()
    results = []
    has_more = False
    for candidate in _iter_visible_files(root, stats):
        relative_to_root = candidate.relative_to(root)
        if not relative_to_root.match(pattern):
            continue
        try:
            size = candidate.stat().st_size
            with candidate.open("rb") as handle:
                raw = handle.read(MAX_READ_BYTES)
        except OSError:
            continue
        if b"\x00" in raw[:8192]:
            stats.binary_files += 1
            continue
        stats.scanned_files += 1
        relative = candidate.relative_to(workspace_root())
        if size > MAX_READ_BYTES:
            stats.truncated_files += 1
            stats.truncated_paths.append(str(relative))

        text = raw.decode("utf-8", errors="replace")
        for line_number, line in enumerate(text.splitlines(), start=1):
            haystack = line if case_sensitive else line.casefold()
            if needle not in haystack:
                continue
            if len(results) >= max_results:
                has_more = True
                break
            preview = line.strip().replace("\t", "    ")
            if len(preview) > MAX_SEARCH_LINE_CHARS:
                preview = preview[:MAX_SEARCH_LINE_CHARS] + "…"
            results.append(f"{relative}:{line_number}: {preview}")
        if has_more:
            break

    if not results:
        return (
            f"没有在匹配 {pattern!r} 的文本文件中找到 {query!r}。"
            + _scan_filter_note(stats)
        )
    output = "\n".join(results)
    if has_more:
        output += f"\n\n（匹配超过 {max_results} 处，只返回前 {max_results} 处。）"
    return output + _scan_filter_note(stats)

@tool(parse_docstring=True)
def list_files(pattern: str = "*", max_results: int = MAX_LIST_ROWS) -> str:
    """列出工作目录下的文件，跳过常见生成目录和敏感文件。

    Args:
        pattern: glob 匹配模式，匹配任意层级。例如 '*.md' 找出所有层级的 md，
            'out/*' 只看 out 目录。默认 '*' 列出全部。
        max_results: 最多返回多少条，超出会截断并说明总数。

    Returns:
        每行一个「相对路径  (字节数, 修改时间)」，以及必要时的截断提示。
    """
    if not 1 <= max_results <= MAX_LIST_ROWS:
        return f"max_results 必须在 1-{MAX_LIST_ROWS} 之间。"
    target = _resolve(".")

    matches, skipped_dirs, skipped_sensitive = _list_matching_files(target, pattern)
    filter_note = _list_filter_note(skipped_dirs, skipped_sensitive)

    total = len(matches)
    shown = matches[:max_results]

    if not shown:
        return f"没有匹配 {pattern} 的文件。{filter_note}"

    lines = _describe_visible(shown)
    if not lines:
        return f"没有匹配 {pattern} 的文件。{filter_note}"
    out = "\n".join(lines)

    if total > len(shown):
        out += (
            f"\n\n（共 {total} 个文件，只返回前 {len(shown)} 个。"
            f"缩小 pattern 范围再看其余的。）"
        )
    return out + filter_note


@tool(parse_docstring=True)
def read_file(path: str, offset: int = 0, limit: int = DEFAULT_READ_LINES, symbol: str = "") -> str:
    """读取文件内容，可按行分段或按符号名直接定位读取（支持绕过大文件头部截断读取尾部函数）。

    Args:
        path: 目标路径，相对于工作目录。例如 'out/report.md'。
        offset: 起始行号，从 0 开始。用来接着上次读到的位置继续读。
        limit: 最多返回多少行。默认 200；传 0 也按 200 处理。
        symbol: 可选符号名（函数/类/方法名）；传入且 offset=0 时直接定位到该符号所在行范围。

    Returns:
        文件的文本内容，末尾附行号说明（这次是第几到第几行、共多少行）。
        文件不存在、是目录、是二进制或路径越界时，返回对应的说明文字。
    """
    target, err = _resolve_safe(path)
    if target is None:
        return err
    if _is_sensitive_path(path, target):
        return "出于安全原因，不能读取敏感配置或密钥文件。"
    rule_err = _check_workspace_rule(target)
    if rule_err:
        return rule_err
    if not target.exists():
        return f"文件不存在：{path}"
    if target.is_dir():
        return f"{path} 是目录，不是文件。用 list_files 看里面有什么。"
    if target.name in BLOCKED_NAMES:
        return f"{path} 是运行时自己的数据库（含记忆库），不能读取。"
    cleaned_symbol = str(symbol or "").strip()
    if cleaned_symbol and offset == 0:
        from .code_nav import _locate_symbol_span_in_file

        span = _locate_symbol_span_in_file(target, cleaned_symbol)
        if span is None:
            return f"{path} 中未定位到符号 `{cleaned_symbol}`；请先用 code_outline 或 find_symbol 确认名称，或改用 offset/limit 分段读取。"
        start_line, end_line = span
        sym_limit = min(max(1, end_line - start_line + 1), DEFAULT_READ_LINES if limit <= 0 else limit)
        return _read_lines(target, max(0, start_line - 1), sym_limit)
    return _read_lines(target, offset, limit)


def _resolve_writable(path: str) -> tuple[Path | None, str]:
    """解析写入目标，拒绝敏感配置、运行时数据库、临时文件与已有目录。"""
    target, err = _resolve_safe(path)
    if target is None:
        return None, err
    if _is_sensitive_path(path, target):
        return None, "出于安全原因，不能写入敏感配置或密钥文件。"
    if _is_hidden(target):
        return None, f"{path} 是运行时自己的数据库或临时文件，不能写入。"
    rule_err = _check_workspace_rule(target, write=True)
    if rule_err:
        return None, rule_err
    if target.is_dir():
        return None, f"{path} 是目录，不是文件。"
    return target, ""


def _resolve_source_file(path: str, action: str, *, write: bool = False) -> tuple[Path | None, str]:
    """解析复制或移动的源文件，拒绝敏感配置、运行时数据库与目录。"""
    target, err = _resolve_safe(path)
    if target is None:
        return None, err
    if _is_sensitive_path(path, target):
        return None, f"出于安全原因，不能{action}敏感配置或密钥文件。"
    if _is_hidden(target):
        return None, f"{path} 是运行时自己的数据库或临时文件，不能{action}。"
    rule_err = _check_workspace_rule(target, write=write)
    if rule_err:
        return None, rule_err
    if not target.exists():
        return None, f"源文件不存在：{path}"
    if not target.is_file():
        return None, f"{path} 不是普通文件，当前仅支持对单个文件执行{action}。"
    return target, ""


@tool(parse_docstring=True)
def file_info(path: str) -> str:
    """获取工作区内文件或目录的元信息（不读取文件内容）。

    Args:
        path: 目标路径，相对于工作目录。

    Returns:
        包含相对路径、类型、字节大小和修改时间的 JSON 字符串；路径不可访问时返回中文说明。
    """
    target, err = _resolve_safe(path)
    if target is None:
        return err
    if _is_sensitive_path(path, target):
        return "出于安全原因，不能查看敏感配置或密钥文件信息。"
    if _is_hidden(target):
        return f"{path} 是运行时自己的数据库或临时文件，不能查看。"
    rule_err = _check_workspace_rule(target)
    if rule_err:
        return rule_err
    if not target.exists():
        return f"路径不存在：{path}"
    st = target.stat()
    rel = target.relative_to(workspace_root()).as_posix()
    payload = {
        "path": rel or ".",
        "type": "directory" if target.is_dir() else "file",
        "size_bytes": st.st_size,
        "modified_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(),
    }
    if target.is_file():
        payload["suffix"] = target.suffix
    return json.dumps(payload, ensure_ascii=False)


@tool(parse_docstring=True)
def write_file(path: str, content: str) -> str:
    """把文本写入文件（覆盖原有内容）。

    Args:
        path: 目标路径，相对于工作目录。父目录会自动创建。
        content: 要写入的完整文本。

    Returns:
        写入后的相对路径、绝对路径和字符数。
    """
    target, err = _resolve_writable(path)
    if target is None:
        return err
    # parents=True 递归建父目录，exist_ok=True 目录已存在也不报错。
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(target, content)
    return (
        f"已写入 {target.relative_to(workspace_root())}（{len(content)} 字符）；"
        f"绝对路径：{target}"
    )


@tool(parse_docstring=True)
def append_file(path: str, content: str) -> str:
    """把文本追加到文件末尾。

    Args:
        path: 目标路径，相对于工作目录。父目录会自动创建，文件不存在则新建。
        content: 要追加的文本。

    Returns:
        追加后的相对路径和追加的字符数。
    """
    target, err = _resolve_writable(path)
    if target is None:
        return err
    target.parent.mkdir(parents=True, exist_ok=True)
    # 用 with 保证文件句柄一定被关闭。
    #
    # 追加不用原子写：append 的语义本身就是「接在后面」，
    # 原子替换反而要把整个旧内容读进内存再写回，大文件上不划算。
    with target.open("a", encoding="utf-8") as f:
        f.write(content)
    return f"已追加 {len(content)} 字符到 {target.relative_to(workspace_root())}"


@tool(parse_docstring=True)
def save_json(path: str, data_json: str) -> str:
    """解析 JSON 原文并保存成文件（覆盖原有内容）。

    Args:
        path: 目标路径，相对于工作目录。父目录会自动创建。
        data_json: 完整的 JSON 对象或数组原文，例如 {"passed":true,"count":3}。
            保留用户给出的字段类型和引号；只有用户明确要求字符串时才给字段值加引号。

    Returns:
        保存位置的相对路径。
    """
    target, err = _resolve_writable(path)
    if target is None:
        return err
    try:
        data = json.loads(data_json)
    except json.JSONDecodeError as exc:
        return f"JSON 格式错误：{exc.msg}（第 {exc.lineno} 行第 {exc.colno} 列），文件未写入。"
    if not isinstance(data, (dict, list)):
        return "JSON 顶层必须是对象或数组，文件未写入。"
    target.parent.mkdir(parents=True, exist_ok=True)
    # ensure_ascii=False：保留中文原样，不要转成 \uXXXX。
    # indent=2：缩进两格，方便人和模型都能读。
    _atomic_write(target, json.dumps(data, ensure_ascii=False, indent=2))
    return f"已保存 JSON 到 {target.relative_to(workspace_root())}"


@tool(parse_docstring=True)
def read_json(path: str) -> str:
    """读取并解析 JSON 文件。

    Args:
        path: 目标路径，相对于工作目录。

    Returns:
        格式化后的 JSON 文本（缩进两格）。
        解析失败时返回错误说明，含出错位置，方便模型改。
    """
    target, err = _resolve_safe(path)
    if target is None:
        return err
    if _is_sensitive_path(path, target):
        return "出于安全原因，不能读取敏感配置或密钥文件。"
    rule_err = _check_workspace_rule(target)
    if rule_err:
        return rule_err
    if not target.exists():
        return f"文件不存在：{path}"
    if target.is_dir():
        return f"{path} 是目录，不是文件。"
    if target.name in BLOCKED_NAMES:
        return f"{path} 是运行时自己的数据库（含记忆库），不能读取。"

    size = target.stat().st_size
    with target.open("rb") as handle:
        raw = handle.read(MAX_READ_BYTES + 1)
    if b"\x00" in raw[:8192]:
        return f"{target.name} 是二进制文件（{size} 字节），无法作为 JSON 读取。"
    if len(raw) > MAX_READ_BYTES:
        return f"JSON 文件超过 {MAX_READ_BYTES} 字节读取上限，请改用 read_file 分段读取。"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return f"{path} 不是有效的 UTF-8 文本，无法作为 JSON 解析。"
    except json.JSONDecodeError as exc:
        return (
            f"{path} 不是合法的 JSON：{exc.msg}"
            f"（第 {exc.lineno} 行第 {exc.colno} 列）。"
            f"请检查该文件的格式，或改用 read_file 读取原文。"
        )
    return json.dumps(parsed, ensure_ascii=False, indent=2)


@tool(parse_docstring=True)
def read_csv(path: str, offset: int = 0, limit: int = MAX_CSV_ROWS) -> str:
    """读取 UTF-8 CSV 的表头、总数据行数和指定范围的数据行，不执行单元格内容。

    Args:
        path: 工作目录内的 .csv 文件路径。
        offset: 从第几条数据行开始，从 0 计数；不包含表头。
        limit: 本次最多读取 20 条数据行。继续读取时增加 offset。

    Returns:
        JSON 文本，包含 columns、total_rows、offset、rows 和 has_more。
        文件过大、编码或列数不合规、路径越界时返回错误说明。
    """
    if offset < 0 or not 1 <= limit <= MAX_CSV_ROWS:
        return f"offset 须不小于 0，limit 须为 1-{MAX_CSV_ROWS}。"
    target, err = _resolve_safe(path)
    if target is None:
        return err
    if _is_sensitive_path(path, target):
        return "出于安全原因，不能读取敏感配置或密钥文件。"
    rule_err = _check_workspace_rule(target)
    if rule_err:
        return rule_err
    if not target.is_file():
        return f"CSV 文件不存在或不是普通文件：{path}"
    if target.suffix.lower() != ".csv":
        return "read_csv 只读取 .csv 文件。"

    # 只读上限 + 1 字节；文件在检查后增长也不会使本次读取无限扩大。
    try:
        with target.open("rb") as handle:
            raw = handle.read(MAX_READ_BYTES + 1)
    except OSError:
        return f"无法读取 CSV 文件：{path}"
    if len(raw) > MAX_READ_BYTES:
        return f"CSV 超过 {MAX_READ_BYTES} 字节，需先拆分后再读取。"
    try:
        source = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "CSV 不是 UTF-8 文本，请先转换编码。"

    reader = csv.reader(io.StringIO(source, newline=""), strict=True)
    try:
        columns = next(reader, [])
        if not columns:
            return "CSV 为空或没有表头。"
        if len(columns) > MAX_CSV_COLUMNS:
            return f"CSV 有 {len(columns)} 列，超过 {MAX_CSV_COLUMNS} 列上限。"
        rows: list[list[str]] = []
        total_rows = 0
        truncated_cells = 0
        row_truncations: list[int] = []
        for row in reader:
            if len(row) != len(columns):
                return f"CSV 第 {reader.line_num} 行有 {len(row)} 列，表头有 {len(columns)} 列；请检查格式。"
            if total_rows >= offset and len(rows) < limit:
                preview = []
                row_truncated = 0
                for value in row:
                    if len(value) > MAX_CSV_CELL_CHARS:
                        row_truncated += 1
                    preview.append(value[:MAX_CSV_CELL_CHARS])
                rows.append(preview)
                row_truncations.append(row_truncated)
                truncated_cells += row_truncated
            total_rows += 1
    except csv.Error as exc:
        return f"CSV 格式错误（第 {reader.line_num} 行）：{exc}。"

    # JSON 保留引号和换行的真实单元格边界；不把 CSV 公式当代码运行。
    payload = {
        "columns": [value[:MAX_CSV_CELL_CHARS] for value in columns],
        "total_rows": total_rows,
        "offset": offset,
        "rows": rows,
        "has_more": offset + len(rows) < total_rows,
        "truncated_cells": truncated_cells,
        "truncated_columns": sum(len(value) > MAX_CSV_CELL_CHARS for value in columns),
        "output_truncated": False,
    }
    result = json.dumps(payload, ensure_ascii=False)
    while len(result) > MAX_CSV_OUTPUT_CHARS and rows:
        rows.pop()
        payload["truncated_cells"] -= row_truncations.pop()
        payload["has_more"] = True
        payload["output_truncated"] = True
        result = json.dumps(payload, ensure_ascii=False)
    if len(result) > MAX_CSV_OUTPUT_CHARS:
        return "CSV 表头过长，无法在单次输出上限内展示。"
    return result


MAX_OOXML_ENTRY_BYTES = 5 * 1024 * 1024


def _read_ooxml_xml(archive: zipfile.ZipFile, member: str) -> ET.Element:
    """安全读取 OOXML 压缩包内的 XML 节点，限制解压大小并拒绝实体声明。"""
    info = archive.getinfo(member)
    if info.file_size > MAX_OOXML_ENTRY_BYTES:
        raise ValueError(f"文档内部成员 {member} 超过 {MAX_OOXML_ENTRY_BYTES} 字节上限。")
    raw = archive.read(member)
    if len(raw) > MAX_OOXML_ENTRY_BYTES:
        raise ValueError(f"文档内部成员 {member} 超过 {MAX_OOXML_ENTRY_BYTES} 字节上限。")
    head = raw[:4096].upper()
    if b"<!DOCTYPE" in head or b"<!ENTITY" in head:
        raise ValueError(f"出于安全原因，拒绝解析包含 DTD/实体声明的 {member}。")
    return ET.fromstring(raw)


def _col_ref_to_index(ref: str) -> int | None:
    """将 Excel 单元格坐标（如 'AB12'）转为 0 基列索引。"""
    letters = "".join(ch for ch in ref if ch.isalpha()).upper()
    if not letters:
        return None
    idx = 0
    for ch in letters:
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


_INLINE_MD_RE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\*[^*]+\*)")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_ORDERED_LIST_RE = re.compile(r"^\d+[.)]\s+(.*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-+:?\s*\|)+\s*:?-+:?\s*\|?\s*$")
_IMAGE_MD_RE = re.compile(r"^!\[([^\]]*)\]\(([^)]+)\)$")
_XLSX_FORBIDDEN_SHEET_RE = re.compile(r"[\\/?*\[\]:]")
MAX_OFFICE_SHEETS = 20
MAX_OFFICE_ROWS_PER_SHEET = 5000


def _svg_to_png_bytes(svg_path: Path) -> bytes | None:
    """将工作区内的 SVG 图表转为 PNG 字节（优先 rsvg-convert，macOS 回退 qlmanage）。"""
    import subprocess
    import tempfile

    rsvg = shutil.which("rsvg-convert")
    if rsvg:
        try:
            proc = subprocess.run(
                [rsvg, "-f", "png", "-w", "1200", str(svg_path)],
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout
        except (OSError, subprocess.TimeoutExpired):
            pass

    qlmanage = "/usr/bin/qlmanage" if Path("/usr/bin/qlmanage").is_file() else shutil.which("qlmanage")
    if qlmanage:
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                proc = subprocess.run(
                    [qlmanage, "-t", "-s", "1200", "-o", tmp_dir, str(svg_path)],
                    capture_output=True,
                    timeout=15,
                    check=False,
                )
                png_file = Path(tmp_dir) / f"{svg_path.name}.png"
                if proc.returncode == 0 and png_file.is_file():
                    return png_file.read_bytes()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return None


def _add_markdown_runs(paragraph: Any, text: str) -> None:
    """解析行内粗体、斜体和行内代码写入 docx 段落。"""
    from docx.shared import Pt

    pos = 0
    for match in _INLINE_MD_RE.finditer(text):
        if match.start() > pos:
            paragraph.add_run(text[pos:match.start()])
        token = match.group(0)
        if token.startswith("**") and token.endswith("**"):
            run = paragraph.add_run(token[2:-2])
            run.bold = True
        elif token.startswith("`") and token.endswith("`"):
            run = paragraph.add_run(token[1:-1])
            run.font.name = "Menlo"
            run.font.size = Pt(9.5)
        elif token.startswith("*") and token.endswith("*"):
            run = paragraph.add_run(token[1:-1])
            run.italic = True
        pos = match.end()
    if pos < len(text):
        paragraph.add_run(text[pos:])


def _split_md_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _sanitize_sheet_name(raw: Any, fallback: str, used: set[str]) -> str:
    base = _XLSX_FORBIDDEN_SHEET_RE.sub("_", str(raw or "").strip())[:31] or fallback
    candidate = base
    idx = 2
    while candidate in used:
        suffix = f"_{idx}"
        candidate = f"{base[:31 - len(suffix)]}{suffix}"
        idx += 1
    used.add(candidate)
    return candidate


@tool(parse_docstring=True)
def write_docx(path: str, markdown: str) -> str:
    """将 Markdown 内容（标题、段落、列表、表格、代码块）生成为工作区内的 .docx Word 文档。

    Args:
        path: 目标 .docx 文件路径，相对于工作目录。父目录会自动创建。
        markdown: 要转换的 Markdown 文本内容。

    Returns:
        写入后的相对路径、绝对路径和段落/表格统计。
    """
    if not isinstance(markdown, str) or not markdown.strip():
        return "markdown 内容不能为空。"
    target, err = _resolve_writable(path)
    if target is None:
        return err
    if target.suffix.lower() != ".docx":
        return f"{path} 不是 .docx 文件路径。"

    from docx import Document

    doc = Document()
    lines = markdown.splitlines()
    i = 0
    heading_count = 0
    para_count = 0
    table_count = 0
    list_count = 0
    image_count = 0

    while i < len(lines):
        raw_line = lines[i]
        stripped = raw_line.strip()
        if not stripped:
            i += 1
            continue

        # 图片 / SVG 图表嵌入（仅允许工作区内安全文件，SVG 自动转 PNG）
        im = _IMAGE_MD_RE.match(stripped)
        if im:
            alt_text = im.group(1).strip()
            img_ref = im.group(2).strip()
            img_target, img_err = _resolve_source_file(img_ref, "嵌入")
            if img_target is not None:
                from docx.shared import Inches

                suffix = img_target.suffix.lower()
                img_bytes: bytes | None = None
                if suffix == ".svg":
                    img_bytes = _svg_to_png_bytes(img_target)
                elif suffix in {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}:
                    img_bytes = img_target.read_bytes()
                if img_bytes:
                    doc.add_picture(io.BytesIO(img_bytes), width=Inches(5.5))
                    if alt_text:
                        cap = doc.add_paragraph(alt_text)
                        if cap.runs:
                            cap.runs[0].italic = True
                    image_count += 1
                    i += 1
                    continue
            fallback_p = doc.add_paragraph(f"[图片未嵌入：{alt_text or img_ref}（{img_err or '不支持或转换失败'}）]")
            if fallback_p.runs:
                fallback_p.runs[0].italic = True
            para_count += 1
            i += 1
            continue

        # 代码块
        if stripped.startswith("```"):
            i += 1
            code_lines: list[str] = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            if code_lines:
                p = doc.add_paragraph("\n".join(code_lines))
                if p.runs:
                    p.runs[0].font.name = "Menlo"
                para_count += 1
            continue

        # 标题
        hm = _HEADING_RE.match(stripped)
        if hm:
            level = min(len(hm.group(1)), 6)
            heading = doc.add_heading(level=level)
            _add_markdown_runs(heading, hm.group(2).strip())
            heading_count += 1
            i += 1
            continue

        # Markdown 表格（当前行含 | 且下一行为分隔行）
        if "|" in stripped and i + 1 < len(lines) and _TABLE_SEP_RE.match(lines[i + 1]):
            header_cells = _split_md_table_row(raw_line)
            i += 2
            data_rows: list[list[str]] = []
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                data_rows.append(_split_md_table_row(lines[i]))
                i += 1
            col_count = max([len(header_cells), *(len(r) for r in data_rows)], default=1)
            table = doc.add_table(rows=1 + len(data_rows), cols=col_count)
            table.style = "Table Grid"
            for c_idx in range(col_count):
                cell_p = table.rows[0].cells[c_idx].paragraphs[0]
                text = header_cells[c_idx] if c_idx < len(header_cells) else ""
                run = cell_p.add_run(text)
                run.bold = True
            for r_idx, row_vals in enumerate(data_rows, start=1):
                for c_idx in range(col_count):
                    cell_p = table.rows[r_idx].cells[c_idx].paragraphs[0]
                    text = row_vals[c_idx] if c_idx < len(row_vals) else ""
                    _add_markdown_runs(cell_p, text)
            table_count += 1
            continue

        # 无序列表
        if stripped.startswith(("- ", "* ", "+ ")):
            p = doc.add_paragraph(style="List Bullet")
            _add_markdown_runs(p, stripped[2:].strip())
            list_count += 1
            i += 1
            continue

        # 有序列表
        om = _ORDERED_LIST_RE.match(stripped)
        if om:
            p = doc.add_paragraph(style="List Number")
            _add_markdown_runs(p, om.group(1).strip())
            list_count += 1
            i += 1
            continue

        # 普通段落
        p = doc.add_paragraph()
        _add_markdown_runs(p, stripped)
        para_count += 1
        i += 1

    buf = io.BytesIO()
    doc.save(buf)
    data = buf.getvalue()
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(target, data)
    rel = target.relative_to(workspace_root())
    return (
        f"已生成 Word 文档 {rel}（{len(data)} 字节，"
        f"标题 {heading_count}，段落 {para_count}，列表 {list_count}，表格 {table_count}，图片 {image_count}）；"
        f"绝对路径：{target}"
    )


@tool(parse_docstring=True)
def write_xlsx(path: str, sheets: list[dict[str, Any]]) -> str:
    """将结构化工作表数据生成为工作区内的 .xlsx Excel 工作簿（支持多工作表、表头样式与数值类型）。

    Args:
        path: 目标 .xlsx 文件路径，相对于工作目录。父目录会自动创建。
        sheets: 工作表列表，每项为对象：{"name": "工作表名", "headers": ["列1", "列2"], "rows": [["文本", 123.4]]}。

    Returns:
        写入后的相对路径、绝对路径和工作表/行数统计。
    """
    if not isinstance(sheets, list) or not sheets:
        return "sheets 必须为非空列表。"
    if len(sheets) > MAX_OFFICE_SHEETS:
        return f"单次最多生成 {MAX_OFFICE_SHEETS} 个工作表。"
    target, err = _resolve_writable(path)
    if target is None:
        return err
    if target.suffix.lower() != ".xlsx":
        return f"{path} 不是 .xlsx 文件路径。"

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    # 移除默认空白工作表，按传入 sheets 顺序创建
    default_ws = wb.active
    used_names: set[str] = set()
    header_font = Font(bold=True, color="1F2937")
    header_fill = PatternFill(start_color="E8EEF5", end_color="E8EEF5", fill_type="solid")
    header_border = Border(bottom=Side(style="thin", color="94A3B8"))
    header_align = Alignment(vertical="center")

    total_rows = 0
    created_names: list[str] = []

    for idx, spec in enumerate(sheets, start=1):
        if not isinstance(spec, dict):
            return f"第 {idx} 个工作表定义必须是对象。"
        sheet_name = _sanitize_sheet_name(spec.get("name"), f"Sheet{idx}", used_names)
        headers = spec.get("headers") or []
        rows = spec.get("rows") or []
        if not isinstance(headers, list) or not isinstance(rows, list):
            return f"工作表 {sheet_name} 的 headers 与 rows 必须是列表。"
        if len(rows) > MAX_OFFICE_ROWS_PER_SHEET:
            return f"工作表 {sheet_name} 行数超过上限 {MAX_OFFICE_ROWS_PER_SHEET}。"

        ws = wb.create_sheet(title=sheet_name)
        created_names.append(sheet_name)
        col_widths: dict[int, int] = {}
        current_row = 1

        if headers:
            for c_idx, h_val in enumerate(headers, start=1):
                cell = ws.cell(row=current_row, column=c_idx)
                text = "" if h_val is None else str(h_val)
                cell.value = text
                cell.data_type = "s"
                cell.font = header_font
                cell.fill = header_fill
                cell.border = header_border
                cell.alignment = header_align
                col_widths[c_idx] = max(col_widths.get(c_idx, 0), len(text))
            ws.freeze_panes = "A2"
            current_row += 1

        for row_vals in rows:
            if not isinstance(row_vals, (list, tuple)):
                return f"工作表 {sheet_name} 中存在非列表行数据。"
            for c_idx, val in enumerate(row_vals, start=1):
                cell = ws.cell(row=current_row, column=c_idx)
                if val is None:
                    cell.value = None
                elif isinstance(val, bool):
                    cell.value = val
                elif isinstance(val, (int, float)):
                    cell.value = val
                elif isinstance(val, str):
                    cell.value = val
                    # 以 =/+/-/@ 开头的字符串强制按纯文本写入，避免误触发公式求值。
                    if val.startswith(("=", "+", "-", "@")):
                        cell.data_type = "s"
                else:
                    cell.value = str(val)
                    cell.data_type = "s"
                disp = "" if val is None else str(val)
                col_widths[c_idx] = max(col_widths.get(c_idx, 0), len(disp))
            current_row += 1
            total_rows += 1

        for c_idx, width in col_widths.items():
            ws.column_dimensions[get_column_letter(c_idx)].width = max(10, min(50, width * 1.4 + 2))

    if default_ws is not None:
        wb.remove(default_ws)

    buf = io.BytesIO()
    wb.save(buf)
    data = buf.getvalue()
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(target, data)
    rel = target.relative_to(workspace_root())
    return (
        f"已生成 Excel 工作簿 {rel}（{len(data)} 字节，"
        f"工作表 {len(created_names)} 个：{', '.join(created_names)}，数据行 {total_rows} 行）；"
        f"绝对路径：{target}"
    )


@tool(parse_docstring=True)
def read_docx(path: str, offset: int = 0, limit: int = 50) -> str:
    """读取工作区内 .docx Word 文档的纯文本段落（只读，按段落分页）。

    Args:
        path: 工作目录内的 .docx 文件路径。
        offset: 起始段落索引（从 0 计数）。
        limit: 本次最多读取的段落数（1～100，默认 50）。

    Returns:
        JSON 文本，包含 total_paragraphs、offset、paragraphs、has_more。
    """
    if offset < 0:
        return "offset 不能为负数。"
    if limit <= 0:
        return "limit 必须大于 0。"
    target, err = _resolve_source_file(path, "读取")
    if target is None:
        return err
    if target.suffix.lower() != ".docx":
        return f"{path} 不是 .docx 文件。"
    if target.stat().st_size > MAX_COPY_BYTES:
        return f"文档超过 {MAX_COPY_BYTES} 字节读取上限。"

    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    try:
        with zipfile.ZipFile(target) as archive:
            if "word/document.xml" not in archive.namelist():
                return f"{path} 缺少 word/document.xml，不是有效的 .docx 文档。"
            root = _read_ooxml_xml(archive, "word/document.xml")
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, OSError) as exc:
        return f"无法解析 .docx 文档：{exc}"

    paragraphs: list[str] = []
    for para in root.iter(f"{w_ns}p"):
        parts: list[str] = []
        for elem in para.iter():
            if elem.tag == f"{w_ns}t" and elem.text:
                parts.append(elem.text)
            elif elem.tag == f"{w_ns}tab":
                parts.append("\t")
            elif elem.tag == f"{w_ns}br":
                parts.append("\n")
        text = "".join(parts).strip()
        if text:
            paragraphs.append(text)

    capped = min(limit, 100)
    page = paragraphs[offset:offset + capped]
    payload: dict[str, Any] = {
        "total_paragraphs": len(paragraphs),
        "offset": offset,
        "paragraphs": page,
        "has_more": offset + len(page) < len(paragraphs),
        "output_truncated": False,
    }
    result = json.dumps(payload, ensure_ascii=False)
    while len(result) > MAX_CSV_OUTPUT_CHARS and page:
        page.pop()
        payload["has_more"] = True
        payload["output_truncated"] = True
        result = json.dumps(payload, ensure_ascii=False)
    if len(result) > MAX_CSV_OUTPUT_CHARS and page == []:
        return "单段文本过长，超过单次输出上限。"
    return result


@tool(parse_docstring=True)
def read_xlsx(path: str, sheet: str = "", offset: int = 0, limit: int = MAX_CSV_ROWS) -> str:
    """读取工作区内 .xlsx Excel 工作簿的工作表与行数据（只读，按行分页，不执行公式）。

    Args:
        path: 工作目录内的 .xlsx 文件路径。
        sheet: 工作表名称；留空时读取第一个工作表。
        offset: 起始行索引（从 0 计数）。
        limit: 本次最多读取的行数（1～20，默认 20）。

    Returns:
        JSON 文本，包含 sheet、sheets、total_rows、offset、rows、has_more。
    """
    if offset < 0:
        return "offset 不能为负数。"
    if limit <= 0:
        return "limit 必须大于 0。"
    target, err = _resolve_source_file(path, "读取")
    if target is None:
        return err
    if target.suffix.lower() != ".xlsx":
        return f"{path} 不是 .xlsx 文件。"
    if target.stat().st_size > MAX_COPY_BYTES:
        return f"工作簿超过 {MAX_COPY_BYTES} 字节读取上限。"

    s_ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
    try:
        with zipfile.ZipFile(target) as archive:
            names = set(archive.namelist())
            if "xl/workbook.xml" not in names:
                return f"{path} 缺少 xl/workbook.xml，不是有效的 .xlsx 文件。"
            wb_root = _read_ooxml_xml(archive, "xl/workbook.xml")
            rels_map: dict[str, str] = {}
            if "xl/_rels/workbook.xml.rels" in names:
                rels_root = _read_ooxml_xml(archive, "xl/_rels/workbook.xml.rels")
                for rel in rels_root:
                    rid = rel.attrib.get("Id")
                    tgt = rel.attrib.get("Target", "")
                    if rid and tgt:
                        norm = tgt.lstrip("/")
                        rels_map[rid] = norm if norm.startswith("xl/") else f"xl/{norm}"

            sheets: list[tuple[str, str]] = []
            for idx, sh in enumerate(wb_root.iter(f"{s_ns}sheet"), start=1):
                name = sh.attrib.get("name") or f"Sheet{idx}"
                rid = sh.attrib.get(f"{r_ns}id", "")
                member = rels_map.get(rid, f"xl/worksheets/sheet{idx}.xml")
                sheets.append((name, member))
            if not sheets:
                return f"{path} 不包含任何工作表。"

            sheet_names = [item[0] for item in sheets]
            selected = sheets[0]
            if sheet:
                matched = [item for item in sheets if item[0] == sheet]
                if not matched:
                    return f"未找到工作表 {sheet}；可用工作表：{', '.join(sheet_names)}"
                selected = matched[0]
            active_name, sheet_member = selected
            if sheet_member not in names:
                return f"工作表文件 {sheet_member} 不存在。"

            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names:
                ss_root = _read_ooxml_xml(archive, "xl/sharedStrings.xml")
                for si in ss_root.iter(f"{s_ns}si"):
                    shared_strings.append("".join(t.text or "" for t in si.iter(f"{s_ns}t")))

            ws_root = _read_ooxml_xml(archive, sheet_member)
    except (zipfile.BadZipFile, ET.ParseError, KeyError, ValueError, OSError) as exc:
        return f"无法解析 .xlsx 文件：{exc}"

    all_rows: list[list[str]] = []
    for row_el in ws_root.iter(f"{s_ns}row"):
        cells: dict[int, str] = {}
        fallback_col = 0
        for cell in row_el.iter(f"{s_ns}c"):
            col_idx = _col_ref_to_index(cell.attrib.get("r", ""))
            if col_idx is None:
                col_idx = fallback_col
            fallback_col = col_idx + 1
            if col_idx >= MAX_CSV_COLUMNS:
                continue
            ctype = cell.attrib.get("t", "")
            val = ""
            if ctype == "inlineStr":
                val = "".join(t.text or "" for t in cell.iter(f"{s_ns}t"))
            else:
                v_el = cell.find(f"{s_ns}v")
                raw_v = (v_el.text or "") if v_el is not None else ""
                if ctype == "s" and raw_v.isdigit():
                    s_idx = int(raw_v)
                    val = shared_strings[s_idx] if 0 <= s_idx < len(shared_strings) else ""
                elif ctype == "b":
                    val = "TRUE" if raw_v == "1" else "FALSE"
                else:
                    val = raw_v
            cells[col_idx] = val[:MAX_CSV_CELL_CHARS]
        if cells:
            width = min(max(cells) + 1, MAX_CSV_COLUMNS)
            all_rows.append([cells.get(i, "") for i in range(width)])

    capped = min(limit, MAX_CSV_ROWS)
    page = all_rows[offset:offset + capped]
    payload: dict[str, Any] = {
        "sheet": active_name,
        "sheets": sheet_names,
        "total_rows": len(all_rows),
        "offset": offset,
        "rows": page,
        "has_more": offset + len(page) < len(all_rows),
        "output_truncated": False,
    }
    result = json.dumps(payload, ensure_ascii=False)
    while len(result) > MAX_CSV_OUTPUT_CHARS and page:
        page.pop()
        payload["has_more"] = True
        payload["output_truncated"] = True
        result = json.dumps(payload, ensure_ascii=False)
    return result


def _decode_pdf_literal(raw: bytes) -> str:
    """解码 PDF 文字括号里的转义字符与常见编码。"""
    out = bytearray()
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == 92 and i + 1 < len(raw):  # backslash
            nxt = raw[i + 1]
            escapes = {ord("n"): 10, ord("r"): 13, ord("t"): 9, ord("b"): 8, ord("f"): 12, 40: 40, 41: 41, 92: 92}
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
            if 48 <= nxt <= 55:
                oct_digits = raw[i + 1:i + 4]
                digits = bytes(b for b in oct_digits if 48 <= b <= 55)
                out.append(int(digits, 8) & 0xFF)
                i += 1 + len(digits)
                continue
        out.append(ch)
        i += 1
    data = bytes(out)
    if data.startswith(b"\xfe\xff"):
        return data[2:].decode("utf-16-be", errors="replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1", errors="replace")


@tool(parse_docstring=True)
def read_pdf(path: str, offset: int = 0, limit: int = 50) -> str:
    """提取工作区内文本型 .pdf 文件的可读文本片段（只读，按片段分页；不支持扫描图片或加密 PDF）。

    Args:
        path: 工作目录内的 .pdf 文件路径。
        offset: 起始文本片段索引（从 0 计数）。
        limit: 本次最多返回的片段数（1～100，默认 50）。

    Returns:
        JSON 文本，包含 total_chunks、offset、chunks、has_more。
    """
    if offset < 0:
        return "offset 不能为负数。"
    if limit <= 0:
        return "limit 必须大于 0。"
    target, err = _resolve_source_file(path, "读取")
    if target is None:
        return err
    if target.suffix.lower() != ".pdf":
        return f"{path} 不是 .pdf 文件。"
    if target.stat().st_size > MAX_COPY_BYTES:
        return f"PDF 文件超过 {MAX_COPY_BYTES} 字节读取上限。"

    raw = target.read_bytes()
    if not raw.lstrip().startswith(b"%PDF-"):
        return f"{path} 不是有效的 PDF 文件。"
    if b"/Encrypt" in raw:
        return f"{path} 已加密，当前不支持读取加密 PDF。"

    streams: list[bytes] = []
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", raw, re.DOTALL):
        chunk = match.group(1)
        header = raw[max(0, match.start() - 256):match.start()]
        if b"/FlateDecode" in header:
            try:
                decomp = zlib.decompressobj()
                chunk = decomp.decompress(chunk, MAX_OOXML_ENTRY_BYTES + 1)
                if len(chunk) > MAX_OOXML_ENTRY_BYTES:
                    continue
            except zlib.error:
                continue
        streams.append(chunk)
    if not streams:
        streams = [raw]

    chunks: list[str] = []
    for stream_bytes in streams:
        for block in re.findall(rb"BT\b(.*?)\bET", stream_bytes, re.DOTALL) or [stream_bytes]:
            parts: list[str] = []
            for lit in re.findall(rb"\((?:\\.|[^\\()])*\)(?=\s*(?:Tj|'|\"|\s*\]\s*TJ))", block):
                parts.append(_decode_pdf_literal(lit[1:-1]))
            for arr in re.findall(rb"\[(.*?)\]\s*TJ", block, re.DOTALL):
                for lit in re.findall(rb"\((?:\\.|[^\\()])*\)", arr):
                    parts.append(_decode_pdf_literal(lit[1:-1]))
            text = "".join(parts).strip()
            if text:
                chunks.append(text)

    if not chunks:
        return f"{path} 未提取到可读文本（可能是扫描图片 PDF 或使用不支持的字体/压缩编码）。"

    capped = min(limit, 100)
    page = chunks[offset:offset + capped]
    payload: dict[str, Any] = {
        "total_chunks": len(chunks),
        "offset": offset,
        "chunks": page,
        "has_more": offset + len(page) < len(chunks),
        "output_truncated": False,
    }
    result = json.dumps(payload, ensure_ascii=False)
    while len(result) > MAX_CSV_OUTPUT_CHARS and page:
        page.pop()
        payload["has_more"] = True
        payload["output_truncated"] = True
        result = json.dumps(payload, ensure_ascii=False)
    return result


@tool(parse_docstring=True)
def create_directory(path: str) -> str:
    """在工作区内创建目录（支持多级父目录）。

    Args:
        path: 要创建的目录路径，相对于工作目录。

    Returns:
        已创建或已存在目录的相对路径，或失败说明。
    """
    if not path.strip():
        return "目录路径不能为空。"
    target, err = _resolve_safe(path)
    if target is None:
        return err
    root = workspace_root()
    if (
        _is_sensitive_path(path, target)
        or any(
            part.lower() in SENSITIVE_DIR_NAMES
            or part.lower() in {".env", ".envrc"}
            or part.lower().startswith(".env.")
            for part in target.relative_to(root).parts
        )
    ):
        return "出于安全原因，不能创建敏感配置或密钥目录。"
    if _is_hidden(target):
        return f"{path} 是运行时保留名称，不能创建目录。"
    rule_err = _check_workspace_rule(target, write=True)
    if rule_err:
        return rule_err

    if target.is_dir():
        rel = "." if target == root else str(target.relative_to(root))
        return f"目录已存在：{rel}"
    if target.exists() or target.is_symlink():
        return f"目标路径已存在且不是目录：{path}"

    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"创建目录失败：{exc}"
    return f"已创建目录 {target.relative_to(root)}"


@tool(parse_docstring=True)
def copy_file(source: str, destination: str, overwrite: bool = False) -> str:
    """在工作区内复制单个普通文件。

    Args:
        source: 源文件路径，相对于工作目录。
        destination: 目标文件路径，相对于工作目录。父目录会自动创建。
        overwrite: 目标文件已存在时是否允许覆盖，默认 False。

    Returns:
        复制结果的相对路径和字节数，或失败说明。
    """
    src, err = _resolve_source_file(source, "复制")
    if src is None:
        return err
    dst, err = _resolve_writable(destination)
    if dst is None:
        return err
    if src == dst:
        return "源路径与目标路径相同，无需复制。"
    size = src.stat().st_size
    if size > MAX_COPY_BYTES:
        return f"文件过大（{size} 字节），超过单次复制上限 {MAX_COPY_BYTES} 字节。"
    if dst.exists() and not overwrite:
        return f"目标文件已存在：{destination}。如需覆盖请显式设置 overwrite=True。"

    dst.parent.mkdir(parents=True, exist_ok=True)
    temp_path = dst.with_name(f".{dst.name}.{uuid.uuid4().hex[:8]}{TMP_SUFFIX}")
    try:
        shutil.copy2(src, temp_path)
        os.replace(temp_path, dst)
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)
    root = workspace_root()
    return f"已复制 {src.relative_to(root)} 到 {dst.relative_to(root)}（{size} 字节）"


@tool(parse_docstring=True)
def move_file(source: str, destination: str, overwrite: bool = False) -> str:
    """在工作区内移动或重命名单个普通文件。

    Args:
        source: 源文件路径，相对于工作目录。
        destination: 目标文件路径，相对于工作目录。父目录会自动创建。
        overwrite: 目标文件已存在时是否允许覆盖，默认 False。

    Returns:
        移动结果的相对路径，或失败说明。
    """
    src, err = _resolve_source_file(source, "移动", write=True)
    if src is None:
        return err
    dst, err = _resolve_writable(destination)
    if dst is None:
        return err
    if src == dst:
        return "源路径与目标路径相同，无需移动。"
    if dst.exists() and not overwrite:
        return f"目标文件已存在：{destination}。如需覆盖请显式设置 overwrite=True。"

    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)
    root = workspace_root()
    return f"已移动 {src.relative_to(root)} 到 {dst.relative_to(root)}"


@tool(parse_docstring=True)
def delete_file(path: str) -> str:
    """删除工作区内的单个普通文件（不支持删除目录、敏感文件或运行时数据库）。

    Args:
        path: 要删除的文件路径，相对于工作目录。

    Returns:
        已删除文件的相对路径，或失败说明。
    """
    target, err = _resolve_writable(path)
    if target is None:
        return err
    if not target.exists():
        return f"文件不存在：{path}"
    if not target.is_file():
        return f"{path} 不是普通文件，不能删除。"
    rel = target.relative_to(workspace_root())
    target.unlink()
    return f"已删除 {rel}"


def _resolve_dir_target(path: str, action: str, *, write: bool = False) -> tuple[Path | None, str]:
    """校验整目录操作的目标目录：必须在工作区内、非根目录、非敏感/保留目录。"""
    if not path.strip():
        return None, "目录路径不能为空。"
    target, err = _resolve_safe(path)
    if target is None:
        return None, err
    root = workspace_root()
    if target == root:
        return None, f"不能对工作区根目录执行{action}。"
    if (
        _is_sensitive_path(path, target)
        or any(
            part.lower() in SENSITIVE_DIR_NAMES
            or part.lower() in {".env", ".envrc"}
            or part.lower().startswith(".env.")
            for part in target.relative_to(root).parts
        )
    ):
        return None, f"出于安全原因，不能{action}敏感配置或密钥目录。"
    if _is_hidden(target):
        return None, f"{path} 是运行时保留名称，不能{action}。"
    rule_err = _check_workspace_rule(target, write=write)
    if rule_err:
        return None, rule_err
    return target, ""


def _scan_dir_safety(directory: Path, action: str, *, write: bool) -> tuple[int, int, str]:
    """递归检查目录内所有子项是否安全（无软链接、敏感文件、隐藏保留文件或规则拦截）。"""
    root = workspace_root()
    file_count = 0
    total_bytes = 0
    for current, dirnames, filenames in os.walk(directory, topdown=True, followlinks=False):
        check_current_cancelled()
        cur = Path(current)
        for name in [*dirnames, *filenames]:
            entry = cur / name
            if entry.is_symlink():
                return 0, 0, f"出于安全原因，目录包含软链接 {entry.relative_to(root)}，不能{action}。"
            if name.lower() in SENSITIVE_DIR_NAMES or _is_sensitive_file(entry) or _is_hidden(entry):
                return 0, 0, f"出于安全原因，目录包含敏感或保留项 {entry.relative_to(root)}，不能{action}。"
            rule_err = _check_workspace_rule(entry, write=write)
            if rule_err:
                return 0, 0, rule_err
            if entry.is_file():
                file_count += 1
                total_bytes += entry.stat().st_size
    return file_count, total_bytes, ""


@tool(parse_docstring=True)
def copy_directory(source: str, destination: str, overwrite: bool = False) -> str:
    """在工作区内复制整个目录。

    Args:
        source: 源目录路径，相对于工作目录。
        destination: 目标目录路径，相对于工作目录。
        overwrite: 目标目录已存在时是否允许合并覆盖，默认 False。

    Returns:
        复制结果的相对路径及文件数量，或失败说明。
    """
    src, err = _resolve_dir_target(source, "复制", write=False)
    if src is None:
        return err
    if not src.exists():
        return f"源目录不存在：{source}"
    if src.is_symlink() or not src.is_dir():
        return f"{source} 不是目录，请改用 copy_file。"
    dst, err = _resolve_dir_target(destination, "复制目标", write=True)
    if dst is None:
        return err
    if src == dst or dst.is_relative_to(src):
        return "目标目录不能与源目录相同或位于源目录内部。"
    if dst.exists():
        if dst.is_symlink() or not dst.is_dir():
            return f"目标路径已存在且不是目录：{destination}"
        if not overwrite:
            return f"目标目录已存在：{destination}。如需覆盖请显式设置 overwrite=True。"
        _, _, dst_err = _scan_dir_safety(dst, "覆盖", write=True)
        if dst_err:
            return dst_err

    file_count, total_bytes, scan_err = _scan_dir_safety(src, "复制", write=False)
    if scan_err:
        return scan_err
    if file_count > MAX_DIR_COPY_FILES or total_bytes > MAX_DIR_COPY_BYTES:
        return (
            f"目录过大（{file_count} 个文件，{total_bytes} 字节），"
            f"超过单次整目录复制上限（{MAX_DIR_COPY_FILES} 文件 / {MAX_DIR_COPY_BYTES} 字节）。"
        )

    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, symlinks=False, dirs_exist_ok=overwrite)
    root = workspace_root()
    return f"已复制目录 {src.relative_to(root)} 到 {dst.relative_to(root)}（{file_count} 个文件，{total_bytes} 字节）"


@tool(parse_docstring=True)
def move_directory(source: str, destination: str, overwrite: bool = False) -> str:
    """在工作区内移动或重命名整个目录。

    Args:
        source: 源目录路径，相对于工作目录。
        destination: 目标目录路径，相对于工作目录。
        overwrite: 目标目录已存在时是否允许替换，默认 False。

    Returns:
        移动结果的相对路径，或失败说明。
    """
    src, err = _resolve_dir_target(source, "移动", write=True)
    if src is None:
        return err
    if not src.exists():
        return f"源目录不存在：{source}"
    if src.is_symlink() or not src.is_dir():
        return f"{source} 不是目录，请改用 move_file。"
    dst, err = _resolve_dir_target(destination, "移动目标", write=True)
    if dst is None:
        return err
    if src == dst or dst.is_relative_to(src):
        return "目标目录不能与源目录相同或位于源目录内部。"
    _, _, scan_err = _scan_dir_safety(src, "移动", write=True)
    if scan_err:
        return scan_err
    if dst.exists():
        if dst.is_symlink() or not dst.is_dir():
            return f"目标路径已存在且不是目录：{destination}"
        if not overwrite:
            return f"目标目录已存在：{destination}。如需覆盖请显式设置 overwrite=True。"
        _, _, dst_err = _scan_dir_safety(dst, "覆盖", write=True)
        if dst_err:
            return dst_err
        shutil.rmtree(dst)

    dst.parent.mkdir(parents=True, exist_ok=True)
    os.replace(src, dst)
    root = workspace_root()
    return f"已移动目录 {src.relative_to(root)} 到 {dst.relative_to(root)}"


@tool(parse_docstring=True)
def delete_directory(path: str, recursive: bool = False) -> str:
    """删除工作区内的目录（默认仅删除空目录，非空目录需显式 recursive=True）。

    Args:
        path: 要删除的目录路径，相对于工作目录。
        recursive: 目录非空时是否递归删除全部内容，默认 False。

    Returns:
        已删除目录的相对路径，或失败说明。
    """
    target, err = _resolve_dir_target(path, "删除", write=True)
    if target is None:
        return err
    if not target.exists():
        return f"目录不存在：{path}"
    if target.is_symlink() or not target.is_dir():
        return f"{path} 不是目录，不能使用 delete_directory。"
    has_entries = any(target.iterdir())
    if has_entries and not recursive:
        return f"目录非空：{path}。如需递归删除请显式设置 recursive=True。"
    if has_entries:
        _, _, scan_err = _scan_dir_safety(target, "删除", write=True)
        if scan_err:
            return scan_err
        shutil.rmtree(target)
    else:
        target.rmdir()
    return f"已删除目录 {target.relative_to(workspace_root())}"


@tool(parse_docstring=True)
def search_knowledge(query: str, limit: int = 5) -> str:
    """按关键词检索工作区知识索引（Markdown 与文本文档），返回最相关的标题与片段。

    Args:
        query: 检索关键词或问题。
        limit: 最多返回片段条数（1 到 10，默认 5）。

    Returns:
        命中的文档路径、标题与片段列表，或未命中说明。
    """
    hits = search_knowledge_index(workspace_root(), query, limit=max(1, min(limit, 10)))
    if not hits:
        return f"工作区知识索引中未找到与「{query}」相关的文档片段。"
    return json.dumps({"query": query, "items": hits}, ensure_ascii=False, indent=2)


# ============================================================
# 4. 工具清单
# ============================================================

# FILE_TOOLS：本模块提供的全部工具。
#
# agent/tools/__init__.py 会把它并进 ALL_TOOLS，
# 而 ALL_TOOLS 才是最终注入 create_agent 的那份清单。
#
# 顺序不影响功能，但保持「只读在前、写操作在后」，
# 方便人一眼扫过去。
FILE_TOOLS = [
    directory_tree,
    search_files,
    search_text,
    search_knowledge,
    list_files,
    file_info,
    read_file,
    read_json,
    read_csv,
    read_docx,
    read_xlsx,
    read_pdf,
    write_file,
    write_docx,
    write_xlsx,
    append_file,
    save_json,
    create_directory,
    copy_file,
    move_file,
    delete_file,
    copy_directory,
    move_directory,
    delete_directory,
]

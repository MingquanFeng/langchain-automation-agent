"""按指定 GitHub tag 读取公开源码，供版本相关问题核对。"""

from __future__ import annotations

import re

import httpx
from langchain_core.tools import tool

from ..context import check_current_cancelled
from ..http_abort import build_cancellable_http_client


_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
# shortcut: 暂不支持带斜杠的分支名；出现真实分支核对任务时再解析 ref 与路径边界。
_REF = re.compile(r"[A-Za-z0-9_.-]{1,80}\Z")
_PATH = re.compile(r"[A-Za-z0-9_.\-/]{1,240}\Z")
_MAX_BYTES = 256_000
_MAX_OUTPUT = 16_000


@tool(parse_docstring=True)
def github_source(repo_name: str, ref: str, path: str, start_line: int = 1, max_lines: int = 80) -> str:
    """读取公开 GitHub 仓库指定 tag 或 commit 下的源码行，核对版本相关事实。

    Args:
        repo_name: 公开仓库名，格式为 owner/repo。
        ref: 精确 tag 或 commit，不接受分支斜杠；例如 v1.30.0。
        path: 仓库内源码文件路径，例如 src/mcp/client/session.py。
        start_line: 从第几行开始读取，最小为 1。
        max_lines: 最多返回多少行，范围为 1 到 120。
    """
    if not _REPO.fullmatch(repo_name) or ".." in repo_name:
        return "仓库名须为公开 GitHub 仓库的 owner/repo 格式。"
    if not _REF.fullmatch(ref) or ref in {".", ".."} or ".." in ref:
        return "ref 须为不含斜杠的 tag 或 commit。"
    if not _PATH.fullmatch(path) or any(part in {"", ".", ".."} for part in path.split("/")):
        return "path 须为仓库内的普通源码文件路径。"
    if not 1 <= start_line <= 20_000 or not 1 <= max_lines <= 120:
        return "start_line 须在 1 到 20000 之间，max_lines 须在 1 到 120 之间。"

    url = f"https://raw.githubusercontent.com/{repo_name}/{ref}/{path}"
    try:
        # URL 主机固定，不跟随重定向；分块读取避免大文件占满运行时内存，并支持运行取消硬中断。
        with build_cancellable_http_client(
            timeout=15.0,
            client_cls=httpx.Client,
            follow_redirects=False,
        ) as client:
            with client.stream("GET", url) as response:
                if response.status_code == 404:
                    return "指定仓库、版本或文件不存在，或不是公开内容。"
                if response.status_code != 200:
                    return "GitHub 源码读取失败；请稍后重试。"
                data = bytearray()
                for chunk in response.iter_bytes():
                    check_current_cancelled()
                    data.extend(chunk)
                    if len(data) > _MAX_BYTES:
                        return "源码文件超过 256000 字节上限，请选择较小文件。"
    except httpx.HTTPError:
        check_current_cancelled()
        return "GitHub 源码连接失败；请稍后重试。"

    lines = data.decode("utf-8", errors="replace").splitlines()
    if start_line > len(lines):
        return f"文件共 {len(lines)} 行，起始行超出范围。"
    selected = lines[start_line - 1:start_line - 1 + max_lines]
    numbered = "\n".join(f"{index}: {line}" for index, line in enumerate(selected, start_line))
    source = f"https://github.com/{repo_name}/blob/{ref}/{path}#L{start_line}"
    result = f"来源：{source}\n总行数：{len(lines)}\n{numbered}"
    return result[:_MAX_OUTPUT] + ("\n[后续内容已截断]" if len(result) > _MAX_OUTPUT else "")


GITHUB_SOURCE_TOOLS = [github_source]

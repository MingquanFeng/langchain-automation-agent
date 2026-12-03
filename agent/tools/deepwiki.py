"""通过官方 DeepWiki MCP 查询公开 GitHub 仓库。

这里只暴露两个固定用途，不把远端工具列表直接交给模型。联网动作仍由
TaskGateMiddleware 在每次调用前审批；服务返回的文字只当作外部资料。
"""

from __future__ import annotations

import asyncio
import re

import httpx
from langchain_core.tools import tool
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


_SERVER_URL = "https://mcp.deepwiki.com/mcp"
_REPO_NAME = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_RESULT_LIMIT = 16_000


async def _call_deepwiki(name: str, repo_name: str, question: str | None = None) -> str:
    """创建短连接、调用白名单工具，并限制进入模型上下文的结果长度。"""
    if not _REPO_NAME.fullmatch(repo_name) or ".." in repo_name:
        return "仓库名必须是公开 GitHub 仓库的 owner/repo 格式。"
    if question is not None and (not question.strip() or len(question) > 500):
        return "问题不能为空，且不能超过 500 个字符。请勿提交私有代码或凭据。"

    arguments = {"repoName": repo_name}
    if question is not None:
        arguments["question"] = question
    try:
        # 单次调用有总时限；网络读写也各自有超时，避免桌面审批后无限等待。
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            async with streamable_http_client(_SERVER_URL, http_client=client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    result = await asyncio.wait_for(session.call_tool(name, arguments), timeout=60.0)
    except Exception:
        # 异常可能含代理地址或连接细节；不把原始异常送进模型和事件日志。
        return "DeepWiki MCP 连接或查询失败；请稍后重试。"
    if result.isError:
        return "DeepWiki MCP 未能完成查询；请核对仓库名或稍后重试。"
    content = "\n".join(block.text for block in result.content if hasattr(block, "text"))
    if not content:
        return "DeepWiki MCP 未返回文本内容。"
    return content[:_RESULT_LIMIT] + ("\n[后续内容已截断]" if len(content) > _RESULT_LIMIT else "")


@tool
def deepwiki_structure(repo_name: str) -> str:
    """读取公开 GitHub 仓库的 DeepWiki 文档目录；参数是 owner/repo。调用前需用户逐次批准联网。"""
    return asyncio.run(_call_deepwiki("read_wiki_structure", repo_name))


@tool
def deepwiki_question(repo_name: str, question: str) -> str:
    """向 DeepWiki 询问公开 GitHub 仓库；仅传 owner/repo 和问题，不发送私有源码或凭据。调用前需用户逐次批准联网。"""
    return asyncio.run(_call_deepwiki("ask_wiki_question", repo_name, question))


DEEPWIKI_TOOLS = [deepwiki_structure, deepwiki_question]

"""只读代码探索子代理工具（P1 长程任务上下文隔离）。

允许主 Agent 派发轻量子任务在独立上下文中完成跨文件定位、大纲分析或 Git 排查，
仅返回简洁的 `文件路径:行号` 与结论摘要，不污染主会话上下文。
"""

from __future__ import annotations

from langchain.agents import create_agent
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from ..config import MODEL
from ..context import AgentContext, check_current_cancelled
from ..redaction import redact_sensitive_text
from . import files as files_mod
from .code_nav import CODE_NAV_TOOLS
from .files import (
    directory_tree,
    file_info,
    list_files,
    read_file,
    search_files,
    search_text,
)

MAX_SUBAGENT_RESULT_CHARS = 6_000
MAX_SUBAGENT_RECURSION = 16

_READONLY_EXPLORE_TOOLS = [
    list_files,
    directory_tree,
    search_files,
    search_text,
    read_file,
    file_info,
    *CODE_NAV_TOOLS,
]

_EXPLORE_SYSTEM_PROMPT = """你是一个只读代码库探索子代理。你的职责是快速定位代码、分析结构与排查只读 Git 状态。

严格遵守以下规则：
1. 你只有只读工具，禁止尝试修改任何文件或执行写操作。
2. 优先使用 `code_outline`、`batch_search_text`、`list_files` 定位，再按行号范围精准调用 `read_file`。
3. 最终回复必须简洁结构化：列出关键 `文件路径:行号`、符号名与核心结论，不要粘贴大段源码。"""


def _build_explorer_agent():
    return create_agent(
        model=MODEL.build(),
        tools=_READONLY_EXPLORE_TOOLS,
        system_prompt=_EXPLORE_SYSTEM_PROMPT,
        context_schema=AgentContext,
    )


def _extract_final_text(result: object) -> str:
    messages = result.get("messages", []) if isinstance(result, dict) else []
    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            content = msg.content
            if isinstance(content, str) and content.strip():
                return content.strip()
            if isinstance(content, list):
                parts = [
                    str(item.get("text", ""))
                    for item in content
                    if isinstance(item, dict) and item.get("type") == "text"
                ]
                joined = "\n".join(p for p in parts if p.strip()).strip()
                if joined:
                    return joined
    return "只读探索子代理未返回有效文本结论。"


@tool(parse_docstring=True)
def explore_codebase(task: str, path: str = ".") -> str:
    """派发只读探索子代理在工作区内进行跨文件代码定位或日志/Git 排查，仅返回精简结论摘要。

    Args:
        task: 具体的探索目标，例如“找出审批弹窗在前端和后端的完整处理链路”。
        path: 探索起点目录（相对于工作区），默认 '.'。

    Returns:
        精简的 `文件路径:行号` 定位与结论摘要。
    """
    cleaned_task = (task or "").strip()
    if not cleaned_task:
        return "task 不能为空。"
    if len(cleaned_task) > 2000:
        return "task 不能超过 2000 个字符。"

    root, err = files_mod._scan_root(path)
    if root is None:
        return err

    check_current_cancelled()
    ws = files_mod.workspace_root()
    rel_root = str(root.relative_to(ws)) or "."
    explorer = _build_explorer_agent()
    ctx = AgentContext(
        task_name="explore_codebase",
        trigger="subagent",
        allow_write=False,
        execution_mode="readonly",
        workspace=ws,
    )
    prompt = f"探索目录：{rel_root}\n探索任务：{cleaned_task}"
    result = explorer.invoke(
        {"messages": [HumanMessage(content=prompt)]},
        config={"recursion_limit": MAX_SUBAGENT_RECURSION},
        context=ctx,
    )
    text = redact_sensitive_text(_extract_final_text(result))
    if len(text) > MAX_SUBAGENT_RESULT_CHARS:
        return text[:MAX_SUBAGENT_RESULT_CHARS] + "\n…[子代理摘要已截断]"
    return text


SUBAGENT_TOOLS = [explore_codebase]

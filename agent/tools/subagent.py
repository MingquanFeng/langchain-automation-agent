"""只读代码探索子代理工具（P1 长程任务上下文隔离）。

允许主 Agent 派发轻量子任务在独立上下文中完成跨文件定位、大纲分析或 Git 排查，
仅返回简洁的 `文件路径:行号` 与结论摘要，不污染主会话上下文。
"""

from __future__ import annotations

from langchain.agents import create_agent
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool
from langgraph.errors import GraphRecursionError

from ..config import build_fast_model
from ..context import (
    AgentContext,
    RunBudgetExceededError,
    TaskCancelledError,
    check_current_cancelled,
    get_current_context,
)
from ..redaction import redact_sensitive_text
from . import files as files_mod
from .code_nav import (
    CODE_NAV_TOOLS,
    _run_git,
    code_outline,
    git_diff,
    git_status,
    review_copy_changes,
)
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
MAX_REVIEW_RECURSION = 8

_READONLY_EXPLORE_TOOLS = [
    list_files,
    directory_tree,
    search_files,
    search_text,
    read_file,
    file_info,
    *CODE_NAV_TOOLS,
]
_READONLY_REVIEW_TOOLS = [
    read_file,
    code_outline,
    git_status,
    git_diff,
    review_copy_changes,
]

_EXPLORE_SYSTEM_PROMPT = """你是一个只读代码库探索子代理。你的职责是快速定位代码、分析结构与排查只读 Git 状态。

严格遵守以下规则：
1. 你只有只读工具，禁止尝试修改任何文件或执行写操作。
2. 优先使用 `inspect_project_entries` 识别项目入口、多子项目工作目录与测试方式，用 `trace_call_path` 从页面文案或端点反查调用链（区分已证实调用与待验证动态引用），用 `analyze_feature_impact` 形成拟改文件、需核对调用方、测试、受保护路径与关键行为约束，再结合 `code_outline`、`batch_search_text`、`list_files` 按行号精准调用 `read_file`。
3. 最终回复必须简洁结构化：列出关键 `文件路径:行号`、符号名与核心结论，不要粘贴大段源码。"""


_REVIEW_SYSTEM_PROMPT = """你是一个独立只读代码审查子代理（Reviewer）。你的职责是在隔离副本交付前做风险排查。

严格遵守以下规则：
1. 你只有只读工具，禁止尝试修改任何文件或执行写操作。
2. 优先用 `git_diff`、`git_status`、`review_copy_changes` 与 `read_file` 核对当前变更，对照计划候选文件与验收项重点检查：
   - 是否存在计划范围外的越界修改；
   - 是否遗漏关键测试或有未验证逻辑；
   - 是否存在调试残留（print/console.log/pdb/debugger）、硬编码凭据或未处理的异常边界。
3. 最终回复仅输出简洁结构化审查意见（`结论`、`越界风险`、`测试与遗漏`、`具体建议`），你只给风险提示，不代替运行时权限与验收闸门。"""


def _build_explorer_agent():
    return create_agent(
        model=build_fast_model(),
        tools=_READONLY_EXPLORE_TOOLS,
        system_prompt=_EXPLORE_SYSTEM_PROMPT,
        context_schema=AgentContext,
    )


def _build_reviewer_agent():
    return create_agent(
        model=build_fast_model(),
        tools=_READONLY_REVIEW_TOOLS,
        system_prompt=_REVIEW_SYSTEM_PROMPT,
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
    try:
        result = explorer.invoke(
            {"messages": [HumanMessage(content=prompt)]},
            config={"recursion_limit": MAX_SUBAGENT_RECURSION},
            context=ctx,
        )
    except GraphRecursionError:
        return (
            f"只读探索达到步数预算上限（{MAX_SUBAGENT_RECURSION} 步），未能完整遍历 `{rel_root}`。"
            "请缩小 path 目录范围或将探索任务拆分为更具体的问题。"
        )
    except RunBudgetExceededError as exc:
        return f"只读探索超出运行预算，已停止：{exc}"
    except TaskCancelledError:
        return "只读探索已取消，未继续扫描工作区。"
    except PermissionError as exc:
        return f"只读探索因权限受限未完成：{exc}"
    text = redact_sensitive_text(_extract_final_text(result))
    if len(text) > MAX_SUBAGENT_RESULT_CHARS:
        return text[:MAX_SUBAGENT_RESULT_CHARS] + "\n…[子代理摘要已截断]"
    return text


@tool(parse_docstring=True)
def review_changes(
    focus: str = "",
    runtime: ToolRuntime[AgentContext, dict] = None,
) -> str:
    """派发独立只读审查子代理检查当前工作区/隔离副本的代码变更范围、测试覆盖与潜在风险。

    Args:
        focus: 可选重点审查方向（如“检查权限边界与测试覆盖”）。

    Returns:
        结构化审查结论摘要（仅作风险提示，不替代运行时权限与核验闸门）。
    """
    check_current_cancelled()
    parent_ctx = getattr(runtime, "context", None) if runtime is not None else None
    if not isinstance(parent_ctx, AgentContext):
        parent_ctx = get_current_context()

    ws = files_mod.workspace_root()
    has_isolated_copy = isinstance(parent_ctx, AgentContext) and getattr(parent_ctx, "isolated_copy", None) is not None
    git_code, git_stat = _run_git(["status", "--short"])
    if not has_isolated_copy and (git_code is None or git_code != 0):
        return "结论：当前工作区不是 Git 仓库且未启用隔离开发副本，无代码变更 diff 可供审查（无需重试）。"
    if not has_isolated_copy and not (git_stat or "").strip():
        return "结论：当前 Git 工作区无未提交变更，无需额外代码审查。"

    scope_lines: list[str] = []
    if (git_stat or "").strip():
        scope_lines.append("当前 Git 变更摘要：\n" + "\n".join(git_stat.splitlines()[:40]))
    if isinstance(parent_ctx, AgentContext):
        todos = parent_ctx.plan_state.snapshot().get("todos") or []
        candidate_files: list[str] = []
        acceptance_ids: list[str] = []
        for todo in todos:
            if isinstance(todo, dict):
                candidate_files.extend(str(f) for f in (todo.get("candidate_files") or []) if f)
                acceptance_ids.extend(str(a) for a in (todo.get("acceptance_ids") or []) if a)
        if candidate_files:
            scope_lines.append("计划候选文件：" + "、".join(dict.fromkeys(candidate_files)))
        if acceptance_ids:
            scope_lines.append("关联验收项：" + "、".join(dict.fromkeys(acceptance_ids)))

    reviewer = _build_reviewer_agent()
    ctx = AgentContext(
        task_name="review_changes",
        trigger="subagent",
        allow_write=False,
        execution_mode="readonly",
        workspace=ws,
    )
    prompt = "请审查当前工作区/隔离副本的全部代码变更。"
    if scope_lines:
        prompt += "\n" + "\n".join(scope_lines)
    if str(focus or "").strip():
        prompt += f"\n重点关注：{str(focus).strip()[:500]}"

    try:
        result = reviewer.invoke(
            {"messages": [HumanMessage(content=prompt)]},
            config={"recursion_limit": MAX_REVIEW_RECURSION},
            context=ctx,
        )
    except GraphRecursionError:
        return f"只读审查达到步数预算上限（{MAX_REVIEW_RECURSION} 步），已根据既有变更摘要停止；请勿重试。"
    except RunBudgetExceededError as exc:
        return f"只读审查超出运行预算，已停止：{exc}"
    except TaskCancelledError:
        return "只读审查已取消。"
    except PermissionError as exc:
        return f"只读审查因权限受限未完成：{exc}"

    text = redact_sensitive_text(_extract_final_text(result))
    if len(text) > MAX_SUBAGENT_RESULT_CHARS:
        text = text[:MAX_SUBAGENT_RESULT_CHARS] + "\n…[审查摘要已截断]"
    if isinstance(parent_ctx, AgentContext):
        parent_ctx.last_code_review = text
    return text


SUBAGENT_TOOLS = [explore_codebase, review_changes]

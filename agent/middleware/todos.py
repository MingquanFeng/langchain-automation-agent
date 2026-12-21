"""为 LangChain 执行清单中间件补齐桌面事件。"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from langchain.agents.middleware import TodoListMiddleware
from langchain.agents.middleware.todo import WRITE_TODOS_SYSTEM_PROMPT, WRITE_TODOS_TOOL_DESCRIPTION
from langchain.tools import InjectedToolCallId
from langchain_core.messages import ToolMessage
from langchain_core.tools import tool
from langgraph.config import get_stream_writer
from langgraph.types import Command
from typing_extensions import NotRequired, TypedDict

from ..context import AgentContext


class AcceptanceCriterion(TypedDict):
    """单条可复核的业务行为，必验标记由计划明确给出。"""

    id: str
    precondition: str
    action: str
    expected: str
    required: bool


class PlannedCommand(TypedDict):
    """计划中待审批的检查命令；声明不触发执行，timeout_seconds 可用于声明大型套件放宽超时。"""

    argv: list[str]
    cwd: str
    timeout_seconds: NotRequired[int]


class ExecutionTodo(TypedDict):
    """单次运行的有序步骤；仍存入 LangChain 原有的 `todos` 状态。"""

    id: str
    content: str
    status: Literal["pending", "in_progress", "completed", "failed", "skipped"]
    depends_on: NotRequired[list[str]]
    expected_result: NotRequired[str]
    actual_result: NotRequired[str]
    reason: NotRequired[str]
    acceptance_items: NotRequired[list[AcceptanceCriterion]]
    candidate_files: NotRequired[list[str]]
    required_commands: NotRequired[list[PlannedCommand]]
    launch_target: NotRequired[str]
    acceptance_ids: NotRequired[list[str]]


_PLAN_GUIDANCE = """
每个步骤必须有稳定且唯一的 id；更新清单时保留原 id 和步骤顺序。
获批后仅更新步骤进度时，原样保留 content、depends_on、candidate_files、
required_commands、launch_target、acceptance_ids、acceptance_items 和 expected_result；
不要给已完成步骤补填候选文件或改写其静态字段，否则范围版本变化会使当前授权失效。
depends_on 只能引用清单中排在当前步骤之前的 id。
开始时写 expected_result，完成后写 actual_result；失败或跳过时写 reason，
不要把失败步骤标成 completed。简单问答直接回答，不创建清单。
开发任务的行为验收步骤须填写 acceptance_items，每项给稳定 id、前置数据
precondition、操作 action、预期 expected、必验标记 required。
例如历史筛选分别核对只看失败、继续加载不重不漏、恢复全部、工作区隔离，
不能把这四种行为合并成一句笼统的“功能正常”。
开发计划为各步骤填写 depends_on、candidate_files、required_commands（argv 与 cwd）、
launch_target 和 acceptance_ids；无关字段用空列表或空字符串。所需命令只是计划，
必须另行审批执行。缺少会改变功能行为的条件时先询问，不要臆造验收预期。
"""


def _invalid_todo_reason(todos: list[ExecutionTodo]) -> str | None:
    """拒绝会让依赖与失败原因失真的清单，避免覆盖已有状态。"""
    seen: dict[str, str] = {}
    all_criteria: set[str] = set()
    for todo in todos:
        items = todo.get("acceptance_items", [])
        if isinstance(items, list):
            all_criteria.update(item["id"] for item in items
                                if isinstance(item, dict) and isinstance(item.get("id"), str))
    for todo in todos:
        if not isinstance(todo, dict):
            return "每个步骤必须是对象。"
        todo_id = todo.get("id")
        if not isinstance(todo_id, str):
            return "每个步骤必须有非空且唯一的 id。"
        todo_id = todo_id.strip()
        if not todo_id or todo_id in seen:
            return "每个步骤必须有非空且唯一的 id。"
        if not isinstance(todo.get("content"), str) or not todo["content"].strip():
            return f"步骤 {todo_id} 的 content 必须是非空文本。"
        status = todo.get("status")
        if status not in {"pending", "in_progress", "completed", "failed", "skipped"}:
            return f"步骤 {todo_id} 的 status 无效。"
        for dependency in todo.get("depends_on", []):
            if dependency not in seen:
                return f"步骤 {todo_id} 的依赖 {dependency} 必须是更早的步骤。"
            if status in {"in_progress", "completed"} and seen[dependency] != "completed":
                return (
                    f"步骤 {todo_id} 依赖 {dependency}，前置步骤未完成前不能标为 {status}（当前为 {seen[dependency]}）。"
                    "若前置步骤已 failed/skipped，请将后续步骤标为 skipped（填写 reason）或直接输出最终回复。"
                )
        for field in ("candidate_files", "acceptance_ids"):
            values = todo.get(field, [])
            if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
                return f"步骤 {todo_id} 的 {field} 必须是非空字符串列表。"
            if len(values) != len(set(values)):
                return f"步骤 {todo_id} 的 {field} 不得重复。"
        for acceptance_id in todo.get("acceptance_ids", []):
            if acceptance_id not in all_criteria:
                return f"步骤 {todo_id} 引用了不存在的验收项 {acceptance_id}。"
        for file_path in todo.get("candidate_files", []):
            from pathlib import PurePosixPath
            path = PurePosixPath(file_path)
            if path.is_absolute() or ".." in path.parts or file_path in {".", ""}:
                return f"步骤 {todo_id} 的候选文件必须位于工作区内。"
        commands = todo.get("required_commands", [])
        if not isinstance(commands, list):
            return f"步骤 {todo_id} 的 required_commands 必须是列表。"
        for command in commands:
            if (not isinstance(command, dict) or not isinstance(command.get("argv"), list)
                or not command["argv"] or any(not isinstance(arg, str) or not arg for arg in command["argv"])
                or not isinstance(command.get("cwd"), str) or not command["cwd"].strip()):
                return f"步骤 {todo_id} 的检查命令须包含 argv 和 cwd。"
            if "timeout_seconds" in command and command["timeout_seconds"] is not None:
                ts = command["timeout_seconds"]
                if not isinstance(ts, int) or isinstance(ts, bool) or not 1 <= ts <= 1800:
                    return f"步骤 {todo_id} 的检查命令 timeout_seconds 必须是 1-1800 之间的整数。"
        if not isinstance(todo.get("launch_target", ""), str):
            return f"步骤 {todo_id} 的启动目标必须是文本。"
        if status in {"failed", "skipped"} and not todo.get("reason", "").strip():
            return f"步骤 {todo_id} 失败或跳过时必须填写 reason。"
        criteria = todo.get("acceptance_items", [])
        if not isinstance(criteria, list):
            return f"步骤 {todo_id} 的验收项必须是列表。"
        criterion_ids: set[str] = set()
        for criterion in criteria:
            if not isinstance(criterion, dict):
                return f"步骤 {todo_id} 的验收项格式无效。"
            criterion_id = criterion.get("id", "")
            if not isinstance(criterion_id, str):
                return f"步骤 {todo_id} 的验收项 id 必须是文本。"
            criterion_id = criterion_id.strip()
            if not criterion_id or criterion_id in criterion_ids:
                return f"步骤 {todo_id} 的验收项必须有非空且唯一的 id。"
            if not all(isinstance(criterion.get(field), str) and criterion[field].strip()
                       for field in ("precondition", "action", "expected")):
                return f"验收项 {criterion_id} 缺少前置数据、操作或预期。"
            if not isinstance(criterion.get("required"), bool):
                return f"验收项 {criterion_id} 的 required 必须为布尔值。"
            criterion_ids.add(criterion_id)
        seen[todo_id] = status
    return None


class ObservableTodoListMiddleware(TodoListMiddleware):
    """把内置中间件生成的 `write_todos` 错误回执转成桌面事件。

    LangChain 在 `after_model` 中拦截并发 `write_todos` 调用，直接向状态
    写入错误 ToolMessage。此路径不会进入 `wrap_tool_call`，所以事件桥接
    看不到错误。桌面执行清单需要 custom 流事件才能显示失败原因。
    """

    def __init__(self) -> None:
        """保留框架提示注入与并发保护，仅扩展原 `write_todos` 的字段。"""
        super().__init__(
            system_prompt=WRITE_TODOS_SYSTEM_PROMPT + _PLAN_GUIDANCE,
            tool_description=WRITE_TODOS_TOOL_DESCRIPTION + _PLAN_GUIDANCE,
        )

        @tool(description=self.tool_description)
        def write_todos(
            todos: list[ExecutionTodo], tool_call_id: Annotated[str, InjectedToolCallId]
        ) -> Command[Any] | ToolMessage:
            """按输入顺序替换当前运行清单；错误时不写入状态。"""
            reason = _invalid_todo_reason(todos)
            if reason:
                return ToolMessage(content=reason, tool_call_id=tool_call_id, status="error")
            return Command(update={
                "todos": todos,
                "messages": [ToolMessage(f"Updated todo list to {todos}", tool_call_id=tool_call_id)],
            })

        self.tools = [write_todos]

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        """为 write_todos 同步版本化计划状态，并拦截覆盖用户跳过/终止的更新。"""
        tool_call = getattr(request, "tool_call", None) or {}
        if tool_call.get("name") != "write_todos":
            return handler(request)

        args = tool_call.get("args") or {}
        todos = args.get("todos")
        call_id = str(tool_call.get("id") or "")
        runtime = getattr(request, "runtime", None)
        ctx = getattr(runtime, "context", None) if runtime is not None else None
        if not isinstance(ctx, AgentContext) or not isinstance(todos, list):
            return handler(request)

        # 先跑工具自身的静态校验（唯一 id、依赖顺序、reason）；无效时不推进版本号。
        reason = _invalid_todo_reason(todos)
        if reason:
            ctx.consecutive_write_todos_failures += 1
            if ctx.consecutive_write_todos_failures >= 3:
                msg = f"{reason}\nwrite_todos 已连续失败 {ctx.consecutive_write_todos_failures} 次，请立即停止调用 write_todos，直接向用户汇报当前已获得的真实结果。"
                self._emit_writer({"type": "tool.error", "name": "write_todos", "call_id": call_id, "message": msg})
                return ToolMessage(content=msg, tool_call_id=call_id, status="error")
            return handler(request)

        version, conflict = ctx.plan_state.apply_model_todos(todos)
        if conflict:
            ctx.consecutive_write_todos_failures += 1
            if ctx.consecutive_write_todos_failures >= 3:
                conflict = f"{conflict}\nwrite_todos 已连续失败 {ctx.consecutive_write_todos_failures} 次，请立即停止调用 write_todos，直接向用户汇报当前已获得的真实结果。"
            self._emit_writer({"type": "tool.error", "name": "write_todos", "call_id": call_id, "message": conflict})
            return ToolMessage(content=conflict, tool_call_id=call_id, status="error")

        ctx.consecutive_write_todos_failures = 0
        result = handler(request)
        snap = ctx.plan_state.snapshot()
        summary = f"Agent 更新计划至 v{version}"
        ctx.persist_plan_version(actor="model", action="write_todos", summary=summary)
        self._emit_writer({
            "type": "plan.updated",
            "plan_version": version,
            "scope_version": snap["scope_version"],
            "permission_preview": ctx.plan_permission_preview(),
            "todos": snap["todos"],
            "actor": "model",
            "action": "write_todos",
            "summary": summary,
            "delivery_blocked": snap["delivery_blocked"],
            "delivery_block_reason": snap["delivery_block_reason"],
            "skipped_required_steps": snap["skipped_required_steps"],
        })
        return result

    @staticmethod
    def _emit_writer(payload: dict[str, Any]) -> None:
        try:
            writer = get_stream_writer()
        except RuntimeError:
            return
        writer(payload)

    def after_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """保留内置校验，并转发它生成的错误 ToolMessage。"""
        update = super().after_model(state, runtime)
        self._emit_errors(update)
        return update

    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        """异步图执行同样需要转发并发调用错误。"""
        update = super().after_model(state, runtime)
        self._emit_errors(update)
        return update

    @staticmethod
    def _emit_errors(update: dict[str, Any] | None) -> None:
        """将内置校验生成的清单错误映射为客户端 `tool.error` 事件。"""
        if not update:
            return

        for message in update.get("messages", []):
            if not isinstance(message, ToolMessage) or message.status != "error":
                continue

            try:
                writer = get_stream_writer()
            except RuntimeError:
                # 图外直接调用中间件时没有事件流，不影响原有工具校验。
                return

            writer({
                "type": "tool.error",
                "name": "write_todos",
                "call_id": message.tool_call_id,
                "message": str(message.content),
            })

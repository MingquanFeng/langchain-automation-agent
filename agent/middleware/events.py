"""
事件桥接中间件：把工具执行过程发成 `custom` 流事件。

对应课件：
- 08 章 5.3（courseware/langChain/尚硅谷-08-中间件.pdf）：wrap-style 钩子。
- 课件未覆盖事件流，本模块按桌面 Agent 的需要自行设计。

背景：
`runtime/events.py` 的归一化层能把 `agent.stream()` 的 `(模式名, 载荷)` 二元组
变成客户端能消费的事件，但工具执行过程**不在** `messages` 流里 ——
那里面只有模型的输出和工具结果，没有「工具什么时候开始、跑了多久、成功还是失败」。

这个中间件补上这块：用 `wrap_tool_call` 钩子包住工具执行，
在执行前后各发一条 `custom` 事件。

发出的事件（字段与 `runtime/events.py` 的事件类一一对应）：

| 事件 | 时机 | 字段 |
|---|---|---|
| `tool.start` | 调用工具前 | `name` / `call_id` / `args` |
| `tool.end` | 调用成功返回后 | `name` / `call_id` / `ok` / `duration_ms` / `result_preview` |
| `tool.error` | 调用抛异常时 | `name` / `call_id` / `message` |

**17 个工具函数一行都不用改** —— 事件全部从中间件这一层发出去。

注意：
1. `get_stream_writer()` 只能在图的执行上下文里调用，
   在外面（比如单测直接调工具）会抛 `RuntimeError`。
   所以取 writer 的地方必须 try/except 兜底，拿不到就静默跳过 ——
   不能因为发不出去一个事件就把整个调用搞崩。
2. `run_id` 由归一化层统一盖上，中间件不用管。
3. 只读闸门拦下写工具时，工具**根本没执行**，
   所以不会有 tool.start / tool.end —— 这是对的，没跑的工具不该有执行事件。
4. **它装配在中间件栈的最外层**（见 `agent/graph.py`）——
   wrap-style 钩子是洋葱结构，第一个定义的最外层。
   放最外层才能包住整个「工具调用 + 只读工具重试」过程：
   一次工具调用只发一对事件，失败也只有一条 tool.error，
   而 duration_ms 是用户真正等待的时间（只读工具含重试）。

   代价是**看不到每次重试的细节** —— 那是有意的：
   客户端要的是「这次调用失败了，等了 3 秒」，不是「失败了三次」。
"""

from __future__ import annotations

from contextlib import nullcontext
import json
import logging
import os

# time：算工具执行的耗时。
import time
import re
from pathlib import Path

# Any：typing 的任意类型标注。
from typing import Any

logger = logging.getLogger(__name__)

# AgentMiddleware：所有自定义中间件的基类。
# ToolCallRequest：工具调用的请求对象。
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from ..tools.risk import decide_tool_permission
from ..tools.edits import (
    discard_approval_preview,
    prepare_approval_preview,
)
from ..context import (
    TaskCancelledError,
    TaskPausedError,
    check_cancelled,
    check_paused,
    resolve_runtime_store,
    run_context_scope,
)
from ..redaction import redact_sensitive_text, redact_value
from ..workspace import workspace_scope
from ..change_tracking import AUDIT_LOCK, capture_text, record_tool_changes, reconcile_copy, snapshot_copy
from ..verification import (
    compute_code_and_config_digest,
    extract_failed_test_ids,
    extract_failure_behavior,
    is_tracked_code_or_config,
    match_command_to_acceptance_ids,
    resolve_affected_acceptance_ids,
)

# 这些工具可直接或间接改变副本。命令也必须纳入扫描，才能发现脚本额外写入。
_P4_AUDITED_TOOLS = {
    "edit_file", "edit_files", "restore_file_backup", "write_file", "write_docx",
    "write_xlsx", "append_file",
    "save_json", "generate_chart", "create_directory", "copy_file", "move_file",
    "delete_file", "copy_directory", "move_directory", "delete_directory",
    "run_command", "install_python_dependency", "git_stage", "git_commit", "git_branch",
}


# ============================================================
# 1. 常量
# ============================================================

# RESULT_PREVIEW_LIMIT：tool.end 里结果预览的最大字符数。
#
# 为什么要截断：
# 工具结果可能很大（读一个几百行的文件），
# 完整塞进事件里会撑爆客户端的界面与网络。
# 客户端要完整结果的话，让它自己去查文件。
RESULT_PREVIEW_LIMIT = 500
_REPAIR_EXTENSIONS = frozenset({".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".c", ".h", ".cc", ".cpp", ".rs", ".go", ".java", ".kt", ".swift", ".rb", ".php", ".cs", ".vue", ".svelte", ".html", ".css", ".scss", ".sass", ".less"})


def _extract_edited_code_paths(name: str, args: dict[str, Any]) -> list[str]:
    candidates: list[str] = []
    if name in {"edit_file", "write_file"}:
        p = args.get("path")
        if isinstance(p, str) and p.strip():
            candidates.append(p.strip())
    elif name == "edit_files":
        raw_edits = args.get("edits")
        if isinstance(raw_edits, list):
            for item in raw_edits:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    candidates.append(item["path"].strip())
    return [p for p in candidates if any(p.lower().endswith(ext) for ext in _REPAIR_EXTENSIONS)]
_REPAIR_BLOCKED_PARTS = frozenset({".github", ".gitlab", "alembic", "deploy", "deployment", "infra", "migrations", "migration", "terraform"})
# 明确标记为故意失败的 QA 夹具没有可修复缺陷；防止模型把夹具改绿或绕改其他文件。
_INTENTIONAL_FAILURE_MARKERS = ("QA 固定失败：用于验证三轮上限", "intentional failure fixture for repair limit")


def _repair_payload(session: object | None) -> dict[str, str | None]:
    """将已关闭的修复会话附到工具事件，供工作台立即展示终态。"""
    status = getattr(session, "terminal_status", "") if session is not None else ""
    return {
        "repair_status": status or None,
        "repair_message": getattr(session, "terminal_message", "") or None,
    }


def _close_repair(session: object | None, status: str, message: str) -> None:
    """兼容最小上下文替身；生产 RepairSession 会保留第一个终态。"""
    if session is not None and hasattr(session, "close"):
        session.close(status, message)


def _repair_error(ctx: object, name: str, args: dict[str, Any]) -> str:
    session = getattr(ctx, "repair_session", None)
    if session is None:
        return ""
    if session.terminal_status:
        # 修复已经结束时，模型仍可把运行内 Todo 标记完成；它没有文件副作用。
        if name == "write_todos":
            return ""
        return session.terminal_message or "当前受控修复已结束，不能继续调用工具。"
    if name in {"edit_file", "edit_files"}:
        output = session.output_summary.casefold()
        # 此规则依据失败命令的原始输出，在生成审批请求前拦截所有编辑目标。
        if any(marker.casefold() in output for marker in _INTENTIONAL_FAILURE_MARKERS):
            return "原检查输出标记为故意失败的 QA 夹具，禁止编辑任何文件来消除该失败。"
        edits = args.get("edits") if name == "edit_files" else None
        if name == "edit_files" and (not isinstance(edits, list) or any(not isinstance(edit, dict) for edit in edits)):
            return "整组编辑必须提供修改列表。"
        paths = [args.get("path")] if name == "edit_file" else [edit.get("path") for edit in edits]
        if session.attempts >= 3:
            return "修复验证已达到 3 次上限，不能再编辑。"
        if session.edit_pending:
            return "修复模式正在等待上一处编辑的批准或完成。"
        if session.edited_since_check:
            return "修复模式每次只允许一次编辑；请先复跑原检查。"
        if not paths or any(not isinstance(path, str) for path in paths):
            return "修复模式只允许修改源码、样式或测试文件。"
        for path in paths:
            relative = Path(path)
            if relative.suffix.lower() not in _REPAIR_EXTENSIONS or any(part.lower() in _REPAIR_BLOCKED_PARTS for part in relative.parts):
                return "修复模式只允许修改源码、样式或测试文件，不能修改配置、依赖、迁移或部署文件。"
        return ""
    if name == "run_command":
        if session.attempts >= 3:
            return "修复验证已达到 3 次上限，不能再运行检查。"
        if not session.edited_since_check:
            return "修复模式必须先完成一次已批准的编辑，才能复跑检查。"
        if args.get("argv") != session.argv or args.get("cwd", ".") != session.cwd or args.get("timeout_seconds", 60) != session.timeout_seconds:
            return "修复模式只能复跑来源失败检查的原始命令。"
        return ""
    risk = decide_tool_permission(name, allow_write=False)
    if risk != "allow":
        return "修复模式不允许此工具；只允许读取、编辑源码/测试文件和复跑原检查。"
    return ""


def _is_non_verification_argv(argv: Any) -> bool:
    """在 command_result 缺失 category（文本兜底路径）时，仍识别复现脚本与依赖安装命令。"""
    if not isinstance(argv, list) or not argv:
        return False
    parts = [str(x).replace("\\", "/") for x in argv]
    if any(p.removeprefix("./").startswith(".axu-repro/") or "/.axu-repro/" in p for p in parts):
        return True
    head = Path(parts[0]).name.lower() if parts else ""
    if head in {"npm", "pnpm"} and len(parts) >= 2 and parts[1] in {"ci", "install"}:
        return True
    if head == "uv" and len(parts) >= 2 and (parts[1] in {"venv", "sync"} or parts[1:3] == ["pip", "install"]):
        return True
    if head.startswith("python") and ("venv" in parts[1:4] or parts[1:4] == ["-m", "pip", "install"] or parts[1:5] == ["-I", "-m", "pip", "install"]):
        return True
    return False


def _command_result(ctx: object, call_id: str, result: Any) -> dict[str, Any] | None:
    """读取命令工具写入的终态；兼容中间件重试包装后丢失上下文的旧路径。"""
    detail = getattr(ctx, "command_check_details", {}).pop(call_id, None)
    recorded = getattr(ctx, "command_results", {}).pop(call_id, None)
    if detail is not None:
        return detail
    if recorded is not None:
        return recorded
    content = _preview(result)
    match = re.match(r"命令(完成|失败|超时)（退出码 ([-\d]+|None)）", content)
    if match is None:
        return None
    status = {"完成": "succeeded", "失败": "failed", "超时": "timed_out"}[match.group(1)]
    return {"status": status, "exit_code": None if match.group(2) == "None" else int(match.group(2))}


# ============================================================
# 2. 辅助函数
# ============================================================

_TOOL_SCHEMA_CACHE: dict[str, Any] | None = None


def _get_tool_schema_info(name: str, request: Any = None) -> tuple[list[tuple[str, str, str]], dict[str, Any]]:
    """提取工具必填字段及最小示例参数，供空参/校验失败时生成自愈提示。"""
    global _TOOL_SCHEMA_CACHE
    tool = getattr(request, "tool", None)
    if tool is None and name:
        if _TOOL_SCHEMA_CACHE is None:
            try:
                from ..tools import ALL_TOOLS
                _TOOL_SCHEMA_CACHE = {t.name: t for t in ALL_TOOLS}
            except Exception:
                _TOOL_SCHEMA_CACHE = {}
        tool = _TOOL_SCHEMA_CACHE.get(name)
    schema = getattr(tool, "args_schema", None)
    model_fields = getattr(schema, "model_fields", None) if schema is not None else None
    if not isinstance(model_fields, dict):
        return [], {}
    required: list[tuple[str, str, str]] = []
    example: dict[str, Any] = {}
    for fname, finfo in model_fields.items():
        if not (hasattr(finfo, "is_required") and finfo.is_required()):
            continue
        ann = getattr(finfo, "annotation", Any)
        type_name = getattr(ann, "__name__", None) or str(ann).replace("typing.", "")
        desc = (getattr(finfo, "description", None) or "").strip()
        required.append((fname, type_name, desc))
        if ann is int:
            example[fname] = 1
        elif ann is bool:
            example[fname] = True
        elif "list" in type_name.lower():
            example[fname] = []
        else:
            example[fname] = f"<{fname}>"
    return required, example


def _is_schema_validation_error(args: dict[str, Any], raw_error: str) -> bool:
    """判断错误是否源于空参数或工具入参 Schema 校验失败。"""
    text = (raw_error or "").casefold()
    if "error invoking tool" in text and (
        "field required" in text or "validation error" in text or "input should be" in text
    ):
        return True
    if not args and ("field required" in text or "validation error" in text):
        return True
    return False


def _format_missing_args_guidance(name: str, args: dict[str, Any], raw_error: str, request: Any = None) -> str:
    """将英文 Pydantic 校验报错改写为带必填字段与 JSON 示例的中文自愈引导。"""
    import json

    required, example = _get_tool_schema_info(name, request)
    lines = [f"工具 `{name}` 参数校验失败（传入参数为空 `{{}}` 或缺少必填字段），本次未执行。"]
    if required:
        fields_desc = "、".join(
            f"`{fname}` ({ftype})" + (f"：{desc[:40]}" if desc else "")
            for fname, ftype, desc in required[:6]
        )
        lines.append(f"必填参数：{fields_desc}。")
        if example:
            lines.append(f"最小示例：{json.dumps(example, ensure_ascii=False)}")
    elif raw_error:
        lines.append(f"校验详情：{' '.join(raw_error.split())[:220]}")
    lines.append("请补全上述必填参数后重试；若不需要该工具，请改用 `list_files`、`read_file` 或 `run_command` 等工具继续下一步。")
    return "\n".join(lines)


def _preview(result: Any) -> str:
    """从工具执行结果里取一段文本预览。

    参数：
        result：handler 返回的对象（ToolMessage 或 Command）。

    返回：
        最多 RESULT_PREVIEW_LIMIT 个字符的文本。
        拿不到文本时返回空字符串。
    """
    content = getattr(result, "content", None)
    if isinstance(content, str):
        return content[:RESULT_PREVIEW_LIMIT]
    if isinstance(content, list):
        text = "".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        )
        return text[:RESULT_PREVIEW_LIMIT]
    return ""


# ============================================================
# 3. 事件桥接中间件
# ============================================================

class EventBridgeMiddleware(AgentMiddleware):
    """用 `custom` 流模式把工具执行过程发成事件。

    为什么用 `wrap_tool_call` 而不是 `after_model`：
    `after_model` 只能看到「模型这一轮要调哪些工具」，
    看不到工具什么时候真正跑完、跑了多久、失败没有。
    `wrap_tool_call` 包住的是**实际执行**，所以时序和耗时都准。
    """

    def wrap_tool_call(self, request, handler):
        """按当前运行工作区（若已创建隔离副本则切换至副本并继承原规则）包住完整工具流程。"""
        runtime = getattr(request, "runtime", None)
        context = getattr(runtime, "context", None)
        isolated = getattr(context, "isolated_copy", None)
        with run_context_scope(context):
            if isolated is not None and getattr(isolated, "copy_root", None):
                with workspace_scope(isolated.copy_root, rules=getattr(isolated, "inherited_rules", None)):
                    return self._wrap_tool_call_in_workspace(request, handler)
            with workspace_scope(getattr(context, "workspace", None)):
                return self._wrap_tool_call_in_workspace(request, handler)

    def _wrap_tool_call_in_workspace(self, request, handler):
        """包住一次工具调用：策略限额 → 预览与审批 → 执行与事件发射 → 统一清理。

        失败有两种形态，两种都要处理：
        1. handler 直接抛异常：发 tool.error 后继续往外抛。
        2. handler 返回 status="error" 的 ToolMessage：发 tool.error 而不是 tool.end。
        """
        call = request.tool_call or {}
        name = str(call.get("name", ""))
        call_id = str(call.get("id", ""))
        args = call.get("args", {}) or {}

        runtime = getattr(request, "runtime", None)
        ctx = getattr(runtime, "context", None)
        check_cancelled(ctx)

        if ctx is not None:
            max_total = getattr(ctx, "max_consecutive_tool_failures", 5)
            max_same = getattr(ctx, "max_same_tool_failures", 3)
            max_schema = getattr(ctx, "max_consecutive_schema_errors", 8)
            if max_total > 0 and getattr(ctx, "consecutive_tool_failures", 0) >= max_total:
                ctx.force_final_answer = True
                msg = f"本轮工具已连续失败 {ctx.consecutive_tool_failures} 次，触发防死循环熔断；请停止调用工具并向用户说明当前阻塞点。"
                self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": msg})
                return ToolMessage(content=msg, name=name, tool_call_id=call_id, status="error")
            if max_schema > 0 and getattr(ctx, "consecutive_schema_errors", 0) >= max_schema:
                ctx.force_final_answer = True
                msg = f"本轮工具参数校验已连续失败 {ctx.consecutive_schema_errors} 次，触发防死循环熔断；请停止调用工具并向用户说明当前阻塞点。"
                self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": msg})
                return ToolMessage(content=msg, name=name, tool_call_id=call_id, status="error")
            if max_same > 0 and getattr(ctx, "last_failed_tool", "") == name and getattr(ctx, "same_tool_failures", 0) >= max_same:
                msg = f"工具 `{name}` 已连续失败 {ctx.same_tool_failures} 次，触发防死循环熔断；请换用其他方案或向用户说明阻塞原因。"
                self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": msg})
                return ToolMessage(content=msg, name=name, tool_call_id=call_id, status="error")
            sig_map = getattr(ctx, "succeeded_tool_signatures", None)
            if isinstance(sig_map, dict):
                tool_sig = f"{name}:{json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)}"
                prev_ok = sig_map.get(tool_sig, 0)
                if name in {"notify", "notify_summary"} and prev_ok >= 1:
                    ctx.loop_guard_hits = getattr(ctx, "loop_guard_hits", 0) + 1
                    if ctx.loop_guard_hits >= 2:
                        ctx.force_final_answer = True
                    msg = "通知已使用相同内容推送成功，请勿重复调用，请直接向用户汇总最终结果并结束任务。"
                    self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": msg})
                    return ToolMessage(content=msg, name=name, tool_call_id=call_id, status="error")
                if prev_ok >= 2:
                    ctx.loop_guard_hits = getattr(ctx, "loop_guard_hits", 0) + 1
                    if ctx.loop_guard_hits >= 2:
                        ctx.force_final_answer = True
                    msg = f"工具 `{name}` 已使用相同参数成功执行 {prev_ok} 次，触发防重复循环保护；请直接基于已有结果完成回答并结束任务，不要重复调用。"
                    self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": msg})
                    return ToolMessage(content=msg, name=name, tool_call_id=call_id, status="error")

        if blocked := self._check_single_attempt_quota(ctx, name, call_id):
            self._record_plan_receipt(ctx, name, ok=False, message=str(blocked.content))
            return blocked

        plan_state = getattr(ctx, "plan_state", None)
        plan_auth = getattr(ctx, "plan_authorization", None)
        scope_ver = plan_state.snapshot()["scope_version"] if plan_state is not None else 0
        decision = decide_tool_permission(
            name,
            allow_write=bool(getattr(ctx, "allow_write", False)),
            allow_external_read=bool(getattr(ctx, "allow_external_read", False)),
            execution_mode=getattr(ctx, "execution_mode", "standard"),
            has_active_plan=scope_ver > 0 or plan_auth is not None,
            has_plan_authorization=plan_auth is not None and not getattr(plan_auth, "revoked", False),
        )
        session, repair_blocked = self._check_repair_policy(ctx, name, args, call_id)
        if repair_blocked is not None:
            self._record_plan_receipt(ctx, name, ok=False, message=str(repair_blocked.content))
            return repair_blocked

        entered_pending = session is not None and name in {"edit_file", "edit_files"}
        if decision != "allow":
            write_blocked = getattr(ctx, "write_blocked_reason", "") if ctx is not None else ""
            if write_blocked:
                msg = f"{write_blocked} 后续写入或命令执行已禁止。"
                self._record_plan_receipt(ctx, name, ok=False, message=msg)
                self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": msg})
                return ToolMessage(content=msg, name=name, tool_call_id=call_id, status="error")

        # P5.3：按问题累计 3 轮上限；第 4 轮自动写入前强制拦截并暂停。
        if ctx is not None and name in {"edit_file", "edit_files", "write_file", "append_file", "restore_file_backup"}:
            dev_task_id = getattr(ctx, "dev_task_id", "") or ""
            store = getattr(ctx, "runtime_store", None)
            if dev_task_id and store is not None and hasattr(store, "begin_task_issue_fix"):
                edited_paths = _extract_edited_code_paths(name, args)
                todos_snap = ctx.plan_state.snapshot().get("todos", []) if hasattr(ctx, "plan_state") else []
                aff_acc, _ = resolve_affected_acceptance_ids(todos_snap, edited_paths)
                allowed_fix, block_msg, _ = store.begin_task_issue_fix(
                    dev_task_id, acceptance_ids=aff_acc or None,
                )
                if not allowed_fix:
                    ctx.write_blocked_reason = block_msg
                    ctx.pause_reason = block_msg
                    if getattr(ctx, "pause_event", None) is not None:
                        ctx.pause_event.set()
                    if plan_auth is not None and not getattr(plan_auth, "revoked", False):
                        plan_auth.revoke(block_msg)
                        if hasattr(store, "revoke_plan_authorization"):
                            store.revoke_plan_authorization(
                                plan_auth.authorization_id, status="revoked", reason=block_msg,
                            )
                    self._record_plan_receipt(ctx, name, ok=False, message=block_msg)
                    self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": block_msg})
                    return ToolMessage(content=block_msg, name=name, tool_call_id=call_id, status="error")

        try:
            event_args, preview_error = self._prepare_preview(ctx, name, call_id, args)
            if preview_error:
                self._record_plan_receipt(ctx, name, ok=False, message=preview_error)
                self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": preview_error})
                return ToolMessage(content=preview_error, name=name, tool_call_id=call_id, status="error")

            if decision != "allow":
                rejected = self._await_approval(ctx, decision, name, call_id, event_args, session, raw_args=args)
                if rejected is not None:
                    if name == "run_command":
                        self._record_command_acceptance_outcome(
                            ctx, call_id=call_id, args=args,
                            command_result={"status": "rejected", "exit_code": None, "output": str(rejected.content)},
                        )
                    self._record_plan_receipt(ctx, name, ok=False, message=str(rejected.content))
                    return rejected
                modified = getattr(ctx, "approval_modified_args", {}).pop(call_id, None)
                if isinstance(modified, dict) and modified:
                    updated_args = {**args, **modified}
                    request = request.override(tool_call={**call, "args": updated_args})
                    event_args = redact_value(updated_args)
                else:
                    updated_args = args
                if name in {"write_file", "edit_file", "delete_file"}:
                    auth_obj = getattr(ctx, "plan_authorization", None)
                    raw_target = updated_args.get("path") if isinstance(updated_args, dict) else None
                    if auth_obj is not None and not getattr(auth_obj, "revoked", False) and isinstance(raw_target, str) and raw_target.strip():
                        rel = raw_target.strip().replace("\\", "/")
                        if rel.startswith("./"):
                            rel = rel[2:]
                        if os.path.isabs(rel):
                            iso_root = getattr(getattr(ctx, "isolated_copy", None), "copy_root", None)
                            for base in (iso_root, getattr(ctx, "workspace", None)):
                                if base:
                                    try:
                                        rel = os.path.relpath(rel, base).replace("\\", "/")
                                        break
                                    except ValueError:
                                        pass
                        if rel and not rel.startswith("..") and not os.path.isabs(rel):
                            auth_obj.approved_extra_write_paths.add(rel)

            self._emit({"type": "tool.start", "name": name, "call_id": call_id, "args": event_args})
            started = time.perf_counter()
            try:
                # 计划授权可在本次工具审批等待期间创建隔离副本。外层工作区作用域
                # 是进入工具时的快照；执行前必须按最新上下文重新绑定，避免旧预览写回原目录。
                isolated_now = getattr(ctx, "isolated_copy", None)
                if isolated_now is not None and getattr(isolated_now, "copy_root", None):
                    with workspace_scope(isolated_now.copy_root, rules=getattr(isolated_now, "inherited_rules", None)):
                        auth = getattr(ctx, "plan_authorization", None)
                        store = resolve_runtime_store(ctx) if auth is not None else None
                        audit = name in _P4_AUDITED_TOOLS and auth is not None and store is not None
                        effective_allowed = (
                            set(auth.write_paths) | set(getattr(auth, "approved_extra_write_paths", ()))
                            if auth is not None else set()
                        )
                        with (AUDIT_LOCK if audit else nullcontext()):
                            if audit:
                                preflight = reconcile_copy(
                                    root=isolated_now.copy_root,
                                    baseline=isolated_now.copied_files,
                                    allowed_paths=effective_allowed,
                                    store=store, task_id=auth.task_id,
                                )
                                if preflight["unknown"]:
                                    raise ValueError(
                                        "副本存在未解释或未登记的变更，写入前核对失败："
                                        + "、".join(preflight["unknown"][:20])
                                    )
                            before = snapshot_copy(isolated_now.copy_root) if audit else {}
                            before_text = capture_text(isolated_now.copy_root, before) if audit else {}
                            try:
                                result = handler(request)
                            finally:
                                if audit:
                                    after = snapshot_copy(isolated_now.copy_root)
                                    todos = ctx.plan_state.snapshot()["todos"]
                                    record_tool_changes(
                                        root=isolated_now.copy_root, before=before, after=after,
                                        before_text=before_text, baseline=isolated_now.copied_files,
                                        allowed_paths=effective_allowed, todos=todos,
                                        store=store, task_id=auth.task_id,
                                        run_id=getattr(ctx, "run_id", "") or "",
                                        call_id=call_id, tool_name=name,
                                        approved_extra_paths=set(getattr(auth, "approved_extra_write_paths", ())),
                                    )
                                    ctx.change_audit = reconcile_copy(
                                        root=isolated_now.copy_root,
                                        baseline=isolated_now.copied_files,
                                        allowed_paths=effective_allowed,
                                        store=store, task_id=auth.task_id,
                                    )
                else:
                    result = handler(request)
            except Exception as exc:
                if name == "run_command":
                    cmd_status = "cancelled" if isinstance(exc, TaskCancelledError) else "failed"
                    self._record_command_acceptance_outcome(
                        ctx, call_id=call_id, args=args,
                        command_result={"status": cmd_status, "exit_code": None, "output": f"{type(exc).__name__}: {exc}"},
                    )
                if (
                    session is not None
                    and name in {"edit_file", "edit_files", "run_command"}
                    and getattr(ctx, "cancel_event", None) is not None
                    and ctx.cancel_event.is_set()
                ):
                    _close_repair(session, "cancelled", "修复已停止：用户取消了任务。")
                self._record_plan_receipt(ctx, name, ok=False, message=f"{type(exc).__name__}: {exc}")
                self._record_tool_failure(ctx, name)
                self._emit({
                    "type": "tool.error",
                    "name": name,
                    "call_id": call_id,
                    "message": redact_sensitive_text(f"{type(exc).__name__}: {exc}"),
                    **_repair_payload(session),
                })
                raise
        finally:
            discard_approval_preview(ctx, call_id)
            if entered_pending:
                session.edit_pending = False

        duration_ms = int((time.perf_counter() - started) * 1000)
        command_result = _command_result(ctx, call_id, result) if name == "run_command" else None
        self._finalize_repair_and_audit(ctx, session, name, call_id, command_result)

        backup_ids = getattr(ctx, "edit_backup_ids", {}).pop(call_id, None)
        if getattr(result, "status", None) == "error":
            raw_err = str(getattr(result, "content", ""))
            if _is_schema_validation_error(args, raw_err):
                guided_err = _format_missing_args_guidance(name, args, raw_err, request)
                result = (
                    result.model_copy(update={"content": guided_err})
                    if hasattr(result, "model_copy")
                    else ToolMessage(content=guided_err, name=name, tool_call_id=call_id, status="error")
                )
                self._record_plan_receipt(ctx, name, ok=False, message=guided_err)
                self._record_schema_error(ctx, name)
                err_msg = guided_err
            else:
                self._record_plan_receipt(ctx, name, ok=False, message=raw_err)
                self._record_tool_failure(ctx, name)
                err_msg = raw_err
            self._emit({
                "type": "tool.error",
                "name": name,
                "call_id": call_id,
                "message": redact_sensitive_text(err_msg),
                "duration_ms": duration_ms,
                "command_result": command_result,
                **_repair_payload(session),
            })
            return result

        cmd_status = command_result.get("status") if command_result is not None else None
        cmd_ok = command_result is None or cmd_status in {"succeeded", "passed"}
        self._reset_tool_failures(ctx)
        if ctx is not None and cmd_ok:
            sig_map = getattr(ctx, "succeeded_tool_signatures", None)
            if isinstance(sig_map, dict):
                tool_sig = f"{name}:{json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)}"
                sig_map[tool_sig] = sig_map.get(tool_sig, 0) + 1
        if ctx is not None:
            if name in {"edit_file", "edit_files", "write_file", "append_file", "restore_file_backup"}:
                code_paths = _extract_edited_code_paths(name, args)
                all_changed = code_paths or ([args.get("path")] if isinstance(args.get("path"), str) else [])
                if code_paths:
                    ctx.pending_verify_after_edit = True
                    ctx.verify_gate_reminded = False
                    for cp in code_paths:
                        if cp not in ctx.edited_code_files:
                            ctx.edited_code_files.append(cp)
                if all_changed:
                    self._invalidate_acceptance_after_change(ctx, [str(p) for p in all_changed if p])
            elif name == "run_command" and command_result is not None:
                from ..tools.commands import _NON_VERIFICATION_COMMAND_CATEGORIES

                cmd_category = str(command_result.get("category") or "")
                eff_argv = command_result.get("argv") or args.get("argv") or []
                is_non_verify = cmd_category in _NON_VERIFICATION_COMMAND_CATEGORIES or _is_non_verification_argv(eff_argv)
                self._record_command_acceptance_outcome(
                    ctx, call_id=call_id, args=args, command_result=command_result,
                )
                before_d = command_result.get("before_digest") or ""
                after_d = command_result.get("after_digest") or ""
                if before_d and after_d and before_d != after_d:
                    self._invalidate_acceptance_after_change(ctx, [])
                if not is_non_verify:
                    if cmd_status in {"succeeded", "passed"}:
                        if not (hasattr(ctx, "plan_state") and ctx.plan_state.blocking_acceptance_reasons(after_d)):
                            ctx.pending_verify_after_edit = False
                            ctx.verify_gate_reminded = False
                    else:
                        ctx.pending_verify_after_edit = True
        self._record_plan_receipt(ctx, name, ok=cmd_ok, args=args)
        self._emit({
            "type": "tool.end",
            "name": name,
            "call_id": call_id,
            "ok": True,
            "duration_ms": duration_ms,
            "result_preview": redact_sensitive_text(_preview(result)),
            "command_result": command_result,
            "backup_ids": backup_ids,
            **_repair_payload(session),
        })
        return result

    @staticmethod
    def _record_tool_failure(ctx: object | None, name: str) -> None:
        if ctx is None or not hasattr(ctx, "consecutive_tool_failures"):
            return
        ctx.consecutive_tool_failures += 1
        ctx.same_tool_failures = (ctx.same_tool_failures + 1) if getattr(ctx, "last_failed_tool", "") == name else 1
        ctx.last_failed_tool = name

    @staticmethod
    def _record_schema_error(ctx: object | None, name: str) -> None:
        """空参/Schema 校验失败仅计入单工具失败与独立校验上限，避免提前锁死其他有效工具。"""
        if ctx is None:
            return
        if hasattr(ctx, "consecutive_schema_errors"):
            ctx.consecutive_schema_errors += 1
        if hasattr(ctx, "same_tool_failures"):
            ctx.same_tool_failures = (ctx.same_tool_failures + 1) if getattr(ctx, "last_failed_tool", "") == name else 1
            ctx.last_failed_tool = name

    @staticmethod
    def _reset_tool_failures(ctx: object | None) -> None:
        if ctx is None or not hasattr(ctx, "consecutive_tool_failures"):
            return
        ctx.consecutive_tool_failures = 0
        ctx.same_tool_failures = 0
        ctx.last_failed_tool = ""
        if hasattr(ctx, "consecutive_schema_errors"):
            ctx.consecutive_schema_errors = 0

    def _check_single_attempt_quota(self, ctx: object | None, name: str, call_id: str) -> ToolMessage | None:
        """强制单次命令或单次依赖安装的原子调用上限。"""
        if getattr(ctx, "single_command", False):
            with ctx.command_attempt_lock:
                blocked = ctx.command_attempted
                if name == "run_command" and not blocked:
                    ctx.command_attempted = True
            if blocked:
                message = "本轮单次命令已尝试，禁止继续调用工具或更换解释器重试；请直接报告首次尝试结果。"
                self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": message})
                return ToolMessage(content=message, name=name, tool_call_id=call_id, status="error")
        if getattr(ctx, "single_install", False):
            with ctx.command_attempt_lock:
                attempted = ctx.command_attempted
                allowed = name == "install_python_dependency" or decide_tool_permission(name, allow_write=False) == "allow"
                if name == "install_python_dependency" and not attempted:
                    ctx.command_attempted = True
            if attempted or not allowed:
                message = "本轮仅允许一次 install_python_dependency；其他有副作用工具或后续工具调用未执行。"
                self._emit({"type": "tool.error", "name": name, "call_id": call_id, "message": message})
                return ToolMessage(content=message, name=name, tool_call_id=call_id, status="error")
        return None

    def _check_repair_policy(
        self, ctx: object | None, name: str, args: dict[str, Any], call_id: str,
    ) -> tuple[object | None, ToolMessage | None]:
        """加锁校验受控修复规则，并在通过后原子占住 edit_pending。"""
        session = getattr(ctx, "repair_session", None)
        session_lock = getattr(session, "_lock", None)
        with (session_lock if session_lock is not None else nullcontext()):
            repair_error = _repair_error(ctx, name, args)
            if not repair_error and session is not None and name in {"edit_file", "edit_files"}:
                session.edit_pending = True
        if not repair_error:
            return session, None
        deferred = (
            session is not None
            and not session.terminal_status
            and (
                name in {"edit_file", "edit_files"}
                and (session.edit_pending or session.edited_since_check)
                or name == "run_command"
                and session.edit_pending
                and not session.edited_since_check
            )
        )
        if session is not None and not deferred:
            _close_repair(session, "policy_blocked", f"修复已停止：{repair_error}")
        self._emit({
            "type": "tool.error", "name": name, "call_id": call_id,
            "message": repair_error, **_repair_payload(session),
        })
        return session, ToolMessage(content=repair_error, name=name, tool_call_id=call_id, status="error")

    @staticmethod
    def _prepare_preview(
        ctx: object | None, name: str, call_id: str, args: dict[str, Any],
    ) -> tuple[dict[str, Any], str | None]:
        """生成不落盘的审批预览参数。"""
        try:
            approval_preview = prepare_approval_preview(name, call_id, args, ctx)
        except Exception as exc:
            return {}, redact_sensitive_text(f"无法生成编辑预览：{type(exc).__name__}: {exc}")
        return approval_preview.args, approval_preview.error

    def _await_approval(
        self, ctx: object | None, decision: str, name: str, call_id: str,
        event_args: dict[str, Any], session: object | None,
        *, raw_args: dict[str, Any] | None = None,
    ) -> ToolMessage | None:
        """执行计划授权逐次核对或交互逐次审批等待，并在取消或拒绝时返回匹配的 ToolMessage。"""
        plan_auth = getattr(ctx, "plan_authorization", None)
        plan_mismatch_reason = ""
        if decision == "require_approval" and plan_auth is not None:
            plan_state = getattr(ctx, "plan_state", None)
            current_scope = plan_state.snapshot()["scope_version"] if plan_state is not None else 0
            from ..tools.files import SANDBOX
            from ..workspace import current_workspace

            isolated = getattr(ctx, "isolated_copy", None)
            auth_ws = (
                getattr(ctx, "workspace", None)
                or (getattr(isolated, "source_workspace", None) if isolated is not None else None)
                or current_workspace(SANDBOX)
            )
            in_scope, detail = plan_auth.check_tool_call(
                name,
                raw_args if raw_args is not None else event_args,
                workspace=auth_ws,
                current_scope_version=current_scope,
                script_workspace=getattr(isolated, "copy_root", None) if isolated is not None else auth_ws,
            )
            if in_scope:
                if ctx is not None:
                    ctx.approval_results[call_id] = "approved"
                    store = getattr(ctx, "runtime_store", None)
                    run_id = getattr(ctx, "run_id", "")
                    if store is not None and run_id and hasattr(store, "record_approval"):
                        from ..tools.risk import TOOL_RISK_LEVELS

                        risk_level = TOOL_RISK_LEVELS.get(name, "workspace_write")
                        store.record_approval(
                            run_id,
                            call_id,
                            name,
                            risk_level,
                            "approved",
                            time.time(),
                            basis=detail,
                            scope_version=current_scope,
                        )
                return None
            plan_mismatch_reason = detail

        approval_handler = getattr(ctx, "approval_handler", None)
        approved = False
        if decision == "require_approval" and callable(approval_handler):
            ctx.pending_approval_tool_call = {"id": call_id, "name": name}
            request_args = (
                {**event_args, "_plan_boundary_note": plan_mismatch_reason}
                if plan_mismatch_reason
                else event_args
            )
            wait_started = time.monotonic()
            try:
                approved = approval_handler(name, call_id, request_args) is True
            except Exception:
                approved = False
            finally:
                if hasattr(ctx, "approval_wait_ms"):
                    ctx.approval_wait_ms = int(getattr(ctx, "approval_wait_ms", 0) or 0) + max(
                        0, int((time.monotonic() - wait_started) * 1000),
                    )
        try:
            check_paused(ctx)
        except TaskCancelledError:
            if session is not None and name in {"edit_file", "edit_files", "run_command"}:
                _close_repair(session, "cancelled", "修复已停止：用户取消了审批。")
            message = "任务已取消，工具未执行。"
            self._emit({
                "type": "tool.error", "name": name, "call_id": call_id,
                "message": message, **_repair_payload(session),
            })
            return ToolMessage(content=message, name=name, tool_call_id=call_id, status="error")
        except TaskPausedError:
            if session is not None and name in {"edit_file", "edit_files", "run_command"}:
                _close_repair(session, "paused", "修复已暂停：在工具审批前暂停，未执行该操作。")
            message = "任务在执行此工具前已暂停，工具未执行。"
            self._emit({
                "type": "tool.error", "name": name, "call_id": call_id,
                "message": message, **_repair_payload(session),
            })
            return ToolMessage(content=message, name=name, tool_call_id=call_id, status="error")

        if not approved:
            if ctx is not None:
                ctx.pending_approval_tool_call = None
            if decision == "deny":
                if getattr(ctx, "execution_mode", "standard") == "readonly":
                    message = f"当前处于只读执行模式，工具 {name or '<未知>'} 已被禁止执行。"
                else:
                    message = f"工具 {name or '<未知>'} 没有风险登记，按默认拒绝策略未执行。"
            elif callable(approval_handler):
                message = (
                    f"{plan_mismatch_reason} 用户未批准本次工具调用，工具未执行。"
                    if plan_mismatch_reason
                    else "用户未批准本次工具调用，工具未执行。"
                )
            else:
                message = plan_mismatch_reason or "当前入口不支持单次授权，本次工具调用已拒绝。"
            if session is not None and name in {"edit_file", "edit_files", "run_command"}:
                approval = getattr(ctx, "approval_results", {}).pop(call_id, "rejected")
                terminal = {
                    "timed_out": ("timed_out", "修复已停止：编辑或检查审批超时。"),
                    "cancelled": ("cancelled", "修复已停止：用户取消了审批。"),
                }.get(approval, ("rejected", "修复已停止：用户拒绝了编辑或检查。"))
                _close_repair(session, *terminal)
            elif ctx is not None and plan_auth is not None and not getattr(plan_auth, "revoked", False):
                # P3.4：交互审批被明确拒绝或超时时，撤销当前计划授权、禁止后续写入、停止本次进程并记录现场。
                broker_outcome = getattr(ctx, "approval_results", {}).get(call_id)
                if broker_outcome in {"rejected", "timed_out"}:
                    reason = (
                        "审批超时，开发计划授权已失效，后续写入已禁止。"
                        if broker_outcome == "timed_out"
                        else "审批被拒绝，开发计划授权已失效，后续写入已禁止。"
                    )
                    plan_auth.revoke(reason)
                    ctx.write_blocked_reason = reason
                    ctx.pause_reason = reason
                    if hasattr(ctx, "abort_active"):
                        ctx.abort_active(set_cancel=False)
                    if getattr(ctx, "pause_event", None) is not None:
                        ctx.pause_event.set()
                    store = getattr(ctx, "runtime_store", None)
                    if store is not None and hasattr(store, "revoke_plan_authorization"):
                        store.revoke_plan_authorization(
                            plan_auth.authorization_id,
                            status="expired" if broker_outcome == "timed_out" else "revoked",
                            reason=reason,
                        )
            self._emit({
                "type": "tool.error", "name": name, "call_id": call_id,
                "message": message, **_repair_payload(session),
            })
            return ToolMessage(content=message, name=name, tool_call_id=call_id, status="error")

        if ctx is not None:
            ctx.pending_approval_tool_call = None
        return None

    @staticmethod
    def _finalize_repair_and_audit(
        ctx: object | None, session: object | None, name: str, call_id: str,
        command_result: dict[str, Any] | None,
    ) -> None:
        """根据工具执行回执更新修复状态并持久化。"""
        if session is None:
            return
        if name in {"edit_file", "edit_files"}:
            edit_status = getattr(ctx, "edit_results", {}).pop(call_id, "failed")
            if edit_status == "succeeded":
                session.edited_since_check = True
            elif edit_status == "conflicted":
                _close_repair(session, "conflicted", "修复已停止：文件在审批期间发生变化。")
            else:
                _close_repair(session, "edit_failed", "修复已停止：编辑未成功写入文件。")
        if name == "run_command" and command_result is not None:
            session.attempts += 1
            session.edited_since_check = False
            status = command_result["status"]
            if status in {"succeeded", "passed"}:
                _close_repair(session, "succeeded", "检查通过，修复完成。")
            elif status == "timed_out":
                _close_repair(session, "timed_out", "修复已停止：原检查命令超时。")
            elif status == "cancelled":
                _close_repair(session, "cancelled", "修复已停止：用户取消了原检查。")
            elif status == "skipped_or_empty":
                _close_repair(session, "failed", "修复未完成：测试未运行实际用例或全部被跳过。")
            elif session.attempts >= 3:
                _close_repair(session, "failed", "修复未完成：三次验证后原检查仍失败。")
        if getattr(ctx, "run_id", None):
            try:
                store = resolve_runtime_store(ctx)
                if name == "run_command" and command_result is not None:
                    store.mark_repair_change_group_checked(ctx.run_id, session.attempts)
                store.update_repair_session(
                    ctx.run_id, status=session.terminal_status or "running", attempts=session.attempts,
                )
            except Exception:
                logger.exception("无法保存修复检查状态：%s", ctx.run_id)

    @staticmethod
    def _invalidate_acceptance_after_change(ctx: object | None, changed_paths: list[str]) -> None:
        """P5.2：代码或关键配置变更后，将相关或全部必验项证据置为待复验。"""
        if ctx is None or not hasattr(ctx, "plan_state"):
            return
        tracked_paths = [p for p in changed_paths if is_tracked_code_or_config(p)]
        if not tracked_paths:
            return
        todos = ctx.plan_state.snapshot().get("todos", [])
        affected_ids, all_required = resolve_affected_acceptance_ids(todos, tracked_paths)
        reason = "源码或关键配置已修改，原验证结果已失效，须重新验证。"
        ctx.plan_state.mark_acceptance_stale(
            acceptance_ids=affected_ids or None,
            all_required=all_required,
            reason=reason,
        )
        dev_task_id = getattr(ctx, "dev_task_id", "") or ""
        store = getattr(ctx, "runtime_store", None)
        if dev_task_id and store is not None and hasattr(store, "mark_acceptance_checks_stale"):
            store.mark_acceptance_checks_stale(
                dev_task_id,
                acceptance_ids=affected_ids or None,
                all_required=all_required,
                reason=reason,
            )

    @staticmethod
    def _record_command_acceptance_outcome(
        ctx: object | None,
        *,
        call_id: str,
        args: dict[str, Any],
        command_result: dict[str, Any],
    ) -> None:
        """P5.1/P5.2/P5.3：单独记录每项验收检查证据，并同步问题发现与修复轮次。"""
        if ctx is None or not hasattr(ctx, "plan_state"):
            return
        from ..tools.commands import _NON_VERIFICATION_COMMAND_CATEGORIES

        argv = command_result.get("argv") or args.get("argv") or []
        if str(command_result.get("category") or "") in _NON_VERIFICATION_COMMAND_CATEGORIES:
            return
        if _is_non_verification_argv(argv):
            return
        if not isinstance(argv, list) or not argv:
            return
        cwd = str(command_result.get("cwd") or args.get("cwd") or ".")
        raw_status = str(command_result.get("status") or "failed")
        norm_status = "passed" if raw_status in {"succeeded", "passed"} else raw_status
        exit_code = command_result.get("exit_code")
        output = str(command_result.get("output") or "")
        code_digest = str(command_result.get("after_digest") or command_result.get("before_digest") or "")
        if not code_digest:
            ws = getattr(getattr(ctx, "isolated_copy", None), "copy_root", None) or getattr(ctx, "workspace", None)
            code_digest, _ = compute_code_and_config_digest(ws)
        summary = str(command_result.get("reason") or "")
        if not summary:
            # 优先提取 pytest/测试末尾汇总行（避免把 warnings summary 噪声塞进验收项实际结果）
            lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
            picked = [
                ln for ln in lines
                if (" passed" in ln or " failed" in ln or " error" in ln or " skipped" in ln)
                and not ln.startswith("===")
                and "warnings summary" not in ln.lower()
            ]
            summary = picked[-1][:300] if picked else output[:300]

        todos = ctx.plan_state.snapshot().get("todos", [])
        matches, matched = match_command_to_acceptance_ids(todos, argv, cwd)
        if not matched:
            matches = [("general", "", False)]

        dev_task_id = getattr(ctx, "dev_task_id", "") or ""
        run_id = getattr(ctx, "run_id", "") or ""
        ws_str = str(getattr(ctx, "workspace", "") or "")
        store = getattr(ctx, "runtime_store", None)

        for acc_id, step_id, required in matches:
            ctx.plan_state.record_acceptance_evidence(
                acceptance_id=acc_id,
                step_id=step_id,
                required=required,
                code_digest=code_digest,
                cwd=cwd,
                argv=argv,
                exit_code=exit_code,
                status=norm_status,
                summary=summary,
            )
            if dev_task_id and store is not None and hasattr(store, "record_acceptance_check"):
                store.record_acceptance_check(
                    task_id=dev_task_id,
                    run_id=run_id,
                    call_id=call_id,
                    acceptance_id=acc_id,
                    step_id=step_id,
                    required=required,
                    code_digest=code_digest,
                    cwd=cwd,
                    argv=argv,
                    exit_code=exit_code,
                    status=norm_status,
                    summary=summary,
                )
            if dev_task_id and store is not None and hasattr(store, "complete_task_issue_verification"):
                if norm_status == "passed":
                    store.complete_task_issue_verification(
                        dev_task_id, acceptance_id=acc_id, passed=True,
                    )
                elif norm_status in {"failed", "timed_out", "skipped_or_empty"}:
                    test_ids = extract_failed_test_ids(argv, output)
                    behavior = extract_failure_behavior(
                        argv, norm_status, str(command_result.get("category") or ""),
                    )
                    for tid in test_ids:
                        store.record_task_issue_discovery(
                            task_id=dev_task_id,
                            workspace=ws_str,
                            acceptance_id=acc_id,
                            failure_behavior=behavior,
                            test_id=tid,
                            error_summary=summary,
                        )
                    _, hit_limit = store.complete_task_issue_verification(
                        dev_task_id,
                        acceptance_id=acc_id,
                        passed=False,
                        failed_test_ids=test_ids,
                        error_summary=summary,
                    )
                    if hit_limit:
                        msg = (
                            f"问题（验收项 {acc_id}）已累计 3 轮修复验证仍失败，"
                            "已暂停任务并禁止第 4 轮自动写入；请人工接管处理。"
                        )
                        ctx.write_blocked_reason = msg
                        ctx.pause_reason = msg
                        if getattr(ctx, "pause_event", None) is not None:
                            ctx.pause_event.set()
                        plan_auth = getattr(ctx, "plan_authorization", None)
                        if plan_auth is not None and not getattr(plan_auth, "revoked", False):
                            plan_auth.revoke(msg)
                            if hasattr(store, "revoke_plan_authorization"):
                                store.revoke_plan_authorization(
                                    plan_auth.authorization_id, status="revoked", reason=msg,
                                )

    @staticmethod
    def _record_plan_receipt(ctx: object | None, name: str, *, ok: bool, message: str = "",
                             args: dict | None = None) -> None:
        """同步非清单工具的真实回执到计划状态，供 write_todos 校核一致性。"""
        plan_state = getattr(ctx, "plan_state", None)
        if plan_state is not None and hasattr(plan_state, "record_tool_receipt"):
            plan_state.record_tool_receipt(name, ok=ok, message=message, args=args)

    # ---------- 发事件 ----------

    def _emit(self, payload: dict) -> None:
        """发一条 `custom` 事件。

        注意：
            拿不到 stream writer 时静默跳过 ——
            `get_stream_writer()` 只能在图的执行上下文里调用，
            在外面会抛 RuntimeError。发不出去一个事件不该搞崩整个调用。
        """
        try:
            from langgraph.config import get_stream_writer

            writer = get_stream_writer()
        except Exception:
            return

        if writer is None:
            return

        try:
            writer(payload)
        except Exception:
            # 事件通道本身出问题也不该影响工具执行。
            pass

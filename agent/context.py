
"""
Agent 运行时上下文。

对应课件第 09 章 4.1 节（courseware/langChain/尚硅谷-09-上下文与记忆.pdf）。

主要职责：
1. 描述某一次 Agent 调用的执行环境。
2. 保存任务名称、触发来源、权限等信息。
3. 通过 runtime.context 提供给工具和中间件。

注意：
    Context 不等于 Agent 的消息状态。
    Context 通常不会由 Checkpointer 自动持久化。
"""

from __future__ import annotations

# dataclass：标准库的数据类装饰器。
# 自动生成 __init__、__repr__、__eq__ 等方法。
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import threading
import time
import uuid

# Literal：类型字面量。
# 用来把某个字段的取值限制在固定的几个字符串里。
from typing import Any, Callable, Literal


# ============================================================
# 1. 定义触发来源类型
# ============================================================

# Trigger 是触发来源的取值集合。
#
# 用 Literal 而不是普通 str 的原因：
# 普通 str 写错了编译期发现不了，
# 比如 trigger="schdule"（拼错）也能跑，
# 只是日志里看不出异常。
#
# 用了 Literal 之后，编辑器和类型检查工具
# 会直接标出不在集合里的取值。
#
# 新增触发方式时，要同步改这里。
Trigger = Literal["schedule", "api", "cli", "lab"]
ExecutionMode = Literal["standard", "readonly", "strict", "allow_all"]


class TaskCancelledError(RuntimeError):
    """协作式取消信号；不得作为普通模型或工具失败重试。"""


class TaskPausedError(RuntimeError):
    """安全边界暂停信号；不回滚已完成操作，等待人工接管或继续。"""


class RunBudgetExceededError(RuntimeError):
    """单次运行达到 Token 或费用硬预算上限。"""


def check_cancelled(ctx) -> None:
    """在模型和工具的调用边界检查取消；无上下文的旧调用保持兼容。"""
    event = getattr(ctx, "cancel_event", None)
    if event is not None and event.is_set():
        raise TaskCancelledError("任务已请求取消")


def check_paused(ctx) -> None:
    """在安全边界检查暂停请求；取消优先于暂停。"""
    check_cancelled(ctx)
    event = getattr(ctx, "pause_event", None)
    if event is not None and event.is_set():
        raise TaskPausedError("任务已在安全边界暂停")


_CURRENT_RUN_CONTEXT: ContextVar[AgentContext | None] = ContextVar(
    "axu_current_run_context",
    default=None,
)


def get_current_context() -> AgentContext | None:
    """获取当前工作线程绑定的 AgentContext。"""
    return _CURRENT_RUN_CONTEXT.get()


@contextmanager
def run_context_scope(ctx: AgentContext | None):
    """在当前执行作用域内绑定 AgentContext，供无参工具与传输层读取。"""
    token = _CURRENT_RUN_CONTEXT.set(ctx)
    try:
        yield ctx
    finally:
        _CURRENT_RUN_CONTEXT.reset(token)


def check_current_cancelled() -> None:
    """检查当前作用域上下文是否已请求取消。"""
    check_cancelled(get_current_context())


@dataclass
class RepairSession:
    """一次失败检查修复闭环的短生命周期限制。"""

    argv: list[str]
    cwd: str
    timeout_seconds: int
    output_summary: str
    source_run_id: str = ""
    source_call_id: str = ""
    attempts: int = 0
    edited_since_check: bool = False
    edit_pending: bool = False
    # 空字符串表示修复仍可继续。终态必须来自真实工具回执，不能由模型文本推断。
    terminal_status: str = ""
    terminal_message: str = ""
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def close(self, status: str, message: str) -> None:
        """写入第一个终态，避免后续模型调用覆盖真实的修复结论。"""
        if not self.terminal_status:
            self.terminal_status = status
            self.terminal_message = message


_PLAN_AUTO_APPROVABLE_WRITE_TOOLS: frozenset[str] = frozenset({
    "edit_file",
    "edit_files",
    "write_file",
    "append_file",
    "save_json",
    "generate_chart",
    "create_directory",
    "restore_file_backup",
})


def _normalize_rel_path(workspace: Path, raw_path: str) -> str | None:
    """将工具路径规范化为工作区内 POSIX 相对路径；越界返回 None。"""
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        ws = workspace.expanduser().resolve()
        candidate = (ws / raw_path).resolve()
        if not candidate.is_relative_to(ws):
            return None
        return candidate.relative_to(ws).as_posix()
    except OSError:
        return None


def _sha256_file(path: Path) -> str | None:
    try:
        if not path.is_file():
            return None
        h = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(65_536):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def compute_command_script_digests(
    workspace: str | Path | None,
    argv: list[str],
    cwd: str,
) -> dict[str, str]:
    """计算命令引用的工作区内脚本或 package.json 内容摘要，用于检测换脚本。"""
    if not workspace or not argv:
        return {}
    ws = Path(workspace).expanduser().resolve()
    try:
        cmd_cwd = (ws / (cwd or ".")).resolve()
        if not cmd_cwd.is_relative_to(ws):
            return {}
    except OSError:
        return {}
    digests: dict[str, str] = {}
    # npm/pnpm/yarn/bun 脚本定义依赖 package.json
    prog = Path(argv[0]).name.lower()
    if prog in {"npm", "pnpm", "yarn", "bun"}:
        pkg = (cmd_cwd / "package.json").resolve()
        if pkg.is_relative_to(ws) and pkg.is_file():
            digest = _sha256_file(pkg)
            if digest:
                digests[pkg.relative_to(ws).as_posix()] = digest
    # argv 中指向工作区内真实文件的脚本/测试文件全部锁定摘要
    for token in argv:
        if not isinstance(token, str) or not token or token.startswith("-"):
            continue
        for base in (cmd_cwd, ws):
            try:
                candidate = (base / token).resolve()
            except OSError:
                continue
            if candidate.is_relative_to(ws) and candidate.is_file():
                digest = _sha256_file(candidate)
                if digest:
                    digests[candidate.relative_to(ws).as_posix()] = digest
                break
    return digests


@dataclass
class TaskPlanAuthorization:
    """P3.1 任务级开发计划授权：绑定任务、原工作区、范围版本、路径、命令与脚本摘要、目标实例和预算。"""

    authorization_id: str
    task_id: str
    workspace: str
    scope_version: int
    plan_version: int
    write_paths: tuple[str, ...] = ()
    allowed_commands: tuple[dict[str, Any], ...] = ()
    acceptance_targets: tuple[str, ...] = ()
    budget: dict[str, Any] = field(default_factory=dict)
    approved_at: float = field(default_factory=time.time)
    revoked: bool = False
    revoked_reason: str = ""
    revoked_at: float | None = None
    approved_extra_write_paths: set[str] = field(default_factory=set)

    def revoke(self, reason: str = "") -> bool:
        """P3.4：撤销或失效本次开发计划授权；重复撤销返回 False。"""
        if self.revoked:
            return False
        self.revoked = True
        self.revoked_reason = reason or "当前开发计划授权已撤销，须重新申请审批。"
        self.revoked_at = time.time()
        return True

    def scope_dict(self) -> dict[str, Any]:
        """返回与 PlanState.scope_summary 同结构的授权范围快照，供权限差异比对。"""
        return {
            "write_paths": list(self.write_paths),
            "required_commands": [
                {
                    "argv": list(cmd.get("argv") or ()),
                    "cwd": str(cmd.get("cwd") or "."),
                    **(
                        {"timeout_seconds": int(cmd["timeout_seconds"])}
                        if isinstance(cmd.get("timeout_seconds"), int)
                        and not isinstance(cmd.get("timeout_seconds"), bool)
                        and int(cmd["timeout_seconds"]) > 300
                        else {}
                    ),
                }
                for cmd in self.allowed_commands
                if isinstance(cmd, dict) and isinstance(cmd.get("argv"), list)
            ],
            "acceptance_targets": list(self.acceptance_targets),
        }

    @classmethod
    def from_plan(
        cls,
        *,
        task_id: str,
        workspace: str,
        plan_version: int,
        scope_version: int,
        todos: list[dict[str, Any]],
        budget: dict[str, Any],
    ) -> "TaskPlanAuthorization":
        """从当前计划版本构建并锁定任务授权（含工作区内脚本内容 SHA-256）。"""
        ws = str(Path(workspace).expanduser().resolve()) if workspace else ""
        ws_path = Path(ws) if ws else None
        summary = PlanState.scope_summary(todos)
        norm_paths: list[str] = []
        for raw in summary["write_paths"]:
            rel = _normalize_rel_path(ws_path, raw) if ws_path is not None else raw.strip().lstrip("./")
            if rel and rel not in norm_paths:
                norm_paths.append(rel)
        bound_commands: list[dict[str, Any]] = []
        for cmd in summary["required_commands"]:
            argv = list(cmd["argv"])
            cwd = str(cmd["cwd"])
            norm_cwd = _normalize_rel_path(ws_path, cwd) if ws_path is not None else cwd
            digests = compute_command_script_digests(ws, argv, cwd)
            entry: dict[str, Any] = {
                "argv": argv,
                "cwd": norm_cwd if norm_cwd is not None else cwd,
                "script_digests": digests,
            }
            if isinstance(cmd.get("timeout_seconds"), int) and not isinstance(cmd.get("timeout_seconds"), bool):
                entry["timeout_seconds"] = int(cmd["timeout_seconds"])
            bound_commands.append(entry)
        return cls(
            authorization_id=f"auth-{uuid.uuid4().hex[:8]}",
            task_id=task_id,
            workspace=ws,
            scope_version=scope_version,
            plan_version=plan_version,
            write_paths=tuple(sorted(norm_paths)),
            allowed_commands=tuple(bound_commands),
            acceptance_targets=tuple(summary["acceptance_targets"]),
            budget=dict(budget),
        )

    def basis(self) -> str:
        """返回写入审批审计表的批准依据标识。"""
        return f"plan_authorization:{self.authorization_id}:scope_v{self.scope_version}"

    def check_tool_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        workspace: str | Path | None,
        current_scope_version: int,
        script_workspace: str | Path | None = None,
    ) -> tuple[bool, str]:
        """逐次检查工具调用是否完全处于本次已批准计划边界内。"""
        from .tools.risk import is_critical_config_path

        if self.revoked:
            return False, self.revoked_reason or "当前开发计划授权已撤销，须重新申请审批。"
        current_ws = str(Path(workspace).expanduser().resolve()) if workspace else ""
        if not self.workspace or current_ws != self.workspace:
            return False, "工作区与已批准的开发计划不一致，不能复用任务授权。"
        if current_scope_version <= 0 or current_scope_version != self.scope_version:
            return False, f"计划范围已变更为 v{current_scope_version}（原授权为 v{self.scope_version}），须重新申请审批。"

        # P3.3：安装依赖、删除文件/目录、关键能力配置变更及 Git 写入必须保持单独逐次审批，
        # 不得被开发计划授权自动放行。
        if tool_name == "install_python_dependency":
            return False, "安装依赖（install_python_dependency）须单独逐次审批，不得被开发计划授权自动放行。"
        if tool_name in {"delete_file", "delete_directory"}:
            return False, f"删除操作（{tool_name}）须单独逐次审批，不得被开发计划授权自动放行。"
        if tool_name in {"git_stage", "git_commit", "git_branch"}:
            return False, f"Git 写入操作（{tool_name}）须单独逐次审批，不得被开发计划授权自动放行。"
        if tool_name in {"install_skill", "configure_mcp_server"}:
            return False, f"关键配置变更（{tool_name}）须单独逐次审批，不得被开发计划授权自动放行。"

        ws_path = Path(self.workspace)
        if tool_name in _PLAN_AUTO_APPROVABLE_WRITE_TOOLS:
            raw_paths: list[str] = []
            if tool_name == "edit_files":
                edits = args.get("edits") if isinstance(args.get("edits"), list) else args.get("files")
                if not isinstance(edits, list) or not edits:
                    return False, "批量编辑缺少有效文件路径，无法匹配计划授权。"
                for item in edits:
                    if isinstance(item, dict) and isinstance(item.get("path"), str):
                        raw_paths.append(item["path"])
                    else:
                        return False, "批量编辑包含非法路径项，须重新审批。"
            else:
                path_val = args.get("path")
                if not isinstance(path_val, str) or not path_val.strip():
                    return False, f"工具 {tool_name} 缺少目标路径，须重新审批。"
                raw_paths.append(path_val)
            allowed = set(self.write_paths)
            for raw in raw_paths:
                rel = _normalize_rel_path(ws_path, raw)
                if rel is None or rel not in allowed:
                    return False, f"路径 {raw} 超出已批准开发计划的写入范围，须重新审批。"
                if is_critical_config_path(rel):
                    return False, f"路径 {raw} 属于关键配置文件，须单独逐次审批，不得被开发计划授权自动放行。"
            return True, self.basis()

        if tool_name == "run_command":
            argv = args.get("argv")
            cwd = args.get("cwd", ".")
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv) or not isinstance(cwd, str):
                return False, "命令参数格式无效，无法匹配计划授权。"
            from .tools.commands import (
                DEFAULT_TIMEOUT_SECONDS,
                MAX_TIMEOUT_SECONDS,
                _NON_VERIFICATION_COMMAND_CATEGORIES,
                prepare_command_preview,
            )
            # 先按常规超时上限探测类别（虚拟环境、依赖安装与复现脚本无论超时多少都必须逐次审批）
            probe_args = {**args, "timeout_seconds": min(args.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS), MAX_TIMEOUT_SECONDS)} if isinstance(args.get("timeout_seconds"), int) else dict(args)
            cmd_preview, cmd_err = prepare_command_preview(probe_args)
            if not cmd_err and cmd_preview.get("category") in _NON_VERIFICATION_COMMAND_CATEGORIES:
                return False, "虚拟环境创建、依赖安装与沙箱复现脚本命令须单独逐次审批，不得被开发计划授权自动放行。"
            norm_cwd = _normalize_rel_path(ws_path, cwd)
            if norm_cwd is None:
                return False, f"命令执行目录 {cwd} 越出工作区，不能使用计划授权。"
            matched = next(
                (
                    item for item in self.allowed_commands
                    if item.get("argv") == argv and item.get("cwd") == norm_cwd
                ),
                None,
            )
            if matched is None:
                return False, f"命令 {argv}（cwd={cwd}）未在已批准的开发计划中，须重新审批。"
            req_timeout = args.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
            declared_max = matched.get("timeout_seconds")
            allowed_timeout = (
                int(declared_max)
                if isinstance(declared_max, int) and not isinstance(declared_max, bool) and declared_max > MAX_TIMEOUT_SECONDS
                else MAX_TIMEOUT_SECONDS
            )
            if not isinstance(req_timeout, int) or isinstance(req_timeout, bool) or req_timeout > allowed_timeout:
                return False, f"命令超时 {req_timeout}s 超出已批准上限 {allowed_timeout}s，须重新审批。"
            expected_digests = matched.get("script_digests") or {}
            digest_ws = script_workspace or self.workspace
            actual_digests = compute_command_script_digests(digest_ws, argv, cwd)
            if actual_digests != expected_digests:
                return False, "命令引用的脚本或配置文件内容已发生变化，须重新审批。"
            return True, self.basis()

        return False, f"工具 {tool_name} 属于计划外高风险操作，须单独逐次审批。"


_TOOL_RECOVERY_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"edit_file", "edit_files", "write_file", "append_file", "restore_file_backup"}),
    frozenset({"inspect_project_entries", "trace_call_path", "analyze_feature_impact", "code_outline", "batch_search_text", "search_text", "search_files", "read_file"}),
    frozenset({"git_stage", "git_commit", "git_branch"}),
)


@dataclass
class PlanState:
    """单次运行的版本化执行计划；记录模型与用户的每次调整。"""

    version: int = 0
    scope_version: int = 0
    _scope_signature: str = ""
    todos: list[dict[str, Any]] = field(default_factory=list)
    revisions: list[dict[str, Any]] = field(default_factory=list)
    pending_user_override: bool = False
    terminated_by_user: bool = False
    skipped_required_steps: list[dict[str, Any]] = field(default_factory=list)
    delivery_blocked: bool = False
    delivery_block_reason: str = ""
    authorized_scope_version: int = 0
    authorized_scope: dict[str, Any] | None = None
    unresolved_failures: dict[str, str] = field(default_factory=dict)
    failed_command_keys: dict[str, str] = field(default_factory=dict)
    successful_commands: set[tuple[tuple[str, ...], str]] = field(default_factory=set)
    acceptance_checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @staticmethod
    def _scope_fingerprint(todos: list[dict[str, Any]]) -> str:
        """只把授权相关的计划内容纳入范围版本；进度和执行结果不触发重新授权。"""
        fields = ("id", "content", "depends_on", "candidate_files", "required_commands",
                  "launch_target", "acceptance_ids", "acceptance_items", "expected_result")
        empty_lists = {"depends_on", "candidate_files", "required_commands", "acceptance_ids", "acceptance_items"}
        scope = [{**{key: item.get(key, [] if key in empty_lists else "") for key in fields},
                  "skipped": item.get("status") == "skipped"} for item in todos]
        return hashlib.sha256(json.dumps(scope, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def scope_summary(todos: list[dict[str, Any]]) -> dict[str, Any]:
        """提取用于授权边界核对的最小规范化范围摘要。"""
        paths = sorted({
            path for item in todos
            for path in item.get("candidate_files", [])
            if isinstance(path, str) and path.strip()
        })
        cmd_timeouts: dict[tuple[tuple[str, ...], str], int] = {}
        for item in todos:
            for cmd in item.get("required_commands", []):
                if isinstance(cmd, dict) and isinstance(cmd.get("argv"), list) and isinstance(cmd.get("cwd"), str):
                    key = (tuple(cmd["argv"]), cmd["cwd"])
                    ts = cmd.get("timeout_seconds")
                    ts_val = int(ts) if isinstance(ts, int) and not isinstance(ts, bool) and ts > 300 else 0
                    cmd_timeouts[key] = max(cmd_timeouts.get(key, 0), ts_val)
        targets = sorted({
            item["launch_target"]
            for item in todos
            if isinstance(item.get("launch_target"), str) and item["launch_target"].strip()
        })
        return {
            "write_paths": paths,
            "required_commands": [
                {"argv": list(argv), "cwd": cwd, **({"timeout_seconds": ts} if ts > 300 else {})}
                for (argv, cwd), ts in sorted(cmd_timeouts.items())
            ],
            "acceptance_targets": targets,
        }

    @classmethod
    def check_scope_expansion(
        cls,
        authorized_scope: dict[str, Any] | None,
        todos: list[dict[str, Any]],
    ) -> str | None:
        """校验新计划是否超出了原授权范围；禁止通过更新计划静默扩大授权。"""
        if not authorized_scope:
            return None
        current = cls.scope_summary(todos)
        allowed_paths = set(authorized_scope.get("write_paths") or [])
        added_paths = sorted(set(current["write_paths"]) - allowed_paths)
        allowed_cmd_timeouts: dict[tuple[tuple[str, ...], str], int] = {}
        for cmd in (authorized_scope.get("required_commands") or []):
            if isinstance(cmd, dict):
                key = (tuple(cmd.get("argv") or ()), str(cmd.get("cwd") or ""))
                ts = cmd.get("timeout_seconds")
                allowed_cmd_timeouts[key] = int(ts) if isinstance(ts, int) and not isinstance(ts, bool) else 300
        added_cmds = sorted({
            (tuple(cmd["argv"]), cmd["cwd"])
            for cmd in current["required_commands"]
        } - set(allowed_cmd_timeouts.keys()))
        escalated_timeouts: list[str] = []
        for cmd in current["required_commands"]:
            key = (tuple(cmd["argv"]), cmd["cwd"])
            if key in allowed_cmd_timeouts:
                cur_ts = int(cmd.get("timeout_seconds") or 300)
                if cur_ts > allowed_cmd_timeouts[key]:
                    escalated_timeouts.append(f"{' '.join(key[0])} ({cur_ts}s > {allowed_cmd_timeouts[key]}s)")
        allowed_targets = set(authorized_scope.get("acceptance_targets") or [])
        added_targets = sorted(set(current["acceptance_targets"]) - allowed_targets)

        details: list[str] = []
        if added_paths:
            details.append(f"新增写入路径：{', '.join(added_paths)}")
        if added_cmds:
            formatted = "；".join(f"{' '.join(argv)} ({cwd})" for argv, cwd in added_cmds)
            details.append(f"新增命令：{formatted}")
        if escalated_timeouts:
            details.append(f"上调命令超时上限：{'；'.join(escalated_timeouts)}")
        if added_targets:
            details.append(f"新增验收目标：{', '.join(added_targets)}")
        if not details:
            return None
        return f"新计划不得扩大原授权范围（{'；'.join(details)}）；请保持在原授权范围内，或重新确认授权。"

    @staticmethod
    def _required_acceptance_ids_for_step(
        step: dict[str, Any],
        todos: list[dict[str, Any]],
    ) -> list[str]:
        """收集某个步骤包含或引用的全部必验验收项 ID。"""
        all_required = {
            str(criterion.get("id") or "").strip()
            for item in todos
            for criterion in (item.get("acceptance_items") or [])
            if isinstance(criterion, dict) and criterion.get("required") is True
            and str(criterion.get("id") or "").strip()
        }
        own_required = {
            str(criterion.get("id") or "").strip()
            for criterion in (step.get("acceptance_items") or [])
            if isinstance(criterion, dict) and criterion.get("required") is True
            and str(criterion.get("id") or "").strip()
        }
        linked_required = {
            str(acc_id).strip()
            for acc_id in (step.get("acceptance_ids") or [])
            if str(acc_id).strip() in all_required
        }
        return sorted(own_required | linked_required)

    def _refresh_delivery_block_reason(self) -> None:
        active = [item for item in self.skipped_required_steps if not item.get("reconfirmed_at_version")]
        if not active:
            self.delivery_blocked = False
            self.delivery_block_reason = ""
            return
        self.delivery_blocked = True
        parts = []
        for item in active:
            step_id = item.get("step_id") or ""
            acc_ids = item.get("acceptance_ids") or []
            suffix = f"（必验项：{', '.join(acc_ids)}）" if acc_ids else ""
            parts.append(f"{step_id}{suffix}")
        self.delivery_block_reason = (
            f"用户跳过了必验步骤：{'、'.join(parts)}；当前计划禁止交付，需用户明确修改需求并重新确认后才可解除。"
        )

    def _record_skipped_required(
        self,
        step: dict[str, Any],
        all_todos: list[dict[str, Any]],
        *,
        reason: str,
        plan_version: int,
        scope_version: int,
    ) -> bool:
        """若被跳过步骤关联必验项，保留记录并阻止交付。"""
        required_ids = self._required_acceptance_ids_for_step(step, all_todos)
        if not required_ids:
            return False
        step_id = str(step.get("id") or "")
        record = {
            "step_id": step_id,
            "content": str(step.get("content") or ""),
            "acceptance_ids": required_ids,
            "reason": reason or "用户跳过必验步骤",
            "plan_version": plan_version,
            "scope_version": scope_version,
        }
        replaced = False
        for idx, existing in enumerate(self.skipped_required_steps):
            if existing.get("step_id") == step_id and not existing.get("reconfirmed_at_version"):
                self.skipped_required_steps[idx] = record
                replaced = True
                break
        if not replaced:
            self.skipped_required_steps.append(record)
        self._refresh_delivery_block_reason()
        return True

    def bind_authorized_scope(
        self,
        scope: dict[str, Any] | None = None,
        *,
        scope_version: int | None = None,
    ) -> dict[str, Any]:
        """绑定当前任务的已授权范围，供后续计划更新校验不得扩权。"""
        with self._lock:
            bound = dict(scope) if scope is not None else self.scope_summary(self.todos)
            self.authorized_scope = {
                "write_paths": list(bound.get("write_paths") or []),
                "required_commands": [
                    {"argv": list(cmd["argv"]), "cwd": str(cmd["cwd"])}
                    for cmd in (bound.get("required_commands") or [])
                    if isinstance(cmd, dict) and isinstance(cmd.get("argv"), list)
                ],
                "acceptance_targets": list(bound.get("acceptance_targets") or []),
            }
            self.authorized_scope_version = (
                max(scope_version, 0) if scope_version is not None else self.scope_version
            )
            return dict(self.authorized_scope)

    def _update_scope_version(self, todos: list[dict[str, Any]]) -> None:
        fingerprint = self._scope_fingerprint(todos)
        if fingerprint != self._scope_signature:
            self.scope_version += 1
            self._scope_signature = fingerprint

    def is_scope_version_current(self, approved_version: int) -> bool:
        """后续任务授权只能对应当前范围版本，不能沿用旧版批准。"""
        with self._lock:
            return self.scope_version > 0 and approved_version == self.scope_version

    def permission_preview(
        self,
        *,
        max_model_calls: int,
        max_run_tokens: int,
        max_run_cost_usd: float | None,
        max_run_duration_seconds: int,
        budget_summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """生成只读权限预览；候选范围尚未获批，不改变现有逐次审批闸门。"""
        from .verification import calibrated_task_budget_limits, compute_budget_summary

        limits = calibrated_task_budget_limits(
            max_model_calls=max_model_calls,
            max_run_tokens=max_run_tokens,
            max_run_cost_usd=max_run_cost_usd,
            max_run_duration_seconds=max_run_duration_seconds,
        )
        summary = budget_summary or compute_budget_summary(limits)
        with self._lock:
            scope = self.scope_summary(self.todos)
            paths = scope["write_paths"]
            scripts = scope["required_commands"]
            max_cmd_timeout = max([300, *(int(c["timeout_seconds"]) for c in scripts if isinstance(c.get("timeout_seconds"), int))], default=300)
            targets = sorted({item["launch_target"] for item in self.todos if item.get("launch_target")})
            criteria = sorted({criterion["id"] for item in self.todos
                               for criterion in item.get("acceptance_items", [])})
            extra = []
            if paths or scripts:
                extra.append("批准本范围前仍须逐次审批；批准后，隔离副本内候选非关键文件写入与已锁定命令将自动放行并记录批准依据")
            if max_cmd_timeout > 300:
                extra.append(f"已声明大型套件超时放宽：最高单命令超时上限 {max_cmd_timeout} 秒（常规 300 秒）")
            if targets:
                extra.append("启动验收实例前须核对目标与启动方式")
            if self.delivery_blocked:
                extra.append("已跳过必验步骤：交付已阻止，须用户明确修改需求并重新确认")
            extra.append("安装依赖、删除文件、关键配置变更及 Git 写入始终须单独逐次审批")
            extra.append("超出预览范围、脚本摘要变化或未列明的操作仍须另行逐次审批")
            return {
                "plan_version": self.version,
                "scope_version": self.scope_version,
                "authorized_scope_version": self.authorized_scope_version,
                "write_paths": paths,
                "test_scripts": [cmd for cmd in scripts if any("test" in arg or "pytest" in arg for arg in cmd["argv"])],
                "build_scripts": [cmd for cmd in scripts if any("build" in arg for arg in cmd["argv"])],
                "other_commands": [cmd for cmd in scripts if not any("test" in arg or "pytest" in arg or "build" in arg for arg in cmd["argv"])],
                "acceptance_targets": targets,
                "acceptance_ids": criteria,
                "budget": summary,
                "additional_approvals": extra,
                "approved": False,
                "delivery_blocked": self.delivery_blocked,
                "delivery_block_reason": self.delivery_block_reason,
                "skipped_required_steps": [dict(item) for item in self.skipped_required_steps],
            }

    def record_acceptance_evidence(
        self,
        *,
        acceptance_id: str,
        step_id: str = "",
        required: bool = False,
        code_digest: str = "",
        cwd: str = ".",
        argv: list[str],
        exit_code: int | None,
        status: str,
        summary: str = "",
        checked_at: float | None = None,
    ) -> dict[str, Any]:
        """P5.1/P5.2：按验收项独立记录检查证据；无关命令成功不能清除失败。"""
        from .verification import command_key

        cmd_k = command_key(argv, cwd)
        ev_key = f"{acceptance_id}::{cmd_k}"
        record = {
            "acceptance_id": acceptance_id,
            "step_id": step_id,
            "required": bool(required),
            "code_digest": code_digest,
            "cwd": (cwd or ".").strip() or ".",
            "argv": list(argv),
            "exit_code": exit_code,
            "status": status,
            "effective_passed": status == "passed",
            "summary": summary,
            "checked_at": checked_at if checked_at is not None else time.time(),
        }
        with self._lock:
            existing = self.acceptance_checks.get(ev_key)
            if existing and existing.get("required"):
                record["required"] = True
            self.acceptance_checks[ev_key] = record
        return dict(record)

    def mark_acceptance_stale(
        self,
        *,
        acceptance_ids: list[str] | None = None,
        all_required: bool = False,
        reason: str = "源码或关键配置已修改，原验证结果已失效，须重新验证。",
    ) -> int:
        """P5.2：源码变更后将受影响或全部必验项的已通过证据置为待复验（stale）。"""
        changed = 0
        with self._lock:
            for rec in self.acceptance_checks.values():
                if rec.get("status") != "passed":
                    continue
                if all_required or not acceptance_ids or rec.get("acceptance_id") in acceptance_ids:
                    rec["status"] = "stale"
                    rec["effective_passed"] = False
                    rec["summary"] = reason
                    changed += 1
        return changed

    def blocking_acceptance_reasons(self, current_code_digest: str = "") -> list[str]:
        """P5.1/P5.2：检查是否存在未通过、已失效或未执行的必验项及未解决的检查失败。"""
        reasons: list[str] = []
        with self._lock:
            for rec in self.acceptance_checks.values():
                acc_id = rec.get("acceptance_id") or "general"
                status = rec.get("status") or "not_run"
                if status != "passed":
                    reasons.append(f"验收项 {acc_id} 状态为 {status}（{rec.get('summary') or '未通过'}）")
                elif current_code_digest and rec.get("code_digest") and rec.get("code_digest") != current_code_digest:
                    reasons.append(f"验收项 {acc_id} 的检查基于旧代码版本，当前版本待复验")
        return reasons

    def record_tool_receipt(self, tool_name: str, *, ok: bool, message: str = "",
                            args: dict[str, Any] | None = None) -> None:
        """记录非清单工具的真实执行回执，供后续 write_todos 状态校核。"""
        if not tool_name or tool_name == "write_todos":
            return
        from .verification import command_key

        with self._lock:
            if tool_name == "run_command" and isinstance(args, dict):
                argv, cwd = args.get("argv"), args.get("cwd", ".")
                if isinstance(argv, list) and all(isinstance(arg, str) for arg in argv) and isinstance(cwd, str):
                    cmd_k = command_key(argv, cwd)
                    if ok:
                        self.successful_commands.add((tuple(argv), cwd))
                        self.failed_command_keys.pop(cmd_k, None)
                        if not self.failed_command_keys:
                            self.unresolved_failures.pop("run_command", None)
                    else:
                        self.failed_command_keys[cmd_k] = message or "命令失败"
                        self.unresolved_failures["run_command"] = message or "命令失败"
                    return
            if ok:
                self.unresolved_failures.pop(tool_name, None)
                for group in _TOOL_RECOVERY_GROUPS:
                    if tool_name in group:
                        for peer in group:
                            self.unresolved_failures.pop(peer, None)
            else:
                self.unresolved_failures[tool_name] = message or "执行失败"

    def apply_model_todos(self, todos: list[dict[str, Any]]) -> tuple[int, str | None]:
        """校验并记录模型提交的计划清单，防止覆盖用户跳过或终止决定。"""
        with self._lock:
            if self.terminated_by_user:
                return self.version, "用户已终止后续步骤，请直接汇总已完成结果，不再更新或继续执行计划。"
            previous_status = {
                str(item.get("id") or ""): item.get("status")
                for item in self.todos
            }
            user_skipped = {
                str(item.get("id") or "")
                for item in self.todos
                if item.get("status") == "skipped" and item.get("adjusted_by") == "user"
            }
            acknowledged_failure = False
            for item in todos:
                step_id = str(item.get("id") or "")
                status = item.get("status")
                if status == "completed" and previous_status.get(step_id) != "completed":
                    for command in item.get("required_commands", []):
                        receipt = (tuple(command["argv"]), command["cwd"])
                        if receipt not in self.successful_commands:
                            return self.version, f"步骤 {step_id} 所需命令尚未成功执行：{command['argv']}。"
                    step_accs = {
                        str(a).strip() for a in (item.get("acceptance_ids") or [])
                        if isinstance(a, str) and a.strip()
                    }
                    for crit in (item.get("acceptance_items") or []):
                        if isinstance(crit, dict) and isinstance(crit.get("id"), str) and crit["id"].strip():
                            step_accs.add(crit["id"].strip())
                    if step_accs:
                        for ev in self.acceptance_checks.values():
                            if ev.get("acceptance_id") in step_accs and ev.get("status") != "passed":
                                return (
                                    self.version,
                                    f"步骤 {step_id} 关联的验收项 {ev.get('acceptance_id')} 当前状态为 {ev.get('status')}，不能标为 completed。",
                                )
                if step_id in user_skipped and status in {"pending", "in_progress", "completed"}:
                    return self.version, f"步骤 {step_id} 已被用户跳过，不能恢复执行或标为已完成。"
                if (
                    self.unresolved_failures
                    and status == "completed"
                    and previous_status.get(step_id) != "completed"
                ):
                    failed_tools = "、".join(sorted(self.unresolved_failures))
                    return (
                        self.version,
                        f"存在未解决的工具执行失败（{failed_tools}），不能将步骤 {step_id} 标为 completed；请将失败步骤标为 failed（填写 reason），依赖它的后续步骤标为 skipped（填写 reason），或直接停止调用 write_todos 并向用户汇报真实结果。",
                    )
                if status in {"failed", "skipped"} and previous_status.get(step_id) != status:
                    acknowledged_failure = True
            if acknowledged_failure:
                self.unresolved_failures.clear()
            expansion_error = self.check_scope_expansion(self.authorized_scope, todos)
            if expansion_error:
                return self.version, expansion_error
            self._update_scope_version(todos)
            self.version += 1
            self.todos = [dict(item) for item in todos]
            self.revisions.append({
                "version": self.version,
                "scope_version": self.scope_version,
                "actor": "model",
                "action": "write_todos",
                "adopted_version": self.version,
                "step_count": len(self.todos),
            })
            return self.version, None

    def apply_user_adjustment(
        self,
        *,
        base_version: int,
        action: Literal["skip_step", "edit_step", "terminate_remaining", "reconfirm_requirement"],
        step_id: str | None = None,
        content: str | None = None,
        reason: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """在版本一致前提下应用用户的跳过、调整、终止或需求变更重新确认操作。"""
        with self._lock:
            if base_version != self.version:
                return None, f"计划版本已变更为 v{self.version}，请刷新后再操作。"
            if not self.todos:
                return None, "当前没有可调整的执行计划。"

            updated = [dict(item) for item in self.todos]
            summary = ""
            skipped_targets: list[tuple[dict[str, Any], str]] = []
            reconfirmed_note = ""
            if action == "skip_step":
                target = next((item for item in updated if item.get("id") == step_id), None)
                if target is None:
                    return None, f"未找到步骤 {step_id}。"
                if target.get("status") not in {"pending", "in_progress"}:
                    return None, "仅待执行或进行中的步骤可跳过；已完成结果保留。"
                skip_reason = reason or "用户跳过此步骤"
                target["status"] = "skipped"
                target["reason"] = skip_reason
                target["adjusted_by"] = "user"
                skipped_targets.append((target, skip_reason))
                summary = f"用户跳过步骤 {step_id}"
            elif action == "edit_step":
                target = next((item for item in updated if item.get("id") == step_id), None)
                if target is None:
                    return None, f"未找到步骤 {step_id}。"
                if target.get("status") != "pending":
                    return None, "仅待执行的步骤可调整内容。"
                if not content:
                    return None, "调整后的步骤内容不能为空。"
                target["content"] = content
                target["adjusted_by"] = "user"
                summary = f"用户调整步骤 {step_id}"
            elif action == "terminate_remaining":
                changed = 0
                term_reason = reason or "用户终止后续步骤"
                for item in updated:
                    if item.get("status") == "pending":
                        item["status"] = "skipped"
                        item["reason"] = term_reason
                        item["adjusted_by"] = "user"
                        skipped_targets.append((item, term_reason))
                        changed += 1
                self.terminated_by_user = True
                summary = f"用户终止剩余 {changed} 个待执行步骤"
            elif action == "reconfirm_requirement":
                reconfirmed_note = (content or reason or "").strip()
                if not reconfirmed_note:
                    return None, "重新确认交付前必须明确填写修改后的需求说明。"
                summary = f"用户修改需求并重新确认：{reconfirmed_note}"
            else:
                return None, "不支持的计划调整动作。"

            if action == "reconfirm_requirement":
                # 需求已变更：强制递增范围版本，使旧授权立即失效，并保留历史跳过审计记录。
                self.scope_version += 1
                self._scope_signature = self._scope_fingerprint(updated)
            else:
                self._update_scope_version(updated)

            self.version += 1
            if skipped_targets:
                for target, skip_reason in skipped_targets:
                    if self._record_skipped_required(
                        target,
                        updated,
                        reason=skip_reason,
                        plan_version=self.version,
                        scope_version=self.scope_version,
                    ):
                        summary += "（已记录必验步骤跳过并阻止交付）"
            elif action == "reconfirm_requirement":
                for item in self.skipped_required_steps:
                    if not item.get("reconfirmed_at_version"):
                        item["reconfirmed_at_version"] = self.version
                        item["reconfirm_note"] = reconfirmed_note
                self._refresh_delivery_block_reason()

            self.todos = updated
            self.pending_user_override = True
            self.revisions.append({
                "version": self.version,
                "scope_version": self.scope_version,
                "actor": "user",
                "action": action,
                "step_id": step_id,
                "reason": reconfirmed_note if action == "reconfirm_requirement" else (reason or ""),
                "adopted_version": None,
            })
            return {
                "plan_version": self.version,
                "scope_version": self.scope_version,
                "todos": [dict(item) for item in self.todos],
                "actor": "user",
                "action": action,
                "summary": summary,
                "delivery_blocked": self.delivery_blocked,
                "delivery_block_reason": self.delivery_block_reason,
                "skipped_required_steps": [dict(item) for item in self.skipped_required_steps],
            }, None

    def snapshot(self) -> dict[str, Any]:
        """返回当前计划版本与步骤副本，供暂停/接管事件与持久化使用。"""
        with self._lock:
            return {
                "plan_version": self.version,
                "scope_version": self.scope_version,
                "authorized_scope_version": self.authorized_scope_version,
                "authorized_scope": dict(self.authorized_scope) if self.authorized_scope else None,
                "todos": [dict(item) for item in self.todos],
                "terminated_by_user": self.terminated_by_user,
                "delivery_blocked": self.delivery_blocked,
                "delivery_block_reason": self.delivery_block_reason,
                "skipped_required_steps": [dict(item) for item in self.skipped_required_steps],
            }

    def restore(
        self,
        todos: list[dict[str, Any]],
        *,
        version: int = 0,
        scope_version: int | None = None,
        skipped_required_steps: list[dict[str, Any]] | None = None,
        delivery_blocked: bool = False,
        delivery_block_reason: str = "",
        authorized_scope: dict[str, Any] | None = None,
        authorized_scope_version: int = 0,
    ) -> None:
        """从持久化计划版本、检查点或接管调整恢复计划状态。"""
        with self._lock:
            self.version = max(version, 0)
            self.todos = [dict(item) for item in todos]
            self._scope_signature = self._scope_fingerprint(self.todos)
            if scope_version is not None:
                self.scope_version = max(scope_version, 0)
            else:
                # 仅在旧调用未显式传 scope_version 时兜底为 1，不把 plan_version 混作 scope_version。
                self.scope_version = 1 if self.todos else 0
            self.pending_user_override = any(
                item.get("adjusted_by") == "user" for item in self.todos
            )
            self.terminated_by_user = False
            self.unresolved_failures.clear()
            self.authorized_scope = dict(authorized_scope) if authorized_scope else None
            self.authorized_scope_version = max(authorized_scope_version, 0)
            self.skipped_required_steps = [
                dict(item) for item in (skipped_required_steps or []) if isinstance(item, dict)
            ]
            if not self.skipped_required_steps:
                for item in self.todos:
                    if item.get("status") == "skipped" and item.get("adjusted_by") == "user":
                        self._record_skipped_required(
                            item,
                            self.todos,
                            reason=str(item.get("reason") or "用户跳过必验步骤"),
                            plan_version=self.version,
                            scope_version=self.scope_version,
                        )
            if self.skipped_required_steps:
                self._refresh_delivery_block_reason()
            else:
                self.delivery_blocked = bool(delivery_blocked)
                self.delivery_block_reason = delivery_block_reason if self.delivery_blocked else ""

    def consume_prompt_guidance(self) -> str:
        """在下一次模型调用边界生成最新计划约束，并标记用户修改已被采用。"""
        with self._lock:
            if self.version == 0 or not self.todos:
                return ""
            had_override = self.pending_user_override
            if had_override:
                for rev in self.revisions:
                    if rev.get("actor") == "user" and rev.get("adopted_version") is None:
                        rev["adopted_version"] = self.version
                self.pending_user_override = False
            lines = [f"\n\n[当前执行计划 v{self.version}]", f"（授权范围版本 v{self.scope_version}）"]
            for item in self.todos:
                step_id = item.get("id", "")
                status = item.get("status", "pending")
                text = item.get("content", "")
                extra = f"（原因：{item['reason']}）" if item.get("reason") else ""
                lines.append(f"- [{status}] {step_id}: {text}{extra}")
            if self.delivery_blocked and self.delivery_block_reason:
                lines.append(f"交付已阻止：{self.delivery_block_reason}不得宣称任务可交付。")
            if self.terminated_by_user:
                lines.append("用户已终止后续步骤：不得再调用写操作、命令或外部通知，请立即汇总已完成内容。")
            elif had_override:
                lines.append("用户已调整执行计划：请严格按最新版本执行；已完成步骤与副作用保留，已跳过步骤不得执行，新步骤仍需逐次审批。")
            return "\n".join(lines)


@dataclass
class RunMetrics:
    """只保存本次运行的计数；工具并行执行时由锁保护累计值。"""

    model_calls: int = 0
    model_errors: int = 0
    model_duration_ms: int = 0
    input_tokens: int | None = 0
    output_tokens: int | None = 0
    total_tokens: int | None = 0
    cached_tokens: int | None = 0
    tool_calls: int = 0
    tool_errors: int = 0
    tool_duration_ms: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def record_model(self, usage: dict | None, duration_ms: int, *, error: bool = False) -> None:
        """一次模型请求只记一次；缺失的用量不能被后续已知请求补成假总数。"""
        with self._lock:
            self.model_calls += 1
            self.model_errors += int(error)
            self.model_duration_ms += duration_ms
            for key in ("input_tokens", "output_tokens", "total_tokens", "cached_tokens"):
                current = getattr(self, key)
                value = usage.get(key) if isinstance(usage, dict) else None
                setattr(self, key, current + value if current is not None
                        and isinstance(value, int) and value >= 0 else None)

    def record_tool(self, duration_ms: int, *, error: bool = False) -> None:
        """统计进入实际工具执行阶段的调用；审批拒绝不算工具执行。"""
        with self._lock:
            self.tool_calls += 1
            self.tool_errors += int(error)
            self.tool_duration_ms += duration_ms

    def snapshot(self) -> dict[str, int | None]:
        """取一次一致快照，供运行终态持久化。"""
        with self._lock:
            return {
                "model_calls": self.model_calls,
                "model_errors": self.model_errors,
                "model_duration_ms": self.model_duration_ms,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "total_tokens": self.total_tokens,
                "cached_tokens": self.cached_tokens,
                "tool_calls": self.tool_calls,
                "tool_errors": self.tool_errors,
                "tool_duration_ms": self.tool_duration_ms,
            }

# 各取值的含义：
#
# schedule：定时调度器触发（runtime/scheduler.py）。
# api：HTTP 层触发（runtime/server.py）。目前没有调用方，
#      桌面版的 WebSocket 端点会用这个值。
# cli：命令行或直接调用触发（runtime/runner.py）。
# lab：学习实验脚本触发（自己写的实验脚本）。


# ============================================================
# 2. Agent 运行时上下文
# ============================================================

@dataclass
class AgentContext:
    """
    单次 Agent 调用的上下文数据结构。

    在 graph.py 中通过：
        context_schema=AgentContext

    告诉 create_agent 使用该上下文结构。

    执行时通过：
        agent.invoke(..., context=AgentContext(...))

    将具体上下文传入 Agent。

    工具中可以通过：
        runtime.context

    访问当前上下文。

    注意：
        thread_id 不放在这里。

        thread_id 是 Checkpointer 使用的会话标识，
        应通过 config["configurable"]["thread_id"] 传入。
    """

    # --------------------------------------------------------
    # 1. 任务名称
    # --------------------------------------------------------

    # 当前任务的人类可读名称。
    # 主要用于日志、通知和任务追踪。
    #
    # 示例：
    # task_name="每日新闻汇总"
    # task_name="文件异常检查"
    #
    # 默认 manual，表示手动任务。
    task_name: str = "manual"

    # 当前任务使用的规范化项目路径；桌面端每轮独立传入，不修改进程全局配置。
    workspace: str | None = field(default=None, repr=False, compare=False)

    # --------------------------------------------------------
    # 2. 任务触发来源
    # --------------------------------------------------------

    # 当前任务是从哪儿触发的。
    #
    # 可选值见上面的 Trigger 定义：
    # cli：命令行触发。
    # api：HTTP API 触发。
    # schedule：定时调度器触发。
    # lab：实验脚本触发。
    #
    # 这里用 Trigger 类型做了取值约束，
    # 写错会在编辑时就提示。
    trigger: Trigger = "cli"

    # --------------------------------------------------------
    # 3. 写操作权限
    # --------------------------------------------------------

    # 是否允许当前任务执行写操作。
    #
    # True：允许写操作。
    # False：禁止写操作。
    #
    # 写操作例如：
    # - 修改或删除文件
    # - 发送消息
    # - 修改数据库
    #
    # 重要：
    # 此字段本身不会自动阻止写操作。
    # 必须由相关工具或中间件主动检查。
    #
    # 保留原代码默认值 True。
    # 无人值守场景建议考虑默认 False。
    allow_write: bool = True
    allow_external_read: bool = False
    execution_mode: ExecutionMode = "standard"

    # WebSocket 交互任务提供的单次工具授权回调。
    #
    # TaskGateMiddleware 用它区分「需要向用户请求确认」与「没有授权入口」。
    # EventBridgeMiddleware 在工具真正执行前调用它；回调会阻塞当前工作线程，
    # 直到用户响应、任务取消或请求超时。普通 Python / 定时任务不传此字段。
    approval_handler: Callable[[str, str, dict[str, Any]], bool] | None = field(
        default=None,
        repr=False,
        compare=False,
    )

    # --------------------------------------------------------
    # 4. 通知渠道
    # --------------------------------------------------------

    # 当前任务的通知渠道标识。
    #
    # 示例：
    # terminal：终端。
    # webhook：HTTP Webhook。
    #
    # 具体支持哪些渠道取决于通知模块。
    #
    # 与 RUNTIME.notify_channel 不同：
    # 这里表示单次任务的配置。
    #
    # 当前代码没有自动继承 RUNTIME 的值。
    notify_channel: str = "terminal"

    # 由执行入口注入，与审批等待、流消费器共用；不写入会话检查点。
    cancel_event: threading.Event | None = field(default=None, repr=False, compare=False)
    pause_event: threading.Event | None = field(default=None, repr=False, compare=False)

    # 本次执行的短生命周期标识。命令工具用它把审计记录关联到运行历史；
    # 不属于会话状态，不能写入 Checkpointer。
    run_id: str = field(default="", repr=False, compare=False)
    thread_id: str = field(default="", repr=False, compare=False)
    dev_task_id: str = field(default="", repr=False, compare=False)
    metrics: RunMetrics = field(default_factory=RunMetrics, repr=False, compare=False)
    # 托管入口用此回调即时保存最小调用轨迹；不进入 Checkpointer 或模型上下文。
    on_call_record: Callable[[dict[str, Any]], None] | None = field(
        default=None, repr=False, compare=False,
    )

    # 仅由桌面端“修复此检查”入口注入，不进入会话检查点。
    repair_session: RepairSession | None = field(default=None, repr=False, compare=False)
    command_results: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)
    command_check_details: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)
    # 明确要求单次开发命令或依赖安装时，校验失败、审批拒绝也消耗尝试次数。
    # 锁覆盖并行工具节点，避免两个调用同时通过检查；每轮由中间件重置。
    single_command: bool = field(default=False, repr=False, compare=False)
    single_install: bool = field(default=False, repr=False, compare=False)
    command_attempted: bool = field(default=False, repr=False, compare=False)
    command_attempt_lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)
    # edit_file 返回人类可读文本；这两个映射保存实际文件操作终态与备份 ID，
    # 防止中间件误判写入结果或从截断的预览文本中漏掉批量编辑的备份标识。
    edit_results: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    edit_backup_ids: dict[str, list[str]] = field(default_factory=dict, repr=False, compare=False)
    # 审批通道回填批准、拒绝、超时或取消，受控修复据此决定是否关闭。
    approval_results: dict[str, str] = field(default_factory=dict, repr=False, compare=False)
    approval_modified_args: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)
    # 由运行时入口注入；工具和中间件优先使用它，未注入时由 resolve_runtime_store 兜底。
    runtime_store: Any = field(default=None, repr=False, compare=False)
    plan_state: PlanState = field(default_factory=PlanState, repr=False, compare=False)
    plan_authorization: TaskPlanAuthorization | None = field(default=None, repr=False, compare=False)
    isolated_copy: Any = field(default=None, repr=False, compare=False)
    # P4：最近一次副本整体差异核对；未知文件阻止进入后续交付清单。
    change_audit: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    last_acceptance_report: dict[str, Any] | None = field(default=None, repr=False, compare=False)
    # 改后验证闸门（Verify-after-Edit）：记录本轮修改过的源码文件，
    # 在 run_command 验证通过前阻止模型直接宣布完成。
    verify_after_edit: bool = field(default=False, repr=False, compare=False)
    edited_code_files: list[str] = field(default_factory=list, repr=False, compare=False)
    pending_verify_after_edit: bool = field(default=False, repr=False, compare=False)
    verify_gate_reminded: bool = field(default=False, repr=False, compare=False)
    # 连续工具失败熔断计数（P3 防死循环空转保护）。
    consecutive_tool_failures: int = field(default=0, repr=False, compare=False)
    consecutive_write_todos_failures: int = field(default=0, repr=False, compare=False)
    last_failed_tool: str = field(default="", repr=False, compare=False)
    same_tool_failures: int = field(default=0, repr=False, compare=False)
    max_consecutive_tool_failures: int = field(default=5, repr=False, compare=False)
    max_same_tool_failures: int = field(default=3, repr=False, compare=False)
    succeeded_tool_signatures: dict[str, int] = field(default_factory=dict, repr=False, compare=False)
    loop_guard_hits: int = field(default=0, repr=False, compare=False)
    force_final_answer: bool = field(default=False, repr=False, compare=False)
    consecutive_schema_errors: int = field(default=0, repr=False, compare=False)
    max_consecutive_schema_errors: int = field(default=8, repr=False, compare=False)
    # 审批等待中的工具调用。取消可在图提交 ToolMessage 前中断流消费器；
    # 此字段让消费器在关闭流后补偿持久化对应结果，避免污染会话协议。
    pending_approval_tool_call: dict[str, str] | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    # 单次运行硬预算覆盖与上下文调试快照；不写入 Checkpointer。
    max_run_tokens: int | None = field(default=None, repr=False, compare=False)
    max_run_cost_usd: float | None = field(default=None, repr=False, compare=False)
    max_run_duration_seconds: int | None = field(default=None, repr=False, compare=False)
    approval_wait_ms: int = field(default=0, repr=False, compare=False)
    max_tool_calls: int | None = field(default=None, repr=False, compare=False)
    # P5.4：任务级累计用量基线（跨探索与续跑），由运行时从 dev_tasks 恢复。
    task_baseline_usage: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    run_started_at: float = field(default_factory=time.time, repr=False, compare=False)
    budget_exhausted_reason: str = field(default="", repr=False, compare=False)
    abort_reason: str = field(default="", repr=False, compare=False)
    pause_reason: str = field(default="", repr=False, compare=False)
    write_blocked_reason: str = field(default="", repr=False, compare=False)
    context_debug: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)
    # Phase 1 效率与缓存优化：单次 Run 固定工具分流档位与按需只增不减解锁集合。
    tool_profile: str = field(default="", repr=False, compare=False)
    base_tool_names: frozenset[str] | None = field(default=None, repr=False, compare=False)
    unlocked_tools: set[str] = field(default_factory=set, repr=False, compare=False)
    # B3：工具发现轨迹埋点（记录 query、候选与本次解锁项，最多保留 20 条）。
    tool_discovery_log: list[dict[str, Any]] = field(default_factory=list, repr=False, compare=False)
    # Phase 4：独立只读审查子 Agent 最近一次审查摘要（仅作提示，不替代运行时闸门）。
    last_code_review: str = field(default="", repr=False, compare=False)
    # Phase 8：本轮图片附件相对路径列表（仅存工作区路径引用，不存 base64、不写入长期记忆）。
    attachments: list[str] = field(default_factory=list, repr=False, compare=False)
    # 长上下文工作记忆：按工作区隔离的文件摘要、关键约束，文件变更时自动标脏要求重读。
    observed_workspace: str = field(default="", repr=False, compare=False)
    file_digests: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False, compare=False)
    key_constraints: list[str] = field(default_factory=list, repr=False, compare=False)
    _abort_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _abort_callbacks: dict[int, Callable[[], None]] = field(default_factory=dict, init=False, repr=False, compare=False)
    _abort_seq: int = field(default=0, init=False, repr=False, compare=False)
    _cleanup_callbacks: list[Callable[[], None]] = field(default_factory=list, init=False, repr=False, compare=False)

    def task_budget_summary(self) -> dict[str, Any]:
        """P5.4：汇总任务级总预算（含探索与续跑基线 + 本轮累计），显式给出剩余量；费用未知不得为 0。"""
        from .config import MODEL, RUNTIME
        from .verification import calibrated_task_budget_limits, compute_budget_summary

        base = self.task_baseline_usage or {}
        base_limits = base.get("budget_limits") if isinstance(base.get("budget_limits"), dict) else {}
        limits = calibrated_task_budget_limits(
            max_model_calls=base_limits.get("max_model_calls") or RUNTIME.max_model_calls,
            max_tool_calls=self.max_tool_calls if self.max_tool_calls is not None else base_limits.get("max_tool_calls"),
            max_run_tokens=self.max_run_tokens if self.max_run_tokens is not None else base_limits.get("max_run_tokens"),
            max_run_cost_usd=self.max_run_cost_usd if self.max_run_cost_usd is not None else base_limits.get("max_run_cost_usd"),
            max_run_duration_seconds=(
                self.max_run_duration_seconds
                if self.max_run_duration_seconds is not None
                else base_limits.get("max_run_duration_seconds")
            ),
        )
        snap = self.metrics.snapshot()
        cur_model = int(snap.get("model_calls") or 0)
        cur_tool = int(snap.get("tool_calls") or 0)
        base_model = int(base.get("used_model_calls") or 0)
        base_tool = int(base.get("used_tool_calls") or 0)

        cur_tokens = snap.get("total_tokens")
        base_tokens = base.get("used_tokens")
        if base_model > 0 and base_tokens is None:
            total_tokens: int | None = None
        elif cur_model > 0 and cur_tokens is None:
            total_tokens = None
        else:
            total_tokens = int(base_tokens or 0) + int(cur_tokens or 0)

        wall_ms = int((time.time() - float(self.run_started_at or time.time())) * 1000)
        active_wall_ms = max(0, wall_ms - max(0, int(self.approval_wait_ms or 0)))
        elapsed_ms = max(
            active_wall_ms,
            int(snap.get("model_duration_ms") or 0) + int(snap.get("tool_duration_ms") or 0),
        )
        total_duration_ms = int(base.get("used_duration_ms") or 0) + max(0, elapsed_ms)

        cur_cost: float | None = None
        cur_cost_known = False
        in_tok = snap.get("input_tokens")
        out_tok = snap.get("output_tokens")
        if cur_model > 0 and isinstance(in_tok, int) and isinstance(out_tok, int):
            from runtime.storage import estimate_run_cost

            est = estimate_run_cost(
                provider=MODEL.provider,
                model=MODEL.model,
                input_tokens=in_tok,
                output_tokens=out_tok,
            )
            if est is not None:
                cur_cost = est
                cur_cost_known = True

        base_cost = base.get("used_cost_usd")
        base_cost_known = bool(base.get("cost_known"))
        if base_model == 0:
            total_cost = cur_cost if cur_cost_known else None
            total_cost_known = cur_cost_known
        elif cur_model == 0:
            total_cost = float(base_cost) if base_cost_known and base_cost is not None else None
            total_cost_known = bool(base_cost_known and base_cost is not None)
        elif base_cost_known and cur_cost_known and base_cost is not None and cur_cost is not None:
            total_cost = float(base_cost) + float(cur_cost)
            total_cost_known = True
        else:
            total_cost = None
            total_cost_known = False

        return compute_budget_summary(
            limits,
            used_model_calls=base_model + cur_model,
            used_tool_calls=base_tool + cur_tool,
            used_tokens=total_tokens,
            used_duration_ms=total_duration_ms,
            used_cost_usd=total_cost,
            cost_known=total_cost_known,
        )

    def plan_permission_preview(self) -> dict[str, Any]:
        """按本轮实际预算生成计划权限预览；若当前范围版本已获批则标明授权 ID。"""
        from .config import RUNTIME

        budget_summary = self.task_budget_summary()
        preview = self.plan_state.permission_preview(
            max_model_calls=budget_summary["max_model_calls"],
            max_run_tokens=budget_summary["max_run_tokens"],
            max_run_cost_usd=budget_summary["max_run_cost_usd"],
            max_run_duration_seconds=budget_summary["max_run_duration_seconds"],
            budget_summary=budget_summary,
        )
        auth = self.plan_authorization
        base_scope = (
            auth.scope_dict()
            if auth is not None
            else (self.plan_state.authorized_scope if self.plan_state.authorized_scope else None)
        )
        base_scope_version = (
            auth.scope_version
            if auth is not None
            else self.plan_state.authorized_scope_version
        )
        if base_scope is not None:
            current_scope = PlanState.scope_summary(self.plan_state.snapshot()["todos"])
            base_paths = set(base_scope.get("write_paths") or [])
            cur_paths = set(current_scope.get("write_paths") or [])
            base_cmds = {
                (tuple(c.get("argv") or ()), str(c.get("cwd") or "."))
                for c in (base_scope.get("required_commands") or [])
                if isinstance(c, dict)
            }
            cur_cmds = {
                (tuple(c.get("argv") or ()), str(c.get("cwd") or "."))
                for c in (current_scope.get("required_commands") or [])
                if isinstance(c, dict)
            }
            base_targets = set(base_scope.get("acceptance_targets") or [])
            cur_targets = set(current_scope.get("acceptance_targets") or [])
            added_paths = sorted(cur_paths - base_paths)
            removed_paths = sorted(base_paths - cur_paths)
            added_cmds = [{"argv": list(a), "cwd": c} for a, c in sorted(cur_cmds - base_cmds)]
            removed_cmds = [{"argv": list(a), "cwd": c} for a, c in sorted(base_cmds - cur_cmds)]
            added_targets = sorted(cur_targets - base_targets)
            removed_targets = sorted(base_targets - cur_targets)
            has_diff = bool(
                added_paths or removed_paths or added_cmds or removed_cmds or added_targets or removed_targets
            )
            preview["permission_diff"] = {
                "base_scope_version": base_scope_version,
                "has_diff": has_diff,
                "added_write_paths": added_paths,
                "removed_write_paths": removed_paths,
                "added_commands": added_cmds,
                "removed_commands": removed_cmds,
                "added_targets": added_targets,
                "removed_targets": removed_targets,
            }
        if auth is not None and auth.revoked:
            preview["approved"] = False
            preview["revoked"] = True
            preview["authorization_id"] = auth.authorization_id
            preview["revoke_reason"] = auth.revoked_reason
            preview["additional_approvals"] = [
                item for item in preview.get("additional_approvals", [])
                if not item.startswith("批准本范围前仍须逐次审批")
            ]
            preview["additional_approvals"].insert(0, "当前开发计划授权已撤销或失效：所有写入与命令已禁止或须重新审批")
        elif (
            auth is not None
            and not auth.revoked
            and not preview.get("delivery_blocked")
            and auth.scope_version > 0
            and auth.scope_version == preview.get("scope_version")
        ):
            preview["approved"] = True
            preview["revoked"] = False
            preview["authorization_id"] = auth.authorization_id
            preview["authorized_scope_version"] = auth.scope_version
            preview["additional_approvals"] = [
                item for item in preview.get("additional_approvals", [])
                if not item.startswith("批准本范围前仍须逐次审批")
            ]
            preview["additional_approvals"].insert(
                0,
                "已授权：隔离副本内候选非关键文件写入与已锁定命令自动放行（逐次核对摘要并记账）",
            )
            if self.isolated_copy is not None:
                preview["isolated_copy_root"] = str(getattr(self.isolated_copy, "copy_root", ""))
                runtime_env = getattr(self.isolated_copy, "runtime_env", None)
                if runtime_env is not None and hasattr(runtime_env, "summary"):
                    preview["runtime_env"] = runtime_env.summary()
        return preview

    def persist_plan_version(self, *, actor: str, action: str, summary: str = "") -> str | None:
        """将当前计划版本与任务状态持久化到 runtime_store（若已注入）。"""
        store = self.runtime_store
        if store is None or not self.run_id or not hasattr(store, "record_plan_version"):
            return None
        snap = self.plan_state.snapshot()
        if snap["plan_version"] <= 0:
            return None
        preview = self.plan_permission_preview()
        task_id = store.record_plan_version(
            task_id=self.dev_task_id or None,
            run_id=self.run_id,
            thread_id=self.thread_id,
            workspace=str(self.workspace) if self.workspace else "",
            title=self.task_name or "开发任务",
            plan_version=snap["plan_version"],
            scope_version=snap["scope_version"],
            actor=actor,
            action=action,
            summary=summary,
            todos=snap["todos"],
            permission_preview=preview,
            skipped_required_steps=snap["skipped_required_steps"],
            delivery_blocked=snap["delivery_blocked"],
            delivery_block_reason=snap["delivery_block_reason"],
            authorized_scope_version=snap["authorized_scope_version"],
            authorized_scope=snap["authorized_scope"],
        )
        if task_id:
            self.dev_task_id = task_id
        if hasattr(store, "replace_task_items") and snap["todos"]:
            store.replace_task_items(self.run_id, snap["todos"])
        return task_id

    def sync_observation_workspace(self, workspace: Path | str | None) -> bool:
        """校验当前工作区是否切换；跨工作区时清空旧文件摘要与约束，禁止复用旧内容。"""
        ws_key = str(Path(workspace).expanduser().resolve()) if workspace else ""
        if self.observed_workspace and ws_key and self.observed_workspace != ws_key:
            self.file_digests.clear()
            self.key_constraints.clear()
            self.observed_workspace = ws_key
            return True
        if ws_key and not self.observed_workspace:
            self.observed_workspace = ws_key
        return False

    @staticmethod
    def _compute_file_digest(target: Path) -> str | None:
        try:
            if not target.is_file():
                return None
            h = hashlib.sha256()
            with target.open("rb") as handle:
                while chunk := handle.read(65_536):
                    h.update(chunk)
            return h.hexdigest()[:16]
        except OSError:
            return None

    def record_file_digest(self, workspace: Path | str | None, rel_path: str) -> str | None:
        """记录工作区内已读文件的 SHA-256 摘要，用于后续变更检测与长上下文压缩保留。"""
        if not workspace or not rel_path:
            return None
        ws = Path(workspace).expanduser().resolve()
        self.sync_observation_workspace(ws)
        try:
            target = (ws / rel_path).resolve()
            if not target.is_relative_to(ws) or not target.is_file():
                return None
            rel = str(target.relative_to(ws))
        except OSError:
            return None
        digest = self._compute_file_digest(target)
        if digest is None:
            return None
        self.file_digests[rel] = {"sha256": digest, "workspace": str(ws)}
        return digest

    def detect_stale_files(self, workspace: Path | str | None) -> list[str]:
        """比对已记录文件摘要与当前磁盘内容，返回已变化或被删除的文件路径列表。"""
        if not workspace or not self.file_digests:
            return []
        ws = Path(workspace).expanduser().resolve()
        if self.sync_observation_workspace(ws):
            return []
        stale: list[str] = []
        for rel, meta in list(self.file_digests.items()):
            if meta.get("workspace") != str(ws):
                self.file_digests.pop(rel, None)
                continue
            current = self._compute_file_digest((ws / rel).resolve())
            if current is None or current != meta.get("sha256"):
                stale.append(rel)
        return sorted(stale)

    def record_constraint(self, note: str) -> None:
        cleaned = " ".join((note or "").split()).strip()
        if not cleaned:
            return
        if cleaned not in self.key_constraints:
            self.key_constraints.append(cleaned[:160])
            if len(self.key_constraints) > 10:
                self.key_constraints = self.key_constraints[-10:]

    def register_abort(self, callback: Callable[[], None]) -> Callable[[], None]:
        """登记活跃同步调用的中止回调；若已取消则立即触发。"""
        with self._abort_lock:
            if self.cancel_event is not None and self.cancel_event.is_set():
                already_cancelled = True
                token = None
            else:
                already_cancelled = False
                self._abort_seq += 1
                token = self._abort_seq
                self._abort_callbacks[token] = callback
        if already_cancelled:
            try:
                callback()
            except Exception:
                pass
            return lambda: None

        def unregister() -> None:
            with self._abort_lock:
                self._abort_callbacks.pop(token, None)

        return unregister

    def register_cleanup(self, callback: Callable[[], None]) -> None:
        """登记运行结束时的资源清理回调。"""
        with self._abort_lock:
            self._cleanup_callbacks.append(callback)

    def abort_active(self, *, set_cancel: bool = True) -> None:
        """立即触发所有活跃同步调用的中止回调；仅取消时置位 cancel_event，撤销/暂停可只停子进程。"""
        if set_cancel and self.cancel_event is not None:
            self.cancel_event.set()
        with self._abort_lock:
            callbacks = list(self._abort_callbacks.values())
        for callback in callbacks:
            try:
                callback()
            except Exception:
                pass

    def close(self) -> None:
        """释放本轮运行绑定的传输与临时资源。"""
        with self._abort_lock:
            cleanups = list(self._cleanup_callbacks)
            self._cleanup_callbacks.clear()
            self._abort_callbacks.clear()
        for callback in reversed(cleanups):
            try:
                callback()
            except Exception:
                pass


def resolve_runtime_store(ctx: object | None = None) -> Any:
    """优先使用上下文注入的存储实例；兼容未传上下文的直接工具单测。"""
    injected = getattr(ctx, "runtime_store", None)
    if injected is not None:
        return injected
    from runtime.storage import get_runtime_store

    return get_runtime_store()

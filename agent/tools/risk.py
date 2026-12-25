"""登记工具风险等级，并在工具清单装配时检查登记是否完整。

风险信息集中放在这里，供工具注册表和 TaskGateMiddleware 共用。
这样新增、重命名或删除工具时，只需维护一份风险表；清单遗漏会在
Agent 启动阶段尽早报错，不会因为漏改另一份写工具名单而绕过只读闸门。
"""

from __future__ import annotations

from typing import Any, Iterable, Literal


# Literal 把合法的风险等级写进类型提示：编辑器和静态类型检查器可以
# 提前发现拼写错误。运行时仍需用下面的 RISK_LEVELS 再检查一次，
# 因为 Python 的类型标注本身不会阻止错误字符串进入字典。
ToolRiskLevel = Literal[
    "read_only",
    "internal_state",
    "persistent_state_write",
    "workspace_write",
    "workspace_command",
    "external_effect",
    "external_read",
    "capability_config",
    "git_write",
]
PermissionDecision = Literal["allow", "require_approval", "deny"]

# RISK_LEVELS 是运行时校验使用的合法值集合。
# frozenset 表示这组允许值定义后不应再被调用方修改。
RISK_LEVELS: frozenset[str] = frozenset({
    "read_only",
    "internal_state",
    "persistent_state_write",
    "workspace_write",
    "workspace_command",
    "external_effect",
    "external_read",
    "capability_config",
    "git_write",
})

# 工具名到风险等级的映射，是权限策略读取风险信息的唯一来源。
#
# read_only：只读取工作区数据，不修改文件，也不向外部发送信息。
# internal_state：只更新当前 Agent 运行中的内部任务状态。
# persistent_state_write：修改应用自己的持久数据，例如长期记忆。
# workspace_write：会在 Agent 工作目录内创建或修改文件。
# external_effect：会向项目外部发送通知等信息，产生外部副作用。
# external_read：把指定的公开仓库名或问题发送到外部服务读取资料。
#
# 新增工具时，在工具清单中注册后也要在这里登记；不要再另建一份
# WRITE_TOOLS 名单，否则两份名单可能逐渐不一致。
TOOL_RISK_LEVELS: dict[str, ToolRiskLevel] = {
    # 只读文件工具：可在只读任务中直接使用。
    "list_files": "read_only",
    "directory_tree": "read_only",
    "search_files": "read_only",
    "search_text": "read_only",
    "search_knowledge": "read_only",
    "read_file": "read_only",
    "read_json": "read_only",
    "read_csv": "read_only",
    "read_docx": "read_only",
    "read_xlsx": "read_only",
    "read_pdf": "read_only",
    "ocr_document": "read_only",
    "file_info": "read_only",
    "list_file_backups": "read_only",
    "list_memories": "read_only",
    "inspect_project_entries": "read_only",
    "trace_call_path": "read_only",
    "analyze_feature_impact": "read_only",
    "code_outline": "read_only",
    "find_symbol": "read_only",
    "repo_map": "read_only",
    "batch_search_text": "read_only",
    "git_status": "read_only",
    "git_diff": "read_only",
    "review_copy_changes": "read_only",
    "git_log": "read_only",
    "explore_codebase": "read_only",
    "review_changes": "read_only",
    "search_tools": "read_only",
    "list_scheduled_tasks": "read_only",

    # 长期记忆写入：不修改项目文件，但会改变跨会话持久状态。
    "save_memory": "persistent_state_write",
    "delete_memory": "persistent_state_write",

    # 文件写入工具：会修改 data/ 沙箱内的项目数据。
    "write_file": "workspace_write",
    "write_docx": "workspace_write",
    "write_xlsx": "workspace_write",
    "append_file": "workspace_write",
    "save_json": "workspace_write",
    "generate_chart": "workspace_write",
    "create_directory": "workspace_write",
    "copy_file": "workspace_write",
    "move_file": "workspace_write",
    "delete_file": "workspace_write",
    "copy_directory": "workspace_write",
    "move_directory": "workspace_write",
    "delete_directory": "workspace_write",
    "edit_file": "workspace_write",
    "edit_files": "workspace_write",
    "restore_file_backup": "workspace_write",

    # 受控开发命令可能启动本地子进程；即使旧入口传入 allow_write，
    # 也必须在交互式工作台逐次批准。
    "run_command": "workspace_command",
    "install_python_dependency": "workspace_command",
    "run_local_acceptance": "workspace_command",
    "start_local_preview": "workspace_command",
    "stop_local_preview": "workspace_command",

    # 通知工具：可能向 webhook 接收方投递消息。
    "notify": "external_effect",
    "notify_summary": "external_effect",
    "deepwiki_structure": "external_read",
    "deepwiki_question": "external_read",
    "github_source": "external_read",
    "call_mcp_tool": "external_read",
    "read_mcp_resource": "external_read",
    "get_mcp_prompt": "external_read",
    "web_search": "external_read",
    "fetch_web_page": "external_read",
    # 自主扩展能力（安装 Skill、配置 MCP Server）：高风险配置变更，必须逐次审批。
    "install_skill": "capability_config",
    "configure_mcp_server": "capability_config",
    "save_scheduled_task": "capability_config",
    "update_scheduled_task": "capability_config",
    "delete_scheduled_task": "capability_config",
    "run_scheduled_task": "capability_config",

    # 受控 Git 变更工具：高风险逐次审批，不得加入会话级放行。
    "git_stage": "git_write",
    "git_commit": "git_write",
    "git_branch": "git_write",
}

# 中间件提供的内部状态工具不属于 Agent 的业务工具清单，单独登记，
# 避免它们被外部副作用闸门误判为未登记工具。不要在这里登记任意业务工具。
INTERNAL_TOOL_RISK_LEVELS: dict[str, ToolRiskLevel] = {
    "write_todos": "internal_state",
}


# 仅本地工作区写入与持久记忆写入允许在交互会话内由用户显式选择“本会话允许同类”。
# 命令执行、外部通知、联网读取以及下方显式列出的高风险工具即使在交互模式也必须保持逐次审批。
SESSION_APPROVABLE_RISK_LEVELS: frozenset[str] = frozenset({
    "workspace_write",
    "persistent_state_write",
})

# P3.3：安装依赖、删除文件/目录、关键能力配置变更及 Git 写入始终必须单独逐次审批，
# 既不得授予会话级放行，也不得被开发计划授权自动放行。
ALWAYS_PER_CALL_APPROVAL_TOOLS: frozenset[str] = frozenset({
    "delete_file",
    "delete_directory",
    "install_python_dependency",
    "run_local_acceptance",
    "start_local_preview",
    "stop_local_preview",
    "install_skill",
    "configure_mcp_server",
    "save_scheduled_task",
    "update_scheduled_task",
    "delete_scheduled_task",
    "run_scheduled_task",
    "git_stage",
    "git_commit",
    "git_branch",
})

# 关键配置文件名与敏感目录段：即便出现在计划候选写路径中，也不得由计划授权自动放行，
# 必须退回单独逐次审批，防止模型静默篡改依赖清单、锁文件、密钥环境、工作区规则或部署配置。
_CRITICAL_CONFIG_FILENAMES: frozenset[str] = frozenset({
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "uv.lock",
    "poetry.lock",
    "pipfile",
    "pipfile.lock",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "cargo.toml",
    "cargo.lock",
    "go.mod",
    "go.sum",
    ".env",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "mcp.json",
    "tauri.conf.json",
    "alembic.ini",
    "dockerfile",
    "docker-compose.yml",
    "docker-compose.yaml",
    "makefile",
    ".gitlab-ci.yml",
})
_CRITICAL_CONFIG_DIR_PARTS: frozenset[str] = frozenset({
    ".axu",
    ".github",
    ".gitlab",
    "terraform",
    "alembic",
    "migrations",
    "migration",
    "deploy",
    "deployment",
    "infra",
})
_NON_CRITICAL_ENV_TEMPLATES: frozenset[str] = frozenset({
    ".env.example",
    ".env.sample",
    ".env.template",
})


def is_critical_config_path(rel_posix: str) -> bool:
    """判断工作区内相对路径是否属于关键配置文件（依赖/锁文件/环境密钥/规则/CI/部署）。"""
    if not isinstance(rel_posix, str) or not rel_posix.strip():
        return False
    normalized = rel_posix.replace("\\", "/").strip().strip("/")
    if not normalized:
        return False
    parts = [part.lower() for part in normalized.split("/") if part and part != "."]
    if not parts:
        return False
    if any(part in _CRITICAL_CONFIG_DIR_PARTS for part in parts[:-1]):
        return True
    name = parts[-1]
    if name in _NON_CRITICAL_ENV_TEMPLATES:
        return False
    if name in _CRITICAL_CONFIG_FILENAMES:
        return True
    if name.startswith(".env.") or name.endswith(".env"):
        return True
    if name.startswith("requirements") and name.endswith(".txt"):
        return True
    if name.endswith((".pem", ".key", ".secret")):
        return True
    return False


def supports_session_approval(tool_name: str | None) -> bool:
    """判断工具是否允许在交互会话内授予同类放行。"""
    if not tool_name or tool_name in ALWAYS_PER_CALL_APPROVAL_TOOLS:
        return False
    return TOOL_RISK_LEVELS.get(tool_name) in SESSION_APPROVABLE_RISK_LEVELS


def session_approval_key(
    tool_name: str | None,
    args: dict[str, Any] | None = None,
) -> str | None:
    """计算会话级审批放行键。

    - `workspace_write` / `persistent_state_write` 等允许同类放行的工具沿用工具名；
    - `fetch_web_page` 仅在合法公开 http(s) URL 时按规范化 origin（`scheme://host[:port]`）
      授予同域名只读放行，绝不放开整类 `external_read` 或跨域名/回环内网地址。
    """
    if not tool_name or tool_name in ALWAYS_PER_CALL_APPROVAL_TOOLS:
        return None
    if tool_name == "fetch_web_page":
        import ipaddress
        from urllib.parse import urlparse

        raw_url = args.get("url") if isinstance(args, dict) else None
        if not isinstance(raw_url, str) or not raw_url.strip():
            return None
        parsed = urlparse(raw_url.strip())
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower().rstrip(".")
        if scheme not in {"http", "https"} or not host or parsed.username or parsed.password:
            return None
        if host == "localhost" or host.endswith(".localhost"):
            return None
        try:
            ip = ipaddress.ip_address(host)
            if not ip.is_global:
                return None
        except ValueError:
            pass
        port = parsed.port
        origin = f"{scheme}://{host}:{port}" if port and not (
            (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
        ) else f"{scheme}://{host}"
        return f"fetch_web_page:{origin}"
    if supports_session_approval(tool_name):
        return tool_name
    return None


# 仅对标量路径/文本/通知/记忆工具开放审批时修改参数；
# 差异编辑快照工具、命令工具与联网工具保持不可改，避免预览与实际执行脱节。
EDITABLE_APPROVAL_FIELDS: dict[str, frozenset[str]] = {
    "write_file": frozenset({"path", "content"}),
    "append_file": frozenset({"path", "content"}),
    "save_json": frozenset({"path", "data_json"}),
    "create_directory": frozenset({"path"}),
    "copy_file": frozenset({"source", "destination", "overwrite"}),
    "move_file": frozenset({"source", "destination", "overwrite"}),
    "delete_file": frozenset({"path"}),
    "copy_directory": frozenset({"source", "destination", "overwrite"}),
    "move_directory": frozenset({"source", "destination", "overwrite"}),
    "delete_directory": frozenset({"path", "recursive"}),
    "save_memory": frozenset({"content", "scope", "kind", "ttl_days"}),
    "notify": frozenset({"title", "message", "channel"}),
    "notify_summary": frozenset({"title", "summary", "channel"}),
}


def supports_approval_arg_edit(tool_name: str | None) -> bool:
    """判断工具是否允许在审批卡片中微调参数。"""
    return bool(tool_name and tool_name in EDITABLE_APPROVAL_FIELDS)


def sanitize_modified_approval_args(
    tool_name: str | None,
    modified_args: object,
) -> dict[str, Any] | None:
    """校验并过滤审批时提交的修改参数；非法工具、字段或类型抛 ValueError。"""
    if not tool_name or tool_name not in EDITABLE_APPROVAL_FIELDS:
        raise ValueError("该工具不支持在审批时修改参数")
    if not isinstance(modified_args, dict) or not modified_args:
        raise ValueError("modified_args 必须是非空对象")
    allowed = EDITABLE_APPROVAL_FIELDS[tool_name]
    cleaned: dict[str, Any] = {}
    for key, value in modified_args.items():
        if key not in allowed:
            raise ValueError(f"参数 {key} 不允许在审批时修改")
        if key == "overwrite":
            if type(value) is not bool:
                raise ValueError("overwrite 必须是布尔值")
        elif key == "ttl_days":
            if value is not None and type(value) is not int:
                raise ValueError("ttl_days 必须是整数或 null")
        else:
            if not isinstance(value, str):
                raise ValueError(f"参数 {key} 必须是字符串")
        cleaned[key] = value
    return cleaned


def decide_tool_permission(
    tool_name: str | None,
    *,
    allow_write: bool,
    allow_external_read: bool = False,
    execution_mode: str = "standard",
    has_active_plan: bool = False,
    has_plan_authorization: bool = False,
) -> PermissionDecision:
    """按工具风险等级给出统一的权限决策。

    返回值分三种：
        allow：工具可以进入执行阶段。
        require_approval：工具有副作用，需为本次调用取得授权。
        deny：工具没有风险登记，按默认拒绝处理。

    `allow_write` 是旧入口使用的整轮授权开关。为了兼容 Python API、
    定时任务和旧版 WebSocket 客户端，显式设为 True 时仍放行工具；
    当前桌面工作台不发送这个开关，而是通过 `approval_handler` 对有副作用的
    工具逐次确认。未分类工具即使有旧入口的整轮授权也始终拒绝。
    用户显式选择 `allow_all`（完全允许）时直接放行已登记工具；
    非 `allow_all` 模式下绑定计划授权（`has_plan_authorization=True`）时，
    有副作用工具必须逐次核对任务边界并记录批准依据。
    """
    name = tool_name or ""
    risk_level = TOOL_RISK_LEVELS.get(name)
    if risk_level is None:
        risk_level = INTERNAL_TOOL_RISK_LEVELS.get(name)
    # 未登记工具没有经过风险审查；旧入口的整轮写权限也不能代替登记。
    if risk_level is None:
        return "deny"
    if execution_mode == "readonly" and risk_level not in {"read_only", "internal_state"}:
        return "deny"
    if risk_level in {"read_only", "internal_state"}:
        return "allow"
    if execution_mode == "allow_all":
        return "allow"
    if has_plan_authorization:
        return "require_approval"
    if risk_level == "external_read" and allow_external_read:
        return "allow"
    # 命令执行不能被旧的整轮 allow_write 绕过：它只在工作台获得本次授权
    # 后才会执行；没有 approval_handler 的入口默认拒绝。
    if risk_level in {"workspace_command", "external_read", "capability_config", "git_write"}:
        return "require_approval"
    if execution_mode == "strict":
        return "require_approval"
    # 旧入口显式授权整轮写操作时，保持既有文件/通知兼容语义。
    if allow_write:
        return "allow"
    return "require_approval"


def validate_tool_risk_levels(
    tools: Iterable[object],
    risk_levels: dict[str, str] = TOOL_RISK_LEVELS,
) -> None:
    """检查工具清单与风险表是否一一对应。

    参数：
        tools：最终传给 Agent 的工具对象集合；每个对象都应有非空 `name`。
        risk_levels：工具名到风险等级的映射。默认使用本模块的正式登记表；
            暴露此参数也便于调用方单独校验其他清单或验证错误情形。

    校验内容：
        1. 工具都有可用名称，且名称不重复。
        2. 工具清单中的每个名称都登记了风险等级。
        3. 风险表中没有已从工具清单移除或改名的旧条目。
        4. 每个等级都属于 RISK_LEVELS。

    抛出：
        RuntimeError：发现任何登记差异。工具注册表在模块导入时调用本函数，
        因此错误会在启动阶段暴露，而不是等到 Agent 尝试执行工具时才出现。
    """
    # 先取出名字，保留列表用于之后检测重复项。
    names = [getattr(tool, "name", None) for tool in tools]
    if any(not isinstance(name, str) or not name for name in names):
        raise RuntimeError("工具清单中存在没有有效 name 的工具")

    # 转成集合用于比较两份清单；转换前先检查长度，避免集合去重掩盖重复注册。
    tool_names = set(names)
    if len(names) != len(tool_names):
        raise RuntimeError("工具清单中存在重复名称")

    # missing 表示工具已经注册，但忘了声明权限等级。
    # stale 表示工具已被删除或改名，风险表却还留着旧名字。
    missing = tool_names - risk_levels.keys()
    stale = risk_levels.keys() - tool_names

    # 静态类型标注不能防止运行时拼错字符串，所以仍检查每个等级。
    invalid = {
        name: level for name, level in risk_levels.items()
        if level not in RISK_LEVELS
    }

    if missing or stale or invalid:
        details = []
        if missing:
            details.append(f"缺少风险等级: {sorted(missing)}")
        if stale:
            details.append(f"风险表中有未注册工具: {sorted(stale)}")
        if invalid:
            details.append(f"存在未知风险等级: {invalid}")
        raise RuntimeError("工具风险登记不完整；" + "；".join(details))

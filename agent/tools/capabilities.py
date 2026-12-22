"""Agent 自主扩展能力工具：受控安装 Skill 与配置 MCP Server。

两个工具均在 TOOL_RISK_LEVELS 中登记为高风险（capability_config），
不加入 SESSION_APPROVABLE_RISK_LEVELS，每次调用必须由用户逐次审批。
"""

from __future__ import annotations

import json
import re
import sys
from typing import Any, Literal
from urllib.parse import urlparse

from langchain.tools import ToolRuntime
from langchain_core.tools import tool

from ..context import AgentContext, get_current_context

from ..mcp import normalize_mcp_server, upsert_mcp_server
from ..redaction import redact_sensitive_text
from ..sandbox import is_os_sandbox_supported
from ..skills import (
    MAX_SKILL_BYTES,
    _parse_skill_content,
    _validate_skill_id,
    install_external_skill,
    save_custom_skill,
    set_skill_enabled,
)
from . import files as files_mod
from . import web as web_mod

# 仅允许 ${ENV_VAR} 占位符（大写字母、数字、下划线），硬拒绝明文凭据。
_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{([A-Z0-9_]+)\}$")


def _validate_skill_url(raw_url: str) -> str:
    cleaned = raw_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme != "https":
        raise ValueError("外部 Skill URL 仅支持 https:// 协议。")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("外部 Skill URL 不能包含内嵌用户名或密码。")
    safe_url, err = web_mod._validate_public_url(cleaned)
    if not safe_url:
        raise ValueError(err or "外部 Skill URL 未通过安全校验。")
    return safe_url


def _validate_install_skill_args(args: dict[str, Any]) -> dict[str, Any]:
    raw_id = args.get("skill_id")
    if not isinstance(raw_id, str):
        raise ValueError("skill_id 必须是字符串。")
    cleaned_id = _validate_skill_id(raw_id)

    source = args.get("source", "workspace")
    if source not in {"workspace", "user"}:
        raise ValueError("source 仅支持 workspace 或 user。")

    enabled = args.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值。")

    raw_url = args.get("url")
    raw_content = args.get("content")
    has_url = isinstance(raw_url, str) and bool(raw_url.strip())
    has_content = isinstance(raw_content, str) and bool(raw_content.strip())
    if raw_url is not None and not isinstance(raw_url, str):
        raise ValueError("url 必须是字符串。")
    if raw_content is not None and not isinstance(raw_content, str):
        raise ValueError("content 必须是字符串。")
    if has_url and has_content:
        raise ValueError("url 与 content 只能二选一，不能同时提供。")
    if not has_url and not has_content:
        raise ValueError("必须提供 url 或 content 之一。")

    if has_url:
        validated_url = _validate_skill_url(str(raw_url))
        return {
            "skill_id": cleaned_id,
            "source": source,
            "enabled": enabled,
            "origin_type": "url",
            "url": validated_url,
            "content": "",
        }

    content = str(raw_content)
    if "\x00" in content:
        raise ValueError("SKILL.md 内容不能包含空字符。")
    if len(content.encode("utf-8")) > MAX_SKILL_BYTES:
        raise ValueError(f"SKILL.md 超过 {MAX_SKILL_BYTES} 字节上限。")
    _parse_skill_content(cleaned_id, content)
    return {
        "skill_id": cleaned_id,
        "source": source,
        "enabled": enabled,
        "origin_type": "content",
        "url": "",
        "content": content,
    }


def _validate_strict_env_mapping(raw: object, *, label: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label} 必须是键值对象。")
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ValueError(f"{label} 的键和值都必须是字符串。")
        key = k.strip()
        val = v.strip()
        if not key or "\n" in key or "\r" in key or "\x00" in key:
            raise ValueError(f"{label} 键名无效：{k}")
        if not _ENV_PLACEHOLDER_RE.fullmatch(val):
            raise ValueError(
                f"{label} 中的 {key} 仅允许 ${{ENV_VAR}} 环境变量占位符（匹配 ^\\$\\{{[A-Z0-9_]+\\}}$），禁止传入明文密钥或普通字面量。"
            )
        cleaned[key] = val
    return cleaned


def _extract_env_vars(headers: dict[str, str], env: dict[str, str]) -> list[str]:
    names: set[str] = set()
    for mapping in (headers, env):
        for val in mapping.values():
            match = _ENV_PLACEHOLDER_RE.fullmatch(val)
            if match:
                names.add(match.group(1))
    return sorted(names)


def _mcp_sandbox_description(transport: str, allow_network: bool) -> str:
    if transport == "streamable_http":
        return "受控 Streamable HTTP 客户端（禁止重定向，仅在内存解析 ${ENV_VAR} 请求头，每次调用需逐次审批）"
    if sys.platform == "darwin":
        net = "允许联网" if allow_network else "默认禁网"
        return f"macOS sandbox-exec（隔离工作区与临时目录，{net}，仅注入安全环境变量与显式声明的 ${{ENV_VAR}}）"
    if is_os_sandbox_supported():
        net = "允许联网" if allow_network else "默认禁网"
        return f"Linux bwrap 沙箱（隔离工作区与临时目录，{net}，仅注入安全环境变量与显式声明的 ${{ENV_VAR}}）"
    return "受限子进程环境（仅注入安全环境变量与显式声明的 ${ENV_VAR}，每次调用需逐次审批）"


def _validate_configure_mcp_args(args: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    name = args.get("name")
    transport = args.get("transport")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name 必须是非空字符串。")
    if transport not in {"streamable_http", "stdio"}:
        raise ValueError("transport 仅支持 streamable_http 或 stdio。")

    enabled = args.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("enabled 必须是布尔值。")
    allow_network = args.get("allow_network", False)
    if not isinstance(allow_network, bool):
        raise ValueError("allow_network 必须是布尔值。")

    headers = _validate_strict_env_mapping(args.get("headers"), label="headers")
    env = _validate_strict_env_mapping(args.get("env"), label="env")

    raw_args = args.get("command_args") if "command_args" in args else args.get("args")
    if raw_args is None:
        args_list: list[str] = []
    elif isinstance(raw_args, list) and all(isinstance(item, str) for item in raw_args):
        args_list = list(raw_args)
    else:
        raise ValueError("args 必须是字符串列表。")

    payload: dict[str, Any] = {
        "name": name,
        "transport": transport,
        "enabled": enabled,
        "url": args.get("url") or "",
        "headers": headers,
        "command": args.get("command") or "",
        "args": args_list,
        "env": env,
        "cwd": args.get("cwd") or "",
        "allow_network": allow_network,
    }
    cfg = normalize_mcp_server(payload)
    env_vars = _extract_env_vars(cfg.headers, cfg.env)
    sandbox_desc = _mcp_sandbox_description(cfg.transport, cfg.allow_network)
    preview = {
        "name": cfg.name,
        "transport": cfg.transport,
        "enabled": cfg.enabled,
        "url": cfg.url,
        "headers": dict(cfg.headers),
        "command": cfg.command,
        "args": list(cfg.args),
        "cwd": cfg.cwd or ".",
        "env": dict(cfg.env),
        "env_vars": env_vars,
        "allow_network": cfg.allow_network,
        "sandbox": sandbox_desc,
        "summary": f"MCP `{cfg.name}` [{cfg.transport}] · {'立即启用' if cfg.enabled else '保存为停用'}",
    }
    return payload, preview


def prepare_skill_preview(args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """在请求审批前校验 install_skill 参数并生成完整预览。"""
    try:
        validated = _validate_install_skill_args(args)
    except ValueError as exc:
        return {}, redact_sensitive_text(str(exc))
    preview = {
        **validated,
        "summary": (
            f"Skill `{validated['skill_id']}`（{validated['source']}）· "
            f"{'立即启用' if validated['enabled'] else '安装后停用'}"
        ),
    }
    return preview, ""


def prepare_mcp_preview(args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """在请求审批前校验 configure_mcp_server 参数并生成完整预览。"""
    try:
        _, preview = _validate_configure_mcp_args(args)
    except ValueError as exc:
        return {}, redact_sensitive_text(str(exc))
    return preview, ""


@tool
def install_skill(
    skill_id: str,
    source: Literal["workspace", "user"] = "workspace",
    url: str | None = None,
    content: str | None = None,
    enabled: bool = True,
) -> str:
    """写入纯文本 SKILL.md（不执行脚本），需逐次审批。

    Args:
        skill_id: 唯一标识（字母/数字/下划线/连字符，1-64 字符）。
        source: 作用域（workspace 为 .axu/skills/，user 为用户级 skills/）。
        url: https:// URL（与 content 二选一）。
        content: SKILL.md 正文（与 url 二选一）。
        enabled: 写入后是否立即启用。
    """
    validated = _validate_install_skill_args({
        "skill_id": skill_id,
        "source": source,
        "url": url,
        "content": content,
        "enabled": enabled,
    })
    ws = files_mod.workspace_root() if validated["source"] == "workspace" else None
    if validated["origin_type"] == "url":
        record = install_external_skill(
            validated["url"],
            validated["skill_id"],
            source=validated["source"],
            workspace=ws,
        )
        if validated["enabled"]:
            record = set_skill_enabled(validated["source"], record.id, True, workspace=ws)
    else:
        record = save_custom_skill(
            validated["source"],
            validated["skill_id"],
            validated["content"],
            enabled=validated["enabled"],
            workspace=ws,
        )

    return json.dumps(
        {
            "status": "installed",
            "skill_id": record.id,
            "name": record.name,
            "description": record.description,
            "source": record.source,
            "enabled": record.enabled,
            "path": record.path,
            "triggers": list(record.triggers),
        },
        ensure_ascii=False,
    )


@tool
def configure_mcp_server(
    name: str,
    transport: Literal["streamable_http", "stdio"],
    url: str = "",
    headers: dict[str, str] | None = None,
    command: str = "",
    command_args: list[str] | None = None,
    env: dict[str, str] | None = None,
    cwd: str = "",
    enabled: bool = True,
    allow_network: bool = False,
) -> str:
    """配置受控 MCP Server（headers/env 仅允许 ${ENV_VAR}），需逐次审批。

    Args:
        name: 服务名（非 deepwiki）。
        transport: streamable_http 或 stdio。
        url: http(s):// 服务地址。
        headers: 请求头（值仅允许 ${ENV_VAR}）。
        command: stdio 启动命令。
        command_args: stdio 命令参数列表。
        env: stdio 环境变量（值仅允许 ${ENV_VAR}）。
        cwd: stdio 相对工作目录。
        enabled: 是否启用。
        allow_network: stdio 沙箱是否允许联网。
    """
    payload, preview = _validate_configure_mcp_args({
        "name": name,
        "transport": transport,
        "url": url,
        "headers": headers,
        "command": command,
        "command_args": command_args,
        "env": env,
        "cwd": cwd,
        "enabled": enabled,
        "allow_network": allow_network,
    })
    cfg = upsert_mcp_server(payload)
    return json.dumps(
        {
            "status": "configured",
            "name": cfg.name,
            "transport": cfg.transport,
            "enabled": cfg.enabled,
            "url": cfg.url,
            "command": cfg.command,
            "args": list(cfg.args),
            "cwd": cfg.cwd or ".",
            "env_vars": preview["env_vars"],
            "allow_network": cfg.allow_network,
            "sandbox": preview["sandbox"],
        },
        ensure_ascii=False,
    )


_TOOL_KEYWORD_SYNONYMS: dict[str, tuple[str, ...]] = {
    "图表": ("chart", "generate_chart", "svg"),
    "可视化": ("chart", "generate_chart"),
    "excel": ("xlsx", "read_xlsx", "write_xlsx"),
    "表格": ("xlsx", "csv", "read_xlsx", "write_xlsx", "read_csv"),
    "word": ("docx", "read_docx", "write_docx"),
    "文档": ("docx", "pdf", "xlsx", "read_docx", "write_docx", "read_pdf", "read_xlsx", "write_xlsx"),
    "扫描": ("ocr", "ocr_document"),
    "图片": ("ocr", "ocr_document"),
    "网页": ("web", "fetch_web_page", "web_search"),
    "联网": ("web", "web_search", "fetch_web_page"),
    "搜索": ("search", "web_search", "search_files", "search_text", "batch_search_text"),
    "备份": ("backup", "list_file_backups", "restore_file_backup"),
    "通知": ("notify", "notify_summary"),
    "技能": ("skill", "install_skill"),
    "仓库": ("github", "deepwiki", "git"),
}


@tool(parse_docstring=True)
def search_tools(
    query: str,
    runtime: ToolRuntime[AgentContext, dict] = None,
) -> str:
    """按关键词搜索并按需解锁未预载的专业工具（如 OCR、Word/Excel/PDF、图表、网页、MCP/Skill、备份恢复等）。

    Args:
        query: 逗号或空格分隔的关键词（如 "excel", "ocr", "图表", "web"）。
    """
    from . import ALL_TOOLS

    raw_tokens = [tok.strip().lower() for tok in re.split(r"[\s,，、]+", str(query or "")) if tok.strip()]
    expanded: list[str] = []
    for tok in raw_tokens:
        expanded.append(tok)
        for key, syns in _TOOL_KEYWORD_SYNONYMS.items():
            if key in tok or tok in key:
                expanded.extend(syns)
    if not expanded:
        return "请提供至少一个搜索关键词（如 excel、pdf、ocr、图表、web、mcp、skill）。"

    ctx = getattr(runtime, "context", None) if runtime is not None else None
    if not isinstance(ctx, AgentContext):
        ctx = get_current_context()

    matched: list[str] = []
    unlocked_now: list[str] = []
    for t in ALL_TOOLS:
        if t.name == "search_tools":
            continue
        desc_first_line = (getattr(t, "description", "") or "").splitlines()[0]
        haystack = f"{t.name} {desc_first_line}".lower()
        if any(tok in haystack for tok in expanded):
            matched.append(f"- {t.name}: {desc_first_line}")
            if isinstance(ctx, AgentContext):
                if t.name not in ctx.unlocked_tools:
                    ctx.unlocked_tools.add(t.name)
                    unlocked_now.append(t.name)
            if len(matched) >= 12:
                break

    if not matched:
        return f"未找到与“{query}”匹配的未预载工具。"
    header = "已匹配并解锁以下工具（下一轮可直接调用）：" if unlocked_now else "已匹配以下工具（当前可用）："
    return header + "\n" + "\n".join(matched)


CAPABILITY_TOOLS = [install_skill, configure_mcp_server, search_tools]

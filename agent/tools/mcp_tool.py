"""受控外部 MCP 工具调用入口。

所有已启用的自定义 Streamable HTTP / Stdio MCP Server 均通过此统一工具调用，
在 TOOL_RISK_LEVELS 中登记为 external_read，由 TaskGateMiddleware 逐次审批。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from langchain_core.tools import tool

from ..mcp import (
    get_mcp_prompt as _get_mcp_prompt,
    invoke_mcp_tool,
    read_mcp_resource as _read_mcp_resource,
)


@tool
def call_mcp_tool(server_name: str, tool_name: str, arguments_json: str = "{}") -> str:
    """调用已启用的外部 MCP Server 工具；server_name 为服务名，tool_name 为远端工具名，arguments_json 为 JSON 对象参数。每次调用均需用户逐次审批。"""
    raw = (arguments_json or "{}").strip()
    try:
        parsed: Any = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return "arguments_json 必须是合法的 JSON 对象字符串。"
    if not isinstance(parsed, dict):
        return "arguments_json 必须是 JSON 对象（例如 {}）。"
    return asyncio.run(invoke_mcp_tool(server_name, tool_name, parsed))


@tool
def read_mcp_resource(server_name: str, uri: str) -> str:
    """读取已启用的外部 MCP Server 资源；server_name 为服务名，uri 为资源 URI。每次调用均需用户逐次审批。"""
    return asyncio.run(_read_mcp_resource(server_name, uri))


@tool
def get_mcp_prompt(server_name: str, prompt_name: str, arguments_json: str = "{}") -> str:
    """获取已启用的外部 MCP Server 提示模板；server_name 为服务名，prompt_name 为模板名，arguments_json 为字符串键值 JSON 对象。每次调用均需用户逐次审批。"""
    raw = (arguments_json or "{}").strip()
    try:
        parsed: Any = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        return "arguments_json 必须是合法的 JSON 对象字符串。"
    if not isinstance(parsed, dict):
        return "arguments_json 必须是 JSON 对象（例如 {}）。"
    str_args = {str(k): str(v) for k, v in parsed.items()}
    return asyncio.run(_get_mcp_prompt(server_name, prompt_name, str_args))


MCP_TOOLS = [call_mcp_tool, read_mcp_resource, get_mcp_prompt]

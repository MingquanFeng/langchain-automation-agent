"""Skills 与 MCP Server 受控管理路由。"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from agent.mcp import (
    delete_mcp_server,
    list_mcp_servers,
    probe_mcp_server,
    serialize_mcp_server_public,
    update_mcp_server,
    upsert_mcp_server,
)
from agent.secrets import (
    is_keychain_supported,
    list_mcp_secret_names,
    remove_mcp_secret,
    save_mcp_secret,
)
from agent.skills import (
    SkillRecord,
    SkillSource,
    delete_custom_skill,
    install_external_skill,
    list_skills,
    save_custom_skill,
    set_skill_enabled,
)
from agent.tools.deepwiki import _SERVER_URL, DEEPWIKI_TOOLS
from agent.workspace import current_workspace

router = APIRouter()


class CreateSkillRequest(BaseModel):
    """创建或更新用户/工作区自定义 Skill 请求体。"""

    id: str = Field(min_length=1, max_length=64)
    source: Literal["user", "workspace"] = "workspace"
    content: str = Field(min_length=1)
    enabled: bool = False


class InstallSkillRequest(BaseModel):
    """从外部受控 URL 安装 SKILL.md 请求体（安装后默认停用）。"""

    id: str = Field(min_length=1, max_length=64)
    url: str = Field(min_length=8, max_length=1024)
    source: Literal["user", "workspace"] = "workspace"


class UpdateSkillRequest(BaseModel):
    """启用/停用或更新 Skill 内容请求体。"""

    enabled: bool | None = None
    content: str | None = None


class McpServerUpsertRequest(BaseModel):
    """新增或更新受控 MCP Server 请求体。"""

    name: str = Field(min_length=1, max_length=64)
    transport: Literal["streamable_http", "stdio"]
    enabled: bool = False
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str = ""
    allow_network: bool = False


class McpServerUpdateRequest(BaseModel):
    """更新或启停受控 MCP Server 请求体。"""

    transport: Literal["streamable_http", "stdio"] | None = None
    enabled: bool | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    cwd: str | None = None
    allow_network: bool | None = None


def _active_workspace():
    from runtime import server as server_mod

    return current_workspace(server_mod.DATA_DIR)


def _serialize_skill(record: SkillRecord) -> dict[str, Any]:
    data = asdict(record)
    data["triggers"] = list(record.triggers)
    return data


@router.get("/skills")
def get_skills() -> list[dict[str, Any]]:
    """列出内置、用户级与当前工作区级的所有 Skill 及启停状态。"""
    return [_serialize_skill(item) for item in list_skills(workspace=_active_workspace())]


@router.post("/skills")
def create_or_update_skill(payload: CreateSkillRequest) -> dict[str, Any]:
    """创建或更新用户级/工作区级自定义 Skill（仅写入 SKILL.md）。"""
    try:
        record = save_custom_skill(
            payload.source,
            payload.id,
            payload.content,
            enabled=payload.enabled,
            workspace=_active_workspace(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_skill(record)


@router.post("/skills/install")
def install_skill_from_url(payload: InstallSkillRequest) -> dict[str, Any]:
    """从受控 HTTPS URL 安装外部 SKILL.md，默认保持停用状态。"""
    try:
        record = install_external_skill(
            payload.url,
            payload.id,
            source=payload.source,
            workspace=_active_workspace(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_skill(record)


@router.put("/skills/{source}/{skill_id}")
def update_skill(source: SkillSource, skill_id: str, payload: UpdateSkillRequest) -> dict[str, Any]:
    """启用/停用指定 Skill 或更新自定义 Skill 内容。"""
    workspace = _active_workspace()
    try:
        record: SkillRecord | None = None
        if payload.content is not None:
            if source == "builtin":
                raise ValueError("内置 Skill 内容不可修改。")
            existing = next(
                (item for item in list_skills(workspace=workspace) if item.source == source and item.id == skill_id),
                None,
            )
            next_enabled = payload.enabled if payload.enabled is not None else (existing.enabled if existing else False)
            record = save_custom_skill(
                source,
                skill_id,
                payload.content,
                enabled=next_enabled,
                workspace=workspace,
            )
        elif payload.enabled is not None:
            record = set_skill_enabled(source, skill_id, payload.enabled, workspace=workspace)
        else:
            raise ValueError("至少需要提供 enabled 或 content 字段。")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _serialize_skill(record)


@router.delete("/skills/{source}/{skill_id}")
def remove_skill(source: SkillSource, skill_id: str) -> dict[str, str]:
    """删除用户级或工作区级自定义 Skill。"""
    if source == "builtin":
        raise HTTPException(status_code=400, detail="内置 Skill 不可删除，仅支持停用。")
    try:
        delete_custom_skill(source, skill_id, workspace=_active_workspace())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "deleted"}


def _builtin_deepwiki_entry() -> dict[str, Any]:
    return {
        "name": "deepwiki",
        "source": "builtin",
        "transport": "streamable_http",
        "enabled": True,
        "url": _SERVER_URL,
        "headers": {},
        "command": "",
        "args": [],
        "env": {},
        "cwd": "",
        "cached_tools": [{"name": t.name, "description": (t.description or "").splitlines()[0], "params": []} for t in DEEPWIKI_TOOLS],
        "last_probe_status": "ok",
        "last_probe_error": None,
        "last_probed_at": None,
    }


@router.get("/mcp/servers")
def get_mcp_servers() -> list[dict[str, Any]]:
    """列出内置 DeepWiki 与受控配置的外部 MCP Server（不含明文凭据）。"""
    items = [_builtin_deepwiki_entry()]
    for cfg in list_mcp_servers():
        entry = serialize_mcp_server_public(cfg)
        entry["source"] = "configured"
        items.append(entry)
    return items


@router.post("/mcp/servers")
def create_mcp_server(payload: McpServerUpsertRequest) -> dict[str, Any]:
    """新增或覆盖受控 MCP Server 配置。"""
    try:
        cfg = upsert_mcp_server(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    entry = serialize_mcp_server_public(cfg)
    entry["source"] = "configured"
    return entry


class McpSecretRequest(BaseModel):
    """保存 MCP 密钥到 macOS Keychain 的请求体。"""

    name: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=4096)


@router.get("/secrets/mcp")
def get_mcp_secrets() -> dict[str, Any]:
    """仅返回 Keychain 可用状态与已登记变量名列表，绝不返回密钥值。"""
    return {
        "supported": is_keychain_supported(),
        "keys": list_mcp_secret_names(),
    }


@router.post("/secrets/mcp")
def create_mcp_secret(payload: McpSecretRequest) -> dict[str, str]:
    """保存 MCP 密钥到 macOS Keychain。"""
    try:
        saved = save_mcp_secret(payload.name, payload.value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": saved, "status": "saved"}


@router.delete("/secrets/mcp/{name}")
def delete_mcp_secret_route(name: str) -> dict[str, Any]:
    """从 macOS Keychain 删除指定 MCP 密钥。"""
    try:
        deleted = remove_mcp_secret(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": name, "deleted": deleted}


@router.put("/mcp/servers/{name}")
def edit_mcp_server(name: str, payload: McpServerUpdateRequest) -> dict[str, Any]:
    """更新或启停受控 MCP Server。"""
    if name == "deepwiki":
        raise HTTPException(status_code=400, detail="内置 deepwiki 服务不支持修改。")
    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    try:
        cfg = update_mcp_server(name, updates)
    except ValueError as exc:
        status = 404 if "未找到" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    entry = serialize_mcp_server_public(cfg)
    entry["source"] = "configured"
    return entry


class McpSecretRequest(BaseModel):
    """保存 MCP 密钥到 macOS Keychain 的请求体。"""

    name: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=4096)


@router.get("/secrets/mcp")
def get_mcp_secrets() -> dict[str, Any]:
    """仅返回 Keychain 可用状态与已登记变量名列表，绝不返回密钥值。"""
    return {
        "supported": is_keychain_supported(),
        "keys": list_mcp_secret_names(),
    }


@router.post("/secrets/mcp")
def create_mcp_secret(payload: McpSecretRequest) -> dict[str, str]:
    """保存 MCP 密钥到 macOS Keychain。"""
    try:
        saved = save_mcp_secret(payload.name, payload.value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": saved, "status": "saved"}


@router.delete("/secrets/mcp/{name}")
def delete_mcp_secret_route(name: str) -> dict[str, Any]:
    """从 macOS Keychain 删除指定 MCP 密钥。"""
    try:
        deleted = remove_mcp_secret(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": name, "deleted": deleted}


@router.delete("/mcp/servers/{name}")
def remove_mcp_server(name: str) -> dict[str, str]:
    """删除受控 MCP Server 配置。"""
    if name == "deepwiki":
        raise HTTPException(status_code=400, detail="内置 deepwiki 服务不可删除。")
    try:
        delete_mcp_server(name)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"status": "deleted"}


@router.post("/mcp/servers/{name}/probe")
async def probe_mcp_server_route(name: str) -> dict[str, Any]:
    """探测指定 MCP Server 的连通性与工具清单。"""
    if name == "deepwiki":
        return _builtin_deepwiki_entry()
    try:
        cfg = await probe_mcp_server(name)
    except ValueError as exc:
        status = 404 if "未找到" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    entry = serialize_mcp_server_public(cfg)
    entry["source"] = "configured"
    return entry


class McpSecretRequest(BaseModel):
    """保存 MCP 密钥到 macOS Keychain 的请求体。"""

    name: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=4096)


@router.get("/secrets/mcp")
def get_mcp_secrets() -> dict[str, Any]:
    """仅返回 Keychain 可用状态与已登记变量名列表，绝不返回密钥值。"""
    return {
        "supported": is_keychain_supported(),
        "keys": list_mcp_secret_names(),
    }


@router.post("/secrets/mcp")
def create_mcp_secret(payload: McpSecretRequest) -> dict[str, str]:
    """保存 MCP 密钥到 macOS Keychain。"""
    try:
        saved = save_mcp_secret(payload.name, payload.value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": saved, "status": "saved"}


@router.delete("/secrets/mcp/{name}")
def delete_mcp_secret_route(name: str) -> dict[str, Any]:
    """从 macOS Keychain 删除指定 MCP 密钥。"""
    try:
        deleted = remove_mcp_secret(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"name": name, "deleted": deleted}

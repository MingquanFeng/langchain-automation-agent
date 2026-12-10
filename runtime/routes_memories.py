"""长期记忆管理路由：/memories*。"""

from __future__ import annotations

import logging
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from agent.memory import (
    MAX_MEMORY_CONTENT_CHARS,
    MemoryConflictError,
    MemoryNotFoundError,
    MemoryValidationError,
    clear_memory_records,
    delete_memory_record,
    list_memory_records,
    save_memory_record,
    set_memory_disabled,
)

logger = logging.getLogger(__name__)
router = APIRouter()


class MemoryWriteRequest(BaseModel):
    """POST /memories 与 PUT /memories/{id} 的显式记忆请求。"""

    model_config = ConfigDict(extra="forbid")

    scope: Literal["user", "project"] = "project"
    memory_type: Literal["preference", "fact", "experience"] = "preference"
    content: str = Field(min_length=1, max_length=MAX_MEMORY_CONTENT_CHARS)
    expiration_policy: Literal["never", "30_days", "90_days", "365_days"] = "never"
    expected_revision: int | None = Field(default=None, ge=1)


class MemoryDisableRequest(BaseModel):
    """PATCH /memories/{id}/disabled 的禁用/启用请求。"""

    model_config = ConfigDict(extra="forbid")

    scope: Literal["user", "project"] = "project"
    disabled: bool
    expected_revision: int = Field(ge=1)


def _agent_memory_store():
    """取得与 Agent 工具共用的 Store，避免 HTTP 与聊天入口数据分叉。"""
    from runtime import server as server_mod

    try:
        store = getattr(server_mod.get_agent(), "store", None)
    except Exception as exc:
        logger.exception("初始化长期记忆 Store 失败")
        raise HTTPException(status_code=503, detail="暂时无法访问长期记忆") from exc
    if store is None:
        raise HTTPException(status_code=503, detail="当前 Agent 未配置长期记忆 Store")
    return store


@router.get("/memories")
def list_memories_api(
    scope: Literal["user", "project"] = Query(default="project"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    query: str = Query(default="", max_length=200),
    include_disabled: bool = Query(default=True),
    memory_type: Literal["preference", "fact", "experience"] | None = Query(default=None),
) -> dict:
    """分页查看用户明确保存的当前用户级或项目级长期记忆，支持 FTS/词项检索与类型过滤。"""
    try:
        return list_memory_records(
            _agent_memory_store(),
            scope=scope,
            limit=limit,
            offset=offset,
            query=query,
            include_disabled=include_disabled,
            memory_type=memory_type,
        )
    except MemoryValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("读取长期记忆失败：scope=%s", scope)
        raise HTTPException(status_code=503, detail="暂时无法读取长期记忆") from exc


@router.post("/memories", status_code=201)
def create_memory_api(req: MemoryWriteRequest) -> dict:
    """由用户在管理界面明确提交一条新的长期记忆。"""
    try:
        return save_memory_record(
            _agent_memory_store(),
            scope=req.scope,
            memory_kind=req.memory_type,
            content=req.content,
            source="settings",
            expiration_policy=req.expiration_policy,
            expected_revision=req.expected_revision,
        )
    except MemoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MemoryValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("创建长期记忆失败：scope=%s", req.scope)
        raise HTTPException(status_code=500, detail="创建长期记忆失败") from exc


@router.put("/memories/{memory_id}")
def update_memory_api(memory_id: str, req: MemoryWriteRequest) -> dict:
    """由用户明确修改当前作用域中一条已存在的长期记忆。"""
    try:
        return save_memory_record(
            _agent_memory_store(),
            scope=req.scope,
            memory_kind=req.memory_type,
            content=req.content,
            memory_id=memory_id,
            source="settings",
            expiration_policy=req.expiration_policy,
            expected_revision=req.expected_revision,
        )
    except MemoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MemoryNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MemoryValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("修改长期记忆失败：%s", memory_id)
        raise HTTPException(status_code=500, detail="修改长期记忆失败") from exc


@router.delete("/memories/{memory_id}")
def delete_memory_api(
    memory_id: str,
    scope: Literal["user", "project"] = Query(default="project"),
    expected_revision: int = Query(ge=1),
) -> dict:
    """由用户明确删除当前作用域中的一条长期记忆。"""
    try:
        deleted = delete_memory_record(
            _agent_memory_store(),
            scope=scope,
            memory_id=memory_id,
            expected_revision=expected_revision,
        )
    except MemoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MemoryValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("删除长期记忆失败：%s", memory_id)
        raise HTTPException(status_code=500, detail="删除长期记忆失败") from exc
    if not deleted:
        raise HTTPException(status_code=404, detail="长期记忆不存在")
    return {"id": memory_id, "scope": scope, "deleted": True}


@router.patch("/memories/{memory_id}/disabled")
def set_memory_disabled_api(memory_id: str, req: MemoryDisableRequest) -> dict:
    """启用或禁用指定长期记忆；禁用后不注入模型上下文。"""
    try:
        return set_memory_disabled(
            _agent_memory_store(),
            scope=req.scope,
            memory_id=memory_id,
            disabled=req.disabled,
            expected_revision=req.expected_revision,
        )
    except MemoryConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MemoryNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except MemoryValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.delete("/memories")
def clear_memories_api(
    scope: Literal["user", "project"] = Query(default="project"),
    confirm: bool = Query(default=False),
) -> dict:
    """全清指定作用域的长期记忆，必须显式传 confirm=true。"""
    if not confirm:
        raise HTTPException(status_code=400, detail="全清长期记忆必须显式确认（confirm=true）")
    deleted_count = clear_memory_records(_agent_memory_store(), scope=scope)
    return {"scope": scope, "deleted_count": deleted_count}


@router.get("/knowledge/search")
def search_knowledge_api(
    query: str = Query(min_length=1, max_length=200),
    limit: int = Query(default=5, ge=1, le=20),
) -> dict:
    """检索当前工作区文档知识索引。"""
    from agent.knowledge import search_knowledge_index
    from agent.workspace import current_workspace, workspace_scope
    from agent import config

    ws = current_workspace(config.DATA_DIR)
    with workspace_scope(ws):
        items = search_knowledge_index(ws, query, limit=limit)
    return {"query": query, "items": items}

"""Agent 自主扩展能力工具：受控安装 Skill 与配置 MCP Server。

两个工具均在 TOOL_RISK_LEVELS 中登记为高风险（capability_config），
不加入 SESSION_APPROVABLE_RISK_LEVELS，每次调用必须由用户逐次审批。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx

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


# 工具智能发现：最大返回条数、MCP 缓存提示上限与扩展同义词表
_MAX_SEARCH_TOOLS_RESULTS = 5
_MAX_MCP_HINT_RESULTS = 3
_RRF_K = 60
_MIN_VECTOR_SIMILARITY = 0.35
_EMBEDDING_TIMEOUT_SECONDS = 5.0
_TOOL_EMBEDDING_CACHE_FILENAME = "tool_embeddings_cache.json"
_WRITE_INTENT_KEYWORDS: frozenset[str] = frozenset({
    "生成", "创建", "新建", "写入", "写", "保存", "导出", "修改", "编辑", "删除",
    "移除", "移动", "重命名", "复制", "提交", "推送", "分支", "安装", "配置", "发送",
    "恢复", "write", "create", "save", "export", "edit", "delete", "move", "rename",
    "copy", "commit", "push", "branch", "install", "configure", "notify", "restore",
})
_MUTATING_RISK_LEVELS: frozenset[str] = frozenset({
    "workspace_write",
    "workspace_command",
    "external_effect",
    "capability_config",
    "git_write",
    "persistent_state_write",
})
_READ_INTENT_WRITE_PENALTY = 0.35
_TOOL_KEYWORD_SYNONYMS: dict[str, tuple[str, ...]] = {
    "图表": ("chart", "generate_chart", "svg"),
    "可视化": ("chart", "generate_chart"),
    "excel": ("xlsx", "read_xlsx", "write_xlsx"),
    "表格": ("xlsx", "csv", "read_xlsx", "write_xlsx", "read_csv"),
    "word": ("docx", "read_docx", "write_docx"),
    "文档": ("docx", "pdf", "xlsx", "read_docx", "write_docx", "read_pdf", "read_xlsx", "write_xlsx"),
    "扫描": ("ocr", "ocr_document"),
    "图片": ("ocr", "ocr_document"),
    "文字": ("ocr", "ocr_document"),
    "识别": ("ocr", "ocr_document"),
    "提取": ("ocr", "read_pdf", "read_docx", "read_xlsx"),
    "pdf": ("read_pdf", "ocr_document"),
    "网页": ("web", "fetch_web_page", "web_search"),
    "抓取": ("fetch_web_page", "web"),
    "联网": ("web", "web_search", "fetch_web_page"),
    "搜索": ("search", "web_search", "search_files", "search_text", "batch_search_text"),
    "备份": ("backup", "list_file_backups", "restore_file_backup"),
    "恢复": ("restore_file_backup", "backup"),
    "通知": ("notify", "notify_summary"),
    "推送": ("notify", "notify_summary"),
    "定时": ("schedule", "cron", "list_scheduled_tasks", "save_scheduled_task"),
    "调度": ("schedule", "cron", "list_scheduled_tasks", "save_scheduled_task"),
    "cron": ("schedule", "list_scheduled_tasks", "save_scheduled_task"),
    "技能": ("skill", "install_skill"),
    "仓库": ("github", "deepwiki", "git"),
    "提交": ("git_commit", "git_stage", "git_log"),
    "分支": ("git_branch", "git_status"),
    "历史": ("git_log", "list_file_backups"),
    "差异": ("git_diff", "review_changes", "review_copy_changes"),
}

_TOKEN_SPLIT_RE = re.compile(r"[\s,，、；;：:/\\|()（）\[\]{}\"'`]+")
_ASCII_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _tokenize_tool_text(text: str) -> list[str]:
    """将工具检索文本拆分为小写词项（兼容 snake_case 拆分与中文双字切分）。"""
    lowered = str(text or "").lower()
    tokens: list[str] = []
    for word in _ASCII_WORD_RE.findall(lowered):
        tokens.append(word)
        if "_" in word:
            tokens.extend(part for part in word.split("_") if part)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.append(run)
            for idx in range(len(run) - 1):
                tokens.append(run[idx:idx + 2])
    return tokens


def _extract_tool_args_text(tool_obj: Any) -> str:
    """提取工具参数名与说明文本，用于扩展多字段检索召回。"""
    parts: list[str] = []
    raw_args = getattr(tool_obj, "args", None)
    if isinstance(raw_args, dict):
        for arg_name, meta in raw_args.items():
            if arg_name == "runtime":
                continue
            parts.append(str(arg_name))
            if isinstance(meta, dict):
                desc = meta.get("description") or meta.get("title")
                if desc:
                    parts.append(str(desc))
    return " ".join(parts)


def _expand_query_tokens(query: str) -> tuple[list[str], list[str]]:
    """拆分用户查询并结合同义词表扩展，返回 (原始词项, 扩展词项)。"""
    raw_tokens = [tok.strip().lower() for tok in _TOKEN_SPLIT_RE.split(str(query or "")) if tok.strip()]
    if not raw_tokens:
        return [], []
    expanded: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        cleaned = tok.strip().lower()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            expanded.append(cleaned)

    for tok in raw_tokens:
        _add(tok)
        for key, syns in _TOOL_KEYWORD_SYNONYMS.items():
            if key in tok or tok in key:
                for syn in syns:
                    _add(syn)
    return raw_tokens, expanded


def _score_tool_document(
    *,
    name: str,
    groups: tuple[str, ...],
    haystack_lower: str,
    doc_counter: Counter[str],
    doc_len: int,
    avg_doc_len: float,
    idf_map: dict[str, float],
    raw_tokens: list[str],
    query_terms: list[str],
) -> float:
    """按 BM25 词项加权 + 字段命中加成计算工具相关性得分。"""
    score = 0.0
    k1 = 1.2
    b = 0.75
    denom_norm = k1 * (1.0 - b + b * (doc_len / max(avg_doc_len, 1.0)))
    name_lower = name.lower()
    group_text = " ".join(groups).lower()

    for term in query_terms:
        tf = doc_counter.get(term, 0)
        if tf > 0:
            idf = idf_map.get(term, 0.5)
            score += idf * (tf * (k1 + 1.0)) / (tf + denom_norm)
        # 兼容中文短语或未切中边界的子串匹配，按字段区分权重
        if term == name_lower:
            score += 6.0
        elif term in name_lower:
            score += 3.0
        elif term in group_text:
            score += 2.0
        elif term in haystack_lower and tf == 0:
            score += 1.2

    # 原始查询词直接命中名称或文本时额外加分，确保意图直达的工具排在前列
    for raw in raw_tokens:
        if raw == name_lower:
            score += 4.0
        elif raw in name_lower:
            score += 1.5
    return score


def _embedding_config() -> tuple[str, str, str] | None:
    """读取可选的工具发现 Embedding 配置；未配置模型名时返回 None（保持纯 BM25）。"""
    model = os.getenv("TOOL_EMBEDDING_MODEL", "").strip()
    if not model:
        return None
    base_url = (
        os.getenv("TOOL_EMBEDDING_BASE_URL", "").strip()
        or os.getenv("LLM_BASE_URL", "").strip()
        or "https://api.openai.com/v1"
    ).rstrip("/")
    api_key = (
        os.getenv("TOOL_EMBEDDING_API_KEY", "").strip()
        or os.getenv("LLM_API_KEY", "").strip()
    )
    return model, base_url, api_key


def _tool_embedding_cache_path() -> Path:
    from .. import config as config_mod
    return Path(config_mod.DATA_DIR) / _TOOL_EMBEDDING_CACHE_FILENAME


def _load_embedding_cache(cache_key: str) -> dict[str, list[float]]:
    """从 DATA_DIR 加载指定 model/base_url 的工具向量缓存，异常时返回空字典。"""
    path = _tool_embedding_cache_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("cache_key") != cache_key:
        return {}
    vectors = raw.get("vectors")
    if not isinstance(vectors, dict):
        return {}
    cleaned: dict[str, list[float]] = {}
    for digest, vec in vectors.items():
        if isinstance(digest, str) and isinstance(vec, list) and vec and all(isinstance(v, (int, float)) for v in vec):
            cleaned[digest] = [float(v) for v in vec]
    return cleaned


def _save_embedding_cache(cache_key: str, vectors: dict[str, list[float]]) -> None:
    """以临时文件原子替换写入工具向量缓存，不保存任何 API Key。"""
    path = _tool_embedding_cache_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"cache_key": cache_key, "vectors": vectors}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
    except OSError:
        return


def _request_embeddings(
    texts: list[str],
    *,
    model: str,
    base_url: str,
    api_key: str,
) -> list[list[float]] | None:
    """调用 OpenAI 兼容 /embeddings 接口获取向量；失败时返回 None 以静默降级 BM25。"""
    if not texts:
        return []
    url = base_url if base_url.endswith("/embeddings") else f"{base_url}/embeddings"
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    try:
        with httpx.Client(timeout=_EMBEDDING_TIMEOUT_SECONDS) as client:
            resp = client.post(url, headers=headers, json={"model": model, "input": texts})
            resp.raise_for_status()
            payload = resp.json()
    except Exception:
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list) or len(data) != len(texts):
        return None
    ordered = sorted(
        (item for item in data if isinstance(item, dict)),
        key=lambda item: item.get("index", 0),
    )
    vectors: list[list[float]] = []
    for item in ordered:
        emb = item.get("embedding")
        if not isinstance(emb, list) or not emb or not all(isinstance(v, (int, float)) for v in emb):
            return None
        vectors.append([float(v) for v in emb])
    return vectors if len(vectors) == len(texts) else None


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    """纯 Python 余弦相似度计算，避免桌面 sidecar 引入 numpy/scipy。"""
    if len(vec_a) != len(vec_b) or not vec_a:
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


def _rank_vector_candidates(
    query: str,
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """可选向量语义召回：优先命中内容哈希缓存，仅对新增/变更工具与查询发起请求。"""
    cfg = _embedding_config()
    if cfg is None or not candidates:
        return []
    model, base_url, api_key = cfg
    cache_key = f"{model}@{base_url}"
    cache = _load_embedding_cache(cache_key)

    missing_items: list[tuple[str, str]] = []
    seen_missing: set[str] = set()
    for item in candidates:
        digest = item["content_hash"]
        if digest not in cache and digest not in seen_missing:
            seen_missing.add(digest)
            missing_items.append((digest, item["embed_text"]))

    if missing_items:
        new_vecs = _request_embeddings(
            [text for _, text in missing_items],
            model=model,
            base_url=base_url,
            api_key=api_key,
        )
        if new_vecs is None:
            return []
        for (digest, _), vec in zip(missing_items, new_vecs):
            cache[digest] = vec
        _save_embedding_cache(cache_key, cache)

    query_vecs = _request_embeddings([query], model=model, base_url=base_url, api_key=api_key)
    if not query_vecs:
        return []
    query_vec = query_vecs[0]

    scored: list[tuple[float, dict[str, Any]]] = []
    for item in candidates:
        vec = cache.get(item["content_hash"])
        if not vec:
            continue
        sim = _cosine_similarity(query_vec, vec)
        if sim >= _MIN_VECTOR_SIMILARITY:
            scored.append((sim, item))
    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    return [item for _, item in scored]


def _fuse_rankings_rrf(
    bm25_ranked: list[dict[str, Any]],
    vector_ranked: list[dict[str, Any]],
    *,
    k: int = _RRF_K,
) -> list[dict[str, Any]]:
    """使用 RRF（倒数排名融合）合并 BM25 与向量召回排名。"""
    if not vector_ranked:
        return bm25_ranked
    scores: dict[str, float] = {}
    items_by_name: dict[str, dict[str, Any]] = {}
    for rank, item in enumerate(bm25_ranked, start=1):
        name = item["name"]
        items_by_name[name] = item
        scores[name] = scores.get(name, 0.0) + 1.0 / (k + rank)
    for rank, item in enumerate(vector_ranked, start=1):
        name = item["name"]
        items_by_name[name] = item
        scores[name] = scores.get(name, 0.0) + 1.0 / (k + rank)
    fused = sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))
    return [items_by_name[name] for name, _ in fused]


def _search_enabled_mcp_hints(
    raw_tokens: list[str],
    query_terms: list[str],
) -> list[str]:
    """在已启用的 MCP Server 缓存工具中检索候选提示（失败静默降级）。"""
    try:
        from ..mcp import list_mcp_servers
        servers = list_mcp_servers()
    except Exception:
        return []

    hints: list[tuple[float, str]] = []
    for cfg in servers:
        if not getattr(cfg, "enabled", False):
            continue
        cached = getattr(cfg, "cached_tools", ()) or ()
        for item in cached:
            if isinstance(item, dict):
                t_name = str(item.get("name") or "").strip()
                t_desc = str(item.get("description") or "").strip()
            else:
                t_name = str(item).strip()
                t_desc = ""
            if not t_name:
                continue
            first_line = t_desc.splitlines()[0] if t_desc else "MCP 外部工具"
            hay = f"{cfg.name} {t_name} {t_desc}".lower()
            hit_score = sum(
                (2.5 if tok in t_name.lower() else 1.0)
                for tok in query_terms
                if tok in hay
            )
            hit_score += sum(1.0 for tok in raw_tokens if tok in hay)
            if hit_score > 0:
                hints.append((hit_score, f"- MCP `{cfg.name}/{t_name}`: {first_line}（通过 call_mcp_tool 调用，[external_read]）"))
    hints.sort(key=lambda pair: (-pair[0], pair[1]))
    return [line for _, line in hints[:_MAX_MCP_HINT_RESULTS]]


@tool(parse_docstring=True)
def search_tools(
    query: str,
    runtime: ToolRuntime[AgentContext, dict] = None,
) -> str:
    """按关键词搜索并按需解锁未预载的专业工具（如 OCR、Word/Excel/PDF、图表、网页、MCP/Skill、备份恢复等）。

    采用多字段 BM25 词项加权打分并按相关性返回 Top-8，自动过滤已禁用工具组与当前只读模式不可用项。

    Args:
        query: 逗号或空格分隔的关键词（如 "excel", "ocr", "图表", "web"）。
    """
    from . import ALL_TOOLS
    from .risk import TOOL_RISK_LEVELS
    from ..config import TOOL_GROUPS, disabled_tool_names

    raw_tokens, expanded = _expand_query_tokens(query)
    if not expanded:
        return "请提供至少一个搜索关键词（如 excel、pdf、ocr、图表、web、mcp、skill）。"

    ctx = getattr(runtime, "context", None) if runtime is not None else None
    if not isinstance(ctx, AgentContext):
        ctx = get_current_context()

    disabled = disabled_tool_names()
    is_readonly = isinstance(ctx, AgentContext) and ctx.execution_mode == "readonly"
    group_map: dict[str, list[str]] = {}
    for group_name, tool_names in TOOL_GROUPS.items():
        for name in tool_names:
            group_map.setdefault(name, []).append(group_name)

    # 先按权限与禁用组前置过滤，再构建多字段检索文档
    candidates: list[dict[str, Any]] = []
    df_counts: Counter[str] = Counter()
    total_len = 0
    for t in ALL_TOOLS:
        if t.name == "search_tools":
            continue
        if t.name in disabled:
            continue
        risk_level = TOOL_RISK_LEVELS.get(t.name, "unknown")
        if is_readonly and risk_level != "read_only":
            continue
        full_desc = (getattr(t, "description", "") or "").strip()
        desc_first_line = full_desc.splitlines()[0] if full_desc else ""
        args_text = _extract_tool_args_text(t)
        groups = tuple(sorted(group_map.get(t.name, ())))
        haystack = f"{t.name} {' '.join(groups)} {full_desc} {args_text}"
        tokens = _tokenize_tool_text(haystack)
        counter = Counter(tokens)
        doc_len = max(len(tokens), 1)
        total_len += doc_len
        for term in set(tokens):
            df_counts[term] += 1
        embed_text = f"{t.name} ({', '.join(groups)}): {full_desc} {args_text}".strip()
        content_hash = hashlib.sha256(embed_text.encode("utf-8")).hexdigest()[:24]
        candidates.append({
            "name": t.name,
            "risk_level": risk_level,
            "desc_first_line": desc_first_line,
            "groups": groups,
            "haystack_lower": haystack.lower(),
            "counter": counter,
            "doc_len": doc_len,
            "embed_text": embed_text,
            "content_hash": content_hash,
        })

    num_docs = max(len(candidates), 1)
    avg_doc_len = total_len / num_docs
    query_terms: list[str] = list(dict.fromkeys([
        *expanded,
        *(tok for phrase in expanded for tok in _tokenize_tool_text(phrase)),
    ]))
    idf_map = {
        term: math.log(1.0 + (num_docs - df_counts.get(term, 0) + 0.5) / (df_counts.get(term, 0) + 0.5))
        for term in query_terms
    }

    scored: list[tuple[float, dict[str, Any]]] = []
    query_lower = str(query or "").lower()
    has_write_intent = any(kw in query_lower for kw in _WRITE_INTENT_KEYWORDS)
    for item in candidates:
        score = _score_tool_document(
            name=item["name"],
            groups=item["groups"],
            haystack_lower=item["haystack_lower"],
            doc_counter=item["counter"],
            doc_len=item["doc_len"],
            avg_doc_len=avg_doc_len,
            idf_map=idf_map,
            raw_tokens=raw_tokens,
            query_terms=query_terms,
        )
        if score > 0:
            # 读意图查询不主动过滤写工具，仅降权使只读工具排在前列
            if not has_write_intent and item["risk_level"] in _MUTATING_RISK_LEVELS:
                score *= _READ_INTENT_WRITE_PENALTY
            scored.append((score, item))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["name"]))
    bm25_ranked = [item for _, item in scored]
    vector_ranked = _rank_vector_candidates(query, candidates)
    merged = _fuse_rankings_rrf(bm25_ranked, vector_ranked)
    top_items = merged[:_MAX_SEARCH_TOOLS_RESULTS]

    matched: list[str] = []
    unlocked_now: list[str] = []
    for item in top_items:
        matched.append(f"- {item['name']} [{item['risk_level']}]: {item['desc_first_line']}")
        if isinstance(ctx, AgentContext) and item["name"] not in ctx.unlocked_tools:
            ctx.unlocked_tools.add(item["name"])
            unlocked_now.append(item["name"])

    mcp_hints: list[str] = []
    if not is_readonly and "call_mcp_tool" not in disabled:
        mcp_hints = _search_enabled_mcp_hints(raw_tokens, query_terms)
        if mcp_hints and isinstance(ctx, AgentContext) and "call_mcp_tool" not in ctx.unlocked_tools:
            ctx.unlocked_tools.add("call_mcp_tool")
            unlocked_now.append("call_mcp_tool")

    if not matched and not mcp_hints:
        if isinstance(ctx, AgentContext):
            ctx.tool_discovery_log.append({
                "query": str(query or "")[:120],
                "matched": [],
                "unlocked": [],
            })
            if len(ctx.tool_discovery_log) > 20:
                del ctx.tool_discovery_log[:-20]
        return f"未找到与“{query}”匹配的可用工具。"
    if isinstance(ctx, AgentContext):
        ctx.tool_discovery_log.append({
            "query": str(query or "")[:120],
            "matched": [item["name"] for item in top_items],
            "unlocked": list(unlocked_now),
        })
        if len(ctx.tool_discovery_log) > 20:
            del ctx.tool_discovery_log[:-20]
    header = "已匹配并解锁以下工具（下一轮可直接调用）：" if unlocked_now else "已匹配以下工具（当前可用）："
    return header + "\n" + "\n".join([*matched, *mcp_hints])


CAPABILITY_TOOLS = [install_skill, configure_mcp_server, search_tools]

"""模型预设管理与热切换路由：/model/presets、/model/switch。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
from typing import Any
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

router = APIRouter()

_VALID_PROVIDERS = frozenset({"openai", "deepseek", "stepfun", "mimo"})
_PROVIDER_ORDER = ("deepseek", "openai", "stepfun", "mimo")
_PROVIDER_LABELS = {
    "deepseek": "DeepSeek",
    "openai": "OpenAI 兼容接口",
    "stepfun": "阶跃星辰（StepFun）",
    "mimo": "小米 MiMo",
}
_DEFAULT_BASE_URLS = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "stepfun": "https://api.stepfun.com/v1",
    "mimo": "https://api.xiaomimimo.com/v1",
}
_PRESET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NON_CHAT_MODEL_RE = re.compile(
    r"(?:^|[-_./])(asr|tts|voice|voiceclone|whisper|embed|embedding|rerank|"
    r"moderation|audio|realtime|transcribe|transcription|dall-e|imagen|sora|veo)(?:$|[-_./])",
    re.IGNORECASE,
)


def _is_chat_model_id(model_id: str) -> bool:
    """过滤明显的语音/嵌入/审核/生图等非对话模型，避免误填入对话卡槽。"""
    return not bool(_NON_CHAT_MODEL_RE.search(str(model_id or "").strip()))


def _model_sort_key(created_ts: int, model_id: str, *, use_created: bool) -> tuple:
    """将对话模型排在前面，并按时间或版本号倒序让最新模型始终位于前 3 位。"""
    is_chat = 1 if _is_chat_model_id(model_id) else 0
    nums = tuple(int(n) for n in re.findall(r"\d+", model_id))
    # 版本段逐位取负实现倒序（如 2.6 > 2.5，4.1 > 4），补齐长度避免类型冲突
    padded_nums = tuple(-n for n in nums[:6]) + (0,) * max(0, 6 - len(nums))
    if use_created:
        return (-is_chat, -created_ts, padded_nums, model_id.lower())
    return (-is_chat, padded_nums, model_id.lower())


def _providers_path() -> Path:
    from agent import config as config_mod

    base = config_mod.APP_HOME if config_mod.APP_HOME is not None else (config_mod.ROOT / "data")
    base.mkdir(parents=True, exist_ok=True)
    return base / "provider_configs.json"


def _provider_secret_account(provider: str) -> str:
    return f"model_provider:{provider}"


def _read_provider_configs() -> dict[str, dict[str, str]]:
    path = _providers_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for key, val in raw.items():
        if key in _VALID_PROVIDERS and isinstance(val, dict):
            out[key] = {"base_url": str(val.get("base_url") or "").strip()}
    return out


def _write_provider_configs(data: dict[str, dict[str, str]]) -> None:
    path = _providers_path()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _effective_provider_key(provider: str) -> str:
    from agent.config import MODEL
    from agent.secrets import get_secret

    shared = get_secret(_provider_secret_account(provider)) or ""
    if shared:
        return shared
    if provider == MODEL.provider and MODEL.api_key:
        return MODEL.api_key
    return ""


def _effective_provider_base_url(provider: str, configs: dict[str, dict[str, str]], items: list[dict[str, Any]]) -> str:
    from agent.config import MODEL

    cfg_url = (configs.get(provider) or {}).get("base_url", "").strip()
    if cfg_url:
        return cfg_url
    if provider == MODEL.provider and MODEL.base_url:
        return MODEL.base_url.strip()
    for item in items:
        if item["provider"] == provider and item.get("base_url"):
            return str(item["base_url"]).strip()
    return ""


def _presets_path() -> Path:
    from agent import config as config_mod

    base = config_mod.APP_HOME if config_mod.APP_HOME is not None else (config_mod.ROOT / "data")
    base.mkdir(parents=True, exist_ok=True)
    return base / "model_presets.json"


def _secret_account(preset_id: str) -> str:
    return f"model_preset:{preset_id}"


def _read_presets() -> list[dict[str, Any]]:
    path = _presets_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        pid = str(item.get("id") or "").strip()
        model = str(item.get("model") or "").strip()
        provider = str(item.get("provider") or "openai").strip().lower()
        if not pid or not _PRESET_ID_RE.fullmatch(pid) or not model:
            continue
        if provider not in _VALID_PROVIDERS:
            provider = "openai"
        items.append({
            "id": pid,
            "label": str(item.get("label") or model).strip() or model,
            "provider": provider,
            "model": model,
            "base_url": str(item.get("base_url") or "").strip(),
        })
    return items


def _write_presets(items: list[dict[str, Any]]) -> None:
    path = _presets_path()
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _has_preset_secret(preset_id: str) -> bool:
    from agent.secrets import get_secret

    return bool(get_secret(_secret_account(preset_id)))


def _active_summary(items: list[dict[str, Any]]) -> dict[str, str]:
    from agent.config import MODEL

    active_id = ""
    for item in items:
        if (
            item["provider"] == MODEL.provider
            and item["model"] == MODEL.model
            and (item["base_url"] or "") == (MODEL.base_url or "")
        ):
            active_id = item["id"]
            break
    return {
        "id": active_id,
        "provider": MODEL.provider,
        "model": MODEL.model,
        "base_url": MODEL.base_url or "",
    }


def _seed_current_if_empty(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from agent.config import MODEL

    if items:
        return items
    if not MODEL.model:
        return []
    seeded = [{
        "id": "default",
        "label": MODEL.model,
        "provider": MODEL.provider if MODEL.provider in _VALID_PROVIDERS else "openai",
        "model": MODEL.model,
        "base_url": MODEL.base_url or "",
    }]
    _write_presets(seeded)
    return seeded


class ModelPresetPayload(BaseModel):
    id: str = ""
    label: str = ""
    provider: str = Field(..., description="openai | deepseek | stepfun | mimo")
    model: str = Field(..., min_length=1, max_length=128)
    base_url: str = ""
    api_key: str = ""


class ModelSwitchPayload(BaseModel):
    preset_id: str = ""
    provider: str = ""
    model: str = ""
    base_url: str = ""


class ModelFetchPayload(BaseModel):
    provider: str = Field(..., description="openai | deepseek | stepfun | mimo")
    base_url: str = ""
    api_key: str = ""
    preset_id: str = ""


class ProviderConfigPayload(BaseModel):
    base_url: str = ""
    api_key: str = ""
    models: list[str] = Field(default_factory=list)


@router.get("/model/providers")
def list_model_providers() -> dict[str, Any]:
    """返回全部厂商共用配置（base_url / 是否已配 Key）及各自已保存的模型列表。"""
    from agent.config import MODEL

    configs = _read_provider_configs()
    items = _seed_current_if_empty(_read_presets())
    providers: list[dict[str, Any]] = []
    for prov in _PROVIDER_ORDER:
        prov_models: list[str] = []
        seen: set[str] = set()
        for item in items:
            if item["provider"] == prov and item["model"] not in seen:
                seen.add(item["model"])
                prov_models.append(item["model"])
        base_url = _effective_provider_base_url(prov, configs, items)
        has_key = bool(_effective_provider_key(prov))
        providers.append({
            "provider": prov,
            "name": _PROVIDER_LABELS.get(prov, prov),
            "default_base_url": _DEFAULT_BASE_URLS.get(prov, ""),
            "base_url": base_url,
            "has_api_key": has_key,
            "models": prov_models,
            "is_active_provider": prov == MODEL.provider,
            "configured": bool(has_key or prov_models or prov == MODEL.provider),
        })
    return {
        "active": _active_summary(items),
        "providers": providers,
    }


@router.post("/model/providers/{provider}")
def save_model_provider(provider: str, payload: ProviderConfigPayload) -> dict[str, Any]:
    """保存某个厂商的共用 Base URL、可选 API Key 及该厂商的模型卡槽列表。"""
    from agent.secrets import is_keychain_supported, set_secret

    prov = provider.strip().lower()
    if prov not in _VALID_PROVIDERS:
        raise HTTPException(status_code=422, detail=f"不支持的供应商：{prov}")
    base_url = payload.base_url.strip()
    if base_url and not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="Base URL 必须以 http:// 或 https:// 开头")

    api_key = payload.api_key.strip()
    if api_key:
        if not is_keychain_supported():
            raise HTTPException(status_code=400, detail="当前系统不支持 macOS Keychain 保存 API Key")
        try:
            set_secret(_provider_secret_account(prov), api_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    configs = _read_provider_configs()
    configs[prov] = {"base_url": base_url}
    _write_provider_configs(configs)

    # 规范化模型列表（去空、去重、保序）
    clean_models: list[str] = []
    seen: set[str] = set()
    for raw_m in payload.models:
        m = str(raw_m or "").strip()
        if m and m not in seen:
            seen.add(m)
            clean_models.append(m)

    # 保留其他厂商预设，用新的模型列表替换当前厂商的卡槽（保证输入栏下拉菜单同步）
    other_items = [it for it in _read_presets() if it["provider"] != prov]
    prov_items = [
        {
            "id": f"{prov}_{idx + 1}",
            "label": model,
            "provider": prov,
            "model": model,
            "base_url": base_url,
        }
        for idx, model in enumerate(clean_models)
    ]
    _write_presets(other_items + prov_items)
    return {
        "provider": prov,
        "base_url": base_url,
        "has_api_key": bool(_effective_provider_key(prov)),
        "models": clean_models,
        "items": prov_items,
    }


@router.get("/model/presets")
def list_model_presets() -> dict[str, Any]:
    """返回已保存的模型预设列表与当前生效模型（不回显明文 API Key）。"""
    from agent.config import MODEL

    items = _seed_current_if_empty(_read_presets())
    serialized = [
        {
            **item,
            "has_api_key": _has_preset_secret(item["id"]),
        }
        for item in items
    ]
    active = _active_summary(items)
    # 若当前运行模型不在预设中，临时在列表头部展示以便 UI 正确回显。
    if not active["id"] and MODEL.model:
        serialized.insert(0, {
            "id": "",
            "label": MODEL.model,
            "provider": MODEL.provider,
            "model": MODEL.model,
            "base_url": MODEL.base_url or "",
            "has_api_key": bool(MODEL.api_key),
            "ephemeral": True,
        })
    return {"active": active, "items": serialized}


@router.post("/model/presets")
def upsert_model_preset(payload: ModelPresetPayload) -> dict[str, Any]:
    """新增或更新模型预设；若提供 api_key 则存入 macOS Keychain。"""
    from agent.secrets import is_keychain_supported, set_secret

    provider = payload.provider.strip().lower()
    if provider not in _VALID_PROVIDERS:
        raise HTTPException(status_code=422, detail=f"不支持的供应商：{provider}")
    model = payload.model.strip()
    if not model:
        raise HTTPException(status_code=422, detail="模型名不能为空")
    base_url = payload.base_url.strip()
    if base_url and not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="Base URL 必须以 http:// 或 https:// 开头")

    preset_id = payload.id.strip() or f"p_{uuid.uuid4().hex[:8]}"
    if not _PRESET_ID_RE.fullmatch(preset_id):
        raise HTTPException(status_code=422, detail="预设 ID 仅允许字母、数字、下划线和连字符")

    label = payload.label.strip() or model
    items = _seed_current_if_empty(_read_presets())
    entry = {
        "id": preset_id,
        "label": label,
        "provider": provider,
        "model": model,
        "base_url": base_url,
    }
    replaced = False
    for idx, existing in enumerate(items):
        if existing["id"] == preset_id:
            items[idx] = entry
            replaced = True
            break
    if not replaced:
        items.append(entry)

    api_key = payload.api_key.strip()
    if api_key:
        if not is_keychain_supported():
            raise HTTPException(status_code=400, detail="当前系统不支持 macOS Keychain 保存独立 API Key")
        try:
            set_secret(_secret_account(preset_id), api_key)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    _write_presets(items)
    return {
        **entry,
        "has_api_key": _has_preset_secret(preset_id),
    }


@router.delete("/model/presets/{preset_id}")
def delete_model_preset(preset_id: str) -> dict[str, Any]:
    """删除模型预设及对应的 Keychain 凭据。"""
    from agent.secrets import delete_secret

    cleaned = preset_id.strip()
    items = _read_presets()
    next_items = [item for item in items if item["id"] != cleaned]
    if len(next_items) == len(items):
        raise HTTPException(status_code=404, detail=f"未找到模型预设：{cleaned}")
    _write_presets(next_items)
    delete_secret(_secret_account(cleaned))
    return {"removed": cleaned, "ok": True}


@router.post("/model/switch")
async def switch_model(payload: ModelSwitchPayload, request: Request) -> dict[str, Any]:
    """免重启热切换当前运行模型；有活跃任务时拒绝切换。"""
    from runtime import server as server_mod
    from agent.secrets import get_secret, is_keychain_supported, set_secret

    run_manager = getattr(request.app.state, "run_manager", None)
    if run_manager is not None and run_manager.active():
        raise HTTPException(
            status_code=409,
            detail="当前有任务正在运行，请等待完成或取消后再切换模型。",
        )

    preset_id = payload.preset_id.strip()
    target: dict[str, str] | None = None
    if preset_id:
        for item in _seed_current_if_empty(_read_presets()):
            if item["id"] == preset_id:
                target = dict(item)
                break
        if target is None:
            raise HTTPException(status_code=404, detail=f"未找到模型预设：{preset_id}")
    else:
        model = payload.model.strip()
        if not model:
            raise HTTPException(status_code=422, detail="请指定 preset_id 或 model")
        provider = (payload.provider.strip().lower() or server_mod.MODEL.provider)
        if provider not in _VALID_PROVIDERS:
            raise HTTPException(status_code=422, detail=f"不支持的供应商：{provider}")
        base_url = payload.base_url.strip() or _effective_provider_base_url(provider, _read_provider_configs(), _read_presets())
        if base_url and not base_url.startswith(("http://", "https://")):
            raise HTTPException(status_code=422, detail="Base URL 必须以 http:// 或 https:// 开头")
        target = {
            "id": "",
            "provider": provider,
            "model": model,
            "base_url": base_url,
        }

    updates: dict[str, str] = {
        "LLM_PROVIDER": target["provider"],
        "LLM_MODEL": target["model"],
        "LLM_BASE_URL": target["base_url"],
    }
    if preset_id and is_keychain_supported():
        preset_key = get_secret(_secret_account(preset_id)) or get_secret(_provider_secret_account(target["provider"]))
        if preset_key:
            try:
                set_secret("LLM_API_KEY", preset_key)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            # 清空进程级旧 Key，避免覆盖 reload_model_config 读取的新 Keychain 凭据
            os.environ.pop("LLM_API_KEY", None)
            updates["LLM_API_KEY"] = ""
    elif not preset_id and is_keychain_supported():
        shared_key = get_secret(_provider_secret_account(target["provider"]))
        if shared_key:
            try:
                set_secret("LLM_API_KEY", shared_key)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            os.environ.pop("LLM_API_KEY", None)
            updates["LLM_API_KEY"] = ""

    await asyncio.to_thread(server_mod._update_env_file, updates)
    await asyncio.to_thread(server_mod.reload_agent)
    return {
        "status": "ok",
        "preset_id": target["id"],
        "provider": server_mod.MODEL.provider,
        "model": server_mod.MODEL.model,
        "base_url": server_mod.MODEL.base_url or "",
    }


@router.post("/model/fetch")
async def fetch_provider_models(payload: ModelFetchPayload) -> dict[str, Any]:
    """调用厂商兼容 OpenAI 的 /models 接口，拉取当前厂商可用模型列表（不回显 API Key）。"""
    import httpx
    from agent.config import MODEL
    from agent.secrets import get_secret

    provider = payload.provider.strip().lower()
    if provider not in _VALID_PROVIDERS:
        raise HTTPException(status_code=422, detail=f"不支持的供应商：{provider}")

    base_url = payload.base_url.strip() or _DEFAULT_BASE_URLS.get(provider, "")
    if not base_url:
        raise HTTPException(status_code=422, detail="请先填写 Base URL")
    if not base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="Base URL 必须以 http:// 或 https:// 开头")

    api_key = payload.api_key.strip()
    if not api_key and payload.preset_id.strip():
        api_key = get_secret(_secret_account(payload.preset_id.strip())) or ""
    if not api_key:
        api_key = get_secret(_provider_secret_account(provider)) or ""
    if not api_key and provider == MODEL.provider:
        # 仅当目标地址为空、默认或与当前生效地址一致时复用当前 Key，防止把 Key 发往第三方地址
        req_norm = base_url.rstrip("/")
        cur_norm = (MODEL.base_url or _DEFAULT_BASE_URLS.get(MODEL.provider, "")).rstrip("/")
        if req_norm == cur_norm:
            api_key = MODEL.api_key or ""
    if not api_key:
        raise HTTPException(status_code=400, detail="请先填写 API Key（或选择已保存凭据的预设）后再拉取模型列表。")

    endpoint = base_url.rstrip("/")
    models_url = endpoint if endpoint.endswith("/models") else f"{endpoint}/models"

    def _do_fetch() -> dict[str, Any]:
        resp = httpx.get(
            models_url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10.0,
        )
        if resp.status_code in (401, 403):
            raise HTTPException(status_code=400, detail="鉴权失败，请检查 API Key 是否有效。")
        if resp.status_code >= 400:
            raise HTTPException(status_code=502, detail=f"拉取模型失败（HTTP {resp.status_code}）。")
        data = resp.json()
        raw_items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(raw_items, list):
            raise HTTPException(status_code=502, detail="厂商返回格式不支持（缺少 data 列表）。")
        seen: set[str] = set()
        entries: list[tuple[int, str]] = []
        created_values: set[int] = set()
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("id") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            raw_created = entry.get("created")
            if isinstance(raw_created, (int, float)) and raw_created > 0:
                created_ts = int(raw_created)
                created_values.add(created_ts)
            else:
                created_ts = 0
            entries.append((created_ts, mid))
        # 仅当厂商返回了多个不同时间戳时才按 created 排序，否则按版本号倒序
        use_created = len(created_values) > 1
        entries.sort(key=lambda pair: _model_sort_key(pair[0], pair[1], use_created=use_created))
        models = [mid for _, mid in entries]
        chat_models = [mid for mid in models if _is_chat_model_id(mid)]
        latest_models = (chat_models or models)[:3]
        return {
            "provider": provider,
            "base_url": endpoint,
            "models": models,
            "chat_models": chat_models,
            "latest_models": latest_models,
            "count": len(models),
        }

    try:
        return await asyncio.to_thread(_do_fetch)
    except HTTPException:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=f"拉取模型列表失败：{type(exc).__name__}") from exc

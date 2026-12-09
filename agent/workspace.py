"""单次运行工作区上下文与细粒度规则，供并发工具调用共享目录与权限边界。"""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable, Iterator, Literal

from .config import APP_HOME

MAX_WORKSPACE_RULE_PATHS = 50
MAX_WORKSPACE_INSTRUCTIONS_CHARS = 1200


@dataclass(frozen=True)
class WorkspaceRules:
    """单个工作区的细粒度目录边界与项目规则说明。"""

    blocked_paths: tuple[str, ...] = ()
    read_only_paths: tuple[str, ...] = ()
    instructions: str = ""


_ACTIVE_WORKSPACE: ContextVar[Path | None] = ContextVar("agent_active_workspace", default=None)
_ACTIVE_RULES: ContextVar[WorkspaceRules | None] = ContextVar("agent_active_workspace_rules", default=None)


def _normalize_relative_rule_path(raw: str) -> str:
    """规范化工作区相对路径规则，拒绝越界、空串与工作区根目录本身。"""
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        raise ValueError("规则路径不能为空。")
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":"):
        raise ValueError(f"规则路径必须是工作区内的相对路径：{raw}")
    posix = PurePosixPath(cleaned)
    parts = [part for part in posix.parts if part not in ("", ".")]
    if not parts:
        raise ValueError("不能将工作区根目录 '.' 设为禁止或只读规则。")
    if any(part == ".." for part in parts):
        raise ValueError(f"规则路径不能包含 '..'：{raw}")
    return "/".join(parts)


def normalize_workspace_rules(
    blocked_paths: Iterable[str] = (),
    read_only_paths: Iterable[str] = (),
    instructions: str = "",
) -> WorkspaceRules:
    """校验并去重工作区规则，限制条数与说明长度。"""
    def _clean_list(items: Iterable[str], label: str) -> tuple[str, ...]:
        seen: list[str] = []
        for item in items:
            normalized = _normalize_relative_rule_path(str(item))
            if normalized not in seen:
                seen.append(normalized)
        if len(seen) > MAX_WORKSPACE_RULE_PATHS:
            raise ValueError(f"{label}最多配置 {MAX_WORKSPACE_RULE_PATHS} 条。")
        return tuple(seen)

    blocked = _clean_list(blocked_paths, "禁止访问路径")
    read_only = _clean_list(read_only_paths, "只读路径")
    text = str(instructions or "").strip()
    if len(text) > MAX_WORKSPACE_INSTRUCTIONS_CHARS:
        raise ValueError(f"项目规则说明不能超过 {MAX_WORKSPACE_INSTRUCTIONS_CHARS} 个字符。")
    return WorkspaceRules(blocked_paths=blocked, read_only_paths=read_only, instructions=text)


def _rules_file() -> Path | None:
    """返回应用支持目录下的工作区规则配置文件；无 APP_HOME 时返回 None。"""
    if APP_HOME is None:
        return None
    return APP_HOME / "workspace-rules.json"


def _read_all_rules() -> dict[str, dict[str, object]]:
    path = _rules_file()
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def load_workspace_rules(workspace: Path) -> WorkspaceRules:
    """从应用支持目录读取指定规范化工作区的规则；损坏或未配置时返回空规则。"""
    key = str(workspace.expanduser().resolve())
    entry = _read_all_rules().get(key)
    if not isinstance(entry, dict):
        return WorkspaceRules()
    try:
        return normalize_workspace_rules(
            blocked_paths=entry.get("blocked_paths") or (),
            read_only_paths=entry.get("read_only_paths") or (),
            instructions=str(entry.get("instructions") or ""),
        )
    except (TypeError, ValueError):
        return WorkspaceRules()


def save_workspace_rules(workspace: Path, rules: WorkspaceRules) -> WorkspaceRules:
    """原子保存指定工作区的规则到应用支持目录。"""
    path = _rules_file()
    if path is None:
        raise ValueError("当前运行模式未配置应用数据目录，无法持久化工作区规则。")
    normalized = normalize_workspace_rules(
        blocked_paths=rules.blocked_paths,
        read_only_paths=rules.read_only_paths,
        instructions=rules.instructions,
    )
    key = str(workspace.expanduser().resolve())
    payload = _read_all_rules()
    if not normalized.blocked_paths and not normalized.read_only_paths and not normalized.instructions:
        payload.pop(key, None)
    else:
        payload[key] = {
            "blocked_paths": list(normalized.blocked_paths),
            "read_only_paths": list(normalized.read_only_paths),
            "instructions": normalized.instructions,
        }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return normalized


def current_workspace(default: Path) -> Path:
    """返回当前异步任务绑定的工作区；未绑定时沿用应用默认目录。"""
    return _ACTIVE_WORKSPACE.get() or default


def current_workspace_rules() -> WorkspaceRules:
    """返回当前上下文绑定的工作区规则。"""
    active_rules = _ACTIVE_RULES.get()
    if active_rules is not None:
        return active_rules
    active_ws = _ACTIVE_WORKSPACE.get()
    if active_ws is not None:
        return load_workspace_rules(active_ws)
    return WorkspaceRules()


def match_workspace_rule(
    target: Path,
    workspace: Path,
    rules: WorkspaceRules | None = None,
) -> Literal["blocked", "read_only"] | None:
    """判断工作区内目标路径是否命中禁止访问或只读规则。"""
    active_rules = rules if rules is not None else current_workspace_rules()
    if not active_rules.blocked_paths and not active_rules.read_only_paths:
        return None
    try:
        rel = target.relative_to(workspace).as_posix()
    except ValueError:
        return "blocked"
    if rel == ".":
        return None
    for prefix in active_rules.blocked_paths:
        if rel == prefix or rel.startswith(f"{prefix}/"):
            return "blocked"
    for prefix in active_rules.read_only_paths:
        if rel == prefix or rel.startswith(f"{prefix}/"):
            return "read_only"
    return None


@contextmanager
def workspace_scope(
    path: str | Path | None,
    *,
    rules: WorkspaceRules | None = None,
) -> Iterator[None]:
    """在当前任务上下文临时绑定规范化工作区与规则，并在退出时恢复原值。"""
    if path is None:
        if rules is None:
            yield
            return
        rules_token = _ACTIVE_RULES.set(rules)
        try:
            yield
        finally:
            _ACTIVE_RULES.reset(rules_token)
        return
    workspace = Path(path).expanduser().resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("工作目录必须是已存在的文件夹。")
    ws_token = _ACTIVE_WORKSPACE.set(workspace)
    resolved_rules = rules if rules is not None else load_workspace_rules(workspace)
    rules_token = _ACTIVE_RULES.set(resolved_rules)
    try:
        yield
    finally:
        _ACTIVE_RULES.reset(rules_token)
        _ACTIVE_WORKSPACE.reset(ws_token)

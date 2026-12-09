"""macOS Keychain 受控凭据存储：仅保存模型 API Key 与 MCP 环境变量引用值，不落盘明文。"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from .config import APP_HOME, ROOT

KEYCHAIN_SERVICE = "com.fmq.automationagent"
_SECURITY_BIN = "/usr/bin/security"
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_MCP_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def is_keychain_supported() -> bool:
    """仅在 macOS 且系统自带 security 工具可用时启用 Keychain。"""
    return sys.platform == "darwin" and Path(_SECURITY_BIN).is_file()


def _keys_index_file() -> Path:
    base = APP_HOME if APP_HOME is not None else ROOT / "data"
    return base / "keychain-keys.json"


def _validate_account(account: str) -> str:
    cleaned = account.strip()
    if not _ACCOUNT_RE.fullmatch(cleaned):
        raise ValueError("凭据账号标识无效。")
    return cleaned


def _validate_mcp_key_name(name: str) -> str:
    cleaned = name.strip()
    if not _MCP_KEY_RE.fullmatch(cleaned):
        raise ValueError("MCP 密钥变量名仅允许字母、数字和下划线，且不能以数字开头。")
    return cleaned


def _escape_security_arg(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def get_secret(account: str) -> str | None:
    """从 macOS Keychain 读取指定账号的密钥；未找到或不可用时返回 None。"""
    if not is_keychain_supported():
        return None
    cleaned = _validate_account(account)
    try:
        proc = subprocess.run(
            [_SECURITY_BIN, "find-generic-password", "-a", cleaned, "-s", KEYCHAIN_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    val = proc.stdout.rstrip("\r\n")
    return val if val else None


def set_secret(account: str, value: str) -> None:
    """通过 security -i 标准输入写入 macOS Keychain，避免密钥出现在进程命令行参数中。"""
    if not is_keychain_supported():
        raise ValueError("当前系统不支持 macOS Keychain。")
    cleaned = _validate_account(account)
    if not value or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("密钥不能为空，且不能包含换行或空字符。")
    cmd = (
        f"add-generic-password -U -a {_escape_security_arg(cleaned)} "
        f"-s {_escape_security_arg(KEYCHAIN_SERVICE)} -w {_escape_security_arg(value)}\n"
    )
    proc = subprocess.run(
        [_SECURITY_BIN, "-i"],
        input=cmd,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode != 0:
        raise ValueError("写入 macOS Keychain 失败。")


def delete_secret(account: str) -> bool:
    """从 macOS Keychain 删除指定账号密钥。"""
    if not is_keychain_supported():
        return False
    cleaned = _validate_account(account)
    proc = subprocess.run(
        [_SECURITY_BIN, "delete-generic-password", "-a", cleaned, "-s", KEYCHAIN_SERVICE],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    return proc.returncode == 0


def list_mcp_secret_names() -> list[str]:
    """仅返回已登记在 Keychain 中的 MCP 密钥变量名列表（绝不返回密钥值）。"""
    path = _keys_index_file()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return sorted({str(item) for item in data if _MCP_KEY_RE.fullmatch(str(item))})


def _save_mcp_secret_names(names: list[str]) -> None:
    path = _keys_index_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.write_text(json.dumps(sorted(set(names)), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def save_mcp_secret(name: str, value: str) -> str:
    """保存 MCP 密钥到 macOS Keychain，并在本地索引仅记录变量名。"""
    cleaned = _validate_mcp_key_name(name)
    set_secret(f"mcp:{cleaned}", value)
    names = list_mcp_secret_names()
    if cleaned not in names:
        names.append(cleaned)
        _save_mcp_secret_names(names)
    return cleaned


def remove_mcp_secret(name: str) -> bool:
    """从 macOS Keychain 与本地变量名索引中移除 MCP 密钥。"""
    cleaned = _validate_mcp_key_name(name)
    deleted = delete_secret(f"mcp:{cleaned}")
    names = [item for item in list_mcp_secret_names() if item != cleaned]
    _save_mcp_secret_names(names)
    return deleted

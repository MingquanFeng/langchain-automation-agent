"""运行记录、审批预览与日志的最小凭据脱敏。"""

from __future__ import annotations

import logging
import re
from typing import Any


_WS_BEARER_SUBPROTOCOL = re.compile(r"(?i)\bbearer\.[a-z0-9._~+/=-]+")
_BEARER_TOKEN = re.compile(r"(?i)\bbearer[ \t]+[a-z0-9._~+/=-]+")
_BASIC_AUTH = re.compile(r"(?i)\b(authorization[ \t]*[:=][ \t]*['\"]?basic)[ \t]+[a-z0-9+/=]+")
_URL_PASSWORD = re.compile(r"(https?://[^\s:/@]+:)([^@\s/]+)(@)", re.I)
_STANDALONE_SK = re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])"
    r"((?:[A-Za-z0-9_]*[_-])?(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|"
    r"id[_ -]?token|auth(?:orization)?|bearer|client[_ -]?secret|password|passwd|secret|token))"
    r"(['\"]?[ \t]*[:=][ \t]*['\"]?)([^\s,;'\")\]}]+)"
)


def _replace_secret_assignment(match: re.Match[str]) -> str:
    value = match.group(3)
    if value == "[已隐藏]":
        return match.group(0)
    if value.lower() in {"bearer", "basic"}:
        trailing = match.string[match.end():].lstrip(" \t")
        if trailing.startswith("[已隐藏]"):
            return match.group(0)
    return f"{match.group(1)}{match.group(2)}[已隐藏]"


def redact_sensitive_text(value: object) -> str:
    """保留可诊断的错误上下文，同时替换常见凭据值。"""
    text = str(value)
    text = _WS_BEARER_SUBPROTOCOL.sub("bearer.[已隐藏]", text)
    text = _BEARER_TOKEN.sub("Bearer [已隐藏]", text)
    text = _BASIC_AUTH.sub(r"\1 [已隐藏]", text)
    text = _URL_PASSWORD.sub(r"\1[已隐藏]\3", text)
    text = _SECRET_ASSIGNMENT.sub(_replace_secret_assignment, text)
    return _STANDALONE_SK.sub("[已隐藏]", text)


def redact_value(value: Any) -> Any:
    """递归脱敏审批参数或事件载荷中的字符串值。"""
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item) for item in value)
    if isinstance(value, dict):
        return {key: redact_value(item) for key, item in value.items()}
    return value


class RedactingFormatter(logging.Formatter):
    """在输出日志正文和异常堆栈前脱敏常见凭据。"""

    def __init__(
        self,
        inner: logging.Formatter | None = None,
        fmt: str | None = None,
        datefmt: str | None = None,
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self._inner = inner or logging.Formatter(fmt=fmt, datefmt=datefmt)

    def format(self, record: logging.LogRecord) -> str:
        return redact_sensitive_text(self._inner.format(record))


def install_log_redaction(*logger_names: str) -> None:
    """为根日志器与指定日志器的所有处理器安装凭据脱敏格式化器。"""
    targets = [logging.getLogger(), *(logging.getLogger(name) for name in logger_names)]
    for target in targets:
        for handler in target.handlers:
            if not isinstance(handler.formatter, RedactingFormatter):
                handler.setFormatter(RedactingFormatter(handler.formatter))

"""兼容旧导入路径：实际脱敏实现已迁至 agent.redaction。"""

from agent.redaction import (
    RedactingFormatter,
    install_log_redaction,
    redact_sensitive_text,
    redact_value,
)

__all__ = [
    "RedactingFormatter",
    "install_log_redaction",
    "redact_sensitive_text",
    "redact_value",
]

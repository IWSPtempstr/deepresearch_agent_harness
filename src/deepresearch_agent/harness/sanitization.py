"""Stable redaction for error text and public failure payloads."""
from __future__ import annotations

import re
from typing import Any

_PATTERNS = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"(?i)\b(?:sk|pk|api[_-]?key)[-_a-z0-9]*\s*[:=]\s*[^\s,;]+"), "api_key=[REDACTED]"),
    (re.compile(r"(?i)Bearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|redis|mongodb(?:\+srv)?)://[^\s]+"), "[REDACTED_DSN]"),
    (re.compile(r"(?i)\b(password|passwd|token|secret)\s*[:=]\s*[^\s,;]+"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)(?:/home/|/root/|[A-Za-z]:\\)[^\s\"']+"), "[REDACTED_PATH]"),
)

def sanitize_error(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text[:2000]

def sanitize_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: (sanitize_error(v) if k in {"error_message", "message", "error", "detail"} else sanitize_payload(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_payload(v) for v in value]
    return value

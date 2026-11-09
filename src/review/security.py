from __future__ import annotations

import base64
from collections.abc import Callable


def redact_token(text: str, token: str) -> str:
    if not token:
        return text
    basic = base64.b64encode(f"oauth2:{token}".encode()).decode()
    return text.replace(token, "[REDACTED]").replace(basic, "[REDACTED]")


def redact_value(value, redact: Callable[[str], str]):
    """Sanitize structured data without relying on JSON escaping conventions."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_value(item, redact) for item in value]
    if isinstance(value, dict):
        return {
            redact(key) if isinstance(key, str) else key: redact_value(item, redact)
            for key, item in value.items()
        }
    return value

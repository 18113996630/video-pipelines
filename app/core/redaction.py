from __future__ import annotations

import os
import re
from typing import Any

REDACTED = "***REDACTED***"

SECRET_KEY_PATTERN = re.compile(r"(?i)(api[_-]?key|access[_-]?key|token|secret|password|authorization)")
SK_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{8,}")
BEARER_PATTERN = re.compile(r"(?i)(bearer\s+)\S+")
ASSIGNMENT_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9])((?:[A-Za-z0-9]+[_-])*(?:api[_-]?key|access[_-]?key|token|secret|password|authorization|key))"
    r"([\"']?\s*[=:]\s*)([\"']?)([^\s\"',}]+)"
)
BARE_TOKENS_PATTERN = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(tokens)([\"']?\s*[=:]\s*)([\"']?)([^\s\"',}]+)"
)
ENV_NAME_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD")


def _mask_assignment(match: re.Match[str]) -> str:
    if match.group(4).lower() == "bearer":
        return match.group(0)
    return match.group(1) + match.group(2) + match.group(3) + REDACTED


def redact_text(text: str) -> str:
    for name, value in os.environ.items():
        if len(value) >= 8 and any(marker in name.upper() for marker in ENV_NAME_MARKERS):
            text = text.replace(value, REDACTED)
    text = SK_PATTERN.sub(REDACTED, text)
    text = BEARER_PATTERN.sub(lambda match: match.group(1) + REDACTED, text)
    text = ASSIGNMENT_PATTERN.sub(_mask_assignment, text)
    text = BARE_TOKENS_PATTERN.sub(_mask_assignment, text)
    return text


def redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _is_secret_key(key):
                redacted[key] = _mask_leaves(item)
            else:
                redacted[key] = redact_obj(item)
        return redacted
    if isinstance(value, list):
        return [redact_obj(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_obj(item) for item in value)
    return value


def _is_secret_key(key: str) -> bool:
    return bool(SECRET_KEY_PATTERN.search(key)) and not key.lower().endswith("_tokens")


def _mask_leaves(value: Any) -> Any:
    if isinstance(value, str):
        return REDACTED if value else value
    if isinstance(value, dict):
        return {key: _mask_leaves(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_leaves(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_mask_leaves(item) for item in value)
    if value is None or isinstance(value, bool):
        return value
    return REDACTED


def redact_processor(logger: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """structlog processor: redact secrets from every event value before rendering."""
    return {key: redact_obj(value) for key, value in event_dict.items()}

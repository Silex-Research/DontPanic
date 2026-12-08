"""The one reader of protocol-defined error fields, for every harness.

Nothing here truncates, and a completed assistant reply is never returned:
``result`` / ``response`` / message text is read only from an object that
reports itself as an error.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

_ERROR_KEYS = ("error", "errors")
_FAILED_ONLY_KEYS = ("subtype", "api_error_status", "status", "code", "message", "result")
_FAILED_TYPES = ("error", "turn.failed")


def _leaves(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    elif value is not None and value != "" and not isinstance(value, bool):
        yield str(value)


def error_fields(payload: Any) -> list[str]:
    """Every error string of one protocol object: a CLI result, a stream event
    or an API response body. Empty when it reports no error."""
    if not isinstance(payload, dict):
        return []
    parts: list[str] = []
    for key in _ERROR_KEYS:
        parts.extend(_leaves(payload.get(key)))
    failed = (
        payload.get("is_error") is True
        or payload.get("type") in _FAILED_TYPES
        or str(payload.get("subtype") or "").startswith("error")
    )
    if failed:
        for key in _FAILED_ONLY_KEYS:
            parts.extend(_leaves(payload.get(key)))
        if not parts:
            parts.append("reported an error")
    item = payload.get("item")
    if isinstance(item, dict) and item.get("type") == "error":
        parts.extend(_leaves(item.get("message")))
    choices = payload.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        if isinstance(choice, dict):
            parts.extend(_leaves(choice.get("error")))
    return parts


def _json_object(text: str) -> dict | None:
    text = text.strip()
    if not text.startswith("{"):
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def structured_error_text(stdout: bytes) -> str:
    """Error fields reported on stdout, as one JSON document or as JSON lines."""
    raw = stdout.decode(errors="replace")
    whole = _json_object(raw)
    objects = [whole] if whole is not None else [_json_object(line) for line in raw.splitlines()]
    return "\n".join(part for obj in objects for part in error_fields(obj))


def plain_stdout_text(stdout: bytes, exit_code: int | None) -> str:
    """Non-JSON stdout of a process that failed: CLI output, not a reply."""
    if exit_code in (0, None):
        return ""
    raw = stdout.decode(errors="replace")
    if _json_object(raw) is not None:
        return ""
    return "\n".join(line for line in raw.splitlines() if not line.lstrip().startswith("{"))


__all__ = ["error_fields", "plain_stdout_text", "structured_error_text"]

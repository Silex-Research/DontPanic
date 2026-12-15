"""The one reader of protocol output, for every harness.

Nothing here truncates, and a completed assistant reply is never returned:
``result`` / ``response`` / message text is read only from an object that
reports itself as an error, and then every string of it is read. Anything this module does not positively recognize
makes the output "not fully parsed", which classification treats as fail closed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate.diagnostic_text import REDACTED_FIELD, SECRET_KEY_RE

_ERROR_KEYS = ("error", "errors")
_FAILED_ONLY_KEYS = ("subtype", "api_error_status", "status", "code", "message", "result")
_FAILED_TYPES = ("error", "turn.failed")
_KNOWN_TYPES = (
    "result",
    "error",
    "thread.started",
    "turn.started",
    "turn.completed",
    "turn.failed",
    "item.started",
    "item.updated",
    "item.completed",
)
_KNOWN_KEYS = frozenset({"response", "result", "stats", "is_error", "error", "errors", "choices"})


def _values(value: dict) -> list[Any]:
    """The values of an object. Flattening loses the key names, so a
    secret-named field is withheld here, while the name is still known."""
    return [
        REDACTED_FIELD if SECRET_KEY_RE.match(str(key)) and item is not None else item
        for key, item in value.items()
    ]


def _leaves(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        value = _values(value)
    if isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    elif value is not None and value != "" and not isinstance(value, bool):
        yield str(value)


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        value = _values(value)
    if isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str) and value:
        yield value


def _siblings(obj: dict) -> Iterator[str]:
    """Every other string of an object that reports an error. Numbers count only
    under the status keys, so a token count cannot read as a status code."""
    for key in _FAILED_ONLY_KEYS:
        yield from _leaves(obj.get(key))
    for key, value in obj.items():
        if key not in (*_ERROR_KEYS, *_FAILED_ONLY_KEYS, "type", "choices"):
            secret = SECRET_KEY_RE.match(str(key)) and value is not None
            yield from _strings(REDACTED_FIELD if secret else value)


def error_fields(payload: Any) -> list[str]:
    """Every error string of one protocol object: a CLI result, a stream event
    or an API response body. Empty when it reports no error."""
    if not isinstance(payload, dict):
        return []
    parts: list[str] = []
    for key in _ERROR_KEYS:
        for value in occurrences(payload, key):
            parts.extend(_leaves(value))
    failed = (
        bool(parts)
        or payload.get("is_error") is True
        or payload.get("type") in _FAILED_TYPES
        or str(payload.get("subtype") or "").startswith("error")
    )
    if failed:
        parts.extend(_siblings(payload))
        if not parts:
            parts.append("reported an error")
    # An item is read like any other object: its own error fields, and when it
    # reports an error (by type or by field), every other string of it too.
    parts.extend(error_fields(payload.get("item")))
    choices = payload.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        if isinstance(choice, dict):
            found = list(_leaves(choice.get("error")))
            if choice.get("finish_reason") == "error":
                found.append("finish_reason error")
            if found:
                parts.extend([*found, *_siblings(choice)])
    return parts


def failed_objects(payload: Any) -> list[dict]:
    """The objects of one protocol object that report an error, whole: every key
    and value of them is diagnostic text. A completed reply is never one."""
    if not isinstance(payload, dict):
        return []
    if (
        any(payload.get(key) for key in _ERROR_KEYS)
        or payload.get("is_error") is True
        or payload.get("type") in _FAILED_TYPES
        or str(payload.get("subtype") or "").startswith("error")
    ):
        return [payload]
    found = failed_objects(payload.get("item"))
    choices = payload.get("choices")
    for choice in choices if isinstance(choices, list) else []:
        if isinstance(choice, dict) and (
            choice.get("error") or choice.get("finish_reason") == "error"
        ):
            found.append(choice)
    return found


_DUPLICATE_SUFFIX_RE = re.compile(r"(?:__dup[0-9]+)+$")


def original_key(key: str) -> str:
    """The key as the provider wrote it, without the duplicate marker."""
    return _DUPLICATE_SUFFIX_RE.sub("", key)


def occurrences(obj: dict, key: str) -> list[Any]:
    """Every value ``key`` had in an object read by :func:`json_object`."""
    return [value for name, value in obj.items() if original_key(str(name)) == key]


def _keep_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    """An object whose repeated keys all survive (``key``, ``key__dup1`` ...), so
    classification sees every value, not only the last. Read one back with
    :func:`occurrences`."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        name, count = key, 0
        while name in out:
            count += 1
            name = f"{key}__dup{count}"
        out[name] = value
    return out


def json_object(text: str) -> dict | None:
    """``text`` as one JSON object, or None. Duplicate keys keep every value."""
    text = text.strip()
    if not text.startswith("{"):
        return None
    try:
        value = json.loads(text, object_pairs_hook=_keep_duplicates)
    except (json.JSONDecodeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class StdoutReport:
    errors: str = ""
    """Every error field, newline joined."""
    plain: str = ""
    """Every line that is not a JSON object, including broken ones."""
    parsed: bool = True
    """True only for empty output or objects of a known protocol shape."""
    objects: tuple[dict, ...] = ()


def read_stdout(stdout: bytes) -> StdoutReport:
    """Read stdout as one JSON document or as JSON lines."""
    raw = stdout.decode(errors="replace")
    if not raw.strip():
        return StdoutReport()
    whole = json_object(raw)
    objects: list[dict] = []
    plain: list[str] = []
    if whole is not None:
        objects.append(whole)
    else:
        for line in raw.splitlines():
            if not line.strip():
                continue
            value = json_object(line)
            if value is None:
                plain.append(line)
            else:
                objects.append(value)
    known = all(obj.get("type") in _KNOWN_TYPES or _KNOWN_KEYS & obj.keys() for obj in objects)
    return StdoutReport(
        errors="\n".join(part for obj in objects for part in error_fields(obj)),
        plain="\n".join(plain),
        parsed=not plain and known,
        objects=tuple(objects),
    )


__all__ = [
    "StdoutReport",
    "error_fields",
    "failed_objects",
    "json_object",
    "occurrences",
    "original_key",
    "read_stdout",
]

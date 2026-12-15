"""The one reader of protocol output, for every harness.

Nothing here truncates. :func:`error_fields` returns only what states an error,
never a reply beside one; classification scans the whole objects separately for
what rules a retry out. A repeated key keeps every value, and any one of them can
report an error. Anything this module does not positively recognize makes the
output "not fully parsed", which classification treats as fail closed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate.diagnostic_text import REDACTED_FIELD, SECRET_KEY_RE

_ERROR_KEYS = ("error", "errors")
_STATUS_KEYS = ("subtype", "api_error_status", "status", "code")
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


def _flagged(obj: dict) -> bool:
    """The object says that it is an error, apart from any error field."""
    return (
        any(value is True for value in occurrences(obj, "is_error"))
        or any(value in _FAILED_TYPES for value in occurrences(obj, "type"))
        or any(str(value or "").startswith("error") for value in occurrences(obj, "subtype"))
    )


def error_fields(payload: Any) -> list[str]:
    """Every string that states an error in one protocol object: a CLI result, a
    stream event or an API response body. Empty when it reports no error.

    These are the error fields and status codes. ``message`` and ``result`` count
    only when the object is itself the error; beside an error field, ``result``
    is a reply."""
    if not isinstance(payload, dict):
        return []
    errors = [value for key in _ERROR_KEYS for value in occurrences(payload, key) if value]
    flagged = _flagged(payload)
    parts = list(_leaves(errors))
    if errors or flagged:
        keys = [*_STATUS_KEYS]
        if flagged:
            keys += ["message"] if parts else ["message", "result"]
        for key in keys:
            parts.extend(_leaves(occurrences(payload, key)))
        if not parts:
            parts.append("reported an error")
    # An item is read like any other object.
    for item in occurrences(payload, "item"):
        parts.extend(error_fields(item))
    for choices in occurrences(payload, "choices"):
        for choice in choices if isinstance(choices, list) else []:
            if isinstance(choice, dict):
                parts.extend(_leaves([e for e in occurrences(choice, "error") if e]))
                if "error" in occurrences(choice, "finish_reason"):
                    parts.append("finish_reason error")
    return parts


_DUPLICATE_SUFFIX_RE = re.compile(r"(?:__dup[0-9]+)+$")


def original_key(key: str) -> str:
    """The key as the provider wrote it, without the duplicate marker."""
    return _DUPLICATE_SUFFIX_RE.sub("", key)


def occurrences(obj: dict, key: str) -> list[Any]:
    """Every value ``key`` had in an object read by :func:`json_object`."""
    return [value for name, value in obj.items() if original_key(str(name)) == key]


def single(obj: Any, key: str) -> Any:
    """The value of ``key``, or None when it is absent or repeated with
    different values: an ambiguous field is not a usable one."""
    values = occurrences(obj, key) if isinstance(obj, dict) else []
    return values[0] if values and all(value == values[0] for value in values) else None


_MAX_NUMBER = 10**12


def safe_number(value: Any) -> int | float | None:
    """A usage number a provider reported, or None for anything else (text, a
    bool, negative, NaN or absurdly large). Never raises, so no provider text can
    travel in an exception."""
    if type(value) not in (int, float) or not 0 <= value <= _MAX_NUMBER:
        return None
    return value


def token_count(usage: Any, *keys: str) -> int:
    """The sum of these token counts of a provider's usage object. A missing or
    malformed count is 0."""
    counts = [safe_number(single(usage, key)) for key in keys]
    return sum(count for count in counts if isinstance(count, int))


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
    except (ValueError, RecursionError):  # an over-long integer is a plain ValueError
        return None
    return value if isinstance(value, dict) else None


@dataclass(frozen=True)
class StdoutReport:
    errors: str = ""
    """Every :func:`error_fields` string, newline joined."""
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
    "json_object",
    "occurrences",
    "original_key",
    "read_stdout",
    "safe_number",
    "single",
    "token_count",
]

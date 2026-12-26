"""The one reader of protocol output, for every harness.

Two questions are kept apart. What rules a retry out is searched for in whole
objects. What an error *states* (:func:`stated_evidence`) is read only from the
fixed diagnostic fields of :func:`stated_fields`, at every depth, and a code or a
delay only when it is one, so a reply, tool output or any other nested text is never
evidence of a transient failure.

Nothing here truncates. A repeated key keeps every value, and any one of them can
report an error. Anything this module does not positively recognize makes the
output "not fully parsed", which classification treats as fail closed.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate.diagnostic_text import (
    RETRY_AFTER_KEY_RE,
    is_code,
    normalize_diagnostic,
    parse_delay,
)

_ERROR_KEYS = ("error", "errors")
# Where an error is stated.
_STATUS_KEYS = ("subtype", "api_error_status", "status", "code")
_TEXT_KEYS = ("type", "message", "reason")
# Read as text; every other key above holds a code.
_FREE_TEXT_KEYS = (*_ERROR_KEYS, "message", "reason")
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


def _errors(obj: dict) -> list[Any]:
    return [value for key in _ERROR_KEYS for value in occurrences(obj, key) if value]


def _vouches(obj: dict) -> bool:
    """False when ``obj`` has a subtype that is no code: nothing in it is evidence then,
    whatever else it says."""
    return all(is_code(value) for value in occurrences(obj, "subtype"))


def _delays(obj: Any) -> dict:
    """The Retry-After fields of ``obj`` that hold a delay."""
    return {
        key: value
        for key, value in (obj.items() if isinstance(obj, dict) else ())
        if RETRY_AFTER_KEY_RE.fullmatch(str(key)) and parse_delay(value) is not None
    }


def _diagnostic_fields(obj: dict, *, protocol: bool = False) -> tuple[bool, dict]:
    """THE admission decision for one object: ``(it reports an error, its evidence)``.
    The two are separate: an object that does not vouch for its fields can still
    report an error, but has no evidence.

    Evidence is the fixed diagnostic fields. A ``message`` beside an error field states
    nothing, unless the object is itself the error. Only ``error``, ``message`` and
    ``reason`` are free text: a code or a delay field that holds anything else states
    nothing at all. ``protocol``: ``obj`` is a protocol object, not one found in text;
    a CLI result flagged as failed carries its error text in ``result``."""
    errors = _errors(obj)
    failed_event = any(value in _FAILED_TYPES for value in occurrences(obj, "type"))
    flagged = (
        failed_event
        or any(value is True for value in occurrences(obj, "is_error"))
        or any(str(value or "").startswith("error") for value in occurrences(obj, "subtype"))
    )
    reported = bool(errors) or flagged
    if not _vouches(obj):
        return reported, {}
    allowed = (*_ERROR_KEYS, *_STATUS_KEYS)
    if flagged or not errors:
        allowed += _TEXT_KEYS
    fields = _delays(obj)
    for key, value in obj.items():
        name = original_key(str(key))
        if name == "headers":  # only a way to a Retry-After header
            fields[key] = _delays(value)
        elif name in allowed and (name in _FREE_TEXT_KEYS or is_code(value)):
            fields[key] = value
    if protocol and flagged and not (errors or failed_event or any(occurrences(obj, "message"))):
        fields["message"] = occurrences(obj, "result")
    return reported, fields


def stated_fields(obj: dict) -> dict:
    """The fields of one object, found at any depth, that can state an error."""
    return _diagnostic_fields(obj)[1]


def stated_evidence(raw: Any, env: Mapping[str, str] | None = None) -> tuple[str, float | None]:
    """``(prose, delay)`` that ``raw`` (text or a structure) states as an error, decoded, for
    classification only. Prose counts; of an object only :func:`stated_fields`. The value of a
    Retry-After is never in the prose. What cannot be decoded safely states nothing: its raw
    text has passed no filter."""
    found = normalize_diagnostic(raw, env, select=stated_fields)
    return ("", None) if found.opaque else (found.signals, found.delay)


def stated_signals(raw: Any, env: Mapping[str, str] | None = None) -> str:
    """The prose of :func:`stated_evidence`."""
    return stated_evidence(raw, env)[0]


def _own_error(obj: dict) -> list[dict]:
    """The evidence of a protocol object that reports an error, or nothing."""
    reported, fields = _diagnostic_fields(obj, protocol=True)
    return [fields] if reported else []


def error_fields(payload: Any) -> list[dict]:
    """What one protocol object (a CLI result, a stream event or an API response
    body) states as errors. Empty only when it reports none. An error that is not
    the provider's own (a failed tool call, or an item of ambiguous type) is
    reported, but states nothing."""
    if not isinstance(payload, dict):
        return []
    found = _own_error(payload)
    for item in _objects(payload, "item"):
        if own := _own_error(item):
            found += own if occurrences(item, "type") in ([], ["error"]) else [{}]
    for choices in occurrences(payload, "choices"):
        for choice in choices if isinstance(choices, list) else []:
            if isinstance(choice, dict):
                found += [{"error": e} if _vouches(choice) else {} for e in _errors(choice)]
                if "error" in occurrences(choice, "finish_reason"):
                    found.append({})
    return found if _vouches(payload) else [{} for _ in found]


def terminal_errors(objects: Iterable[dict]) -> list[dict]:
    """The :func:`error_fields` that end a run: any error that no later
    ``turn.completed`` recovered from. Only an ``error`` event or item can be
    recovered from; one that is also something else (a repeated ``type`` or
    ``item``, a reply that carries an error) cannot. A failed tool call is part of
    the work and ends nothing."""
    fatal: list[dict] = []
    pending: list[dict] = []
    for event in objects:
        types = occurrences(event, "type")
        if types == ["turn.completed"]:
            pending = []
        found = error_fields(event)
        if not found:
            continue
        failed_items = [
            occurrences(item, "type") for item in _objects(event, "item") if _own_error(item)
        ]
        ambiguous = (
            len(types) > 1
            or len(occurrences(event, "item")) > 1
            or any(len(kinds) > 1 or "agent_message" in kinds for kinds in failed_items)
        )
        own = bool(_own_error(event))
        if ambiguous or (own and types != ["error"]):
            fatal += found
        elif own or not failed_items or any(kinds in ([], ["error"]) for kinds in failed_items):
            pending += found
    return fatal + pending


_DUPLICATE_SUFFIX_RE = re.compile(r"(?:__dup[0-9]+)+$")


def original_key(key: str) -> str:
    """The key as the provider wrote it, without the duplicate marker."""
    return _DUPLICATE_SUFFIX_RE.sub("", key)


def occurrences(obj: dict, key: str) -> list[Any]:
    """Every value ``key`` had in an object read by :func:`json_object`."""
    return [value for name, value in obj.items() if original_key(str(name)) == key]


def _objects(obj: dict, key: str) -> list[dict]:
    return [value for value in occurrences(obj, key) if isinstance(value, dict)]


def _repeats(value: Any) -> bool:
    """An object somewhere in ``value`` repeats a key."""
    if isinstance(value, dict):
        return any(original_key(str(key)) != key or _repeats(v) for key, v in value.items())
    return isinstance(value, list) and any(_repeats(item) for item in value)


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
    reported: bool = False
    """Some object reports an error, terminal or not."""
    errors: tuple[dict, ...] = ()
    """The :func:`terminal_errors`."""
    plain: str = ""
    """Every line that is not a JSON object, including broken ones."""
    parsed: bool = True
    """True only for empty output or objects of a known protocol shape."""
    ambiguous: bool = False
    """Some object repeats a key, or some bytes are no text."""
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
        reported=any(error_fields(obj) for obj in objects),
        errors=tuple(terminal_errors(objects)),
        plain="\n".join(plain),
        parsed=not plain and known,
        ambiguous=raw.encode() != stdout or any(_repeats(obj) for obj in objects),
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
    "stated_evidence",
    "stated_fields",
    "stated_signals",
    "token_count",
]

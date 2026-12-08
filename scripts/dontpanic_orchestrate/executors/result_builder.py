"""The one way an adapter builds a :class:`DispatchResult`, and the scrubbers.

Order is fixed: scrub the FULL text, keep it for classification
(``DispatchResult.diagnostic``), and truncate LAST for display and storage.
A marker or a secret past a display limit is therefore never lost or halved.

The provider-reported model keeps its original identity on
``reported_identity`` (for family resolution only, never serialized);
``model_version`` is the scrubbed string that may be persisted.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate.codex_stream import strip_code_fence
from dontpanic_orchestrate.executors.base import DispatchResult, DispatchTask
from dontpanic_orchestrate.secret_patterns import SECRET_REGEXES
from dontpanic_orchestrate.subprocess_runner import SubprocessResult

GEMINI_API_KEY_ENV = "GEMINI_API_KEY"

_REDACTED = "[REDACTED]"
# Always secret, whatever the value looks like.
_PROVIDER_KEY_ENVS = frozenset(
    {
        GEMINI_API_KEY_ENV,
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
    }
)
# Other names that suggest a credential; short values ("1", "true") are skipped.
_SECRET_NAME_RE = re.compile(
    r"(?:_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|WEBHOOK_URL)S?$", re.IGNORECASE
)
_MIN_GUESSED_SECRET = 8
_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]*")
_KEY_ASSIGNMENT_RE = re.compile(
    rf"({GEMINI_API_KEY_ENV}[\"']?\s*[=:]\s*[\"']?)(?!\[REDACTED\])[^\s\"',}}\\]+"
)


def _secret_values(env: Mapping[str, str] | None) -> list[str]:
    """Literal credential values of the child and process environments, longest
    first. Used only for replacement; never log them."""
    found: set[str] = set()
    for source in (env or {}, os.environ):
        for name, raw in source.items():
            value = (raw or "").strip()
            if value and (
                name in _PROVIDER_KEY_ENVS
                or (len(value) >= _MIN_GUESSED_SECRET and _SECRET_NAME_RE.search(name))
            ):
                found.add(value)
    return sorted(found, key=len, reverse=True)


def redact_secrets(text: str, env: Mapping[str, str] | None = None) -> str:
    """Remove known credential values (see :func:`_secret_values`), the Gemini
    key shapes and every shared secret shape from ``text``."""
    if not text:
        return text
    out = text
    for value in _secret_values(env):
        out = out.replace(value, _REDACTED)
    out = _GOOGLE_KEY_RE.sub(_REDACTED, out)
    # A bare "GEMINI_API_KEY is not set; set GEMINI_API_KEY" has no = or :
    # and is left readable.
    out = _KEY_ASSIGNMENT_RE.sub(rf"\g<1>{_REDACTED}", out)
    for rx in SECRET_REGEXES:
        out = rx.sub(_REDACTED, out)
    return out


_STREAM_TYPES = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.updated",
        "item.completed",
        "result",
        "error",
    }
)


def _json_value(text: str) -> Any:
    """``text`` as a JSON object, array or string; None for anything else."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict | list | str) else None


def decode_reply(text: str) -> list[tuple[bool, Any]] | None:
    """The decoded parts of a structured reply, as ``(is_json, value)``: one
    part for a bare or fenced JSON document, one per line for a JSON-lines
    stream (whose other lines stay text). None when ``text`` is not structured."""
    for candidate in (text.strip(), strip_code_fence(text)):
        value = _json_value(candidate)
        if value is not None:
            return [(True, value)]
    lines = [line for line in text.split("\n") if line.strip()]
    values = [_json_value(line) for line in lines]
    values = [None if isinstance(value, str) else value for value in values]
    stream = any(isinstance(v, dict) and str(v.get("type")) in _STREAM_TYPES for v in values)
    if not stream and (len(lines) < 2 or None in values):
        return None
    return [
        (False, line) if value is None else (True, value)
        for line, value in zip(lines, values, strict=True)
    ]


def encode_reply(parts: Sequence[tuple[bool, Any]]) -> str:
    return "\n".join(
        json.dumps(value, ensure_ascii=False) if is_json else value for is_json, value in parts
    )


def redact_reply(text: str, env: Mapping[str, str] | None = None) -> str:
    """:func:`redact_secrets` over a reply. A structured one is decoded first, so
    an escaped secret is seen as itself; it is re-serialized only when something
    was removed."""
    parts = decode_reply(text) if text else None
    if parts is None:
        return redact_secrets(text, env)

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return redact_reply(value, env)
        if isinstance(value, dict):
            return {redact_secrets(k, env): clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    cleaned = [
        (is_json, clean(value) if is_json else redact_secrets(value, env))
        for is_json, value in parts
    ]
    return text if cleaned == parts else encode_reply(cleaned)


# Providers print the location of their local error reports; temp and home
# paths carry machine and user names.
# A quoted location ends at its quote; an unquoted one may contain spaces, so
# the rest of its line goes.
_REPORT_PATH_RE = re.compile(
    r"(report (?:is )?available at:?[ \t]*(?:\r?\n[ \t]*)?)"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|`[^`\r\n]*`|[^\r\n]+)",
    re.IGNORECASE,
)
_ROOTS = r"(?:(?:/private)?/(?:var/folders|var/tmp|tmp)|/Users|/home|/root)/"
_DRIVE = r"[A-Za-z]:[\\/]Users[\\/]"
_PATH_START = rf"(?:(?:file://)?{_ROOTS}|{_DRIVE})"
_QUOTED_PATH_RE = re.compile(
    "|".join(rf"(?<={q}){_PATH_START}[^{q}\r\n]*(?={q})" for q in ('"', "'", "`"))
)
_LOCAL_PATH_RE = re.compile(
    rf"(?:file://|(?<![\w./~-])){_ROOTS}[^\s\"'`<>|,;()\[\]{{}}]*"
    rf"|\b{_DRIVE}[^\s\"'<>|]*"
)
_LOCAL_PATH = "[local-path]"


def scrub_local_paths(text: str) -> str:
    """Replace local filesystem paths. Run on the complete text: an excerpt that
    starts inside a path no longer looks like one."""
    out = _REPORT_PATH_RE.sub(rf"\g<1>{_LOCAL_PATH}", text)
    out = _LOCAL_PATH_RE.sub(_LOCAL_PATH, _QUOTED_PATH_RE.sub(_LOCAL_PATH, out))
    # A home directory outside the usual roots, or glued to other text.
    home = os.path.expanduser("~").rstrip("/\\")
    if len(home) > 1:
        rest = r"(?![\w-])[^\s\"'`<>|,;()\[\]{}]*"
        out = re.sub(re.escape(home) + rest, _LOCAL_PATH, out)
    return out


def scrub_bytes(raw: bytes, env: Mapping[str, str] | None = None) -> bytes:
    """:func:`clean_text` over a captured stream; other bytes are preserved."""
    text = raw.decode("utf-8", errors="surrogateescape")
    return clean_text(text, env).encode("utf-8", errors="surrogateescape")


def redact_subprocess_result(
    proc: SubprocessResult | None,
    env: Mapping[str, str] | None = None,
    *,
    strip_paths: bool = False,
) -> SubprocessResult | None:
    """Redact the captured bytes themselves."""
    if proc is None or not dataclasses.is_dataclass(proc):
        return proc

    def clean(raw: bytes) -> bytes:
        if strip_paths:
            return scrub_bytes(raw, env)
        text = raw.decode("utf-8", errors="surrogateescape")
        return redact_secrets(text, env).encode("utf-8", errors="surrogateescape")

    return dataclasses.replace(proc, stdout=clean(proc.stdout), stderr=clean(proc.stderr))


def clean_text(text: str, env: Mapping[str, str] | None = None) -> str:
    """Redact secrets and local filesystem paths. Run on the complete text."""
    if not text:
        return text
    return scrub_local_paths(redact_secrets(text, env))


def fingerprint(text: str | bytes, env: Mapping[str, str] | None = None) -> str:
    """What is persisted instead of provider text: the length and SHA-256 of
    the scrubbed text."""
    if isinstance(text, bytes):
        data = scrub_bytes(text, env)
    else:
        data = clean_text(text or "", env).encode("utf-8", errors="surrogateescape")
    return f"len={len(data)} sha256={hashlib.sha256(data).hexdigest()}"


def persistable_response(result: DispatchResult) -> str:
    """The text a goal or sufficiency audit may record. A failed run's output is
    provider diagnostics, so only its fingerprint is passed on."""
    if result.success or not result.raw_response:
        return result.raw_response or ""
    exit_code = getattr(result.subprocess_result, "exit_code", None)
    return f"dispatch failed: exit={exit_code} {fingerprint(result.raw_response)}"


def scrub_data(value: Any, env: Mapping[str, str] | None = None) -> Any:
    """:func:`redact_secrets` over every string of a JSON-able structure."""
    if isinstance(value, str):
        return redact_secrets(value, env)
    if isinstance(value, dict):
        return {scrub_data(k, env): scrub_data(v, env) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_data(item, env) for item in value]
    return value


def scrub_result(
    result: DispatchResult,
    env: Mapping[str, str] | None = None,
    *,
    strip_paths: bool = False,
) -> DispatchResult:
    """Scrub every provider-reported string of a result. Idempotent.

    ``error`` and ``diagnostic`` always lose secrets and local paths. A reply is
    the work product, so only secrets are stripped from it unless
    ``strip_paths`` is set and the result failed.
    """
    deep = strip_paths and not result.success
    scrub = clean_text if deep else redact_secrets
    proc = redact_subprocess_result(result.subprocess_result, env, strip_paths=deep)
    reported = result.model_version
    # A model name is persisted, so it loses local paths too.
    shown = clean_text(str(reported), env) if reported else None
    identity = result.reported_identity
    if identity is None and reported and shown != reported:
        identity = str(reported)
    return dataclasses.replace(
        result,
        summary=scrub(result.summary, env),
        model_version=shown,
        reported_identity=identity,
        raw_response=(
            clean_text(result.raw_response, env)
            if deep
            else redact_reply(result.raw_response, env)
        ),
        error=clean_text(result.error, env) if result.error else None,
        diagnostic=clean_text(result.diagnostic, env),
        quota_consumed=scrub_data(result.quota_consumed, env),
        subprocess_result=proc,
    )


@dataclass(frozen=True)
class ErrorPart:
    """One labelled piece of an error. ``limit`` bounds only what is displayed
    and stored; ``tail`` keeps the end instead of the start."""

    label: str
    text: str = ""
    limit: int | None = None
    tail: bool = False

    def full(self, env: Mapping[str, str] | None) -> str:
        return self.label + clean_text(self.text, env)

    def shown(self, env: Mapping[str, str] | None) -> str:
        text = clean_text(self.text, env)
        if self.limit is not None:
            text = text[-self.limit :] if self.tail else text[: self.limit]
        return self.label + text


def stderr_part(exit_code: int | None, stderr: bytes) -> ErrorPart:
    """The exit + stderr error of the CLI adapters."""
    return ErrorPart(f"exit={exit_code}; stderr=", stderr.decode(errors="replace"), limit=300)


def build_result(
    task: DispatchTask,
    *,
    agent: str,
    started: dt.datetime,
    success: bool = False,
    summary: str = "",
    error: str | Sequence[ErrorPart] | None = None,
    raw: str = "",
    raw_limit: int | None = None,
    model_version: str | None = None,
    quota: dict[str, Any] | None = None,
    proc: SubprocessResult | None = None,
    reported_models: Sequence[str] = (),
    opaque: bool = False,
) -> DispatchResult:
    """Scrub on full text, then truncate."""
    env = task.child_env()
    parts = [ErrorPart("", error)] if isinstance(error, str) else list(error or ())
    result = scrub_result(
        DispatchResult(
            agent=agent,
            agent_role=task.agent_role,
            iteration=task.iteration,
            started_at=_iso(started),
            completed_at=_iso(dt.datetime.now(dt.timezone.utc)),
            success=success,
            summary=summary,
            model_version=model_version,
            raw_response=raw,
            quota_consumed=quota or {},
            subprocess_result=proc,
        ),
        env,
    )
    return dataclasses.replace(
        result,
        error="".join(part.shown(env) for part in parts) or None,
        diagnostic="".join(part.full(env) for part in parts),
        raw_response=result.raw_response[:raw_limit],
        reported_models=tuple(reported_models),
        opaque=opaque,
    )


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")

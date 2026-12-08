"""The one way an adapter builds a :class:`DispatchResult`.

Order is fixed: DECODE and scrub the full text with
:mod:`dontpanic_orchestrate.diagnostic_text`, keep the decoded signals for
classification, and truncate LAST for display and storage. A marker or a secret
past a display limit is therefore never lost or halved.

The provider-reported model keeps its original identity on
``reported_identity`` (for family resolution only, never serialized);
``model_version`` is the scrubbed string that may be persisted.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate.diagnostic_text import (
    GEMINI_API_KEY_ENV,
    NormalizedDiagnostic,
    clean_text,
    decode_reply,
    diagnostic_text,
    encode_reply,
    normalize_diagnostic,
    redact_reply,
    redact_secrets,
    scrub_local_paths,
)
from dontpanic_orchestrate.executors.base import DispatchResult, DispatchTask
from dontpanic_orchestrate.subprocess_runner import SubprocessResult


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
    """Redact the captured bytes themselves. They stay in memory for the
    protocol readers; anything shown goes through ``normalize_diagnostic``."""
    if proc is None or not dataclasses.is_dataclass(proc):
        return proc

    def clean(raw: bytes) -> bytes:
        if strip_paths:
            return scrub_bytes(raw, env)
        text = raw.decode("utf-8", errors="surrogateescape")
        return redact_secrets(text, env).encode("utf-8", errors="surrogateescape")

    return dataclasses.replace(proc, stdout=clean(proc.stdout), stderr=clean(proc.stderr))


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

    ``error`` and ``diagnostic`` are diagnostics: only their normalized form
    survives, and what classification needs of them is kept apart. A reply is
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
    error = normalize_diagnostic(result.error, env) if result.error else None
    full = normalize_diagnostic(result.diagnostic, env)
    source = full if result.diagnostic else error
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
        error=error.text if error else None,
        diagnostic=full.text,
        diagnostic_signals=result.diagnostic_signals or (source.signals if source else ""),
        diagnostic_opaque=result.diagnostic_opaque or bool(source and source.opaque),
        quota_consumed=scrub_data(result.quota_consumed, env),
        subprocess_result=proc,
    )


@dataclass(frozen=True)
class ErrorPart:
    """One labelled piece of an error. ``label`` is our own text; ``text`` is
    the provider's, as a string or an already parsed structure. ``limit`` bounds
    only what is displayed and stored; ``tail`` keeps the end instead of the
    start."""

    label: str
    text: Any = ""
    limit: int | None = None
    tail: bool = False
    joiner: str = "\n"

    def normalized(self, env: Mapping[str, str] | None) -> NormalizedDiagnostic:
        return normalize_diagnostic(self.text, env, joiner=self.joiner)

    def shown(self, text: str) -> str:
        """The label and the (already normalized) text, cut to the limit."""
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
    """Decode and scrub on full text, then truncate."""
    env = task.child_env()
    parts = [ErrorPart("", error)] if isinstance(error, str) else list(error or ())
    normalized = [(part, part.normalized(env)) for part in parts]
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
        error="".join(part.shown(found.text) for part, found in normalized) or None,
        diagnostic="".join(part.label + found.text for part, found in normalized),
        diagnostic_signals="\n".join(
            f"{part.label}{found.signals}" for part, found in normalized
        ),
        diagnostic_opaque=any(found.opaque for _, found in normalized),
        raw_response=result.raw_response[:raw_limit],
        reported_models=tuple(reported_models),
        opaque=opaque,
    )


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "ErrorPart",
    "GEMINI_API_KEY_ENV",
    "build_result",
    "clean_text",
    "decode_reply",
    "diagnostic_text",
    "encode_reply",
    "fingerprint",
    "persistable_response",
    "redact_reply",
    "redact_secrets",
    "redact_subprocess_result",
    "scrub_bytes",
    "scrub_data",
    "scrub_local_paths",
    "scrub_result",
    "stderr_part",
]

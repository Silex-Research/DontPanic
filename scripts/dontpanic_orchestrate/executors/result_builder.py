"""The one way an adapter builds a :class:`DispatchResult`.

No provider or model text leaves an adapter as text. A failed run's ``error`` is
either one of our own fixed messages or
:func:`dontpanic_orchestrate.diagnostic_text.failure_line` (harness enum, class,
exit code, byte length and SHA-256 of the full raw output). What classification
needs of the provider's text is kept in memory only, as decoded signals.

The provider-reported model keeps its original identity on
``reported_identity`` (for family resolution only, never serialized);
``model_version`` is mapped through the known-model allowlist and may be
persisted.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate.diagnostic_text import (
    GEMINI_API_KEY_ENV,
    failure_line,
    normalize_diagnostic,
    raw_digest,
    redact_secrets,
)
from dontpanic_orchestrate.executors.base import DispatchResult, DispatchTask
from dontpanic_orchestrate.executors.diagnostics import stated_evidence
from dontpanic_orchestrate.model_family import stored_model
from dontpanic_orchestrate.subprocess_runner import SubprocessResult


def redact_subprocess_result(
    proc: SubprocessResult | None, env: Mapping[str, str] | None = None
) -> SubprocessResult | None:
    """Strip secrets from the captured bytes, which stay in memory for the
    protocol readers."""
    if proc is None or not dataclasses.is_dataclass(proc):
        return proc

    def clean(raw: bytes) -> bytes:
        text = raw.decode("utf-8", errors="surrogateescape")
        return redact_secrets(text, env).encode("utf-8", errors="surrogateescape")

    return dataclasses.replace(proc, stdout=clean(proc.stdout), stderr=clean(proc.stderr))


def fingerprint(text: str | bytes) -> str:
    """``len=<n> sha256=<hex>`` of raw text: what is stored instead of it."""
    length, digest = raw_digest(text or "")
    return f"len={length} sha256={digest}"


def persistable_response(result: DispatchResult) -> str:
    """The reply a goal or sufficiency audit parses. A failed run's output is
    provider diagnostics, so a failed run yields only a structured marker."""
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


def _local_message(error: str) -> bool:
    """Our own adapter messages that carry no provider text."""
    from dontpanic_orchestrate.executors import gemini_cli

    return error in (gemini_cli.MISSING_BINARY_ERROR, gemini_cli.MISSING_KEY_ERROR) or (
        error.startswith(gemini_cli.AUTH_PREFLIGHT_ERROR_PREFIX)
    )


def _raw_of(result: DispatchResult) -> tuple[int, str]:
    proc = result.subprocess_result
    if proc is not None and hasattr(proc, "stdout"):
        return raw_digest(proc.stdout, proc.stderr)
    return raw_digest(result.error or "")


def with_failure_line(result: DispatchResult) -> DispatchResult:
    """Replace ``error`` by the fixed failure line (class from the one
    classifier)."""
    from dontpanic_orchestrate.failure_classes import classify

    verdict = classify(dataclasses.replace(result, success=False))
    exit_code = getattr(result.subprocess_result, "exit_code", None)
    line = failure_line(
        result.agent,
        verdict.code if verdict else "error",
        exit_code,
        result.provider_len,
        result.provider_fp,
    )
    return dataclasses.replace(result, error=line, error_local=True)


def scrub_result(result: DispatchResult, env: Mapping[str, str] | None = None) -> DispatchResult:
    """The boundary every result passes before it is recorded or shown. Idempotent.

    * ``model_version`` becomes a known model id or ``unrecognized``.
    * A failed result whose ``error`` is not marked local is untrusted provider
      text: it is read for classification and replaced by the failure line.
    * Replies stay in memory with secrets removed; nothing here persists them.
    """
    proc = redact_subprocess_result(result.subprocess_result, env)
    reported = result.model_version
    shown = stored_model(reported) if reported else None
    identity = result.reported_identity
    if identity is None and reported and shown != reported:
        identity = str(reported)
    result = dataclasses.replace(
        result,
        summary=redact_secrets(result.summary, env),
        model_version=shown,
        reported_identity=identity,
        raw_response=redact_secrets(result.raw_response, env),
        quota_consumed=scrub_data(result.quota_consumed, env),
        subprocess_result=proc,
    )
    if result.success or not result.error or result.error_local or _local_message(result.error):
        return result
    found = normalize_diagnostic(result.error, env)
    stated = (result.diagnostic_stated, result.diagnostic_delay)
    if stated == ("", None):
        stated = stated_evidence(result.error, env)
    length, digest = _raw_of(result)
    return with_failure_line(
        dataclasses.replace(
            result,
            diagnostic_signals=result.diagnostic_signals or found.signals,
            diagnostic_stated=stated[0],
            diagnostic_delay=stated[1],
            diagnostic_opaque=result.diagnostic_opaque or found.opaque,
            provider_len=result.provider_len or length,
            provider_fp=result.provider_fp or digest,
        )
    )


@dataclass(frozen=True)
class ErrorPart:
    """Provider text of a failure, as a string or an already parsed structure.
    It is read for classification and never shown. ``stated`` is the part that
    states the error, when ``text`` holds more than that."""

    text: Any = ""
    stated: Any = None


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
    """``error`` is our own message (a string) or the provider's text
    (:class:`ErrorPart` items, which become the fixed failure line)."""
    env = task.child_env()
    local = error if isinstance(error, str) else None
    parts = [] if isinstance(error, str) else list(error or ())
    found = [normalize_diagnostic(part.text, env) for part in parts]
    stated = [
        stated_evidence(part.text if part.stated is None else part.stated, env) for part in parts
    ]
    result = scrub_result(
        DispatchResult(
            agent=agent,
            agent_role=task.agent_role,
            iteration=task.iteration,
            started_at=_iso(started),
            completed_at=_iso(dt.datetime.now(dt.timezone.utc)),
            success=success,
            summary=summary,
            error=local,
            error_local=True,
            model_version=model_version,
            raw_response=raw[:raw_limit],
            quota_consumed=quota or {},
            subprocess_result=proc,
            diagnostic_signals="\n".join(f.signals for f in found),
            diagnostic_stated="\n".join(prose for prose, _ in stated),
            diagnostic_delay=next((delay for _, delay in stated if delay is not None), None),
            diagnostic_opaque=any(f.opaque for f in found),
            reported_models=tuple(reported_models),
            opaque=opaque,
        ),
        env,
    )
    if success:
        return result
    length, digest = _raw_of(result) if proc is not None else raw_digest(*(p.text for p in parts))
    result = dataclasses.replace(result, provider_len=length, provider_fp=digest)
    return with_failure_line(result) if parts else result


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "ErrorPart",
    "GEMINI_API_KEY_ENV",
    "build_result",
    "fingerprint",
    "persistable_response",
    "redact_secrets",
    "redact_subprocess_result",
    "scrub_data",
    "scrub_result",
    "with_failure_line",
]

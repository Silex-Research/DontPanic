"""Implementer fallback chain (issue #109): gemini first, then claude.

Kept out of the vendor adapters so each executor stays a single-harness
adapter and claude / codex / ollama behave unchanged when they are primary.

Only the implementer role falls back, and only for transport-level failures.
A run where the model actually answered is the primary result, however
unhelpful; the auditor judges it. One retry on 429, none on 503 / capacity.
If the fallback fails too, the dispatch fails closed — there is no third
harness. A refused Gemini auth preflight or an exit 41 is never retried and
never falls back.

With the default roles (implementer ``gemini``, auditor ``claude``), a Gemini
failure FAILS CLOSED and does not fall back to ``claude`` so the same vendor
cannot both write and audit. Fallback to ``claude`` proceeds only when the
configured auditor is from a different vendor (judged by harness and model) or
when the operator explicitly sets ``DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK=1`` in
the process environment; such an audit can never clear blocking findings or
sign off.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate.executors import get_executor
from dontpanic_orchestrate.executors.base import BaseExecutor, DispatchResult, DispatchTask
from dontpanic_orchestrate.executors.gemini_cli import (
    API_KEY_ENV,
    AUTH_PREFLIGHT_ERROR_PREFIX,
    DEFAULT_MODEL,
    MISSING_BINARY_ERROR,
    MISSING_KEY_ERROR,
    REPORTED_ERROR_PREFIX,
    redact_secrets,
    redact_subprocess_result,
)

FALLBACK_HARNESS: dict[str, str] = {"gemini": "claude"}
"""Primary -> fallback harness map for the implementer role.

With the default roles (implementer ``gemini``, auditor ``claude``), a Gemini
failure FAILS CLOSED and does not fall back to ``claude`` so the same vendor
never both writes and audits. Fallback to ``claude`` happens only when the
configured auditor is a non-Anthropic vendor (see :func:`vendor_of`), or when
the operator sets ``DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK=1`` (truthy:
``1``/``true``/``yes``).
"""

ALLOW_SAME_VENDOR_FALLBACK_ENV = "DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})
SAME_VENDOR_HOLD_MESSAGE = (
    "same-vendor audit cannot clear blocking findings; operator review required"
)
_HARNESS_VENDORS: dict[str, str] = {"claude": "anthropic", "gemini": "google", "codex": "openai"}

RETRY_DELAY_SECONDS = 1.5
MAX_RETRY_DELAY_SECONDS = 30.0

_sleep = time.sleep

_MODEL_REJECTED_RE = re.compile(
    r"ModelNotFoundError"
    r"|(?:unknown|invalid|unsupported) model"
    r"|\bmodels?\b[^\n]{0,80}?(?:not found|not supported|is invalid|does not exist)"
    r"|requested entity was not found",
    re.IGNORECASE,
)
# The look-arounds keep `file.js:429:12` in a stack trace from matching.
_CAPACITY_RE = re.compile(r"(?<![\w:.])503(?![\w:])|high demand|capacity|overloaded", re.IGNORECASE)
_RATE_LIMIT_RE = re.compile(
    r"(?<![\w:.])429(?![\w:])|resource[ _]?(?:has been )?exhausted|rate[ _-]?limit|quota exceeded",
    re.IGNORECASE,
)
_WEAK_CAPACITY_RE = re.compile(r"unavailable|try again later", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"retry[- ]after\D{0,5}(\d+(?:\.\d+)?)", re.IGNORECASE)

_EXIT_AUTH_FAILURE = 41
_EXIT_BAD_INPUT = 42
_EXIT_TURN_LIMIT = 53

AUTH_FAILURE_ERROR = (
    "Gemini authentication failed (exit 41): the key was rejected or revoked; "
    f"fix {API_KEY_ENV}; not switching vendors silently"
)

# Failures where the CLI never ran. Every other class started a process, so an
# unknown worktree state is as risky as a changed one.
_NO_WORKTREE_RISK_CODES: frozenset[str] = frozenset(
    {"missing_binary", "missing_key", "auth_preflight_refused"}
)


def allow_same_vendor_fallback() -> bool:
    """Return True when ``DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK`` is truthy.

    Read only from the operator's process environment, never from a task's
    ``subprocess_env``. Truthy values: ``1``, ``true``, ``yes``
    (case-insensitive, stripped). Defaults to OFF so fallback never silently
    collapses cross-vendor review.
    """
    raw = os.environ.get(ALLOW_SAME_VENDOR_FALLBACK_ENV, "")
    return raw.strip().lower() in _TRUTHY_ENV_VALUES


def vendor_of(harness: str, model: str | None = None) -> str:
    """Model vendor behind a harness + model pair.

    A recognisable model slug wins (openrouter / ollama can serve any vendor);
    otherwise the harness decides, and an unmapped harness is its own vendor.
    """
    slug = (model or "").strip().lower()
    if "claude" in slug or slug.startswith("anthropic/"):
        return "anthropic"
    if "gemini" in slug or slug.startswith("google/"):
        return "google"
    if slug.startswith("openai/") or "gpt-" in slug or "codex" in slug:
        return "openai"
    name = harness.strip().lower()
    return _HARNESS_VENDORS.get(name, name)


def is_same_vendor(
    agent_a: str | None,
    agent_b: str | None,
    *,
    model_a: str | None = None,
    model_b: str | None = None,
) -> bool:
    """Return True when two harness + model pairs resolve to the same vendor."""
    if not (agent_a and agent_a.strip()) or not (agent_b and agent_b.strip()):
        return False
    return vendor_of(agent_a, model_a) == vendor_of(agent_b, model_b)


def same_vendor_as_auditor(
    producer: str | None,
    auditor_agent: str | None,
    *,
    producer_model: str | None = None,
    auditor_model: str | None = None,
) -> bool:
    """Like :func:`is_same_vendor`, but a missing, empty, or whitespace-only
    producer or auditor counts as the same vendor (fail closed)."""
    if not (producer and producer.strip()) or not (auditor_agent and auditor_agent.strip()):
        return True
    return is_same_vendor(producer, auditor_agent, model_a=producer_model, model_b=auditor_model)


def same_vendor_refusal_message(fallback_agent: str | None, auditor_agent: str | None) -> str:
    """Fixed redacted refusal message when fallback matches the auditor vendor."""
    producer = (fallback_agent or "").strip() or "unknown"
    auditor = (
        f"the configured auditor is {auditor_agent.strip()} (the same vendor would write and audit)"
        if auditor_agent and auditor_agent.strip()
        else "the auditor is unknown (the same vendor could write and audit)"
    )
    return (
        f"fallback to {producer} refused: {auditor}; "
        "set an auditor from a different vendor or set "
        f"{ALLOW_SAME_VENDOR_FALLBACK_ENV}=1 to override"
    )


def _detect_primary_worktree_changed(result: DispatchResult) -> bool | None:
    """Return primary worktree mutation state: False=unchanged, True=changed, None=unknown."""
    proc = result.subprocess_result
    if proc is None:
        return None
    return getattr(proc, "worktree_changed", None)


def _worktree_refusal(
    verdict: Classification, worktree_changed: bool | None
) -> tuple[str, str] | None:
    """Return ``(refusal_reason, message)`` when worktree state forbids retry/fallback."""
    if verdict.code in _NO_WORKTREE_RISK_CODES:
        if worktree_changed is True:
            return (
                "primary_worktree_changed",
                "fallback refused: the primary may have modified the worktree (changed=true)",
            )
        return None
    if worktree_changed is False:
        return None
    if worktree_changed is True:
        return (
            "primary_worktree_changed",
            "fallback refused: the primary may have modified the worktree (changed=true)",
        )
    return (
        "primary_worktree_unknown",
        "fallback refused: the primary may have modified the worktree (changed=unknown)",
    )


@dataclass(frozen=True)
class Classification:
    code: str
    reason: str
    eligible: bool
    retry: bool = False


def fallback_harness_for(agent_name: str, role: str) -> str | None:
    """Fallback harness for this primary + role, or None."""
    if role != "implementer":
        return None
    return FALLBACK_HARNESS.get(agent_name)


def classify(
    result: DispatchResult,
    *,
    model: str = DEFAULT_MODEL,
    subprocess_env: Mapping[str, str] | None = None,
) -> Classification | None:
    """Classify a primary result. None means it succeeded.

    ``subprocess_env`` is the task's child environment: a key supplied only
    there (not in ``os.environ``) is redacted from the returned reason too.
    """
    if result.success:
        return None
    error = result.error or ""
    proc = result.subprocess_result
    if error == MISSING_BINARY_ERROR:
        return Classification("missing_binary", MISSING_BINARY_ERROR, True)
    if error == MISSING_KEY_ERROR:
        return Classification("missing_key", MISSING_KEY_ERROR, True)
    if error.startswith(AUTH_PREFLIGHT_ERROR_PREFIX):
        # The suffix can echo settings or env content; it reaches
        # fallback_reason and [fallback] logs through this reason.
        suffix = redact_secrets(error[len(AUTH_PREFLIGHT_ERROR_PREFIX) :], subprocess_env)
        return Classification("auth_preflight_refused", suffix.strip() or "refused", False)
    if proc is not None and proc.timed_out:
        return Classification("timeout", f"timeout after {proc.timeout_seconds}s", True)

    exit_code = proc.exit_code if proc is not None else None
    stdout = proc.stdout if proc is not None else b""
    stderr = proc.stderr.decode(errors="replace") if proc is not None else ""

    if exit_code == _EXIT_AUTH_FAILURE:
        # ``eligible`` is never read for this code: dispatch() refuses
        # auth_failure before checking eligibility, so flipping it to True is
        # an equivalent mutant.
        return Classification("auth_failure", AUTH_FAILURE_ERROR, False)

    # The model ran: stderr noise from the CLI's own retries must not turn a
    # finished run into a vendor switch.
    if exit_code == 0 and stdout.strip() and not error.startswith(REPORTED_ERROR_PREFIX):
        return Classification("unusable_response", "primary ran but gave no usable reply", False)
    if exit_code == _EXIT_TURN_LIMIT:
        return Classification("turn_limit", "turn limit exceeded", False)

    text = redact_secrets(f"{error}\n{stderr}", subprocess_env)
    if _MODEL_REJECTED_RE.search(text):
        # task.model is operator-supplied free text; it reaches audit
        # envelopes and [fallback] logs through this reason.
        safe_model = redact_secrets(model, subprocess_env) if isinstance(model, str) else model
        return Classification("model_rejected", f"gemini rejected model {safe_model!r}", True)
    if _CAPACITY_RE.search(text):
        return Classification("capacity", "503 / capacity", True)
    if _RATE_LIMIT_RE.search(text):
        return Classification("rate_limit", "429 / rate limit", True, retry=True)
    if _WEAK_CAPACITY_RE.search(text):
        return Classification("capacity", "service unavailable", True)
    if exit_code == _EXIT_BAD_INPUT:
        # Our argv is wrong; switching vendors would hide an adapter bug.
        return Classification("bad_input", "gemini rejected the input (exit 42)", False)
    if exit_code == 0 and not stdout.strip():
        return Classification("empty_output", "exit 0 with empty output", True)
    if proc is None:
        return Classification("error", "dispatch failed before the CLI ran", True)
    return Classification("error", f"CLI error (exit={exit_code})", True)


def _retry_delay(result: DispatchResult) -> float:
    proc = result.subprocess_result
    stderr = proc.stderr.decode(errors="replace") if proc is not None else ""
    match = _RETRY_AFTER_RE.search(f"{result.error or ''}\n{stderr}")
    if match is None:
        return RETRY_DELAY_SECONDS
    return min(float(match.group(1)), MAX_RETRY_DELAY_SECONDS)


class FallbackExecutor(BaseExecutor):
    """Runs ``primary``, then ``fallback`` on a fallback-eligible failure.

    The returned result's ``agent`` is whichever harness produced it, and
    ``fallback`` records why the switch happened (or why it was refused).
    """

    def __init__(
        self,
        primary: BaseExecutor,
        fallback: BaseExecutor,
        *,
        before_fallback: Callable[[str], object] | None = None,
        auditor_agent: str | None = None,
        auditor_model: str | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.before_fallback = before_fallback
        self.auditor_agent = auditor_agent
        self.auditor_model = auditor_model
        self.agent_name = primary.agent_name
        self.cli_binary = primary.cli_binary
        self.capabilities = primary.capabilities
        self.binary = getattr(primary, "binary", None)

    def is_available(self) -> bool:
        return self.primary.is_available() or self.fallback.is_available()

    def availability_hint(self) -> str:
        return f"{self.primary.availability_hint()}; fallback {self.fallback.availability_hint()}"

    def _refuse(
        self,
        first: DispatchResult,
        *,
        verdict: Classification,
        attempts: int,
        worktree_changed: bool | None,
        primary_error: str,
        refusal_reason: str,
        refusal_message: str,
        extra_record: dict[str, Any] | None = None,
    ) -> DispatchResult:
        # Fixed redacted log line — never includes stderr or API keys.
        print(
            f"[fallback] REFUSED {self.primary.agent_name} -> {self.fallback.agent_name} "
            f"({refusal_reason}): {refusal_message}"
        )
        record: dict[str, Any] = {
            "primary_agent": self.primary.agent_name,
            "fallback_agent": self.fallback.agent_name,
            "fallback_used": False,
            "fallback_refused": True,
            "fallback_refused_reason": refusal_reason,
            "fallback_reason": f"{verdict.code}: {verdict.reason}",
            "primary_reason": verdict.code,
            "primary_error": primary_error,
            "primary_attempts": attempts,
            "primary_worktree_changed": worktree_changed,
        }
        if extra_record:
            record.update(extra_record)
        return dataclasses.replace(first, success=False, error=refusal_message, fallback=record)

    def _refuse_preflight(
        self,
        first: DispatchResult,
        verdict: Classification,
        attempts: int,
        env: dict[str, str] | None,
    ) -> DispatchResult:
        """The auth preflight refused before the CLI started: never retry or
        switch vendors."""
        reason = redact_secrets(verdict.reason, env)
        return self._refuse(
            first,
            verdict=verdict,
            attempts=attempts,
            worktree_changed=_detect_primary_worktree_changed(first),
            primary_error=redact_secrets(first.error or "(no error string)", env),
            refusal_reason="auth_preflight_refused",
            refusal_message=f"{AUTH_PREFLIGHT_ERROR_PREFIX} {reason}",
            extra_record={"auth_preflight_reason": reason},
        )

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        model = task.model or DEFAULT_MODEL
        env = task.subprocess_env or None

        first = self.primary.dispatch(task)
        verdict = classify(first, model=model, subprocess_env=env)
        attempts = 1
        if verdict is None:
            return first

        if verdict.code == "auth_preflight_refused":
            return self._refuse_preflight(first, verdict, attempts, env)

        if verdict.code == "auth_failure":
            return self._refuse(
                first,
                verdict=verdict,
                attempts=attempts,
                worktree_changed=_detect_primary_worktree_changed(first),
                primary_error=redact_secrets(first.error or "(no error string)", env),
                refusal_reason="auth_failure",
                refusal_message=AUTH_FAILURE_ERROR,
            )

        if not verdict.eligible:
            return first

        if verdict.retry:
            worktree_changed = _detect_primary_worktree_changed(first)
            wt_refusal = _worktree_refusal(verdict, worktree_changed)
            if wt_refusal is not None:
                refusal_reason, refusal_message = wt_refusal
                return self._refuse(
                    first,
                    verdict=verdict,
                    attempts=attempts,
                    worktree_changed=worktree_changed,
                    primary_error=redact_secrets(first.error or "(no error string)", env),
                    refusal_reason=refusal_reason,
                    refusal_message=refusal_message,
                )
            delay = _retry_delay(first)
            print(f"[fallback] {self.primary.agent_name}: {verdict.reason}; retry in {delay}s")
            _sleep(delay)
            first = self.primary.dispatch(task)
            verdict = classify(first, model=model, subprocess_env=env)
            attempts = 2
            if verdict is None:
                return first
            if verdict.code == "auth_preflight_refused":
                return self._refuse_preflight(first, verdict, attempts, env)
            if verdict.code == "auth_failure":
                return self._refuse(
                    first,
                    verdict=verdict,
                    attempts=attempts,
                    worktree_changed=_detect_primary_worktree_changed(first),
                    primary_error=redact_secrets(first.error or "(no error string)", env),
                    refusal_reason="auth_failure",
                    refusal_message=AUTH_FAILURE_ERROR,
                )
            if not verdict.eligible:
                return first

        primary_error = redact_secrets(first.error or "(no error string)", env)
        worktree_changed = _detect_primary_worktree_changed(first)

        # The fallback runs its harness default model (model=None below).
        same_vendor = same_vendor_as_auditor(
            self.fallback.agent_name, self.auditor_agent, auditor_model=self.auditor_model
        )
        same_vendor_override = same_vendor and allow_same_vendor_fallback()
        if same_vendor and not same_vendor_override:
            refusal_message = same_vendor_refusal_message(
                self.fallback.agent_name, self.auditor_agent
            )
            return self._refuse(
                first,
                verdict=verdict,
                attempts=attempts,
                worktree_changed=worktree_changed,
                primary_error=primary_error,
                refusal_reason="same_vendor_as_auditor",
                refusal_message=refusal_message,
            )

        wt_refusal = _worktree_refusal(verdict, worktree_changed)
        if wt_refusal is not None:
            refusal_reason, refusal_message = wt_refusal
            return self._refuse(
                first,
                verdict=verdict,
                attempts=attempts,
                worktree_changed=worktree_changed,
                primary_error=primary_error,
                refusal_reason=refusal_reason,
                refusal_message=refusal_message,
            )

        record: dict[str, Any] = {
            "primary_agent": self.primary.agent_name,
            "fallback_agent": self.fallback.agent_name,
            "fallback_used": False,
            "fallback_refused": False,
            "fallback_reason": f"{verdict.code}: {verdict.reason}",
            "primary_reason": verdict.code,
            "primary_error": primary_error,
            "primary_attempts": attempts,
            "primary_worktree_changed": worktree_changed,
        }
        if same_vendor_override:
            record["same_vendor_override"] = True
            record["same_vendor_audit"] = True

        blocked = self._blocked_reason()
        if blocked is not None:
            return dataclasses.replace(
                first,
                error=f"{primary_error} | fallback {self.fallback.agent_name} not run: "
                f"{redact_secrets(blocked, env)}",
                fallback=record,
            )

        print(
            f"[fallback] {self.primary.agent_name} -> {self.fallback.agent_name}: "
            f"{record['fallback_reason']}"
        )
        # The fallback harness uses its own default model and never needs the
        # Gemini key.
        child_env = dict(task.subprocess_env or os.environ)
        child_env.pop(API_KEY_ENV, None)
        started = dt.datetime.now(dt.timezone.utc)
        try:
            second = self.fallback.dispatch(
                dataclasses.replace(task, model=None, subprocess_env=child_env)
            )
        except OSError as exc:
            return dataclasses.replace(
                first,
                started_at=started.strftime("%Y-%m-%dT%H:%M:%SZ"),
                error=f"{primary_error} | fallback {self.fallback.agent_name} failed to start: "
                f"{redact_secrets(str(exc), env)}",
                fallback=record,
            )

        record["fallback_used"] = True
        error = redact_secrets(second.error, env) if second.error else None
        if not second.success:
            error = (
                f"{self.primary.agent_name} failed ({record['fallback_reason']}): "
                f"{primary_error} | fallback {self.fallback.agent_name} failed: "
                f"{error or '(no error string)'}"
            )
        return dataclasses.replace(
            second,
            summary=redact_secrets(second.summary, env),
            model_version=redact_secrets(second.model_version, env)
            if second.model_version
            else None,
            raw_response=redact_secrets(second.raw_response, env),
            error=error,
            subprocess_result=redact_subprocess_result(second.subprocess_result, env),
            fallback=record,
        )

    def _blocked_reason(self) -> str | None:
        if not self.fallback.is_available():
            return self.fallback.availability_hint()
        if self.before_fallback is not None:
            try:
                self.before_fallback(self.fallback.agent_name)
            except RuntimeError as exc:  # e.g. supervisor.QuotaExceeded
                return str(exc)
        return None


def with_fallback(
    agent_name: str,
    role: str,
    *,
    before_fallback: Callable[[str], object] | None = None,
    auditor_agent: str | None = None,
    auditor_model: str | None = None,
) -> FallbackExecutor | None:
    """Build the fallback chain for ``agent_name``, or None when this
    primary / role has no fallback. Raises RuntimeError when neither harness
    can run."""
    fallback_name = fallback_harness_for(agent_name, role)
    if fallback_name is None:
        return None
    executor = FallbackExecutor(
        get_executor(agent_name),
        get_executor(fallback_name),
        before_fallback=before_fallback,
        auditor_agent=auditor_agent,
        auditor_model=auditor_model,
    )
    if not executor.is_available():
        raise RuntimeError(f"agent {agent_name!r} not available — {executor.availability_hint()}")
    return executor


def audit_markers(record: dict) -> list[str]:
    """``validation_performed`` lines for the audit envelope."""
    used = "yes" if record.get("fallback_used") else "no"
    changed = record.get("primary_worktree_changed")
    markers = [
        f"primary_agent={record['primary_agent']} fallback_agent={record['fallback_agent']} "
        f"fallback_used={used}",
        f"fallback_reason={record['fallback_reason']}",
        f"primary_attempts={record['primary_attempts']} primary_worktree_changed="
        f"{'unknown' if changed is None else str(changed).lower()}",
        f"primary_error={record['primary_error'][:600]}",
    ]
    if record.get("fallback_refused"):
        markers.append(
            f"fallback_refused=true "
            f"fallback_refused_reason={record.get('fallback_refused_reason', 'unknown')}"
        )
    if record.get("fallback_refused_reason") == "auth_preflight_refused":
        raw_reason = str(
            record.get("auth_preflight_reason") or record.get("fallback_reason") or "unknown"
        )
        clean_reason = " ".join(raw_reason.split())[:200]
        markers.append(f"auth_preflight=refused reason={clean_reason}")
    if record.get("same_vendor_override") or record.get("same_vendor_audit"):
        markers.append(
            f"same_vendor_override={str(bool(record.get('same_vendor_override'))).lower()} "
            f"same_vendor_audit={str(bool(record.get('same_vendor_audit'))).lower()}"
        )
    return markers


__all__ = [
    "ALLOW_SAME_VENDOR_FALLBACK_ENV",
    "AUTH_FAILURE_ERROR",
    "FALLBACK_HARNESS",
    "Classification",
    "FallbackExecutor",
    "SAME_VENDOR_HOLD_MESSAGE",
    "allow_same_vendor_fallback",
    "audit_markers",
    "classify",
    "fallback_harness_for",
    "is_same_vendor",
    "same_vendor_as_auditor",
    "same_vendor_refusal_message",
    "vendor_of",
    "with_fallback",
]

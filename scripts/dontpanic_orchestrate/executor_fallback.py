"""Implementer fallback chain (issue #109): gemini first, then claude.

Kept out of the vendor adapters so each executor stays a single-harness
adapter and claude / codex / ollama behave unchanged when they are primary.

Only the implementer role falls back, and only for transport-level failures.
A run where the model actually answered is the primary result, however
unhelpful; the auditor judges it. One retry on 429, none on 503 / capacity.
If the fallback fails too, the dispatch fails closed — there is no third
harness.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from dontpanic_orchestrate.executors import get_executor
from dontpanic_orchestrate.executors.base import BaseExecutor, DispatchResult, DispatchTask
from dontpanic_orchestrate.executors.gemini_cli import (
    API_KEY_ENV,
    DEFAULT_MODEL,
    MISSING_BINARY_ERROR,
    MISSING_KEY_ERROR,
    REPORTED_ERROR_PREFIX,
    redact_secrets,
    redact_subprocess_result,
)

FALLBACK_HARNESS: dict[str, str] = {"gemini": "claude"}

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

_EXIT_BAD_INPUT = 42
_EXIT_TURN_LIMIT = 53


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


def classify(result: DispatchResult, *, model: str = DEFAULT_MODEL) -> Classification | None:
    """Classify a primary result. None means it succeeded."""
    if result.success:
        return None
    error = result.error or ""
    proc = result.subprocess_result
    if error == MISSING_BINARY_ERROR:
        return Classification("missing_binary", MISSING_BINARY_ERROR, True)
    if error == MISSING_KEY_ERROR:
        return Classification("missing_key", MISSING_KEY_ERROR, True)
    if proc is not None and proc.timed_out:
        return Classification("timeout", f"timeout after {proc.timeout_seconds}s", True)

    exit_code = proc.exit_code if proc is not None else None
    stdout = proc.stdout if proc is not None else b""
    stderr = proc.stderr.decode(errors="replace") if proc is not None else ""

    # The model ran: stderr noise from the CLI's own retries must not turn a
    # finished run into a vendor switch.
    if exit_code == 0 and stdout.strip() and not error.startswith(REPORTED_ERROR_PREFIX):
        return Classification("unusable_response", "primary ran but gave no usable reply", False)
    if exit_code == _EXIT_TURN_LIMIT:
        return Classification("turn_limit", "turn limit exceeded", False)

    text = redact_secrets(f"{error}\n{stderr}")
    if _MODEL_REJECTED_RE.search(text):
        return Classification("model_rejected", f"gemini CLI rejected model id {model!r}", True)
    if _CAPACITY_RE.search(text):
        return Classification("capacity", "503 / high demand / capacity", True)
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
    ``fallback`` records why the switch happened.
    """

    def __init__(
        self,
        primary: BaseExecutor,
        fallback: BaseExecutor,
        *,
        before_fallback: Callable[[str], object] | None = None,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.before_fallback = before_fallback
        self.agent_name = primary.agent_name
        self.cli_binary = primary.cli_binary
        self.capabilities = primary.capabilities
        self.binary = getattr(primary, "binary", None)

    def is_available(self) -> bool:
        return self.primary.is_available() or self.fallback.is_available()

    def availability_hint(self) -> str:
        return f"{self.primary.availability_hint()}; fallback {self.fallback.availability_hint()}"

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        model = task.model or DEFAULT_MODEL
        first = self.primary.dispatch(task)
        verdict = classify(first, model=model)
        attempts = 1
        if verdict is not None and verdict.retry:
            delay = _retry_delay(first)
            print(f"[fallback] {self.primary.agent_name}: {verdict.reason}; retry in {delay}s")
            _sleep(delay)
            first = self.primary.dispatch(task)
            verdict = classify(first, model=model)
            attempts = 2
        if verdict is None or not verdict.eligible:
            return first

        env = task.subprocess_env or None
        primary_error = redact_secrets(first.error or "(no error string)", env)
        proc = first.subprocess_result
        record = {
            "primary_agent": self.primary.agent_name,
            "fallback_agent": self.fallback.agent_name,
            "fallback_used": False,
            "fallback_reason": f"{verdict.code}: {verdict.reason}",
            "primary_error": primary_error,
            "primary_attempts": attempts,
            "primary_worktree_changed": getattr(proc, "worktree_changed", None),
        }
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
    )
    if not executor.is_available():
        raise RuntimeError(f"agent {agent_name!r} not available — {executor.availability_hint()}")
    return executor


def audit_markers(record: dict) -> list[str]:
    """``validation_performed`` lines for the audit envelope."""
    used = "yes" if record.get("fallback_used") else "no"
    changed = record.get("primary_worktree_changed")
    return [
        f"primary_agent={record['primary_agent']} fallback_agent={record['fallback_agent']} "
        f"fallback_used={used}",
        f"fallback_reason={record['fallback_reason']}",
        f"primary_attempts={record['primary_attempts']} primary_worktree_changed="
        f"{'unknown' if changed is None else str(changed).lower()}",
        f"primary_error={record['primary_error'][:600]}",
    ]


__all__ = [
    "FALLBACK_HARNESS",
    "Classification",
    "FallbackExecutor",
    "audit_markers",
    "classify",
    "fallback_harness_for",
    "with_fallback",
]

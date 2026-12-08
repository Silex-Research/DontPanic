"""Provider-agnostic executor failure classification (M1).

One classifier and one policy table for every harness. Exit-code
interpretation stays with the adapter that owns it (the gemini-only branches
below).

Fail closed: :func:`_limit_decision` is the only place that decides what a
limit-style or unreadable failure is. It is a non-retryable ``spend_cap``
(or the more specific billing class) unless it positively matches the transient
rate-limit signature: an explicit ``Retry-After`` together with a per-minute /
RPM / TPM message.

Class codes are stable (audit envelopes depend on them). Mapping to the plan's
names: ``rate_limited`` = ``rate_limit``, ``outage`` = ``capacity``,
``auth_failed`` = ``auth_failure``, ``unknown`` = ``error``.

Only error fields, stderr and unparsed stdout are read, never a completed
assistant reply, and always in full: ``DispatchResult.diagnostic`` rather than
the truncated ``error``. The reader is
:mod:`dontpanic_orchestrate.executors.diagnostics`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from dontpanic_orchestrate.executors.base import DispatchResult
from dontpanic_orchestrate.executors.diagnostics import StdoutReport, read_stdout
from dontpanic_orchestrate.executors.gemini_cli import (
    API_KEY_ENV,
    AUTH_PREFLIGHT_ERROR_PREFIX,
    DEFAULT_MODEL,
    MISSING_BINARY_ERROR,
    MISSING_KEY_ERROR,
    REPORTED_ERROR_PREFIX,
    redact_secrets,
)
from dontpanic_orchestrate.model_family import stored_model

HARNESS_DEFAULT_LABEL = "(harness default)"

RETRY_DELAY_SECONDS = 1.5
MAX_RETRY_DELAY_SECONDS = 30.0


@dataclass(frozen=True)
class FailurePolicy:
    """What dispatch does for one class code."""

    eligible: bool  # may reroute to another family
    retries: int = 0  # default same-model retry budget
    lane_closed: bool = False
    operator_action_required: bool = False
    closed_until: str | None = None


CLASS_POLICY: dict[str, FailurePolicy] = {
    "spend_cap": FailurePolicy(True, lane_closed=True, operator_action_required=True),
    "credits_depleted": FailurePolicy(True, lane_closed=True, operator_action_required=True),
    "daily_quota": FailurePolicy(True, lane_closed=True, closed_until="quota_reset"),
    "rate_limit": FailurePolicy(True, retries=1),
    "capacity": FailurePolicy(True),
    "auth_failure": FailurePolicy(False, lane_closed=True, operator_action_required=True),
    "auth_preflight_refused": FailurePolicy(False, lane_closed=True, operator_action_required=True),
    "missing_binary": FailurePolicy(True),
    "missing_key": FailurePolicy(True),
    "model_rejected": FailurePolicy(True),
    "timeout": FailurePolicy(True),
    "empty_output": FailurePolicy(True),
    "turn_limit": FailurePolicy(False),
    "bad_input": FailurePolicy(False),
    "unusable_response": FailurePolicy(False),
    "error": FailurePolicy(False),
}

AUTH_CODES: frozenset[str] = frozenset({"auth_failure", "auth_preflight_refused"})


@dataclass(frozen=True)
class Classification:
    code: str
    reason: str
    eligible: bool
    retry: bool = False
    lane_closed: bool = False
    operator_action_required: bool = False
    closed_until: str | None = None


def classification(code: str, reason: str) -> Classification:
    """Build a :class:`Classification` from the policy table."""
    policy = CLASS_POLICY[code]
    return Classification(
        code=code,
        reason=reason,
        eligible=policy.eligible,
        retry=policy.retries > 0,
        lane_closed=policy.lane_closed,
        operator_action_required=policy.operator_action_required,
        closed_until=policy.closed_until,
    )


_SPEND_CAP_RE = re.compile(
    r"\bspend(?:ing)?[ _-]?(?:cap|limit)s?\b"
    r"|\bbilling[ _-]?hard[ _-]?limit"
    r"|\b(?:monthly|billing)[ _]budget\b[^\n]{0,30}?(?:exceeded|exhausted|reached)"
    r"|\bbudget[ _-](?:cap|limit)\b[^\n]{0,30}?(?:exceeded|reached)",
    re.IGNORECASE,
)
_CREDITS_RE = re.compile(
    r"insufficient_quota"
    r"|insufficient[ _](?:funds|credits?|balance)"
    r"|credit balance is (?:too low|depleted|exhausted)"
    r"|\bcredits?\b[^\n]{0,20}?(?:depleted|exhausted)|out of (?:prepaid )?credits"
    r"|payment required|billing_not_active|(?<![\w:.])402(?![\w:])",
    re.IGNORECASE,
)
_DAILY_QUOTA_RE = re.compile(
    r"\b(?:daily|per[ _-]day)\b[^\n]{0,40}?\b(?:quota|limit)\b"
    r"[^\n]{0,40}?(?:exceeded|exhausted|reached)"
    r"|(?:exceeded|exhausted|reached)[^\n]{0,60}?\b(?:daily|per[ _-]day)\b"
    r"[^\n]{0,30}?\b(?:quota|limit)\b"
    r"|(?:Requests|Tokens)PerDay",
    re.IGNORECASE,
)
_AUTH_TEXT_RE = re.compile(
    r"authentication_error|invalid[ _-]?api[ _-]?key|not logged in|(?<![\w:.])401(?![\w:])",
    re.IGNORECASE,
)
_MODEL_REJECTED_RE = re.compile(
    r"ModelNotFoundError"
    r"|(?:unknown|invalid|unsupported) model"
    r"|\bmodels?\b[^\n]{0,80}?(?:not found|not supported|is invalid|does not exist)"
    r"|requested entity was not found",
    re.IGNORECASE,
)
# The look-arounds keep `file.js:429:12` in a stack trace from matching.
_CAPACITY_RE = re.compile(r"(?<![\w:.])503(?![\w:])|high demand|capacity|overloaded", re.IGNORECASE)
# Anything that smells of a limit. The look-arounds keep `file.js:429:12` out.
_LIMIT_STYLE_RE = re.compile(
    r"(?<![\w:.])429(?![\w:])|too[ _]many[ _]requests|quota|resource[ _]?(?:has been )?exhausted"
    r"|(?<![a-z])limit(?:s|ed)?(?![a-z])|rate[ _-]?limit"
    r"|(?<![a-z])cap(?:s|ped)?(?![a-z])|billing|spend|budget|(?<![a-z])credits?(?![a-z])",
    re.IGNORECASE,
)
# The narrow transient signature: this and Retry-After are both required.
_PER_MINUTE_RE = re.compile(
    r"(?:requests?|tokens?)[ _-]?per[ _-]?minute|per[ _-]minute|PerMinute"
    r"|(?<![a-z])[RT]PM(?![a-z])",
    re.IGNORECASE,
)
# Any of these disqualifies a failure from being transient.
_NOT_TRANSIENT_RE = re.compile(
    r"spend|billing|budget|credit|payment|insufficient|monthly|daily|per[ _-]?day"
    r"|(?<![a-z])cap(?:s|ped)?(?![a-z])",
    re.IGNORECASE,
)
_WEAK_CAPACITY_RE = re.compile(r"unavailable|try again later", re.IGNORECASE)
_RETRY_AFTER_RE = re.compile(r"retry[- ]after\D{0,5}(\d+(?:\.\d+)?)", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_EXIT_AUTH_FAILURE = 41
_EXIT_BAD_INPUT = 42
_EXIT_TURN_LIMIT = 53

AUTH_FAILURE_ERROR = (
    "Gemini authentication failed (exit 41): the key was rejected or revoked; "
    f"fix {API_KEY_ENV}; not switching vendors silently"
)


def _report(result: DispatchResult) -> StdoutReport:
    proc = result.subprocess_result
    return StdoutReport() if proc is None else read_stdout(proc.stdout)


def error_text(result: DispatchResult) -> str:
    """The diagnostic text of a failed result, redacted and untruncated: error,
    stderr, structured error fields and unparsed stdout."""
    proc = result.subprocess_result
    parts = [result.diagnostic or result.error or ""]
    if proc is not None:
        report = _report(result)
        parts += [proc.stderr.decode(errors="replace"), report.errors]
        # Plain stdout of a clean exit is a reply, unless the run could not be
        # read at all.
        if proc.exit_code != 0 or not report.parsed:
            parts.append(report.plain)
    return redact_secrets("\n".join(parts))


def _limit_decision(text: str, *, readable: bool, opaque: bool) -> tuple[str, str] | None:
    """THE decision for limit-style and unreadable failures: ``(code, reason)``,
    or None when the failure is neither.

    ``readable``: stdout was empty or fully recognized. ``opaque``: the provider
    reported an error, or its output could not be read.
    """
    # A docs URL or anchor must not decide a billing class.
    plain = _URL_RE.sub(" ", text)
    if _SPEND_CAP_RE.search(plain):
        return "spend_cap", "spending cap reached"
    if _CREDITS_RE.search(plain):
        return "credits_depleted", "credits depleted"
    if _DAILY_QUOTA_RE.search(plain):
        return "daily_quota", "daily quota exhausted"
    if (
        readable
        and _RETRY_AFTER_RE.search(plain)
        and _PER_MINUTE_RE.search(plain)
        and not _NOT_TRANSIENT_RE.search(plain)
    ):
        return "rate_limit", "429 / transient per-minute rate limit"
    if opaque or _LIMIT_STYLE_RE.search(plain):
        return "spend_cap", "limit or unreadable failure not shown to be transient"
    return None


def classify(
    result: DispatchResult, *, model: str | None = None, harness: str | None = None
) -> Classification | None:
    """Classify a result. None means it succeeded."""
    if result.success:
        return None
    harness = harness or result.agent
    gemini = harness == "gemini"
    model = (
        model
        or result.requested_model
        or result.model_version
        or (DEFAULT_MODEL if gemini else HARNESS_DEFAULT_LABEL)
    )
    # Reasons are persisted, and the model may be provider-reported.
    model = model if model == HARNESS_DEFAULT_LABEL else stored_model(model)
    who = f"{harness}, model {model!r}"
    error = result.error or ""
    proc = result.subprocess_result

    if gemini:
        if error == MISSING_BINARY_ERROR:
            return classification("missing_binary", MISSING_BINARY_ERROR)
        if error == MISSING_KEY_ERROR:
            return classification("missing_key", MISSING_KEY_ERROR)
        if error.startswith(AUTH_PREFLIGHT_ERROR_PREFIX):
            reason = error[len(AUTH_PREFLIGHT_ERROR_PREFIX) :].strip() or "refused"
            return classification("auth_preflight_refused", reason)

    exit_code = proc.exit_code if proc is not None else None
    stdout = proc.stdout if proc is not None else b""
    timed_out = proc is not None and proc.timed_out

    if gemini and exit_code == _EXIT_AUTH_FAILURE:
        return classification("auth_failure", AUTH_FAILURE_ERROR)

    report = _report(result)
    # A cut-off stream is expected after a timeout, which is its own class.
    readable = report.parsed or timed_out
    opaque = not timed_out and (
        result.opaque
        or not report.parsed
        or bool(report.errors)
        or error.startswith(REPORTED_ERROR_PREFIX)
    )
    # The model ran: stderr noise from the CLI's own retries must not turn a
    # finished run into a vendor switch.
    if exit_code == 0 and not timed_out and stdout.strip() and not opaque:
        return classification("unusable_response", f"primary ran but gave no usable reply ({who})")
    if gemini and exit_code == _EXIT_TURN_LIMIT:
        return classification("turn_limit", f"turn limit exceeded ({who})")

    text = error_text(result)
    limit = _limit_decision(text, readable=readable, opaque=False)
    # A rejected credential stops everything, which is stricter than a reroute.
    if limit is None and not gemini and _AUTH_TEXT_RE.search(text):
        return classification(
            "auth_failure",
            f"{harness} authentication failed: the credential was rejected; fix the "
            f"{harness} login or key; not switching vendors silently",
        )
    limit = limit or _limit_decision(text, readable=readable, opaque=opaque)
    if limit is not None:
        return classification(limit[0], f"{limit[1]} ({who})")
    if timed_out:
        return classification("timeout", f"timeout after {proc.timeout_seconds}s ({who})")
    if _MODEL_REJECTED_RE.search(text):
        return classification("model_rejected", f"{harness} rejected model {model!r}")
    if _CAPACITY_RE.search(text):
        return classification("capacity", f"503 / capacity ({who})")
    if _WEAK_CAPACITY_RE.search(text):
        return classification("capacity", f"service unavailable ({who})")
    if gemini and exit_code == _EXIT_BAD_INPUT:
        # Our argv is wrong; switching vendors would hide an adapter bug.
        return classification("bad_input", f"{harness} rejected the input (exit 42)")
    if exit_code == 0 and not stdout.strip():
        return classification("empty_output", f"exit 0 with empty output ({who})")
    if proc is None:
        return classification("error", f"dispatch failed before the CLI ran ({who})")
    return classification("error", f"CLI error (exit={exit_code}; {who})")


def retry_delay(
    result: DispatchResult,
    cap: float,
    *,
    default: float = RETRY_DELAY_SECONDS,
    maximum: float = MAX_RETRY_DELAY_SECONDS,
) -> float:
    """Seconds to wait before retrying: ``Retry-After`` capped at ``cap`` and
    ``maximum``, else ``default``."""
    match = _RETRY_AFTER_RE.search(error_text(result))
    if match is None:
        return default
    return min(float(match.group(1)), cap, maximum)


__all__ = [
    "AUTH_CODES",
    "AUTH_FAILURE_ERROR",
    "CLASS_POLICY",
    "Classification",
    "FailurePolicy",
    "HARNESS_DEFAULT_LABEL",
    "MAX_RETRY_DELAY_SECONDS",
    "RETRY_DELAY_SECONDS",
    "classification",
    "classify",
    "error_text",
    "retry_delay",
]

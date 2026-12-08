"""Provider-agnostic executor failure classification (M1).

One classifier and one policy table for every harness. Exit-code
interpretation stays with the adapter that owns it (the gemini-only branches
below); billing, quota and throttling vocabulary applies to any provider.

Class codes are stable (audit envelopes depend on them). Mapping to the plan's
names: ``rate_limited`` = ``rate_limit``, ``outage`` = ``capacity``,
``auth_failed`` = ``auth_failure``, ``unknown`` = ``error``.

Only error fields and stderr are read, never assistant prose, and always in
full: ``DispatchResult.diagnostic`` rather than the truncated ``error``. On a
non-zero exit, a stdout line that is not a JSON event is CLI output too.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from dontpanic_orchestrate.executors.base import DispatchResult
from dontpanic_orchestrate.executors.gemini_cli import (
    API_KEY_ENV,
    AUTH_PREFLIGHT_ERROR_PREFIX,
    DEFAULT_MODEL,
    MISSING_BINARY_ERROR,
    MISSING_KEY_ERROR,
    REPORTED_ERROR_PREFIX,
    redact_secrets,
)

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
_RATE_LIMIT_RE = re.compile(
    r"(?<![\w:.])429(?![\w:])|resource[ _]?(?:has been )?exhausted|rate[ _-]?limit|quota exceeded",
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


def _json_object(text: str) -> dict | None:
    text = text.strip()
    if not text.startswith("{"):
        return None
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _structured_error_text(harness: str, stdout: bytes) -> str:
    """Error fields a harness reports on stdout. Empty when there are none."""
    if not stdout:
        return ""
    raw = stdout.decode(errors="replace")
    parts: list[str] = []
    if harness == "claude":
        payload = _json_object(raw)
        if payload is not None and payload.get("is_error") is True:
            parts.extend(
                f"{key} {payload[key]}"
                for key in ("subtype", "api_error_status", "result", "error", "errors")
                if payload.get(key)
            )
            if not parts:
                parts.append("claude reported is_error")
    elif harness == "gemini":
        payload = _json_object(raw)
        if payload is not None and payload.get("error"):
            parts.append(json.dumps(payload["error"], ensure_ascii=False))
    elif harness == "codex":
        for line in raw.splitlines():
            event = _json_object(line)
            if event is None or event.get("type") not in ("error", "turn.failed"):
                continue
            message = event.get("message")
            nested = event.get("error")
            if isinstance(nested, dict):
                message = message or nested.get("message")
                code = nested.get("code") or nested.get("type")
                if code:
                    parts.append(str(code))
            parts.append(str(message or event.get("type")))
    return "\n".join(parts)


def _plain_stdout(harness: str, result: DispatchResult) -> str:
    """Non-JSON stdout of a failed JSON-speaking CLI. Empty for a harness whose
    stdout is the reply itself."""
    proc = result.subprocess_result
    if harness not in ("claude", "codex", "gemini") or proc is None:
        return ""
    if proc.exit_code in (0, None):
        return ""
    raw = proc.stdout.decode(errors="replace")
    if _json_object(raw) is not None:
        return ""
    return "\n".join(line for line in raw.splitlines() if not line.lstrip().startswith("{"))


def error_text(result: DispatchResult, harness: str) -> str:
    """Redacted, untruncated error text of a failed result: error, stderr,
    structured fields and plain CLI output."""
    proc = result.subprocess_result
    stderr = proc.stderr.decode(errors="replace") if proc is not None else ""
    stdout = proc.stdout if proc is not None else b""
    parts = (
        result.diagnostic or result.error or "",
        stderr,
        _structured_error_text(harness, stdout),
        _plain_stdout(harness, result),
    )
    return redact_secrets("\n".join(parts))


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
    if proc is not None and proc.timed_out:
        return classification("timeout", f"timeout after {proc.timeout_seconds}s ({who})")

    exit_code = proc.exit_code if proc is not None else None
    stdout = proc.stdout if proc is not None else b""

    if gemini and exit_code == _EXIT_AUTH_FAILURE:
        return classification("auth_failure", AUTH_FAILURE_ERROR)

    structured = _structured_error_text(harness, stdout)
    # The model ran: stderr noise from the CLI's own retries must not turn a
    # finished run into a vendor switch.
    if (
        exit_code == 0
        and stdout.strip()
        and not structured
        and not error.startswith(REPORTED_ERROR_PREFIX)
    ):
        return classification("unusable_response", f"primary ran but gave no usable reply ({who})")
    if gemini and exit_code == _EXIT_TURN_LIMIT:
        return classification("turn_limit", f"turn limit exceeded ({who})")

    text = error_text(result, harness)
    # A docs URL or anchor must not decide a billing class.
    billing = _URL_RE.sub(" ", text)
    if _SPEND_CAP_RE.search(billing):
        return classification("spend_cap", f"spending cap reached ({who})")
    if _CREDITS_RE.search(billing):
        return classification("credits_depleted", f"credits depleted ({who})")
    if _DAILY_QUOTA_RE.search(billing):
        return classification("daily_quota", f"daily quota exhausted ({who})")
    if not gemini and _AUTH_TEXT_RE.search(text):
        return classification(
            "auth_failure",
            f"{harness} authentication failed: the credential was rejected; fix the "
            f"{harness} login or key; not switching vendors silently",
        )
    if _MODEL_REJECTED_RE.search(text):
        return classification("model_rejected", f"{harness} rejected model {model!r}")
    if _CAPACITY_RE.search(text):
        return classification("capacity", f"503 / capacity ({who})")
    if _RATE_LIMIT_RE.search(text):
        return classification("rate_limit", f"429 / rate limit ({who})")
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
    match = _RETRY_AFTER_RE.search(error_text(result, result.agent))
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

"""Enforce the per-model limits and retry budgets of ``executor_policy`` (AFW-013).

Two pure decisions for dispatch to act on. Nothing here reads a config file or a
clock, keeps state, sleeps or calls a provider:

* :func:`enforce_model_limits`: may this model run, given its cumulative usage?
* :func:`enforce_retry_budget`: may the same model be retried after this failure?

A retry is a dispatch too, so it needs a yes from both.

``policy`` is the ``executor_policy`` block as plain data, its config layers
already merged::

    {
        "default_limits": {"retry": {"rate_limit": 1}, "retry_after_cap_seconds": 30},
        "models": {"<exact model id>": {"token_limit": 200000, "spend_limit_usd": 100}},
    }

Resolution is field by field: ``models[<exact id>]``, then ``default_limits``. An
absent or null field is not set. A token or spend limit set nowhere does not
limit; a retry budget set nowhere is 0, so a retry always has to be configured.
Pass the resolved model id, not an alias. ``None`` is the harness default model
and reads ``default_limits`` only.

Fail closed. The whole limits config is checked on every call, and one bad entry
refuses every model. Values are checked as written and never coerced or clamped:
only the builtin types themselves count (a bool is not a number, a subclass is
not its base), and NaN, infinities, negatives and unknown keys are refused. The
two decisions never raise on a bad value: they refuse with ``invalid_input`` (the
caller's) or ``invalid_limit`` (the config's). Messages name fields, never a
value or a model id.

Not wired into dispatch yet: the ``executor_policy`` loader and the failure
classifier that would supply ``policy`` and ``failure_class`` are not part of this
package. Merging the config layers is the loader's work.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Context, Decimal
from typing import Any, Literal, NamedTuple

NON_RETRYABLE_CLASSES: frozenset[str] = frozenset(
    {"spend_cap", "daily_quota", "credits_depleted", "auth_failure", "auth_preflight_refused"}
)
"""Billing and auth failures. Never retried, whatever the config says."""

MAX_RETRIES: dict[str, int] = {"rate_limit": 5, "capacity": 3}
"""The only failure classes that may be retried, with the most a config may ask for."""

MAX_RETRIES_WITHOUT_RETRY_AFTER = 3
"""The most retries, whatever the budget, while the provider names no delay."""

MAX_RETRY_AFTER_CAP_SECONDS = 30.0
"""The largest ``retry_after_cap_seconds``, and the cap when none is configured."""

_LIMIT_FIELDS = frozenset({"token_limit", "spend_limit_usd", "retry_after_cap_seconds", "retry"})
_RETRY_FIELDS = NON_RETRYABLE_CLASSES | frozenset(MAX_RETRIES)
# The other blocks of ``executor_policy`` are allowed and ignored. A key that is
# none of these is refused: a misspelt ``models`` must not drop its limits.
_POLICY_FIELDS = frozenset(
    {
        "default_limits",
        "models",
        "chains",
        "families",
        "gate_profile",
        "preferences",
        "providers",
        "usage",
    }
)

# Every digit of a non-zero amount lies between the 1e-100 and the 1e100 place,
# so a sum of two has at most 202 digits and is never rounded.
_MAX_USD_EXPONENT = 100
_EXACT = Context(prec=250)

LimitReason = Literal[
    "within_limits",
    "token_limit_reached",
    "spend_limit_reached",
    "invalid_input",
    "invalid_limit",
]
RetryReason = Literal[
    "retry_allowed",
    "non_retryable_class",
    "retry_budget_exhausted",
    "invalid_input",
    "invalid_limit",
]


class LimitInputError(ValueError):
    """A usage, model or retry value handed in by the caller is not usable."""

    reason: Literal["invalid_input", "invalid_limit"] = "invalid_input"


class LimitConfigError(LimitInputError):
    """The unusable value is in the policy."""

    reason = "invalid_limit"


class UsageSnapshot(NamedTuple):
    """Cumulative usage of one model; start from ``UsageSnapshot(0, 0)``.

    The caller keeps one per model id. Neither field has a default: usage that is
    not known must not pass for zero. Checked whenever it is used, not when built.
    """

    tokens: int
    spend_usd: int | float | Decimal

    def plus(self, *, tokens: int, spend_usd: int | float | Decimal) -> UsageSnapshot:
        """The new total after one more dispatch, exact to the last digit.
        Raises LimitInputError if either side is not usable."""
        used = _usage(self)
        more = _usage(UsageSnapshot(tokens, spend_usd))
        return _usage(
            UsageSnapshot(used.tokens + more.tokens, _EXACT.add(used.spend_usd, more.spend_usd))
        )


@dataclass(frozen=True)
class ResolvedLimits:
    """The limits that apply to one model. ``None`` means not limited."""

    token_limit: int | None
    spend_limit_usd: Decimal | None
    retry_after_cap_seconds: float
    retry: dict[str, int]  # every retryable class -> its budget


@dataclass(frozen=True)
class LimitDecision:
    """Whether a model may be dispatched. On ``invalid_*`` the numbers are unset."""

    allowed: bool
    reason: LimitReason
    detail: str
    model: str | None = None
    token_limit: int | None = None
    tokens_used: int | None = None
    tokens_requested: int | None = None
    spend_limit_usd: Decimal | None = None
    spend_used_usd: Decimal | None = None
    spend_requested_usd: Decimal | None = None


@dataclass(frozen=True)
class RetryDecision:
    """Whether one more retry of the same model may run.

    ``delay_seconds`` is the provider's delay after the cap. It is ``None`` when
    the provider named none; the caller's own backoff applies then.
    """

    allowed: bool
    reason: RetryReason
    detail: str
    model: str | None = None
    failure_class: str | None = None
    budget: int = 0
    retries_used: int | None = None
    delay_seconds: float | None = None


def _count(value: object, field: str) -> int:
    if type(value) is not int:
        raise LimitInputError(f"{field} must be an integer")
    if value < 0:
        raise LimitInputError(f"{field} must not be negative")
    return value


def _seconds(value: object, field: str) -> int | float:
    if type(value) is not int and type(value) is not float:
        raise LimitInputError(f"{field} must be a number")
    if type(value) is float and not math.isfinite(value):
        raise LimitInputError(f"{field} must be finite")
    if value < 0:
        raise LimitInputError(f"{field} must not be negative")
    return value


def _usd(value: object, field: str) -> Decimal:
    """The amount as an exact Decimal. A float is read as it is written: 0.1 is
    one tenth."""
    if type(value) is float:
        amount = Decimal(repr(value))
    elif type(value) is int or type(value) is Decimal:
        amount = Decimal(value)
    else:
        raise LimitInputError(f"{field} must be a number")
    if not amount.is_finite():
        raise LimitInputError(f"{field} must be finite")
    if amount.is_zero():
        return Decimal(0)
    if amount.is_signed():
        raise LimitInputError(f"{field} must not be negative")
    if amount.adjusted() > _MAX_USD_EXPONENT or amount.as_tuple().exponent < -_MAX_USD_EXPONENT:
        raise LimitInputError(f"{field} is out of range")
    return amount


def _usage(usage: object) -> UsageSnapshot:
    """The checked copy of a snapshot, its spend as a Decimal."""
    if type(usage) is not UsageSnapshot or len(usage) != 2:
        raise LimitInputError("usage must be a UsageSnapshot")
    return UsageSnapshot(_count(usage.tokens, "tokens"), _usd(usage.spend_usd, "spend_usd"))


def _model_id(value: object, field: str) -> str:
    if type(value) is not str:
        raise LimitInputError(f"{field} must be a string")
    if not value or value != value.strip():
        # Padded, it would miss its entry in ``models`` and lose the limits there.
        raise LimitInputError(f"{field} must not be blank or padded with spaces")
    return value


def _table(raw: object, allowed: frozenset[str], field: str) -> dict[str, Any]:
    """The fields that are set in a config table: a copy without its nulls."""
    if type(raw) is not dict:
        raise LimitInputError(f"{field} must be a mapping")
    if not all(type(key) is str and key in allowed for key in raw):
        raise LimitInputError(f"{field} has an unknown field")
    return {key: value for key, value in raw.items() if value is not None}


def _parse_limits(raw: object, field: str) -> dict[str, Any]:
    """One checked limits table, flat (``retry.rate_limit``), only what it sets."""
    limits = _table(raw, _LIMIT_FIELDS, field)
    retry = _table(limits.pop("retry", {}), _RETRY_FIELDS, f"{field}.retry")
    if "token_limit" in limits and _count(limits["token_limit"], f"{field}.token_limit") == 0:
        raise LimitInputError(f"{field}.token_limit must be positive")
    if "spend_limit_usd" in limits:
        limits["spend_limit_usd"] = _usd(limits["spend_limit_usd"], f"{field}.spend_limit_usd")
    if "retry_after_cap_seconds" in limits:
        name = f"{field}.retry_after_cap_seconds"
        if _seconds(limits["retry_after_cap_seconds"], name) > MAX_RETRY_AFTER_CAP_SECONDS:
            raise LimitInputError(f"{name} is above the maximum")
    for code, budget in retry.items():
        name = f"{field}.retry.{code}"
        if _count(budget, name) > MAX_RETRIES.get(code, 0):
            raise LimitInputError(f"{name} is above the maximum")
        limits[f"retry.{code}"] = budget
    return limits


def resolve_limits(policy: dict[str, Any], model: str | None) -> ResolvedLimits:
    """The limits that apply to ``model``, for display or a config check.

    Raises LimitConfigError on an unusable policy, LimitInputError on an unusable
    model. The two decisions below take the policy itself, not this result.
    """
    if model is not None:
        _model_id(model, "model")
    try:
        blocks = _table(policy, _POLICY_FIELDS, "executor_policy")
        limits = _parse_limits(blocks.get("default_limits", {}), "default_limits")
        models = blocks.get("models", {})
        if type(models) is not dict:
            raise LimitInputError("models must be a mapping")
        overrides = {
            _model_id(key, "a model id in models"): _parse_limits(value, "models.<id>")
            for key, value in models.items()
        }
    except LimitInputError as exc:
        raise LimitConfigError(str(exc)) from None
    if model is not None:
        limits.update(overrides.get(model, {}))
    return ResolvedLimits(
        token_limit=limits.get("token_limit"),
        spend_limit_usd=limits.get("spend_limit_usd"),
        retry_after_cap_seconds=float(
            limits.get("retry_after_cap_seconds", MAX_RETRY_AFTER_CAP_SECONDS)
        ),
        retry={code: limits.get(f"retry.{code}", 0) for code in MAX_RETRIES},
    )


def _over(
    limit: int | Decimal | None, used: int | Decimal, total: int | Decimal, field: str
) -> str:
    """Why ``limit`` allows no dispatch that brings ``used`` to ``total``, or ""."""
    if limit is not None and used >= limit:
        return f"{field} is used up"
    if limit is not None and total > limit:
        return f"the request would pass {field}"
    return ""


def enforce_model_limits(
    policy: dict[str, Any],
    model: str | None,
    usage: UsageSnapshot,
    *,
    additional_tokens: int = 0,
    additional_spend_usd: int | float | Decimal = 0,
) -> LimitDecision:
    """May ``model`` be dispatched, given its cumulative ``usage``?

    A limit is reached at equality: usage equal to it allows no further dispatch.
    The ``additional_*`` amounts are what the next dispatch is expected to use;
    usage plus that may equal the limit, not pass it. Without them only usage
    already recorded is checked.
    """
    shown = model if type(model) is str else None
    try:
        limits = resolve_limits(policy, model)
        used = _usage(usage)
        asked = UsageSnapshot(
            _count(additional_tokens, "additional_tokens"),
            _usd(additional_spend_usd, "additional_spend_usd"),
        )
        total = used.plus(tokens=asked.tokens, spend_usd=asked.spend_usd)
    except LimitInputError as exc:
        return LimitDecision(False, exc.reason, str(exc), model=shown)

    reason: LimitReason
    if detail := _over(limits.token_limit, used.tokens, total.tokens, "token_limit"):
        reason = "token_limit_reached"
    elif detail := _over(
        limits.spend_limit_usd, used.spend_usd, total.spend_usd, "spend_limit_usd"
    ):
        reason = "spend_limit_reached"
    else:
        reason, detail = "within_limits", "within the configured limits"
    return LimitDecision(
        allowed=reason == "within_limits",
        reason=reason,
        detail=detail,
        model=shown,
        token_limit=limits.token_limit,
        tokens_used=used.tokens,
        tokens_requested=asked.tokens,
        spend_limit_usd=limits.spend_limit_usd,
        spend_used_usd=used.spend_usd,
        spend_requested_usd=asked.spend_usd,
    )


def enforce_retry_budget(
    policy: dict[str, Any],
    model: str | None,
    failure_class: str,
    retries_used: int,
    *,
    retry_after: int | float | None = None,
) -> RetryDecision:
    """May the same model be retried once more after a ``failure_class`` failure?

    ``retries_used`` counts the retries already made for this class.
    ``retry_after`` is the delay in seconds the provider named, or ``None``.

    The class is decided first, before the config or any number is read: only the
    classes in ``MAX_RETRIES`` can be retried, and an unknown one is not.
    """
    shown = model if type(model) is str else None
    if type(failure_class) is not str:
        return RetryDecision(False, "invalid_input", "failure_class must be a string", shown)
    if failure_class in NON_RETRYABLE_CLASSES or failure_class not in MAX_RETRIES:
        return RetryDecision(
            False, "non_retryable_class", "this class is never retried", shown, failure_class
        )
    try:
        limits = resolve_limits(policy, model)
        used = _count(retries_used, "retries_used")
        delay = None if retry_after is None else _seconds(retry_after, "retry_after")
    except LimitInputError as exc:
        return RetryDecision(False, exc.reason, str(exc), shown, failure_class)

    budget = limits.retry[failure_class]
    if delay is None:
        budget = min(budget, MAX_RETRIES_WITHOUT_RETRY_AFTER)
    else:
        delay = float(min(delay, limits.retry_after_cap_seconds))
    allowed = used < budget
    return RetryDecision(
        allowed=allowed,
        reason="retry_allowed" if allowed else "retry_budget_exhausted",
        detail="retry budget remains" if allowed else "the retry budget is used up",
        model=shown,
        failure_class=failure_class,
        budget=budget,
        retries_used=used,
        delay_seconds=delay if allowed else None,
    )


__all__ = [
    "MAX_RETRIES",
    "MAX_RETRIES_WITHOUT_RETRY_AFTER",
    "MAX_RETRY_AFTER_CAP_SECONDS",
    "NON_RETRYABLE_CLASSES",
    "LimitConfigError",
    "LimitDecision",
    "LimitInputError",
    "LimitReason",
    "ResolvedLimits",
    "RetryDecision",
    "RetryReason",
    "UsageSnapshot",
    "enforce_model_limits",
    "enforce_retry_budget",
    "resolve_limits",
]

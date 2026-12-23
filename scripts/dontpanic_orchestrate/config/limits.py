"""Enforce the per-model limits of ``executor_policy`` (AFW-013).

The limits are resolved by :class:`~dontpanic_orchestrate.effective_policy.
EffectivePolicy`: ``models.<exact id>`` first, field by field, then
``default_limits``. This module turns them into decisions dispatch can act on:

* :func:`enforce_model_limits` checks cumulative usage against ``token_limit``
  and ``spend_limit_usd``;
* :func:`enforce_retry_budget` decides whether one more same-model retry is
  allowed for a failure class, and for how long to wait;
* :func:`cap_retry_after` bounds a provider-named delay;
* :class:`UsageTracker` keeps the cumulative usage per model.

Everything is pure and offline: no clock, no I/O, no config read.

Fail closed. A decision helper never raises on a bad value: it returns a
refusal (``invalid_input`` for a caller value, ``invalid_limit`` for a
configured one). The constructors and :func:`cap_retry_after`, which have no
refusal to return, raise :class:`LimitInputError` (:class:`LimitConfigError`
for a configured value). A bool is never a number
here, and NaN, infinities and negatives are never valid.

Spend is exact. Amounts are held as :class:`~decimal.Decimal` (a float is read
at its shortest repr, so ``0.1`` is one tenth), sums round up and comparisons
do not round, so float drift cannot keep a total under ``spend_limit_usd``.

A limit is reached at equality: usage equal to the limit allows no further
dispatch, and usage plus a requested amount may equal the limit but not pass it.

Messages name fields only, never a value.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal
from typing import Literal

from dontpanic_orchestrate.config.executor_policy import MAX_RETRY_AFTER_CAP_SECONDS
from dontpanic_orchestrate.effective_policy import EffectivePolicy

NON_RETRYABLE_CLASSES: frozenset[str] = frozenset(
    {"spend_cap", "daily_quota", "credits_depleted", "auth_failure", "auth_preflight_refused"}
)
"""Billing and auth classes: zero retries, whatever config or the caller says."""

MAX_RETRIES_BY_CLASS: dict[str, int] = {"rate_limit": 5, "capacity": 3}
"""The only classes that may be retried, with the most the schema allows.
Every other class, known or not, gets zero."""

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
    "budget_exhausted",
    "invalid_input",
    "invalid_limit",
]

# Sums round up and remainders round down, so rounding never favours the caller.
_UP = Context(prec=60, rounding=ROUND_CEILING)
_DOWN = Context(prec=60, rounding=ROUND_FLOOR)
_ZERO = Decimal(0)


class LimitInputError(ValueError):
    """A token, spend, delay, attempt or limit value is not usable."""


class LimitConfigError(LimitInputError):
    """The unusable value is a configured limit, not a caller's."""


def _count(value: object, field: str) -> int:
    """A non-negative int. A bool or a float is not a count."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise LimitInputError(f"{field} must be an integer")
    if value < 0:
        raise LimitInputError(f"{field} must not be negative")
    return int(value)


def _usd(value: object, field: str) -> Decimal:
    """A finite, non-negative amount as an exact Decimal."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise LimitInputError(f"{field} must be a number")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise LimitInputError(f"{field} must be finite")
        amount = Decimal(repr(float(value)))
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise LimitInputError(f"{field} must be finite")
        amount = value
    else:
        amount = Decimal(int(value))
    if amount < 0:
        raise LimitInputError(f"{field} must not be negative")
    return _ZERO if amount.is_zero() else amount


def _seconds(value: object, field: str) -> float:
    """A finite, non-negative delay."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LimitInputError(f"{field} must be a number")
    try:
        seconds = float(value)
    except OverflowError:
        raise LimitInputError(f"{field} must be finite") from None
    if not math.isfinite(seconds):
        raise LimitInputError(f"{field} must be finite")
    if seconds < 0:
        raise LimitInputError(f"{field} must not be negative")
    return seconds + 0.0  # -0.0 -> 0.0


def _model(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise LimitInputError("model must be a string or None")
    return value


def _policy(value: object) -> EffectivePolicy:
    if not isinstance(value, EffectivePolicy):
        raise LimitInputError("policy must be an EffectivePolicy")
    return value


def _add(left: Decimal, right: Decimal) -> Decimal:
    try:
        return _UP.add(left, right)
    except ArithmeticError:
        raise LimitInputError("spend_usd total is out of range") from None


@dataclass(frozen=True)
class UsageSnapshot:
    """Cumulative usage of one model. Validated on construction."""

    tokens: int = 0
    spend_usd: Decimal = _ZERO

    def __post_init__(self) -> None:
        object.__setattr__(self, "tokens", _count(self.tokens, "tokens"))
        object.__setattr__(self, "spend_usd", _usd(self.spend_usd, "spend_usd"))

    def plus(self, *, tokens: object = 0, spend_usd: object = 0) -> UsageSnapshot:
        """This usage plus one more amount. Raises LimitInputError."""
        return UsageSnapshot(
            tokens=self.tokens + _count(tokens, "tokens"),
            spend_usd=_add(self.spend_usd, _usd(spend_usd, "spend_usd")),
        )


@dataclass(frozen=True)
class ResolvedLimits:
    """One model's limits after the exact-id override and the default fallback.
    ``None`` means not limited."""

    model: str | None
    token_limit: int | None
    spend_limit_usd: Decimal | None
    retry_after_cap_seconds: float


@dataclass(frozen=True)
class LimitDecision:
    """Whether a model may be dispatched. Only ``allowed`` grants anything."""

    allowed: bool
    reason: LimitReason
    detail: str
    model: str | None = None
    token_limit: int | None = None
    tokens_used: int | None = None
    tokens_remaining: int | None = None
    spend_limit_usd: Decimal | None = None
    spend_used_usd: Decimal | None = None
    spend_remaining_usd: Decimal | None = None


@dataclass(frozen=True)
class RetryDecision:
    """Whether one more same-model retry may run. ``retry_after_seconds`` is the
    capped provider delay, set only on an allowed retry that named one."""

    allowed: bool
    reason: RetryReason
    detail: str
    code: str | None = None
    budget: int = 0
    attempts_used: int | None = None
    remaining: int = 0
    retry_after_seconds: float | None = None


def _configured(policy: EffectivePolicy, model: str | None, field: str) -> object:
    override = policy.models.get(model) if model is not None else None
    for limits in (override, policy.default_limits):
        value = getattr(limits, field, None) if limits is not None else None
        if value is not None:
            return value
    return None


def _retry_after_cap(policy: EffectivePolicy, model: str | None) -> float:
    try:
        cap = _seconds(policy.retry_after_cap(model), "retry_after_cap_seconds")
    except LimitInputError as exc:
        raise LimitConfigError(f"configured {exc}") from None
    return min(cap, MAX_RETRY_AFTER_CAP_SECONDS)


def resolve_limits(policy: EffectivePolicy, model: str | None) -> ResolvedLimits:
    """The limits that apply to ``model``. Raises LimitInputError on a policy
    or model of the wrong type and on a configured limit that is not usable."""
    policy = _policy(policy)
    model = _model(model)
    try:
        token_limit = _configured(policy, model, "token_limit")
        if token_limit is not None and _count(token_limit, "token_limit") == 0:
            raise LimitInputError("token_limit must be positive")
        spend_limit = _configured(policy, model, "spend_limit_usd")
        if spend_limit is not None:
            spend_limit = _usd(spend_limit, "spend_limit_usd")
    except LimitInputError as exc:
        raise LimitConfigError(f"configured {exc}") from None
    return ResolvedLimits(
        model=model,
        token_limit=token_limit,
        spend_limit_usd=spend_limit,
        retry_after_cap_seconds=_retry_after_cap(policy, model),
    )


def enforce_model_limits(
    policy: EffectivePolicy,
    model: str | None,
    usage: UsageSnapshot,
    *,
    additional_tokens: int = 0,
    additional_spend_usd: int | float | Decimal = 0,
) -> LimitDecision:
    """May ``model`` be dispatched, given its cumulative ``usage``?

    Refused when usage has reached a limit, or when usage plus the requested
    ``additional_*`` amounts would pass one. Never raises on a bad value.
    """
    shown = model if isinstance(model, str) else None
    try:
        limits = resolve_limits(policy, model)
    except LimitConfigError as exc:
        return LimitDecision(False, "invalid_limit", str(exc), model=shown)
    except LimitInputError as exc:
        return LimitDecision(False, "invalid_input", str(exc), model=shown)
    try:
        if not isinstance(usage, UsageSnapshot):
            raise LimitInputError("usage must be a UsageSnapshot")
        # Rebuilt, so a snapshot mutated behind the frozen dataclass is rechecked.
        used = UsageSnapshot(tokens=usage.tokens, spend_usd=usage.spend_usd)
        wanted = used.plus(tokens=additional_tokens, spend_usd=additional_spend_usd)
    except LimitInputError as exc:
        return LimitDecision(False, "invalid_input", str(exc), model=shown)

    tokens_remaining = (
        None if limits.token_limit is None else max(limits.token_limit - used.tokens, 0)
    )
    spend_remaining = (
        None
        if limits.spend_limit_usd is None
        else max(_DOWN.subtract(limits.spend_limit_usd, used.spend_usd), _ZERO)
    )

    def decision(allowed: bool, reason: LimitReason, detail: str) -> LimitDecision:
        return LimitDecision(
            allowed,
            reason,
            detail,
            model=limits.model,
            token_limit=limits.token_limit,
            tokens_used=used.tokens,
            tokens_remaining=tokens_remaining,
            spend_limit_usd=limits.spend_limit_usd,
            spend_used_usd=used.spend_usd,
            spend_remaining_usd=spend_remaining,
        )

    if limits.token_limit is not None:
        if used.tokens >= limits.token_limit:
            return decision(False, "token_limit_reached", "token_limit is used up")
        if wanted.tokens > limits.token_limit:
            return decision(False, "token_limit_reached", "request would pass token_limit")
    if limits.spend_limit_usd is not None:
        if used.spend_usd >= limits.spend_limit_usd:
            return decision(False, "spend_limit_reached", "spend_limit_usd is used up")
        if wanted.spend_usd > limits.spend_limit_usd:
            return decision(False, "spend_limit_reached", "request would pass spend_limit_usd")
    return decision(True, "within_limits", "within token_limit and spend_limit_usd")


def cap_retry_after(policy: EffectivePolicy, model: str | None, delay: int | float) -> float:
    """``delay`` bounded by the model's ``retry_after_cap_seconds`` and by
    ``MAX_RETRY_AFTER_CAP_SECONDS``. Raises LimitInputError on a delay or a
    configured cap that is not a finite, non-negative number."""
    policy = _policy(policy)
    model = _model(model)
    seconds = _seconds(delay, "retry_after")
    return min(seconds, _retry_after_cap(policy, model))


def enforce_retry_budget(
    policy: EffectivePolicy,
    model: str | None,
    code: str,
    attempts_used: int,
    *,
    retry_after: int | float | None = None,
    max_retries: int | None = None,
) -> RetryDecision:
    """May the same model be retried once more after a ``code`` failure?

    ``attempts_used`` is the number of same-model retries already made for this
    failure class. ``retry_after`` is the delay the provider named, or None when
    it named none (the class's backoff budget then applies). ``max_retries`` is
    a caller ceiling: it can lower the budget, never raise it.

    Only ``rate_limit`` and ``capacity`` can have a budget above zero. Never
    raises on a bad value.
    """
    shown = code if isinstance(code, str) else None

    def refuse(reason: RetryReason, detail: str, budget: int = 0, used: int | None = None):
        return RetryDecision(False, reason, detail, code=shown, budget=budget, attempts_used=used)

    if not isinstance(code, str):
        return refuse("invalid_input", "code must be a string")
    ceiling = MAX_RETRIES_BY_CLASS.get(code)
    if code in NON_RETRYABLE_CLASSES or ceiling is None:
        return refuse("non_retryable_class", "this failure class is never retried")
    try:
        policy = _policy(policy)
        model = _model(model)
        used = _count(attempts_used, "attempts_used")
        if max_retries is not None:
            ceiling = min(ceiling, _count(max_retries, "max_retries"))
        delay = None if retry_after is None else _seconds(retry_after, "retry_after")
    except LimitInputError as exc:
        return refuse("invalid_input", str(exc))
    try:
        configured = _count(
            policy.retry_budget(model, code, retry_after=delay is not None), "retry budget"
        )
        cap = _retry_after_cap(policy, model)
    except (LimitInputError, LookupError, AttributeError, TypeError):
        return refuse("invalid_limit", "configured retry limits are not usable", used=used)

    budget = min(configured, ceiling)
    if used >= budget:
        return refuse("budget_exhausted", "retry budget is used up", budget=budget, used=used)
    return RetryDecision(
        True,
        "retry_allowed",
        "retry budget remains",
        code=code,
        budget=budget,
        attempts_used=used,
        remaining=budget - used,
        retry_after_seconds=None if delay is None else min(delay, cap),
    )


class UsageTracker:
    """Cumulative usage per exact model id (``None``: the harness default).

    In memory only. A rejected :meth:`record` changes nothing.
    """

    def __init__(self) -> None:
        self._usage: dict[str | None, UsageSnapshot] = {}
        self._lock = threading.Lock()

    def snapshot(self, model: str | None) -> UsageSnapshot:
        model = _model(model)
        with self._lock:
            return self._usage.get(model, UsageSnapshot())

    def record(
        self,
        model: str | None,
        *,
        tokens: int = 0,
        spend_usd: int | float | Decimal = 0,
    ) -> UsageSnapshot:
        """Add one dispatch's usage; returns the new total. Raises
        LimitInputError, leaving the total as it was."""
        model = _model(model)
        with self._lock:
            total = self._usage.get(model, UsageSnapshot()).plus(tokens=tokens, spend_usd=spend_usd)
            self._usage[model] = total
            return total

    def check(
        self,
        policy: EffectivePolicy,
        model: str | None,
        *,
        additional_tokens: int = 0,
        additional_spend_usd: int | float | Decimal = 0,
    ) -> LimitDecision:
        """:func:`enforce_model_limits` against the recorded total."""
        try:
            usage = self.snapshot(model)
        except LimitInputError as exc:
            return LimitDecision(False, "invalid_input", str(exc))
        return enforce_model_limits(
            policy,
            model,
            usage,
            additional_tokens=additional_tokens,
            additional_spend_usd=additional_spend_usd,
        )


__all__ = [
    "MAX_RETRIES_BY_CLASS",
    "NON_RETRYABLE_CLASSES",
    "LimitConfigError",
    "LimitDecision",
    "LimitInputError",
    "LimitReason",
    "ResolvedLimits",
    "RetryDecision",
    "RetryReason",
    "UsageSnapshot",
    "UsageTracker",
    "cap_retry_after",
    "enforce_model_limits",
    "enforce_retry_budget",
    "resolve_limits",
]

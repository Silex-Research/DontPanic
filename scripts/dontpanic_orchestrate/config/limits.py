"""Enforce the per-model limits of ``executor_policy`` (AFW-013).

This module turns configured limits into decisions dispatch can act on:

* :func:`enforce_model_limits` checks cumulative usage against ``token_limit``
  and ``spend_limit_usd``;
* :func:`enforce_retry_budget` decides whether one more same-model retry is
  allowed for a failure class, and for how long to wait;
* :func:`cap_retry_after` bounds a provider-named delay;
* :class:`UsageTracker` keeps the cumulative usage per model.

Everything is pure and offline: no clock, no I/O, no config read.

Two sources of limits. Every helper takes either one as its ``policy``:

* an :class:`~dontpanic_orchestrate.effective_policy.EffectivePolicy`. Its v0
  ``ModelLimits`` (``config/executor_policy.py``) is a coercing Pydantic model
  that stores ``spend_limit_usd`` as a float, so a limit written with more than
  a float's precision is already rounded when it gets here, and ``True`` or
  ``"5"`` may already have been coerced to a number;
* a :class:`ResolvedLimits`, which holds ``spend_limit_usd`` as an exact
  :class:`~decimal.Decimal`. :func:`parse_model_limits` and
  :func:`resolve_limits_from_raw` build one from raw config without coercion:
  a bool, a string, a float where an int belongs, NaN, an infinity, a negative,
  a value above the schema maximum and an unknown key are all refused. Use
  these when the limit must be enforced exactly as written.

One resolution rule, applied here and to every field (``token_limit``,
``spend_limit_usd``, ``retry_after_cap_seconds`` and each retry budget):
``models[<exact id>]`` first, field by field, then ``default_limits``. A model
of ``None`` is the harness default and reads ``default_limits`` only. A blank
model id is refused, so ``""`` can never stand in for ``None``. The resolution
methods of ``EffectivePolicy`` are not used.

Fail closed. A decision helper never raises on a bad value: it returns a
refusal (``invalid_input`` for a caller value, ``invalid_limit`` for a policy
or a configured value). The constructors, the resolvers and
:func:`cap_retry_after`, which have no refusal to return, raise
:class:`LimitInputError` (:class:`LimitConfigError` for a policy or a
configured value). A bool is never a number here, and NaN, infinities and
negatives are never valid. A configured value is checked as written, before any
arithmetic or clamping.

Spend is exact. Amounts are held as :class:`~decimal.Decimal` (a float is read
at its shortest repr, so ``0.1`` is one tenth), sums round up and comparisons
do not round, so float drift cannot keep a total under ``spend_limit_usd``.
A non-zero amount must lie between ``1e-100`` and ``1e101``, which keeps every
sum and difference inside the arithmetic context.

A limit is reached at equality: usage equal to the limit allows no further
dispatch, and usage plus a requested amount may equal the limit but not pass it.

Messages name fields only, never a value or a model id.
"""

from __future__ import annotations

import math
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Context, Decimal
from typing import Literal

from dontpanic_orchestrate.config.executor_policy import (
    MAX_RETRY_AFTER_CAP_SECONDS,
    ModelLimits,
    RetryBudget,
)
from dontpanic_orchestrate.effective_policy import EffectivePolicy
from dontpanic_orchestrate.failure_classes import CLASS_POLICY

NON_RETRYABLE_CLASSES: frozenset[str] = frozenset(
    {"spend_cap", "daily_quota", "credits_depleted", "auth_failure", "auth_preflight_refused"}
)
"""Billing and auth classes: zero retries, whatever config or the caller says."""

MAX_RETRIES_BY_CLASS: dict[str, int] = {"rate_limit": 5, "capacity": 3}
"""The only classes that may be retried, with the most the schema allows.
Every other class, known or not, gets zero."""

MAX_USD_EXPONENT = 100
"""A non-zero amount's leading digit sits between ``1e-100`` and ``1e100``."""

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

_LIMIT_FIELDS = frozenset({"token_limit", "spend_limit_usd", "retry", "retry_after_cap_seconds"})
_RETRY_FIELDS = NON_RETRYABLE_CLASSES | frozenset(MAX_RETRIES_BY_CLASS)
_RAW_CONFIG_FIELDS = frozenset({"default_limits", "models"})


class LimitInputError(ValueError):
    """A token, spend, delay, attempt or limit value is not usable."""


class LimitConfigError(LimitInputError):
    """The unusable value is a policy or a configured limit, not a caller's."""


def _count(value: object, field: str) -> int:
    """A non-negative int. A bool or a float is not a count."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise LimitInputError(f"{field} must be an integer")
    if value < 0:
        raise LimitInputError(f"{field} must not be negative")
    return int(value)


def _usd(value: object, field: str) -> Decimal:
    """A finite, non-negative, in-range amount as an exact Decimal."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        raise LimitInputError(f"{field} must be a number")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise LimitInputError(f"{field} must be finite")
        amount = Decimal(repr(float(value)))
    elif isinstance(value, Decimal):
        if not value.is_finite():
            raise LimitInputError(f"{field} must be finite")
        amount = Decimal(value)
    else:
        if value < 0:
            raise LimitInputError(f"{field} must not be negative")
        if value >= 10 ** (MAX_USD_EXPONENT + 1):
            raise LimitInputError(f"{field} is out of range")
        amount = Decimal(int(value))
    # No arithmetic and no ordering comparison before the range is known.
    if amount.is_zero():
        return _ZERO
    if amount.is_signed():
        raise LimitInputError(f"{field} must not be negative")
    if not -MAX_USD_EXPONENT <= amount.adjusted() <= MAX_USD_EXPONENT:
        raise LimitInputError(f"{field} is out of range")
    return amount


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
    """``None`` (the harness default) or a non-blank exact model id."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise LimitInputError("model must be a string or None")
    if not value.strip():
        raise LimitInputError("model must not be blank")
    return value


def _configured(check, value: object, field: str):
    """``check`` on a configured value: a failure is a LimitConfigError."""
    try:
        return check(value, field)
    except LimitInputError as exc:
        raise LimitConfigError(f"configured {exc}") from None


@contextmanager
def _config_guard() -> Iterator[None]:
    """Reading a policy or raw config: anything unexpected is a config error."""
    try:
        yield
    except LimitInputError:
        raise
    except Exception:
        # ``from None``: the original error may carry a configured value.
        raise LimitConfigError("configured limits are not usable") from None


def _add(left: Decimal, right: Decimal) -> Decimal:
    try:
        return _UP.add(left, right)
    except ArithmeticError:
        raise LimitInputError("spend_usd total is out of range") from None


@dataclass(frozen=True)
class UsageSnapshot:
    """Cumulative usage of one model. Validated on construction.

    A detached value: changing one never changes a :class:`UsageTracker`.
    """

    tokens: int = 0
    spend_usd: Decimal = _ZERO

    def __post_init__(self) -> None:
        object.__setattr__(self, "tokens", _count(self.tokens, "tokens"))
        object.__setattr__(self, "spend_usd", _usd(self.spend_usd, "spend_usd"))

    def plus(self, *, tokens: object = 0, spend_usd: object = 0) -> UsageSnapshot:
        """This usage plus one more amount. Raises LimitInputError."""
        return UsageSnapshot(
            tokens=_count(self.tokens, "tokens") + _count(tokens, "tokens"),
            spend_usd=_add(_usd(self.spend_usd, "spend_usd"), _usd(spend_usd, "spend_usd")),
        )


@dataclass(frozen=True)
class _Layer:
    """One checked set of limits; ``None`` and a missing budget mean not set."""

    token_limit: int | None
    spend_limit_usd: Decimal | None
    retry_after_cap_seconds: float | None
    retry: dict[str, int]


def _layer(
    token_limit: object,
    spend_limit_usd: object,
    retry_after_cap_seconds: object,
    retry: Mapping[str, object],
    *,
    strict: bool,
) -> _Layer:
    """Check every value as written, then clamp (or, when ``strict``, refuse)
    one above the schema maximum."""
    tokens = None
    if token_limit is not None:
        tokens = _configured(_count, token_limit, "token_limit")
        if tokens == 0:
            raise LimitConfigError("configured token_limit must be positive")
    spend = None
    if spend_limit_usd is not None:
        spend = _configured(_usd, spend_limit_usd, "spend_limit_usd")
    cap = None
    if retry_after_cap_seconds is not None:
        cap = _configured(_seconds, retry_after_cap_seconds, "retry_after_cap_seconds")
        if cap > MAX_RETRY_AFTER_CAP_SECONDS:
            if strict:
                raise LimitConfigError("configured retry_after_cap_seconds is above the maximum")
            cap = MAX_RETRY_AFTER_CAP_SECONDS
    budgets: dict[str, int] = {}
    for code, value in retry.items():
        if value is None:
            continue
        budget = _configured(_count, value, "retry budget")
        most = MAX_RETRIES_BY_CLASS.get(code, 0)
        if budget > most:
            if strict:
                raise LimitConfigError("configured retry budget is above the maximum")
            budget = most
        if code in MAX_RETRIES_BY_CLASS:
            budgets[code] = budget
    return _Layer(tokens, spend, cap, budgets)


def _retry_items(value: object) -> dict[str, object]:
    """The ``retry`` of a ResolvedLimits as a dict: retryable classes only."""
    if isinstance(value, Mapping):
        pairs = list(value.items())
    elif isinstance(value, tuple):
        pairs = list(value)
    else:
        raise LimitConfigError("configured retry must be a mapping")
    items: dict[str, object] = {}
    for pair in pairs:
        if not isinstance(pair, tuple) or len(pair) != 2:
            raise LimitConfigError("configured retry must be a mapping")
        code, budget = pair
        if not isinstance(code, str) or code not in MAX_RETRIES_BY_CLASS or code in items:
            raise LimitConfigError("configured retry names a class that is never retried")
        if budget is None:
            raise LimitConfigError("configured retry budget must be an integer")
        items[code] = budget
    return items


@dataclass(frozen=True)
class ResolvedLimits:
    """One model's limits after the exact-id override and the default fallback.

    Exact and strict: ``spend_limit_usd`` is a Decimal and nothing is coerced.
    ``None`` means not limited. ``retry`` holds the configured budgets of the
    retryable classes as sorted ``(class, budget)`` pairs (pass a mapping); a
    class not in it has its default budget. Validated on construction; raises
    LimitConfigError. Usable wherever a policy is, for its own ``model`` only.
    """

    model: str | None = None
    token_limit: int | None = None
    spend_limit_usd: Decimal | None = None
    retry_after_cap_seconds: float = MAX_RETRY_AFTER_CAP_SECONDS
    retry: tuple[tuple[str, int], ...] = ()

    def __post_init__(self) -> None:
        with _config_guard():
            try:
                _model(self.model)
            except LimitInputError as exc:
                raise LimitConfigError(f"resolved {exc}") from None
            if self.retry_after_cap_seconds is None:
                raise LimitConfigError("configured retry_after_cap_seconds must be a number")
            layer = _layer(
                self.token_limit,
                self.spend_limit_usd,
                self.retry_after_cap_seconds,
                _retry_items(self.retry),
                strict=False,
            )
        object.__setattr__(self, "token_limit", layer.token_limit)
        object.__setattr__(self, "spend_limit_usd", layer.spend_limit_usd)
        object.__setattr__(self, "retry_after_cap_seconds", layer.retry_after_cap_seconds)
        object.__setattr__(self, "retry", tuple(sorted(layer.retry.items())))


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


def _merge(model: str | None, layers: list[_Layer]) -> ResolvedLimits:
    """Field by field: the first layer that sets a field wins."""

    def first(field: str):
        for layer in layers:
            value = getattr(layer, field)
            if value is not None:
                return value
        return None

    retry: dict[str, int] = {}
    for layer in reversed(layers):
        retry.update(layer.retry)
    cap = first("retry_after_cap_seconds")
    return ResolvedLimits(
        model=model,
        token_limit=first("token_limit"),
        spend_limit_usd=first("spend_limit_usd"),
        retry_after_cap_seconds=MAX_RETRY_AFTER_CAP_SECONDS if cap is None else cap,
        retry=tuple(sorted(retry.items())),
    )


def _model_limits_layer(value: object, field: str) -> _Layer:
    """A v0 ``ModelLimits`` checked whole. Its fields are read directly: no
    Pydantic validation is assumed and no policy method is called. Budgets of
    the classes that are never retried are not read at all."""
    if not isinstance(value, ModelLimits):
        raise LimitConfigError(f"{field} must be a ModelLimits")
    retry = value.retry
    if retry is not None and not isinstance(retry, RetryBudget):
        raise LimitConfigError(f"{field}.retry must be a RetryBudget")
    budgets = {} if retry is None else {code: getattr(retry, code) for code in MAX_RETRIES_BY_CLASS}
    return _layer(
        value.token_limit,
        value.spend_limit_usd,
        value.retry_after_cap_seconds,
        budgets,
        strict=False,
    )


def _resolve(policy: object, model: str | None) -> ResolvedLimits:
    """The limits for an already checked ``model``."""
    with _config_guard():
        if isinstance(policy, ResolvedLimits):
            # Rebuilt, so limits mutated behind the frozen dataclass are rechecked.
            limits = ResolvedLimits(
                model=policy.model,
                token_limit=policy.token_limit,
                spend_limit_usd=policy.spend_limit_usd,
                retry_after_cap_seconds=policy.retry_after_cap_seconds,
                retry=policy.retry,
            )
            if limits.model != model:
                raise LimitInputError("model is not the one these limits were resolved for")
            return limits
        if not isinstance(policy, EffectivePolicy):
            raise LimitConfigError("policy must be an EffectivePolicy or a ResolvedLimits")
        layers = [_model_limits_layer(policy.default_limits, "default_limits")]
        models = policy.models
        if not isinstance(models, Mapping):
            raise LimitConfigError("models must be a mapping")
        # ``None`` never reads ``models``: no key, ``""`` included, stands for it.
        if model is not None and model in models:
            layers.insert(0, _model_limits_layer(models[model], "models.<id>"))
        return _merge(model, layers)


def resolve_limits(policy: EffectivePolicy | ResolvedLimits, model: str | None) -> ResolvedLimits:
    """The limits that apply to ``model``.

    Raises LimitInputError on a model that is blank, of the wrong type or not
    the one a ResolvedLimits was built for, and LimitConfigError on a policy
    that is malformed or holds a limit that is not usable.
    """
    return _resolve(policy, _model(model))


def _fields(raw: object, allowed: frozenset[str], field: str) -> dict[str, object]:
    if not isinstance(raw, Mapping):
        raise LimitConfigError(f"{field} must be a mapping")
    fields: dict[str, object] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or key not in allowed:
            raise LimitConfigError(f"{field} has an unknown field")
        fields[key] = value
    return fields


def _raw_layer(raw: object, field: str) -> _Layer:
    fields = _fields(raw, _LIMIT_FIELDS, field)
    retry = fields.get("retry")
    return _layer(
        fields.get("token_limit"),
        fields.get("spend_limit_usd"),
        fields.get("retry_after_cap_seconds"),
        {} if retry is None else _fields(retry, _RETRY_FIELDS, f"{field}.retry"),
        strict=True,
    )


def parse_model_limits(raw: Mapping[str, object], *, model: str | None = None) -> ResolvedLimits:
    """Strict, non-coercing limits for ``model`` from one raw limits mapping.

    ``raw`` has the keys of ``ModelLimits``: ``token_limit`` (an int above 0),
    ``spend_limit_usd`` (an int, a Decimal kept exactly, or a float read at its
    shortest repr), ``retry_after_cap_seconds`` (an int or float up to the
    maximum) and ``retry`` (class -> int within the schema maximum, so 0 for a
    class that is never retried). ``None`` means not set. Nothing is coerced:
    a bool, a string, a float for an int, NaN, an infinity, a negative, a value
    above its maximum and an unknown key raise LimitConfigError.
    """
    model = _model(model)
    with _config_guard():
        return _merge(model, [_raw_layer(raw, "limits")])


def resolve_limits_from_raw(raw_config: Mapping[str, object], model: str | None) -> ResolvedLimits:
    """Strict, non-coercing limits for ``model`` from a raw limits config.

    ``raw_config`` may hold ``default_limits`` (one limits mapping) and
    ``models`` (exact model id -> limits mapping), each read as
    :func:`parse_model_limits` reads one. Every entry is checked, not only the
    one that applies; any other key is refused. Resolution is the module's one
    rule. Raises LimitInputError for the model, LimitConfigError for the config.
    """
    model = _model(model)
    with _config_guard():
        fields = _fields(raw_config, _RAW_CONFIG_FIELDS, "limits config")
        default = fields.get("default_limits")
        layers = [_raw_layer({} if default is None else default, "default_limits")]
        models = fields.get("models")
        if models is not None:
            if not isinstance(models, Mapping):
                raise LimitConfigError("models must be a mapping")
            for key, value in models.items():
                if not isinstance(key, str) or not key.strip():
                    raise LimitConfigError("models has a model id that is not usable")
                layer = _raw_layer(value, "models.<id>")
                if model is not None and key == model:
                    layers.insert(0, layer)
        return _merge(model, layers)


def _decide(limits: ResolvedLimits, used: UsageSnapshot, wanted: UsageSnapshot) -> LimitDecision:
    tokens_remaining = (
        None if limits.token_limit is None else max(limits.token_limit - used.tokens, 0)
    )
    spend_remaining = None
    if limits.spend_limit_usd is not None:
        spend_remaining = _DOWN.subtract(limits.spend_limit_usd, used.spend_usd)
        if spend_remaining.is_signed() or spend_remaining.is_zero():
            spend_remaining = _ZERO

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


def enforce_model_limits(
    policy: EffectivePolicy | ResolvedLimits,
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
    try:
        return _decide(limits, used, wanted)
    except ArithmeticError:
        # Unreachable while amounts are range-checked; kept so no Decimal
        # signal can ever leave a decision.
        return LimitDecision(False, "invalid_limit", "limits are out of range", model=shown)


def cap_retry_after(
    policy: EffectivePolicy | ResolvedLimits, model: str | None, delay: int | float
) -> float:
    """``delay`` bounded by the model's ``retry_after_cap_seconds`` and by
    ``MAX_RETRY_AFTER_CAP_SECONDS``. Raises LimitInputError on a model or a
    delay that is not usable, LimitConfigError on a policy that is not."""
    model = _model(model)
    seconds = _seconds(delay, "retry_after")
    return min(seconds, _resolve(policy, model).retry_after_cap_seconds)


def enforce_retry_budget(
    policy: EffectivePolicy | ResolvedLimits,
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
    it named none (the class's backoff budget then applies, and config may only
    lower it). ``max_retries`` is a caller ceiling: it can lower the budget,
    never raise it.

    Only ``rate_limit`` and ``capacity`` can have a budget above zero; for any
    other class the answer is no before config is looked at. Never raises on a
    bad value.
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
        model = _model(model)
        used = _count(attempts_used, "attempts_used")
        if max_retries is not None:
            ceiling = min(ceiling, _count(max_retries, "max_retries"))
        delay = None if retry_after is None else _seconds(retry_after, "retry_after")
    except LimitInputError as exc:
        return refuse("invalid_input", str(exc))
    try:
        limits = _resolve(policy, model)
        # The configured budget was checked as written by ``_resolve``; only
        # now is it compared with the class's own budgets.
        rule = CLASS_POLICY[code]
        default = _count(rule.retries, "retry budget")
        # The class's ceiling when the provider named no delay; None: it has none.
        backoff = rule.backoff_retries
        if backoff is not None:
            backoff = _count(backoff, "retry budget")
    except LimitConfigError as exc:
        return refuse("invalid_limit", str(exc), used=used)
    except LimitInputError as exc:
        return refuse("invalid_input", str(exc), used=used)
    except LookupError:
        return refuse("invalid_limit", "configured retry limits are not usable", used=used)

    configured = dict(limits.retry).get(code)
    if delay is None and backoff is not None:
        budget = backoff if configured is None else min(configured, backoff)
    else:
        budget = default if configured is None else configured
    budget = min(budget, ceiling)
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
        retry_after_seconds=None if delay is None else min(delay, limits.retry_after_cap_seconds),
    )


class UsageTracker:
    """Cumulative usage per exact model id (``None``: the harness default).

    In memory only. A rejected :meth:`record` changes nothing. The totals are
    kept as plain values; every snapshot handed out is a fresh copy, so nothing
    done to one can change a total.
    """

    def __init__(self) -> None:
        self._totals: dict[str | None, tuple[int, Decimal]] = {}
        self._lock = threading.Lock()

    def _total(self, model: str | None) -> UsageSnapshot:
        tokens, spend_usd = self._totals.get(model, (0, _ZERO))
        return UsageSnapshot(tokens=tokens, spend_usd=spend_usd)

    def snapshot(self, model: str | None) -> UsageSnapshot:
        """The total for ``model``, as a detached copy. Raises LimitInputError."""
        model = _model(model)
        with self._lock:
            return self._total(model)

    def record(
        self,
        model: str | None,
        *,
        tokens: int = 0,
        spend_usd: int | float | Decimal = 0,
    ) -> UsageSnapshot:
        """Add one dispatch's usage; returns the new total as a detached copy.
        Raises LimitInputError, leaving the total as it was."""
        model = _model(model)
        with self._lock:
            total = self._total(model).plus(tokens=tokens, spend_usd=spend_usd)
            self._totals[model] = (total.tokens, total.spend_usd)
            return total

    def check(
        self,
        policy: EffectivePolicy | ResolvedLimits,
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
    "MAX_USD_EXPONENT",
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
    "parse_model_limits",
    "resolve_limits",
    "resolve_limits_from_raw",
]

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
  ``"5"`` may already have been coerced to a number. Every declared field of
  each ``ModelLimits`` and ``RetryBudget`` that is consulted is read from the
  instance itself and checked, the budgets of the never-retried classes
  included: those must be ``None`` or the int ``0``;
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

Exact types only. A number is an ``int``, a ``float`` or a ``Decimal`` itself,
and a model id, a failure class and a config key are a ``str`` itself: an
instance of a subclass is refused before anything is asked of it, so no
overridden ``__int__``, ``__eq__`` or ``__hash__`` ever runs. The same holds for
``ResolvedLimits``, ``UsageSnapshot``, ``ModelLimits`` and ``RetryBudget``.

Plain dicts only. Every mapping handed in (``policy.models``, a raw limits
mapping, a raw config, its ``models``, a ``retry``) is first copied, pair by
pair, into a new plain ``dict``: every key must be a ``str`` itself and no key
may come twice. Every lookup is made on that copy, never on the mapping
supplied, so a mapping with its own idea of equality (a case-insensitive one,
say) cannot make one model id stand for another. Whatever a supplied object
raises while it is read, a :class:`LimitInputError` included, becomes one
:class:`LimitConfigError` with a fixed message.

Spend is exact. Amounts are held as :class:`~decimal.Decimal` (a float is read
at its shortest repr, so ``0.1`` is one tenth). A non-zero amount has every
digit between the ``1e-100`` and the ``1e100`` place: it is below ``1e101`` and
its exponent is at least ``-100``. A sum or a difference of two such amounts
has at most 202 digits, so the 250-digit arithmetic here never rounds, and no
comparison rounds either. A total that reaches ``1e101`` is refused.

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
from decimal import Context, Decimal, Inexact, InvalidOperation, Overflow, Rounded
from typing import Literal

from pydantic import BaseModel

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
"""Every digit of a non-zero amount sits between the ``1e-100`` and the
``1e100`` place: ``adjusted() <= 100`` and an exponent of at least ``-100``."""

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

# Two accepted amounts span at most 202 digits, so nothing here ever rounds.
# Should that reasoning ever be wrong, rounding traps instead of passing.
_EXACT = Context(prec=250, traps=[Inexact, Rounded, InvalidOperation, Overflow])
_ZERO = Decimal(0)

_LIMIT_FIELDS = frozenset({"token_limit", "spend_limit_usd", "retry", "retry_after_cap_seconds"})
_RETRY_FIELDS = NON_RETRYABLE_CLASSES | frozenset(MAX_RETRIES_BY_CLASS)
_RAW_CONFIG_FIELDS = frozenset({"default_limits", "models"})


class LimitInputError(ValueError):
    """A token, spend, delay, attempt or limit value is not usable."""


class LimitConfigError(LimitInputError):
    """The unusable value is a policy or a configured limit, not a caller's."""


def _count(value: object, field: str) -> int:
    """A non-negative int. A bool, a float or an int subclass is not a count."""
    if type(value) is not int:
        raise LimitInputError(f"{field} must be an integer")
    if value < 0:
        raise LimitInputError(f"{field} must not be negative")
    return value


def _usd(value: object, field: str) -> Decimal:
    """A finite, non-negative, in-range amount as an exact Decimal. Only an
    int, a float or a Decimal itself: a subclass of one is not a number here."""
    kind = type(value)
    if kind is float:
        if not math.isfinite(value):
            raise LimitInputError(f"{field} must be finite")
        amount = Decimal(repr(value))
    elif kind is Decimal:
        if not value.is_finite():
            raise LimitInputError(f"{field} must be finite")
        amount = value
    elif kind is int:
        if value < 0:
            raise LimitInputError(f"{field} must not be negative")
        if value >= 10 ** (MAX_USD_EXPONENT + 1):
            raise LimitInputError(f"{field} is out of range")
        amount = Decimal(value)
    else:
        raise LimitInputError(f"{field} must be a number")
    # No arithmetic and no ordering comparison before the range is known.
    if amount.is_zero():
        return _ZERO
    if amount.is_signed():
        raise LimitInputError(f"{field} must not be negative")
    if amount.adjusted() > MAX_USD_EXPONENT or amount.as_tuple().exponent < -MAX_USD_EXPONENT:
        raise LimitInputError(f"{field} is out of range")
    return amount


def _seconds(value: object, field: str) -> float:
    """A finite, non-negative delay: an int or a float itself."""
    if type(value) is not int and type(value) is not float:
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
    """``None`` (the harness default) or a non-blank exact model id. A str
    subclass is refused untouched: it is never hashed, compared or stripped."""
    if value is None:
        return None
    if type(value) is not str:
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


_UNUSABLE = "configured limits are not usable"


def _foreign(read):
    """The result of ``read``, which runs code of a supplied object (an
    ``items()``, an attribute read, an ``isinstance``). Whatever it raises, a
    LimitInputError or a LimitConfigError of its own included, is replaced by
    one LimitConfigError with a fixed message: the object's own error could
    carry a configured value, or pass for a caller's mistake."""
    try:
        return read()
    except Exception:
        raise LimitConfigError(_UNUSABLE) from None


def _plain(raw: object, field: str, bad_key: str) -> dict[str, object]:
    """A new plain dict with the pairs of the mapping ``raw``.

    Every key is a ``str`` itself (``bad_key`` is the message otherwise) and
    none comes twice. Lookups belong on the result, never on ``raw``: its own
    ``__contains__``, ``__getitem__`` and ``get`` are never called.
    """
    if type(raw) is dict:
        # Stored pairs, read without hashing or comparing any key.
        pairs = list(dict.items(raw))
    else:
        if not _foreign(lambda: isinstance(raw, Mapping)):
            raise LimitConfigError(f"{field} must be a mapping")
        pairs = _foreign(lambda: list(raw.items()))
    plain: dict[str, object] = {}
    for pair in pairs:
        if type(pair) is not tuple or len(pair) != 2:
            raise LimitConfigError(f"{field} must be a mapping")
        key, value = pair
        if type(key) is not str:
            raise LimitConfigError(bad_key)
        if key in plain:
            raise LimitConfigError(f"{field} has a duplicate key")
        plain[key] = value
    return plain


@contextmanager
def _config_guard() -> Iterator[None]:
    """Reading a policy or raw config: anything unexpected is a config error.
    A LimitInputError passes: inside the guard only this module raises one,
    since every read of a supplied object goes through :func:`_foreign`."""
    try:
        yield
    except LimitInputError:
        raise
    except Exception:
        # ``from None``: the original error may carry a configured value.
        raise LimitConfigError(_UNUSABLE) from None


def _add(left: Decimal, right: Decimal) -> Decimal:
    """The exact sum of two checked amounts; refused once it reaches 1e101."""
    try:
        total = _EXACT.add(left, right)
    except ArithmeticError:
        raise LimitInputError("spend_usd total is out of range") from None
    if total.adjusted() > MAX_USD_EXPONENT:
        raise LimitInputError("spend_usd total is out of range")
    return total


def _usage(usage: object) -> tuple[int, Decimal]:
    """The checked totals of a UsageSnapshot itself, read from its two tuple
    elements. Nothing is looked up on the instance or its class, so a subclass
    is refused and one made without the constructor (``tuple.__new__``) is
    checked like any other."""
    if type(usage) is not UsageSnapshot:
        raise LimitInputError("usage must be a UsageSnapshot")
    if tuple.__len__(usage) != 2:
        raise LimitInputError("usage is not a usable UsageSnapshot")
    return (
        _count(tuple.__getitem__(usage, 0), "tokens"),
        _usd(tuple.__getitem__(usage, 1), "spend_usd"),
    )


class UsageSnapshot(tuple):
    """Cumulative usage of one model. Validated on construction; raises
    LimitInputError.

    A detached value: nothing done to one can change a :class:`UsageTracker`.

    Immutable: the two checked values are the elements of a tuple, and there is
    no instance ``__dict__``, so neither ``vars()`` nor ``object.__setattr__``
    can change or remove one. A subclass is not accepted as usage, and the
    values are checked again every time one is used. Equal only to another
    UsageSnapshot with the same totals, never to a plain tuple.
    """

    __slots__ = ()

    def __new__(cls, tokens: int = 0, spend_usd: int | float | Decimal = _ZERO) -> UsageSnapshot:
        values = (_count(tokens, "tokens"), _usd(spend_usd, "spend_usd"))
        return tuple.__new__(cls, values)

    @property
    def tokens(self) -> int:
        return tuple.__getitem__(self, 0)

    @property
    def spend_usd(self) -> Decimal:
        return tuple.__getitem__(self, 1)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("UsageSnapshot is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("UsageSnapshot is immutable")

    def __getnewargs__(self) -> tuple[object, ...]:
        # Constructor arguments, so a copy or an unpickle is validated again.
        return tuple(tuple.__iter__(self))

    def __eq__(self, other: object) -> bool:
        # False, not NotImplemented: a plain tuple must not get to answer.
        if type(other) is not type(self):
            return False
        return tuple.__eq__(self, other)

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return tuple.__hash__(self)

    def __repr__(self) -> str:
        fields = ", ".join(
            f"{name}={value!r}"
            for name, value in zip(("tokens", "spend_usd"), tuple.__iter__(self), strict=False)
        )
        return f"UsageSnapshot({fields})"

    def plus(self, *, tokens: object = 0, spend_usd: object = 0) -> UsageSnapshot:
        """This usage plus one more amount. This usage is checked again first
        and only its checked values are added. Raises LimitInputError."""
        held_tokens, held_spend = _usage(self)
        return UsageSnapshot(
            tokens=held_tokens + _count(tokens, "tokens"),
            spend_usd=_add(held_spend, _usd(spend_usd, "spend_usd")),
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
    one above the schema maximum. A budget of a class that is never retried is
    never clamped: anything but ``None`` or the int ``0`` is refused."""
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
        most = MAX_RETRIES_BY_CLASS.get(code)
        if most is None:
            if budget != 0:
                raise LimitConfigError("configured retry budget of a never-retried class is not 0")
            continue
        if budget > most:
            if strict:
                raise LimitConfigError("configured retry budget is above the maximum")
            budget = most
        budgets[code] = budget
    return _Layer(tokens, spend, cap, budgets)


def _retry_items(value: object) -> dict[str, object]:
    """The ``retry`` of a ResolvedLimits as a dict: retryable classes only."""
    never_retried = "configured retry names a class that is never retried"
    if type(value) is tuple:
        pairs = list(value)
    else:
        pairs = list(_plain(value, "configured retry", never_retried).items())
    items: dict[str, object] = {}
    for pair in pairs:
        if type(pair) is not tuple or len(pair) != 2:
            raise LimitConfigError("configured retry must be a mapping")
        code, budget = pair
        if type(code) is not str or code not in MAX_RETRIES_BY_CLASS or code in items:
            raise LimitConfigError(never_retried)
        if budget is None:
            raise LimitConfigError("configured retry budget must be an integer")
        items[code] = budget
    return items


def _checked_limits(
    model: object,
    token_limit: object,
    spend_limit_usd: object,
    retry: object,
    retry_after_cap_seconds: object,
) -> tuple[object, ...]:
    """The five values of a ResolvedLimits, checked and normalised, in the
    order they are stored. Raises LimitConfigError."""
    with _config_guard():
        try:
            _model(model)
        except LimitInputError as exc:
            raise LimitConfigError(f"resolved {exc}") from None
        if retry_after_cap_seconds is None:
            raise LimitConfigError("configured retry_after_cap_seconds must be a number")
        layer = _layer(
            token_limit,
            spend_limit_usd,
            retry_after_cap_seconds,
            _retry_items(retry),
            strict=False,
        )
    return (
        model,
        layer.token_limit,
        layer.spend_limit_usd,
        tuple(sorted(layer.retry.items())),
        layer.retry_after_cap_seconds,
    )


class ResolvedLimits(tuple):
    """One model's limits after the exact-id override and the default fallback.

    Exact and strict: ``spend_limit_usd`` is a Decimal and nothing is coerced.
    ``None`` means not limited. ``retry`` holds the configured budgets of the
    retryable classes as sorted ``(class, budget)`` pairs (pass a mapping); a
    class not in it has its default budget. Validated on construction; raises
    LimitConfigError. Usable wherever a policy is, for its own ``model`` only.

    Immutable: the five checked values are the elements of a tuple, and there
    is no instance ``__dict__``, so neither ``vars()`` nor
    ``object.__setattr__`` can change or remove one. A subclass is not accepted
    as a policy, and the values are checked again every time one is used.
    """

    __slots__ = ()

    def __new__(
        cls,
        model: str | None = None,
        token_limit: int | None = None,
        spend_limit_usd: int | float | Decimal | None = None,
        retry_after_cap_seconds: int | float = MAX_RETRY_AFTER_CAP_SECONDS,
        retry: Mapping[str, int] | tuple[tuple[str, int], ...] = (),
    ) -> ResolvedLimits:
        values = _checked_limits(
            model, token_limit, spend_limit_usd, retry, retry_after_cap_seconds
        )
        return tuple.__new__(cls, values)

    @property
    def model(self) -> str | None:
        return tuple.__getitem__(self, 0)

    @property
    def token_limit(self) -> int | None:
        return tuple.__getitem__(self, 1)

    @property
    def spend_limit_usd(self) -> Decimal | None:
        return tuple.__getitem__(self, 2)

    @property
    def retry(self) -> tuple[tuple[str, int], ...]:
        return tuple.__getitem__(self, 3)

    @property
    def retry_after_cap_seconds(self) -> float:
        return tuple.__getitem__(self, 4)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("ResolvedLimits is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("ResolvedLimits is immutable")

    def __getnewargs__(self) -> tuple[object, ...]:
        # Constructor order, so a copy or an unpickle is validated again.
        model, token_limit, spend_limit_usd, retry, cap = tuple.__iter__(self)
        return (model, token_limit, spend_limit_usd, cap, retry)

    def __repr__(self) -> str:
        names = ("model", "token_limit", "spend_limit_usd", "retry", "retry_after_cap_seconds")
        fields = ", ".join(
            f"{name}={value!r}" for name, value in zip(names, tuple.__iter__(self), strict=True)
        )
        return f"ResolvedLimits({fields})"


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


def _own_fields(value: object, kind: type[BaseModel], field: str) -> dict[str, object]:
    """Every declared field of a ``kind`` itself, read from the instance state.

    No Pydantic validation is assumed and nothing is looked up on the class: a
    subclass, a field deleted from the instance and a key that is not a
    declared field are all refused.
    """
    if type(value) is not kind:
        raise LimitConfigError(f"{field} must be a {kind.__name__}")
    state = vars(value)
    names = kind.model_fields
    if (
        type(state) is not dict
        or len(state) != len(names)
        or not all(type(key) is str for key in state)
        or not all(name in state for name in names)
    ):
        raise LimitConfigError(f"{field} does not hold exactly its declared fields")
    return {name: state[name] for name in names}


def _model_limits_layer(value: object, field: str) -> _Layer:
    """A v0 ``ModelLimits`` checked whole, its ``retry`` included: every budget
    is checked, those of the classes that are never retried too."""
    fields = _own_fields(value, ModelLimits, field)
    retry = fields["retry"]
    return _layer(
        fields["token_limit"],
        fields["spend_limit_usd"],
        fields["retry_after_cap_seconds"],
        {} if retry is None else _own_fields(retry, RetryBudget, f"{field}.retry"),
        strict=False,
    )


def _resolve(policy: object, model: str | None) -> ResolvedLimits:
    """The limits for an already checked ``model``."""
    with _config_guard():
        if type(policy) is ResolvedLimits:
            # Rebuilt from the stored elements, so one made without the
            # constructor (``tuple.__new__``) is checked like any other.
            if tuple.__len__(policy) != 5:
                raise LimitConfigError("policy is not a usable ResolvedLimits")
            held, token_limit, spend_limit_usd, retry, cap = tuple.__iter__(policy)
            limits = ResolvedLimits(
                model=held,
                token_limit=token_limit,
                spend_limit_usd=spend_limit_usd,
                retry_after_cap_seconds=cap,
                retry=retry,
            )
            if limits.model != model:
                raise LimitInputError("model is not the one these limits were resolved for")
            return limits
        # A subclass of ResolvedLimits could answer anything: it is no policy.
        if _foreign(
            lambda: isinstance(policy, ResolvedLimits) or not isinstance(policy, EffectivePolicy)
        ):
            raise LimitConfigError("policy must be an EffectivePolicy or a ResolvedLimits")
        default_limits = _foreign(lambda: policy.default_limits)
        supplied = _foreign(lambda: policy.models)
        layers = [_model_limits_layer(default_limits, "default_limits")]
        # A plain copy with exact str keys, made before any lookup: the mapping
        # supplied never gets to say which key a model id matches.
        models = _plain(supplied, "models", "models has a model id that is not usable")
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
    """The pairs of a raw mapping as a plain dict: ``allowed`` keys only."""
    unknown = f"{field} has an unknown field"
    fields = _plain(raw, field, unknown)
    if not all(key in allowed for key in fields):
        raise LimitConfigError(unknown)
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
            bad_id = "models has a model id that is not usable"
            for key, value in _plain(models, "models", bad_id).items():
                if not key.strip():
                    raise LimitConfigError(bad_id)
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
        spend_remaining = _EXACT.subtract(limits.spend_limit_usd, used.spend_usd)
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


def _limits_or_refusal(policy: object, model: object) -> ResolvedLimits | LimitDecision:
    """The limits for ``model``, or the refusal that says why there are none."""
    shown = model if type(model) is str else None
    try:
        return resolve_limits(policy, model)
    except LimitConfigError as exc:
        return LimitDecision(False, "invalid_limit", str(exc), model=shown)
    except LimitInputError as exc:
        return LimitDecision(False, "invalid_input", str(exc), model=shown)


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
    limits = _limits_or_refusal(policy, model)
    if type(limits) is LimitDecision:
        return limits
    shown = limits.model
    try:
        # Rebuilt from the checked elements: the snapshot passed in is not used.
        tokens, spend_usd = _usage(usage)
        used = UsageSnapshot(tokens=tokens, spend_usd=spend_usd)
        wanted = used.plus(tokens=additional_tokens, spend_usd=additional_spend_usd)
    except LimitInputError as exc:
        return LimitDecision(False, "invalid_input", str(exc), model=shown)
    try:
        return _decide(limits, used, wanted)
    except ArithmeticError:
        # Unreachable while amounts are range-checked (the difference of two
        # is exact); kept so no Decimal signal can ever leave a decision.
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

    Only ``rate_limit`` and ``capacity`` can have a budget above zero. Any other
    class, known or not, is refused with a budget of zero on every path: a bad
    caller value or an unusable policy changes the reason given
    (``invalid_input``, ``invalid_limit``), never the answer. Never raises on a
    bad value.
    """
    shown = code if type(code) is str else None

    def refuse(reason: RetryReason, detail: str, budget: int = 0, used: int | None = None):
        return RetryDecision(False, reason, detail, code=shown, budget=budget, attempts_used=used)

    if type(code) is not str:
        return refuse("invalid_input", "code must be a string")
    ceiling = MAX_RETRIES_BY_CLASS.get(code)
    try:
        model = _model(model)
        used = _count(attempts_used, "attempts_used")
        asked = None if max_retries is None else _count(max_retries, "max_retries")
        delay = None if retry_after is None else _seconds(retry_after, "retry_after")
    except LimitInputError as exc:
        return refuse("invalid_input", str(exc))
    try:
        limits = _resolve(policy, model)
    except LimitConfigError as exc:
        return refuse("invalid_limit", str(exc), used=used)
    except LimitInputError as exc:
        return refuse("invalid_input", str(exc), used=used)
    if ceiling is None or code in NON_RETRYABLE_CLASSES:
        return refuse("non_retryable_class", "this failure class is never retried")
    if asked is not None:
        ceiling = min(ceiling, asked)
    try:
        # The configured budget was checked as written by ``_resolve``; only
        # now is it compared with the class's own budgets.
        rule = CLASS_POLICY[code]
        default = _count(rule.retries, "retry budget")
        # The class's ceiling when the provider named no delay; None: it has none.
        backoff = rule.backoff_retries
        if backoff is not None:
            backoff = _count(backoff, "retry budget")
    except (LimitInputError, LookupError):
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

    Every argument is checked before the lock is taken, and only exact ``str``,
    ``int`` and ``Decimal`` values are touched while it is held, so no caller
    code can run under it.
    """

    def __init__(self) -> None:
        self._totals: dict[str | None, tuple[int, Decimal]] = {}
        self._lock = threading.Lock()

    def snapshot(self, model: str | None) -> UsageSnapshot:
        """The total for ``model``, as a detached copy. Raises LimitInputError."""
        model = _model(model)
        with self._lock:
            tokens, spend_usd = self._totals.get(model, (0, _ZERO))
        return UsageSnapshot(tokens=tokens, spend_usd=spend_usd)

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
        more_tokens = _count(tokens, "tokens")
        more_spend = _usd(spend_usd, "spend_usd")
        with self._lock:
            held_tokens, held_spend = self._totals.get(model, (0, _ZERO))
            total = (held_tokens + more_tokens, _add(held_spend, more_spend))
            self._totals[model] = total
        return UsageSnapshot(tokens=total[0], spend_usd=total[1])

    def check(
        self,
        policy: EffectivePolicy | ResolvedLimits,
        model: str | None,
        *,
        additional_tokens: int = 0,
        additional_spend_usd: int | float | Decimal = 0,
    ) -> LimitDecision:
        """:func:`enforce_model_limits` against the recorded total.

        The policy, the model and both amounts are checked first: a refusal for
        any of them is returned without the lock ever being taken."""
        limits = _limits_or_refusal(policy, model)
        if type(limits) is LimitDecision:
            return limits
        try:
            more_tokens = _count(additional_tokens, "tokens")
            more_spend = _usd(additional_spend_usd, "spend_usd")
        except LimitInputError as exc:
            return LimitDecision(False, "invalid_input", str(exc), model=limits.model)
        return enforce_model_limits(
            limits,
            limits.model,
            self.snapshot(limits.model),
            additional_tokens=more_tokens,
            additional_spend_usd=more_spend,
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

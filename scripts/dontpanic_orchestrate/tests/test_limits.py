"""AFW-013: enforcement of the ``executor_policy`` limits. Offline, no fixtures.

Run: PYTHONPATH=scripts pytest scripts/dontpanic_orchestrate/tests/test_limits.py
"""

from __future__ import annotations

import copy
import json
from collections import OrderedDict
from dataclasses import asdict
from decimal import Decimal, localcontext

import pytest

from dontpanic_orchestrate.config import limits as lim
from dontpanic_orchestrate.config.limits import (
    LimitConfigError,
    LimitInputError,
    UsageSnapshot,
    enforce_model_limits,
    enforce_retry_budget,
    resolve_limits,
)

# Made-up ids: the module knows no model, every id comes from the policy.
A, B = "model-a", "model-b"
NONE_USED = UsageSnapshot(0, 0)
# 1e100 - 1, spelt out: Decimal arithmetic would round it to 28 digits.
ALMOST_1E100 = Decimal("9" * 100)
NAN, INF = float("nan"), float("inf")


class _Int(int):
    def __lt__(self, other):
        return False

    __ge__ = __gt__ = __lt__


class _Str(str):
    pass


BAD_COUNTS = [-1, True, False, 1.0, 1.5, NAN, INF, "1", None, Decimal(1), _Int(1), [1]]
BAD_AMOUNTS = [
    *[-1, -0.01, NAN, INF, -INF, True, False, "1", None, _Int(1), [1], 1 + 0j],
    *[Decimal(text) for text in ("-0.01", "NaN", "sNaN", "Infinity", "-Infinity")],
    *[Decimal("1e101"), Decimal("1e-101"), Decimal("1e999999"), 10**101, 5e-324],
]
BAD_SECONDS = [-1, -0.5, NAN, INF, -INF, True, "1", Decimal(1), _Int(1), [1]]


def _default(**fields: object) -> dict:
    return {"default_limits": fields}


def _for(model: str, **fields: object) -> dict:
    return {"models": {model: fields}}


# --- token_limit and spend_limit_usd: boundaries --------------------------------------


@pytest.mark.parametrize(
    ("used", "asked", "allowed"),
    [
        (0, 0, True),
        (99, 0, True),
        (99, 1, True),  # may reach the limit
        (0, 100, True),
        (99, 2, False),  # may not pass it
        (0, 101, False),
        (100, 0, False),  # reached at equality
        (101, 0, False),
        (10**400, 0, False),
    ],
)
def test_token_limit_boundaries(used: int, asked: int, allowed: bool) -> None:
    decision = enforce_model_limits(
        _for(A, token_limit=100), A, UsageSnapshot(used, 0), additional_tokens=asked
    )
    assert decision.allowed is allowed
    assert decision.reason == ("within_limits" if allowed else "token_limit_reached")
    assert (decision.model, decision.token_limit) == (A, 100)
    assert (decision.tokens_used, decision.tokens_requested) == (used, asked)


@pytest.mark.parametrize(
    ("limit", "used", "asked", "allowed"),
    [
        (100, 99.99, 0, True),
        (100, 99.99, 0.01, True),
        (100, 99.99, 0.02, False),
        (100.0, 100, 0, False),
        (100, Decimal("100.01"), 0, False),
        (0.3, 0.1, 0.2, True),  # as floats 0.1 + 0.2 would pass 0.3
        (0, 0, 0, False),  # a limit of 0 allows nothing
        (Decimal("1e-100"), 0, Decimal("1e-100"), True),
        (Decimal("1e100"), ALMOST_1E100, 1, True),
        (Decimal("1e100"), Decimal("1e100"), 0, False),
    ],
)
def test_spend_limit_boundaries(limit: object, used: object, asked: object, allowed: bool) -> None:
    decision = enforce_model_limits(
        _for(A, spend_limit_usd=limit), A, UsageSnapshot(0, used), additional_spend_usd=asked
    )
    assert decision.allowed is allowed
    assert decision.reason == ("within_limits" if allowed else "spend_limit_reached")


def test_spend_comparison_is_exact_whatever_the_decimal_context() -> None:
    limit = Decimal("1." + "0" * 60 + "1")
    policy = _for(A, spend_limit_usd=limit)
    with localcontext() as ctx:
        ctx.prec = 3
        assert enforce_model_limits(policy, A, NONE_USED, additional_spend_usd=limit).allowed
        policy = _for(A, spend_limit_usd=Decimal("1e100"))
        used = UsageSnapshot(0, ALMOST_1E100)
        assert enforce_model_limits(policy, A, used, additional_spend_usd=1).allowed
        # The smallest amount on top of the largest still counts.
        over = Decimal("1." + "0" * 99 + "1")
        asked = enforce_model_limits(policy, A, used, additional_spend_usd=over)
        assert asked.reason == "spend_limit_reached"
        assert not enforce_model_limits(policy, A, used.plus(tokens=0, spend_usd=1)).allowed


def test_either_limit_refuses_and_tokens_are_named_first() -> None:
    policy = _for(A, token_limit=10, spend_limit_usd=1)
    reasons = {
        (9, 0.5): "within_limits",
        (10, 0.5): "token_limit_reached",
        (9, 1): "spend_limit_reached",
        (10, 1): "token_limit_reached",
    }
    for usage, reason in reasons.items():
        assert enforce_model_limits(policy, A, UsageSnapshot(*usage)).reason == reason


def test_a_limit_that_is_not_configured_does_not_limit() -> None:
    used = UsageSnapshot(10**12, 10**6)
    for policy in ({}, _default(), {"default_limits": None, "models": None}):
        decision = enforce_model_limits(policy, A, used)
        assert decision.allowed
        assert decision.token_limit is None and decision.spend_limit_usd is None


# --- cumulative accounting ------------------------------------------------------------


def test_usage_accumulates_exactly_until_the_limit_is_reached() -> None:
    policy = _for(A, token_limit=1000, spend_limit_usd=0.3)
    used, dispatches = NONE_USED, 0
    while enforce_model_limits(policy, A, used).allowed:
        used = used.plus(tokens=7, spend_usd=0.1)
        dispatches += 1
        assert dispatches < 10
    # Three times 0.1 is 0.3, not the 0.30000000000000004 of float arithmetic.
    assert (dispatches, used) == (3, UsageSnapshot(21, Decimal("0.3")))
    assert enforce_model_limits(policy, A, used).reason == "spend_limit_reached"


def test_usage_is_kept_per_model_and_never_changed_in_place() -> None:
    policy = _default(token_limit=10)
    totals = {A: NONE_USED, B: NONE_USED}
    before = totals[A]
    totals[A] = totals[A].plus(tokens=10, spend_usd=0)
    assert before == NONE_USED
    assert not enforce_model_limits(policy, A, totals[A]).allowed
    assert enforce_model_limits(policy, B, totals[B]).allowed
    with pytest.raises(AttributeError):
        totals[A].tokens = 0  # type: ignore[misc]


@pytest.mark.parametrize("bad", BAD_COUNTS, ids=repr)
def test_bad_token_usage_is_refused(bad: object) -> None:
    policy = _default(token_limit=10**6)
    for decision in (
        enforce_model_limits(policy, A, UsageSnapshot(bad, 0)),
        enforce_model_limits(policy, A, NONE_USED, additional_tokens=bad),
        enforce_model_limits({}, A, UsageSnapshot(bad, 0)),  # with nothing to enforce too
    ):
        assert (decision.allowed, decision.reason) == (False, "invalid_input")
        assert decision.tokens_used is None
    for usage, tokens in ((NONE_USED, bad), (UsageSnapshot(bad, 0), 0)):
        with pytest.raises(LimitInputError):
            usage.plus(tokens=tokens, spend_usd=0)


@pytest.mark.parametrize("bad", BAD_AMOUNTS, ids=repr)
def test_bad_spend_usage_is_refused(bad: object) -> None:
    policy = _default(spend_limit_usd=10**6)
    for decision in (
        enforce_model_limits(policy, A, UsageSnapshot(0, bad)),
        enforce_model_limits(policy, A, NONE_USED, additional_spend_usd=bad),
        enforce_model_limits({}, A, UsageSnapshot(0, bad)),
    ):
        assert (decision.allowed, decision.reason) == (False, "invalid_input")
    for usage, spend in ((NONE_USED, bad), (UsageSnapshot(0, bad), 0)):
        with pytest.raises(LimitInputError):
            usage.plus(tokens=0, spend_usd=spend)


def test_a_negative_total_cannot_be_hidden_behind_a_larger_amount() -> None:
    with pytest.raises(LimitInputError):
        UsageSnapshot(-5, 0).plus(tokens=5, spend_usd=0)
    decision = enforce_model_limits({}, A, UsageSnapshot(-5, 0), additional_tokens=5)
    assert decision.reason == "invalid_input"


def test_a_total_out_of_range_is_refused() -> None:
    most = Decimal("9" * 101)
    with pytest.raises(LimitInputError):
        UsageSnapshot(0, most).plus(tokens=0, spend_usd=1)
    decision = enforce_model_limits({}, A, UsageSnapshot(0, most), additional_spend_usd=1)
    assert decision.reason == "invalid_input"


def test_only_a_complete_usage_snapshot_is_usage() -> None:
    class Sub(UsageSnapshot):
        pass

    short = tuple.__new__(UsageSnapshot, (0,))
    for usage in (None, 0, (0, 0), {"tokens": 0, "spend_usd": 0}, Sub(0, 0), short):
        decision = enforce_model_limits(_default(token_limit=1), A, usage)
        assert (decision.allowed, decision.reason) == (False, "invalid_input")
    with pytest.raises(TypeError):
        UsageSnapshot(5)  # unknown spend must be said, not assumed to be 0
    with pytest.raises(TypeError):
        NONE_USED.plus(tokens=5)


# --- per-model limits over default_limits ---------------------------------------------


def test_a_model_overrides_the_defaults_field_by_field() -> None:
    policy = {
        "default_limits": {
            "token_limit": 100,
            "spend_limit_usd": 5,
            "retry_after_cap_seconds": 20,
            "retry": {"rate_limit": 1, "capacity": 2},
        },
        "models": {
            A: {"token_limit": 200, "spend_limit_usd": None, "retry": {"rate_limit": 4}},
            B: {},
        },
    }
    before = copy.deepcopy(policy)
    default = lim.ResolvedLimits(100, Decimal(5), 20.0, {"rate_limit": 1, "capacity": 2})
    assert resolve_limits(policy, A) == lim.ResolvedLimits(
        200, Decimal(5), 20.0, {"rate_limit": 4, "capacity": 2}
    )
    for model in (B, "not-configured", None):
        assert resolve_limits(policy, model) == default
    assert policy == before

    used = UsageSnapshot(100, 0)
    assert enforce_model_limits(policy, A, used).allowed
    assert not enforce_model_limits(policy, B, used).allowed


def test_a_model_may_be_stricter_than_the_defaults() -> None:
    policy = {
        "default_limits": {"token_limit": 100, "retry": {"rate_limit": 5}},
        "models": {A: {"token_limit": 1, "retry": {"rate_limit": 0}}},
    }
    assert not enforce_model_limits(policy, A, UsageSnapshot(1, 0)).allowed
    assert not enforce_retry_budget(policy, A, "rate_limit", 0, retry_after=1).allowed


def test_nothing_configured_means_no_retry_and_the_largest_cap() -> None:
    assert resolve_limits({}, A) == lim.ResolvedLimits(
        None, None, 30.0, {"rate_limit": 0, "capacity": 0}
    )


@pytest.mark.parametrize("model", ["model-A", "model-a-2", "model"])
def test_only_the_exact_model_id_matches(model: str) -> None:
    policy = {"default_limits": {"token_limit": 1}, "models": {A: {"token_limit": 100}}}
    assert resolve_limits(policy, model).token_limit == 1


@pytest.mark.parametrize("bad", ["", " ", " model-a", "model-a\n", 1, True, b"m", _Str(A)])
def test_a_bad_model_id_is_refused(bad: object) -> None:
    policy = _default(token_limit=10, retry={"rate_limit": 1})
    with pytest.raises(LimitInputError) as caught:
        resolve_limits(policy, bad)
    assert type(caught.value) is LimitInputError
    assert enforce_model_limits(policy, bad, NONE_USED).reason == "invalid_input"
    assert enforce_retry_budget(policy, bad, "rate_limit", 0).reason == "invalid_input"
    assert enforce_model_limits({"models": {bad: {}}}, A, NONE_USED).reason == "invalid_limit"


# --- unusable configuration -----------------------------------------------------------


def _assert_config_refused(policy: object, model: str | None = A) -> None:
    with pytest.raises(LimitConfigError):
        resolve_limits(policy, model)
    dispatch = enforce_model_limits(policy, model, NONE_USED)
    retry = enforce_retry_budget(policy, model, "rate_limit", 0, retry_after=1)
    assert (dispatch.allowed, dispatch.reason) == (False, "invalid_limit")
    assert (retry.allowed, retry.reason, retry.budget) == (False, "invalid_limit", 0)


def _assert_field_refused(**fields: object) -> None:
    _assert_config_refused(_default(**fields))
    _assert_config_refused(_for(A, **fields))
    # An entry for some other model, and a default that is overridden, count too.
    _assert_config_refused(_for(B, **fields))
    _assert_config_refused(_default(**fields), None)


@pytest.mark.parametrize("bad", [0, *[v for v in BAD_COUNTS if v is not None]], ids=repr)
def test_bad_token_limit_is_refused(bad: object) -> None:
    _assert_field_refused(token_limit=bad)


@pytest.mark.parametrize("bad", [v for v in BAD_AMOUNTS if v is not None], ids=repr)
def test_bad_spend_limit_is_refused(bad: object) -> None:
    _assert_field_refused(spend_limit_usd=bad)


@pytest.mark.parametrize("bad", [*BAD_SECONDS, 30.001, 31, 10**400], ids=repr)
def test_bad_retry_after_cap_is_refused(bad: object) -> None:
    _assert_field_refused(retry_after_cap_seconds=bad)


@pytest.mark.parametrize("code", sorted([*lim.NON_RETRYABLE_CLASSES, *lim.MAX_RETRIES]))
def test_bad_retry_budget_is_refused_not_clamped(code: str) -> None:
    most = lim.MAX_RETRIES.get(code, 0)
    for bad in (most + 1, *[v for v in BAD_COUNTS if v is not None]):
        # The billing and auth classes take 0 only, so any 1 is wrong there too.
        _assert_field_refused(retry={code: bad})
    for good in (None, 0, most):
        resolve_limits(_default(retry={code: good}), A)


@pytest.mark.parametrize(
    "policy",
    [
        None,
        [],
        "{}",
        0,
        OrderedDict(),
        {"default_limits": []},
        {"default_limits": False},
        {"models": []},
        {"models": ""},
        {"models": {A: None}},
        {"models": {A: 5}},
        {"models": {A: OrderedDict(token_limit=1)}},
        _default(retry=[]),
        _default(retry=0),
        # A misspelt key must not silently drop a limit.
        {"model": {A: {"token_limit": 1}}},
        {"default_limit": {"token_limit": 1}},
        _default(token_limits=1),
        _default(retry={"rate_limited": 0}),
        _default(retry={"timeout": 0}),
        {1: {}},
        {_Str("models"): {}},
        _default(**{_Str("token_limit"): 1}),
    ],
    ids=repr,
)
def test_malformed_policy_is_refused(policy: object) -> None:
    _assert_config_refused(policy)


def test_the_whole_executor_policy_block_is_accepted() -> None:
    raw = """{
        "chains": {"primary": ["backup"]},
        "families": {"model-*": "family"},
        "gate_profile": "strict",
        "preferences": {"roles": {}},
        "providers": {},
        "usage": {"staleness_seconds": 900},
        "default_limits": {"retry": {"rate_limit": 1}, "retry_after_cap_seconds": 30},
        "models": {"model-a": {"token_limit": 200000, "spend_limit_usd": 100}}
    }"""
    assert resolve_limits(json.loads(raw), A) == lim.ResolvedLimits(
        200000, Decimal(100), 30.0, {"rate_limit": 1, "capacity": 0}
    )


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999", "-1"])
def test_numbers_json_lets_through_are_refused(number: str) -> None:
    for name in ("spend_limit_usd", "retry_after_cap_seconds", "token_limit"):
        _assert_config_refused(json.loads(f'{{"default_limits": {{"{name}": {number}}}}}'))


# --- retry budgets --------------------------------------------------------------------


@pytest.mark.parametrize("code", sorted(lim.NON_RETRYABLE_CLASSES))
@pytest.mark.parametrize("retry_after", [None, 0, 1])
def test_billing_and_auth_failures_are_never_retried(code: str, retry_after: object) -> None:
    generous = {"rate_limit": 5, "capacity": 3}
    for policy in (
        {},
        _default(retry=generous),
        _default(retry={**generous, code: 0}),
        # Not even through a config that asks for it, or through no config at all.
        _default(retry={**generous, code: 5}),
        _for(A, retry={code: 1}),
        None,
    ):
        decision = enforce_retry_budget(policy, A, code, 0, retry_after=retry_after)
        assert (decision.allowed, decision.reason) == (False, "non_retryable_class")
        assert (decision.failure_class, decision.budget) == (code, 0)
        assert decision.delay_seconds is None


def test_the_never_retried_classes_are_these() -> None:
    assert lim.NON_RETRYABLE_CLASSES == {
        "spend_cap",
        "daily_quota",
        "credits_depleted",
        "auth_failure",
        "auth_preflight_refused",
    }
    assert lim.MAX_RETRIES == {"rate_limit": 5, "capacity": 3}


def test_a_non_retryable_class_wins_over_a_raised_maximum(monkeypatch) -> None:
    monkeypatch.setitem(lim.MAX_RETRIES, "spend_cap", 5)
    policy = _default(retry={"spend_cap": 5})
    assert enforce_retry_budget(policy, A, "spend_cap", 0).reason == "non_retryable_class"


@pytest.mark.parametrize("code", ["timeout", "error", "RATE_LIMIT", "rate_limit ", "", "new"])
def test_an_unknown_class_is_not_retried(code: str) -> None:
    decision = enforce_retry_budget(_default(retry={"rate_limit": 5}), A, code, 0, retry_after=1)
    assert (decision.allowed, decision.reason) == (False, "non_retryable_class")


@pytest.mark.parametrize("code", [None, 1, True, b"rate_limit", _Str("rate_limit"), ["rate_limit"]])
def test_a_failure_class_that_is_not_a_string_is_refused(code: object) -> None:
    decision = enforce_retry_budget(_default(retry={"rate_limit": 5}), A, code, 0)
    assert (decision.allowed, decision.reason) == (False, "invalid_input")
    assert decision.failure_class is None


@pytest.mark.parametrize(
    ("code", "budget", "retry_after", "granted"),
    [
        ("rate_limit", None, 1, 0),  # not configured
        ("rate_limit", 0, 1, 0),
        ("rate_limit", 1, 1, 1),
        ("rate_limit", 5, 1, 5),
        ("rate_limit", 5, None, 3),  # the provider named no delay
        ("rate_limit", 2, None, 2),
        ("capacity", None, 1, 0),
        ("capacity", 3, 1, 3),
        ("capacity", 3, None, 3),
    ],
)
def test_retry_budget_boundaries(
    code: str, budget: int | None, retry_after: int | None, granted: int
) -> None:
    policy = _default(retry={code: budget})
    for used in range(granted + 2):
        decision = enforce_retry_budget(policy, A, code, used, retry_after=retry_after)
        assert decision.allowed is (used < granted)
        assert decision.reason == ("retry_allowed" if used < granted else "retry_budget_exhausted")
        assert (decision.budget, decision.retries_used) == (granted, used)


def test_each_class_has_its_own_budget() -> None:
    policy = _default(retry={"rate_limit": 2})
    assert enforce_retry_budget(policy, A, "rate_limit", 1).allowed
    assert not enforce_retry_budget(policy, A, "capacity", 0).allowed


@pytest.mark.parametrize(
    ("cap", "named", "delay"),
    [
        (10, 9.5, 9.5),
        (10, 10, 10.0),
        (10, 10.5, 10.0),
        (10, 10**400, 10.0),
        (0, 7, 0.0),
        (10, 0, 0.0),
        (None, 29, 29.0),
        (None, 3600, 30.0),
        (10, None, None),
    ],
)
def test_the_provider_delay_is_capped(cap: object, named: object, delay: float | None) -> None:
    policy = _default(retry={"rate_limit": 1}, retry_after_cap_seconds=cap)
    decision = enforce_retry_budget(policy, A, "rate_limit", 0, retry_after=named)
    assert decision.allowed
    assert decision.delay_seconds == delay
    assert type(decision.delay_seconds) is type(delay)
    # A refusal carries no delay to sleep on.
    refused = enforce_retry_budget(policy, A, "rate_limit", 1, retry_after=named)
    assert not refused.allowed and refused.delay_seconds is None


def test_bad_retry_inputs_are_refused() -> None:
    policy = _default(retry={"rate_limit": 5})
    for bad in BAD_COUNTS:
        decision = enforce_retry_budget(policy, A, "rate_limit", bad)
        assert (decision.allowed, decision.reason) == (False, "invalid_input"), bad
    for bad in BAD_SECONDS:
        decision = enforce_retry_budget(policy, A, "rate_limit", 0, retry_after=bad)
        assert (decision.allowed, decision.reason) == (False, "invalid_input"), bad
        assert decision.delay_seconds is None


# --- decision records -----------------------------------------------------------------


def test_decisions_are_deterministic_frozen_and_serializable() -> None:
    policy = _for(A, token_limit=10, spend_limit_usd=0.5, retry={"rate_limit": 1})

    def decide() -> list:
        return [
            enforce_model_limits(policy, A, UsageSnapshot(3, 0.25), additional_spend_usd=0.1),
            enforce_retry_budget(policy, A, "rate_limit", 0, retry_after=2),
        ]

    dispatch, retry = decide()
    assert decide() == [dispatch, retry]
    for decision in (dispatch, retry):
        with pytest.raises(AttributeError):
            decision.allowed = True
    assert json.loads(json.dumps(asdict(dispatch), default=str)) == {
        "allowed": True,
        "reason": "within_limits",
        "detail": "within the configured limits",
        "model": A,
        "token_limit": 10,
        "tokens_used": 3,
        "tokens_requested": 0,
        "spend_limit_usd": "0.5",
        "spend_used_usd": "0.25",
        "spend_requested_usd": "0.1",
    }
    assert json.loads(json.dumps(asdict(retry))) == {
        "allowed": True,
        "reason": "retry_allowed",
        "detail": "retry budget remains",
        "model": A,
        "failure_class": "rate_limit",
        "budget": 1,
        "retries_used": 0,
        "delay_seconds": 2.0,
    }


def test_messages_carry_no_value_and_no_configured_key() -> None:
    marker = "marker-value"
    for policy in (
        _default(token_limit=marker),
        _default(retry={marker: 1}),
        {marker: {}},
        {"models": {marker: {"token_limit": -1}}},
        {"models": {f" {marker}": {}}},
    ):
        decision = enforce_model_limits(policy, A, NONE_USED)
        assert decision.reason == "invalid_limit"
        assert marker not in repr(decision)
        with pytest.raises(LimitConfigError) as caught:
            resolve_limits(policy, A)
        assert marker not in str(caught.value)
        assert caught.value.__cause__ is None and caught.value.__suppress_context__

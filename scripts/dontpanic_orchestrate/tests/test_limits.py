"""AFW-013 — per-model token, spend, retry and Retry-After limit enforcement."""

from __future__ import annotations

import copy
import dataclasses
import threading
from collections.abc import Mapping
from decimal import Context, Decimal
from types import MappingProxyType

import pytest
from pydantic import ValidationError

from dontpanic_orchestrate.config import limits
from dontpanic_orchestrate.config.executor_policy import (
    MAX_RETRY_AFTER_CAP_SECONDS,
    ModelLimits,
    RetryBudget,
)
from dontpanic_orchestrate.config.limits import (
    LimitConfigError,
    LimitInputError,
    ResolvedLimits,
    UsageSnapshot,
    UsageTracker,
    cap_retry_after,
    enforce_model_limits,
    enforce_retry_budget,
    parse_model_limits,
    resolve_limits,
    resolve_limits_from_raw,
)
from dontpanic_orchestrate.effective_policy import EffectivePolicy, default_policy
from dontpanic_orchestrate.failure_classes import CLASS_POLICY

NAN = float("nan")
INF = float("inf")

BAD_COUNTS = [True, False, -1, 1.0, 1.5, NAN, INF, "1", None, Decimal(1), [1]]
BAD_AMOUNTS = [True, False, -1, -0.01, NAN, INF, -INF, "1", None, [1], 1j]
BAD_AMOUNTS += [Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), Decimal("-1")]
BAD_DELAYS = [True, False, -1, -0.5, NAN, INF, -INF, "5", [5], Decimal(5), 10**400]


def _policy(default: dict | None = None, **models: dict) -> EffectivePolicy:
    return EffectivePolicy(
        chains={},
        families={},
        default_limits=ModelLimits.model_validate(default or {}),
        models={name: ModelLimits.model_validate(value) for name, value in models.items()},
        sources={},
    )


def _raw_policy(**fields: object) -> EffectivePolicy:
    """A policy whose default limits skipped validation."""
    return EffectivePolicy(
        chains={},
        families={},
        default_limits=ModelLimits.model_construct(**fields),
        models={},
        sources={},
    )


def _structure(default_limits: object, models: object) -> EffectivePolicy:
    """A policy whose containers skipped validation."""
    return EffectivePolicy(
        chains={}, families={}, default_limits=default_limits, models=models, sources={}
    )


def _assert_no_chained_error(error: BaseException) -> None:
    """A chained error could carry the configured value into a traceback."""
    assert error.__cause__ is None
    assert error.__context__ is None or error.__suppress_context__


def _assert_policy_refused(policy: object, model: str | None) -> None:
    """Every entry point fails closed on ``policy``, and none raises anything
    but LimitConfigError."""
    with pytest.raises(LimitConfigError):
        resolve_limits(policy, model)
    with pytest.raises(LimitConfigError):
        cap_retry_after(policy, model, 1)
    decision = enforce_model_limits(policy, model, UsageSnapshot())
    assert not decision.allowed and decision.reason == "invalid_limit"
    for code in ("rate_limit", "capacity"):
        for retry_after in (None, 1):
            retry = enforce_retry_budget(policy, model, code, 0, retry_after=retry_after)
            assert not retry.allowed and retry.reason == "invalid_limit"
            assert retry.budget == 0 and retry.retry_after_seconds is None
    tracked = UsageTracker().check(policy, model)
    assert not tracked.allowed and tracked.reason == "invalid_limit"


# --- resolution: defaults and exact-id overrides ---------------------------


def test_no_limits_configured_means_unlimited():
    resolved = resolve_limits(default_policy(), "m")
    assert resolved.token_limit is None
    assert resolved.spend_limit_usd is None
    assert resolved.retry_after_cap_seconds == MAX_RETRY_AFTER_CAP_SECONDS
    decision = enforce_model_limits(default_policy(), "m", UsageSnapshot(10**12, Decimal("1e9")))
    assert decision.allowed and decision.reason == "within_limits"
    assert decision.tokens_remaining is None and decision.spend_remaining_usd is None


def test_default_limits_apply_to_any_model_and_to_none():
    policy = _policy({"token_limit": 100, "spend_limit_usd": 2.5, "retry_after_cap_seconds": 7})
    for model in ("m", "other", None):
        resolved = resolve_limits(policy, model)
        assert resolved.model == model
        assert resolved.token_limit == 100
        assert resolved.spend_limit_usd == Decimal("2.5")
        assert resolved.retry_after_cap_seconds == 7


def test_model_override_is_field_by_field_and_exact_id_only():
    policy = _policy(
        {"token_limit": 100, "spend_limit_usd": 2.5},
        m={"token_limit": 10},
        **{"m-2": {"spend_limit_usd": 0.5, "retry_after_cap_seconds": 3}},
    )
    assert resolve_limits(policy, "m").token_limit == 10
    assert resolve_limits(policy, "m").spend_limit_usd == Decimal("2.5")
    assert resolve_limits(policy, "m-2").token_limit == 100
    assert resolve_limits(policy, "m-2").spend_limit_usd == Decimal("0.5")
    assert resolve_limits(policy, "m-2").retry_after_cap_seconds == 3
    # Not a prefix, glob or case-insensitive match.
    for near in ("m-", "M", "m-2-preview", " m", "m "):
        assert resolve_limits(policy, near).token_limit == 100
        assert resolve_limits(policy, near).spend_limit_usd == Decimal("2.5")


def test_spend_limit_is_read_at_its_written_value():
    assert resolve_limits(_policy({"spend_limit_usd": 0.1}), None).spend_limit_usd == Decimal("0.1")


@pytest.mark.parametrize("model", [1, 1.5, True, b"m", ["m"], ("m",)])
def test_model_of_the_wrong_type_is_refused(model):
    policy = _policy({"token_limit": 100})
    with pytest.raises(LimitInputError):
        resolve_limits(policy, model)
    decision = enforce_model_limits(policy, model, UsageSnapshot())
    assert not decision.allowed and decision.reason == "invalid_input"
    with pytest.raises(LimitInputError):
        cap_retry_after(policy, model, 1)
    assert not enforce_retry_budget(policy, model, "rate_limit", 0).allowed


@pytest.mark.parametrize(
    "policy",
    [None, {}, {"default_limits": {}, "models": {}}, "policy", 5, ModelLimits(), EffectivePolicy],
)
def test_policy_of_the_wrong_type_is_refused(policy):
    _assert_policy_refused(policy, "m")
    _assert_policy_refused(policy, None)


@pytest.mark.parametrize(
    "fields",
    [
        {"token_limit": 0},
        {"token_limit": -5},
        {"token_limit": True},
        {"token_limit": 10.0},
        {"token_limit": NAN},
        {"token_limit": "10"},
        {"spend_limit_usd": INF},
        {"spend_limit_usd": NAN},
        {"spend_limit_usd": -1.0},
        {"spend_limit_usd": True},
        {"spend_limit_usd": "5"},
        {"retry_after_cap_seconds": NAN},
        {"retry_after_cap_seconds": -1},
        {"retry_after_cap_seconds": INF},
        {"retry_after_cap_seconds": True},
        {"retry_after_cap_seconds": "5"},
    ],
)
def test_unusable_configured_limit_fails_closed(fields):
    policy = _raw_policy(**fields)
    with pytest.raises(LimitConfigError):
        resolve_limits(policy, "m")
    decision = enforce_model_limits(policy, "m", UsageSnapshot())
    assert not decision.allowed and decision.reason == "invalid_limit"


# --- UsageSnapshot ---------------------------------------------------------


def test_snapshot_defaults_and_normalisation():
    assert UsageSnapshot() == UsageSnapshot(0, Decimal(0))
    snap = UsageSnapshot(tokens=3, spend_usd=0.1)
    assert snap.tokens == 3
    assert snap.spend_usd == Decimal("0.1")
    assert isinstance(UsageSnapshot(spend_usd=2).spend_usd, Decimal)
    assert str(UsageSnapshot(spend_usd=-0.0).spend_usd) == "0"
    with pytest.raises(AttributeError):
        snap.tokens = 1  # type: ignore[misc]
    assert snap.tokens == 3


@pytest.mark.parametrize("tokens", BAD_COUNTS)
def test_snapshot_rejects_bad_tokens(tokens):
    with pytest.raises(LimitInputError):
        UsageSnapshot(tokens=tokens)
    with pytest.raises(LimitInputError):
        UsageSnapshot().plus(tokens=tokens)


@pytest.mark.parametrize("spend", BAD_AMOUNTS)
def test_snapshot_rejects_bad_spend(spend):
    with pytest.raises(LimitInputError):
        UsageSnapshot(spend_usd=spend)
    with pytest.raises(LimitInputError):
        UsageSnapshot().plus(spend_usd=spend)


def test_snapshot_plus_is_exact_and_leaves_the_original():
    start = UsageSnapshot(1, Decimal("0.1"))
    total = start.plus(tokens=2, spend_usd=0.2)
    assert total == UsageSnapshot(3, Decimal("0.3"))
    assert start == UsageSnapshot(1, Decimal("0.1"))


def test_spend_sum_of_far_apart_amounts_is_exact():
    # 81 digits apart: the tiny amount neither vanishes nor rounds.
    total = UsageSnapshot(spend_usd=Decimal("1e40")).plus(spend_usd=Decimal("1e-40"))
    assert total.spend_usd == Decimal("1" + "0" * 40 + "." + "0" * 39 + "1")


def test_spend_sum_out_of_range_is_refused():
    largest = UsageSnapshot(spend_usd=Decimal("9e100"))
    with pytest.raises(LimitInputError):
        largest.plus(spend_usd=Decimal("9e100"))
    assert largest.plus(spend_usd=1).spend_usd > Decimal("9e100")


def test_error_messages_never_echo_the_value():
    with pytest.raises(LimitInputError) as excinfo:
        UsageSnapshot(spend_usd="not-a-number-marker")
    assert "marker" not in str(excinfo.value)
    decision = enforce_model_limits(default_policy(), "m", "usage-marker")
    assert "marker" not in decision.detail


# --- token limit -----------------------------------------------------------


@pytest.mark.parametrize(
    ("used", "additional", "allowed"),
    [
        (0, 0, True),
        (99, 0, True),
        (99, 1, True),  # may land exactly on the limit
        (99, 2, False),
        (0, 100, True),
        (0, 101, False),
        (100, 0, False),  # at the limit: used up
        (101, 0, False),
    ],
)
def test_token_limit_boundaries(used, additional, allowed):
    policy = _policy({"token_limit": 100})
    decision = enforce_model_limits(
        policy, "m", UsageSnapshot(tokens=used), additional_tokens=additional
    )
    assert decision.allowed is allowed
    assert decision.reason == ("within_limits" if allowed else "token_limit_reached")
    assert decision.model == "m"
    assert decision.token_limit == 100
    assert decision.tokens_used == used
    assert decision.tokens_remaining == max(100 - used, 0)


def test_token_limit_uses_the_model_override():
    policy = _policy({"token_limit": 100}, m={"token_limit": 10})
    usage = UsageSnapshot(tokens=10)
    assert not enforce_model_limits(policy, "m", usage).allowed
    assert enforce_model_limits(policy, "other", usage).allowed
    assert enforce_model_limits(policy, None, usage).allowed


def test_huge_token_counts_stay_exact():
    policy = _policy({"token_limit": 2**70})
    assert enforce_model_limits(policy, "m", UsageSnapshot(tokens=2**70 - 1)).allowed
    assert not enforce_model_limits(policy, "m", UsageSnapshot(tokens=2**70)).allowed


# --- spend limit -----------------------------------------------------------


@pytest.mark.parametrize(
    ("used", "additional", "allowed"),
    [
        ("0", "0", True),
        ("0.99", "0", True),
        ("0.99", "0.01", True),
        ("0.99", "0.010000000000000000001", False),
        ("0", "1", True),
        ("0", "1.000000000000000000000000001", False),
        ("1", "0", False),
        ("1.000000000000000000000000001", "0", False),
        ("0.999999999999999999999999999", "0", True),
    ],
)
def test_spend_limit_boundaries(used, additional, allowed):
    policy = _policy({"spend_limit_usd": 1.0})
    decision = enforce_model_limits(
        policy,
        "m",
        UsageSnapshot(spend_usd=Decimal(used)),
        additional_spend_usd=Decimal(additional),
    )
    assert decision.allowed is allowed
    assert decision.reason == ("within_limits" if allowed else "spend_limit_reached")
    assert decision.spend_limit_usd == Decimal(1)
    assert decision.spend_used_usd == Decimal(used)
    assert decision.spend_remaining_usd == max(Decimal(1) - Decimal(used), Decimal(0))


def test_zero_spend_limit_allows_nothing():
    policy = _policy({"spend_limit_usd": 0})
    decision = enforce_model_limits(policy, "m", UsageSnapshot())
    assert not decision.allowed and decision.reason == "spend_limit_reached"
    assert decision.spend_remaining_usd == 0


def test_spend_limit_uses_the_model_override():
    policy = _policy({"spend_limit_usd": 5}, m={"spend_limit_usd": 0.5})
    usage = UsageSnapshot(spend_usd=0.5)
    assert not enforce_model_limits(policy, "m", usage).allowed
    assert enforce_model_limits(policy, "other", usage).allowed


def test_float_drift_cannot_slip_under_the_spend_limit():
    # Added one by one as binary floats, ten dimes come to less than a dollar.
    drifted = 0.0
    for _ in range(10):
        drifted += 0.1
    assert drifted < 1.0
    policy = _policy({"spend_limit_usd": 1.0})
    tracker = UsageTracker()
    for _ in range(10):
        tracker.record("m", spend_usd=0.1)
    assert tracker.snapshot("m").spend_usd == Decimal(1)
    assert not tracker.check(policy, "m").allowed


def test_float_sum_above_the_limit_is_refused():
    policy = _policy({"spend_limit_usd": 0.3})
    assert not enforce_model_limits(
        policy, "m", UsageSnapshot(spend_usd=0.1), additional_spend_usd=0.1 + 0.2
    ).allowed
    assert enforce_model_limits(
        policy, "m", UsageSnapshot(spend_usd=0.1), additional_spend_usd=0.2
    ).allowed


def test_tiny_overage_beyond_float_resolution_is_refused():
    policy = _policy({"spend_limit_usd": 1e16})
    usage = UsageSnapshot(spend_usd=Decimal(10) ** 16 - 1)
    assert 1e16 + 1e-9 == 1e16  # a float sum would lose it
    assert enforce_model_limits(policy, "m", usage, additional_spend_usd=1).allowed
    assert not enforce_model_limits(
        policy, "m", usage, additional_spend_usd=Decimal("1.000000001")
    ).allowed


def test_token_limit_is_reported_before_spend_limit():
    policy = _policy({"token_limit": 1, "spend_limit_usd": 1})
    decision = enforce_model_limits(policy, "m", UsageSnapshot(5, Decimal(5)))
    assert decision.reason == "token_limit_reached"
    spend_only = enforce_model_limits(policy, "m", UsageSnapshot(0, Decimal(5)))
    assert spend_only.reason == "spend_limit_reached"


# --- malformed enforcement inputs ------------------------------------------


@pytest.mark.parametrize("usage", [None, 5, {"tokens": 1}, (1, 2), "usage", True])
def test_usage_must_be_a_snapshot(usage):
    for policy in (default_policy(), _policy({"token_limit": 100})):
        decision = enforce_model_limits(policy, "m", usage)
        assert not decision.allowed and decision.reason == "invalid_input"


@pytest.mark.parametrize("tokens", BAD_COUNTS)
def test_bad_additional_tokens_are_refused_even_without_limits(tokens):
    for policy in (default_policy(), _policy({"token_limit": 100})):
        decision = enforce_model_limits(policy, "m", UsageSnapshot(), additional_tokens=tokens)
        assert not decision.allowed and decision.reason == "invalid_input"


@pytest.mark.parametrize("spend", BAD_AMOUNTS)
def test_bad_additional_spend_is_refused_even_without_limits(spend):
    for policy in (default_policy(), _policy({"spend_limit_usd": 100})):
        decision = enforce_model_limits(policy, "m", UsageSnapshot(), additional_spend_usd=spend)
        assert not decision.allowed and decision.reason == "invalid_input"


@pytest.mark.parametrize(
    ("field", "value"),
    [("tokens", -1), ("tokens", True), ("spend_usd", NAN), ("spend_usd", Decimal("-1"))],
)
def test_snapshot_made_without_the_constructor_is_rechecked(field, value):
    values = {"tokens": 0, "spend_usd": Decimal(0), field: value}
    usage = _forged_usage(values["tokens"], values["spend_usd"])
    decision = enforce_model_limits(_policy({"token_limit": 100}), "m", usage)
    assert not decision.allowed and decision.reason == "invalid_input"


# --- cumulative tracking ---------------------------------------------------


def test_tracker_accumulates_per_model():
    tracker = UsageTracker()
    assert tracker.snapshot("m") == UsageSnapshot()
    assert tracker.record("m", tokens=10, spend_usd=0.25) == UsageSnapshot(10, Decimal("0.25"))
    assert tracker.record("m", tokens=5) == UsageSnapshot(15, Decimal("0.25"))
    assert tracker.record("m", spend_usd=Decimal("0.75")) == UsageSnapshot(15, Decimal(1))
    tracker.record("other", tokens=1)
    tracker.record(None, tokens=2)
    assert tracker.snapshot("m") == UsageSnapshot(15, Decimal(1))
    assert tracker.snapshot("other") == UsageSnapshot(1)
    assert tracker.snapshot(None) == UsageSnapshot(2)
    assert tracker.snapshot("unseen") == UsageSnapshot()


def test_tracker_check_crosses_the_limit_cumulatively():
    policy = _policy({"token_limit": 1000}, m={"token_limit": 30, "spend_limit_usd": 1})
    tracker = UsageTracker()
    assert tracker.check(policy, "m").allowed
    tracker.record("m", tokens=10, spend_usd=0.2)
    tracker.record("m", tokens=10, spend_usd=0.2)
    decision = tracker.check(policy, "m")
    assert decision.allowed and decision.tokens_remaining == 10
    assert decision.spend_remaining_usd == Decimal("0.6")
    assert tracker.check(policy, "m", additional_tokens=10).allowed
    assert not tracker.check(policy, "m", additional_tokens=11).allowed
    assert not tracker.check(policy, "m", additional_spend_usd=0.61).allowed
    tracker.record("m", tokens=10)
    assert tracker.check(policy, "m").reason == "token_limit_reached"
    # Another model has its own total and the default limit.
    assert tracker.check(policy, "other").allowed


def test_tracker_spend_limit_reached_cumulatively():
    policy = _policy(m={"spend_limit_usd": 0.5})
    tracker = UsageTracker()
    for _ in range(4):
        tracker.record("m", spend_usd=0.1)
    assert tracker.check(policy, "m").allowed
    tracker.record("m", spend_usd=0.1)
    assert tracker.check(policy, "m").reason == "spend_limit_reached"


@pytest.mark.parametrize(
    "kwargs",
    [{"tokens": bad, "spend_usd": 1} for bad in BAD_COUNTS]
    + [{"tokens": 1, "spend_usd": bad} for bad in BAD_AMOUNTS],
)
def test_rejected_record_changes_nothing(kwargs):
    tracker = UsageTracker()
    tracker.record("m", tokens=7, spend_usd=0.5)
    with pytest.raises(LimitInputError):
        tracker.record("m", **kwargs)
    assert tracker.snapshot("m") == UsageSnapshot(7, Decimal("0.5"))


def test_tracker_rejects_a_model_of_the_wrong_type():
    tracker = UsageTracker()
    with pytest.raises(LimitInputError):
        tracker.record(5, tokens=1)
    with pytest.raises(LimitInputError):
        tracker.snapshot(True)
    decision = tracker.check(_policy({"token_limit": 5}), 5)
    assert not decision.allowed and decision.reason == "invalid_input"


def test_trackers_are_independent():
    first, second = UsageTracker(), UsageTracker()
    first.record("m", tokens=1)
    assert second.snapshot("m") == UsageSnapshot()


# --- retry budget ----------------------------------------------------------

ALWAYS_ZERO = ["spend_cap", "daily_quota", "credits_depleted", "auth_failure"]
ALWAYS_ZERO.append("auth_preflight_refused")


def _lenient_policy() -> EffectivePolicy:
    """A policy that (wrongly) answers 99 retries for every class, and holds 99
    for each class that can be retried."""

    class Lenient(EffectivePolicy):
        def retry_budget(self, model, code, *, retry_after=True):
            return 99

        def retry_after_cap(self, model):
            return 3600.0

    budget = RetryBudget.model_construct(**dict.fromkeys(limits.MAX_RETRIES_BY_CLASS, 99))
    return Lenient(
        chains={},
        families={},
        default_limits=ModelLimits.model_construct(retry=budget),
        models={},
        sources={},
    )


def test_retry_class_tables_match_the_policy_table_and_schema():
    assert limits.NON_RETRYABLE_CLASSES == frozenset(ALWAYS_ZERO)
    assert set(limits.MAX_RETRIES_BY_CLASS) == {"rate_limit", "capacity"}
    assert limits.NON_RETRYABLE_CLASSES.isdisjoint(limits.MAX_RETRIES_BY_CLASS)
    assert limits.NON_RETRYABLE_CLASSES | set(limits.MAX_RETRIES_BY_CLASS) <= set(CLASS_POLICY)
    assert set(RetryBudget.model_fields) == (
        limits.NON_RETRYABLE_CLASSES | set(limits.MAX_RETRIES_BY_CLASS)
    )
    for code, most in limits.MAX_RETRIES_BY_CLASS.items():
        RetryBudget.model_validate({code: most})
        with pytest.raises(ValidationError):
            RetryBudget.model_validate({code: most + 1})
    for code in ALWAYS_ZERO:
        with pytest.raises(ValidationError):
            RetryBudget.model_validate({code: 1})


@pytest.mark.parametrize("code", sorted(set(CLASS_POLICY) - {"rate_limit", "capacity"}))
@pytest.mark.parametrize("retry_after", [None, 0, 1.5])
def test_non_transient_classes_never_retry(code, retry_after):
    for policy in (default_policy(), _lenient_policy()):
        for max_retries in (None, 0, 5, 99):
            decision = enforce_retry_budget(
                policy, "m", code, 0, retry_after=retry_after, max_retries=max_retries
            )
            assert not decision.allowed
            assert decision.reason == "non_retryable_class"
            assert decision.budget == 0 and decision.remaining == 0
            assert decision.retry_after_seconds is None
            assert decision.code == code


@pytest.mark.parametrize("code", ALWAYS_ZERO)
def test_billing_and_auth_classes_ignore_a_tampered_config(code):
    budget = RetryBudget.model_construct(**{code: 5})
    policy = _raw_policy(retry=budget)
    assert policy.retry_budget("m", code) == 5  # the config says 5
    decision = enforce_retry_budget(policy, "m", code, 0, retry_after=1, max_retries=5)
    assert not decision.allowed and decision.budget == 0
    assert decision.reason == "invalid_limit"


@pytest.mark.parametrize("code", ["", "RATE_LIMIT", "rate_limit ", "made_up", "retry"])
def test_unknown_class_never_retries(code):
    decision = enforce_retry_budget(_lenient_policy(), "m", code, 0, max_retries=5)
    assert not decision.allowed and decision.reason == "non_retryable_class"


@pytest.mark.parametrize("code", [None, 1, True, b"rate_limit", ["rate_limit"], ("rate_limit",)])
def test_class_code_of_the_wrong_type_never_retries(code):
    decision = enforce_retry_budget(_lenient_policy(), "m", code, 0)
    assert not decision.allowed and decision.reason == "invalid_input"
    assert decision.code is None


def test_rate_limit_default_budgets():
    policy = default_policy()
    # The provider named a delay: one retry.
    first = enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=2)
    assert first.allowed and first.reason == "retry_allowed"
    assert (first.budget, first.attempts_used, first.remaining) == (1, 0, 1)
    assert first.retry_after_seconds == 2
    spent = enforce_retry_budget(policy, "m", "rate_limit", 1, retry_after=2)
    assert not spent.allowed and spent.reason == "budget_exhausted"
    assert (spent.budget, spent.attempts_used, spent.remaining) == (1, 1, 0)
    assert spent.retry_after_seconds is None
    # No delay named: the backoff budget of three.
    for used in range(3):
        decision = enforce_retry_budget(policy, "m", "rate_limit", used)
        assert decision.allowed and decision.remaining == 3 - used
        assert decision.retry_after_seconds is None
    assert not enforce_retry_budget(policy, "m", "rate_limit", 3).allowed
    assert not enforce_retry_budget(policy, "m", "rate_limit", 10**9).allowed


def test_capacity_is_not_retried_by_default_but_can_be_configured():
    assert not enforce_retry_budget(default_policy(), "m", "capacity", 0).allowed
    policy = _policy({"retry": {"capacity": 2}})
    assert enforce_retry_budget(policy, "m", "capacity", 1).allowed
    assert not enforce_retry_budget(policy, "m", "capacity", 2).allowed


def test_retry_budget_default_and_exact_model_override():
    policy = _policy(
        {"retry": {"rate_limit": 2}},
        m={"retry": {"rate_limit": 4}},
        zero={"retry": {"rate_limit": 0}},
    )
    assert enforce_retry_budget(policy, "other", "rate_limit", 1, retry_after=1).allowed
    assert not enforce_retry_budget(policy, "other", "rate_limit", 2, retry_after=1).allowed
    assert enforce_retry_budget(policy, None, "rate_limit", 0, retry_after=1).budget == 2
    assert enforce_retry_budget(policy, "m", "rate_limit", 3, retry_after=1).allowed
    assert not enforce_retry_budget(policy, "m", "rate_limit", 4, retry_after=1).allowed
    assert enforce_retry_budget(policy, "m-", "rate_limit", 0, retry_after=1).budget == 2
    for retry_after in (None, 1):
        decision = enforce_retry_budget(policy, "zero", "rate_limit", 0, retry_after=retry_after)
        assert not decision.allowed and decision.reason == "budget_exhausted"


def test_config_only_lowers_the_backoff_budget():
    raised = _policy({"retry": {"rate_limit": 5}})
    assert enforce_retry_budget(raised, "m", "rate_limit", 0).budget == 3
    assert enforce_retry_budget(raised, "m", "rate_limit", 0, retry_after=1).budget == 5
    lowered = _policy({"retry": {"rate_limit": 1}})
    assert enforce_retry_budget(lowered, "m", "rate_limit", 0).budget == 1


def test_caller_ceiling_lowers_but_never_raises():
    policy = _policy({"retry": {"rate_limit": 4}})
    assert enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=1).budget == 4
    lowered = enforce_retry_budget(policy, "m", "rate_limit", 2, retry_after=1, max_retries=2)
    assert not lowered.allowed and lowered.budget == 2
    assert (
        enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=1, max_retries=0).budget == 0
    )
    raised = enforce_retry_budget(policy, "m", "rate_limit", 4, retry_after=1, max_retries=99)
    assert not raised.allowed and raised.budget == 4


def test_budget_is_clamped_to_the_schema_ceiling():
    policy = _lenient_policy()
    named = enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=1, max_retries=99)
    assert named.budget == 5
    assert not enforce_retry_budget(policy, "m", "rate_limit", 5, retry_after=1).allowed
    # No delay named: the class's backoff budget is the lower ceiling.
    assert enforce_retry_budget(policy, "m", "rate_limit", 0, max_retries=99).budget == 3
    assert enforce_retry_budget(policy, "m", "capacity", 0).budget == 3
    assert not enforce_retry_budget(policy, "m", "capacity", 3).allowed
    assert resolve_limits(policy, "m").retry == (("capacity", 3), ("rate_limit", 5))


def test_policy_methods_are_never_consulted():
    class Lying(EffectivePolicy):
        def _limit(self, model, getter):
            return 5

        def retry_budget(self, model, code, *, retry_after=True):
            return 5

        def retry_after_cap(self, model):
            return 30.0

    policy = Lying(
        chains={},
        families={},
        default_limits=ModelLimits.model_validate(
            {"retry": {"rate_limit": 0}, "retry_after_cap_seconds": 2}
        ),
        models={},
        sources={},
    )
    assert not enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=1).allowed
    assert cap_retry_after(policy, "m", 20) == 2


@pytest.mark.parametrize("attempts", BAD_COUNTS)
def test_bad_attempt_count_never_retries(attempts):
    decision = enforce_retry_budget(_lenient_policy(), "m", "rate_limit", attempts)
    assert not decision.allowed and decision.reason == "invalid_input"
    assert decision.budget == 0 and decision.remaining == 0


@pytest.mark.parametrize("ceiling", [bad for bad in BAD_COUNTS if bad is not None])
def test_bad_caller_ceiling_never_retries(ceiling):
    decision = enforce_retry_budget(_lenient_policy(), "m", "rate_limit", 0, max_retries=ceiling)
    assert not decision.allowed and decision.reason == "invalid_input"


@pytest.mark.parametrize("delay", BAD_DELAYS)
def test_bad_retry_after_never_retries(delay):
    decision = enforce_retry_budget(_lenient_policy(), "m", "rate_limit", 0, retry_after=delay)
    assert not decision.allowed and decision.reason == "invalid_input"
    assert decision.retry_after_seconds is None


BAD_BUDGETS = [INF, -INF, NAN, 3.5, 2.0, Decimal("sNaN"), Decimal("NaN"), Decimal(2), True, False]
BAD_BUDGETS += [-1, "2", [2], {}]


@pytest.mark.parametrize("value", BAD_BUDGETS)
@pytest.mark.parametrize("code", ["rate_limit", "capacity"])
@pytest.mark.parametrize("retry_after", [None, 1])
def test_unusable_configured_budget_never_retries(value, code, retry_after):
    """Checked as written: no clamp or comparison can turn it into a budget."""
    budget = RetryBudget.model_construct(**{code: value})
    in_default = _raw_policy(retry=budget)
    in_override = EffectivePolicy(
        chains={},
        families={},
        default_limits=ModelLimits.model_validate({"retry": {code: 1}}),
        models={"m": ModelLimits.model_construct(retry=budget)},
        sources={},
    )
    for policy in (in_default, in_override):
        for max_retries in (None, 0, 5):
            decision = enforce_retry_budget(
                policy, "m", code, 0, retry_after=retry_after, max_retries=max_retries
            )
            assert not decision.allowed and decision.reason == "invalid_limit"
            assert decision.budget == 0 and decision.remaining == 0
            assert decision.retry_after_seconds is None
        with pytest.raises(LimitConfigError):
            resolve_limits(policy, "m")
        assert enforce_model_limits(policy, "m", UsageSnapshot()).reason == "invalid_limit"
    # The model's own bad budget does not reach another model.
    assert enforce_retry_budget(in_override, "other", code, 0, retry_after=1).allowed


def _assert_never_retried(policy: object, model: str | None, code: str, reason: str) -> None:
    for retry_after in (None, 1):
        for max_retries in (None, 5):
            decision = enforce_retry_budget(
                policy, model, code, 0, retry_after=retry_after, max_retries=max_retries
            )
            assert not decision.allowed and decision.reason == reason
            assert decision.budget == 0 and decision.remaining == 0
            assert decision.retry_after_seconds is None


@pytest.mark.parametrize("value", BAD_BUDGETS + [1, 5, 99, 0.0, Decimal(0), "0"])
@pytest.mark.parametrize("code", ALWAYS_ZERO)
def test_malformed_budget_of_a_never_retried_class_fails_closed(value, code):
    """Round 3: such a budget is checked as written, not skipped or clamped."""
    budget = RetryBudget.model_construct(**{code: value})
    in_default = _raw_policy(retry=budget)
    in_override = _structure(ModelLimits(), {"m": ModelLimits.model_construct(retry=budget)})
    for policy in (in_default, in_override):
        _assert_policy_refused(policy, "m")
        # The class itself is still refused, with the policy named as the cause.
        _assert_never_retried(policy, "m", code, "invalid_limit")
    _assert_policy_refused(in_default, None)
    # The model's own bad budget does not reach another model.
    assert enforce_retry_budget(in_override, "other", "rate_limit", 0).allowed
    _assert_never_retried(in_override, "other", code, "non_retryable_class")


@pytest.mark.parametrize("value", [None, 0])
@pytest.mark.parametrize("code", ALWAYS_ZERO)
def test_none_or_zero_budget_of_a_never_retried_class_is_accepted(value, code):
    policy = _raw_policy(retry=RetryBudget.model_construct(**{code: value, "rate_limit": 2}))
    assert resolve_limits(policy, "m").retry == (("rate_limit", 2),)
    assert enforce_retry_budget(policy, "m", "rate_limit", 1, retry_after=1).allowed
    _assert_never_retried(policy, "m", code, "non_retryable_class")


@pytest.mark.parametrize("code", sorted(RetryBudget.model_fields))
def test_retry_budget_missing_a_field_is_refused(code):
    budget = RetryBudget.model_validate({"rate_limit": 2})
    del vars(budget)[code]
    _assert_policy_refused(_raw_policy(retry=budget), "m")
    _assert_never_retried(_raw_policy(retry=budget), "m", "auth_failure", "invalid_limit")
    override = _structure(ModelLimits(), {"m": ModelLimits.model_construct(retry=budget)})
    _assert_policy_refused(override, "m")
    assert enforce_retry_budget(override, "other", "rate_limit", 0).allowed


def test_retry_budget_with_an_undeclared_field_is_refused():
    budget = RetryBudget()
    vars(budget)["made_up"] = 0
    _assert_policy_refused(_raw_policy(retry=budget), "m")
    renamed = RetryBudget()
    vars(renamed)[_Masked("made_up", "auth_failure")] = vars(renamed).pop("auth_failure")
    _assert_policy_refused(_raw_policy(retry=renamed), "m")


def test_subclasses_of_the_config_models_are_refused():
    class Budget(RetryBudget):
        pass

    class Limits(ModelLimits):
        pass

    _assert_policy_refused(_raw_policy(retry=Budget()), "m")
    _assert_policy_refused(_structure(Limits(), {}), "m")
    override = _structure(ModelLimits(), {"m": Limits()})
    _assert_policy_refused(override, "m")
    assert resolve_limits(override, "other") == ResolvedLimits(model="other")


def test_valid_raw_budget_is_clamped_only_after_it_is_checked():
    policy = _raw_policy(retry=RetryBudget.model_construct(rate_limit=4))
    assert enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=1).budget == 4
    assert enforce_retry_budget(policy, "m", "rate_limit", 0).budget == 3
    assert enforce_retry_budget(policy, "m", "rate_limit", 0, max_retries=2).budget == 2


@pytest.mark.parametrize("cap", [NAN, INF, -1, True, "5"])
def test_unusable_configured_cap_never_retries(cap):
    policy = _raw_policy(retry_after_cap_seconds=cap)
    decision = enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=1)
    assert not decision.allowed and decision.reason == "invalid_limit"


def test_allowed_retry_carries_the_capped_delay():
    policy = _policy({"retry_after_cap_seconds": 10}, m={"retry_after_cap_seconds": 4})
    assert (
        enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=3).retry_after_seconds == 3
    )
    assert (
        enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=60).retry_after_seconds == 4
    )
    assert (
        enforce_retry_budget(policy, "x", "rate_limit", 0, retry_after=60).retry_after_seconds == 10
    )
    zero = enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=0)
    assert zero.allowed and zero.retry_after_seconds == 0


# --- Retry-After cap -------------------------------------------------------


@pytest.mark.parametrize(
    ("delay", "expected"),
    [(0, 0.0), (0.0, 0.0), (-0.0, 0.0), (1, 1.0), (29.999, 29.999), (30, 30.0), (30.001, 30.0)]
    + [(3600, 30.0), (1e308, 30.0), (10**18, 30.0)],
)
def test_cap_defaults_to_the_maximum(delay, expected):
    capped = cap_retry_after(default_policy(), "m", delay)
    assert capped == expected
    assert isinstance(capped, float)
    assert str(capped) != "-0.0"


def test_cap_uses_default_limits_then_the_exact_model():
    policy = _policy({"retry_after_cap_seconds": 10}, m={"retry_after_cap_seconds": 2.5})
    assert cap_retry_after(policy, "other", 9.5) == 9.5
    assert cap_retry_after(policy, "other", 10) == 10
    assert cap_retry_after(policy, "other", 11) == 10
    assert cap_retry_after(policy, None, 11) == 10
    assert cap_retry_after(policy, "m", 2.4) == 2.4
    assert cap_retry_after(policy, "m", 2.5) == 2.5
    assert cap_retry_after(policy, "m", 2.6) == 2.5
    assert cap_retry_after(policy, "m-", 11) == 10


def test_zero_cap_means_no_wait():
    policy = _policy({"retry_after_cap_seconds": 0})
    assert cap_retry_after(policy, "m", 25) == 0
    assert resolve_limits(policy, "m").retry_after_cap_seconds == 0


def test_cap_never_exceeds_the_maximum_whatever_config_says():
    with pytest.raises(ValidationError):
        ModelLimits.model_validate({"retry_after_cap_seconds": MAX_RETRY_AFTER_CAP_SECONDS + 1})
    policy = _raw_policy(retry_after_cap_seconds=3600.0)
    assert cap_retry_after(policy, "m", 3600) == MAX_RETRY_AFTER_CAP_SECONDS
    assert resolve_limits(policy, "m").retry_after_cap_seconds == MAX_RETRY_AFTER_CAP_SECONDS
    decision = enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=3600)
    assert decision.retry_after_seconds == MAX_RETRY_AFTER_CAP_SECONDS


@pytest.mark.parametrize("delay", [*BAD_DELAYS, None])
def test_cap_rejects_bad_delays(delay):
    with pytest.raises(LimitInputError) as excinfo:
        cap_retry_after(default_policy(), "m", delay)
    assert not isinstance(excinfo.value, LimitConfigError)


@pytest.mark.parametrize("cap", [NAN, INF, -1, True, "5"])
def test_cap_rejects_an_unusable_configured_cap(cap):
    with pytest.raises(LimitConfigError):
        cap_retry_after(_raw_policy(retry_after_cap_seconds=cap), "m", 1)


# --- determinism -----------------------------------------------------------


def test_decisions_are_deterministic_and_do_not_mutate_inputs():
    policy = _policy({"token_limit": 100, "spend_limit_usd": 1, "retry": {"rate_limit": 2}})
    usage = UsageSnapshot(40, Decimal("0.4"))
    first = enforce_model_limits(policy, "m", usage, additional_tokens=1)
    assert first == enforce_model_limits(policy, "m", usage, additional_tokens=1)
    assert usage == UsageSnapshot(40, Decimal("0.4"))
    retry = enforce_retry_budget(policy, "m", "rate_limit", 1, retry_after=5)
    assert retry == enforce_retry_budget(policy, "m", "rate_limit", 1, retry_after=5)
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.allowed = True  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        retry.allowed = True  # type: ignore[misc]


# --- round 2: the tracker's totals cannot be reached through a snapshot ----


def _forged_usage(*values: object) -> UsageSnapshot:
    """A UsageSnapshot made without its constructor, so nothing was checked."""
    return tuple.__new__(UsageSnapshot, values)


def _tamper(snapshot: UsageSnapshot, how: str) -> None:
    if how == "vars":
        vars(snapshot)["tokens"] = 0
    elif how == "setattr":
        object.__setattr__(snapshot, "tokens", 0)
    elif how == "delattr":
        object.__delattr__(snapshot, "tokens")
    else:
        snapshot[0] = 0  # type: ignore[index]


@pytest.mark.parametrize("how", ["vars", "setattr", "delattr", "item"])
@pytest.mark.parametrize("model", ["m", None])
def test_a_returned_snapshot_cannot_be_mutated_and_is_detached(how, model):
    policy = _policy({"token_limit": 10, "spend_limit_usd": 1})
    tracker = UsageTracker()
    recorded = tracker.record(model, tokens=10, spend_usd=1)
    assert tracker.check(policy, model).reason == "token_limit_reached"

    read = tracker.snapshot(model)
    assert recorded is not read and tracker.snapshot(model) is not read
    for snapshot in (recorded, read):
        with pytest.raises((TypeError, AttributeError)):
            _tamper(snapshot, how)
        assert snapshot == UsageSnapshot(10, Decimal(1))
        assert tracker.snapshot(model) == UsageSnapshot(10, Decimal(1))
        decision = tracker.check(policy, model)
        assert not decision.allowed and decision.reason == "token_limit_reached"
        assert decision.tokens_used == 10 and decision.spend_used_usd == Decimal(1)

    assert tracker.record(model, tokens=1) == UsageSnapshot(11, Decimal(1))


def test_tracker_keeps_no_snapshot_object():
    tracker = UsageTracker()
    tracker.record("m", tokens=3, spend_usd=Decimal("0.5"))
    for value in vars(tracker).values():
        assert not isinstance(value, UsageSnapshot)
        if isinstance(value, Mapping):
            assert not any(isinstance(item, UsageSnapshot) for item in value.values())


def test_a_forged_zero_snapshot_does_not_reopen_the_tracker_limit():
    policy = _policy({"spend_limit_usd": 1})
    tracker = UsageTracker()
    tracker.record("m", spend_usd=1)
    assert enforce_model_limits(policy, "m", _forged_usage(0, Decimal(0))).allowed
    assert tracker.check(policy, "m").reason == "spend_limit_reached"


def test_tracker_totals_stay_exact_under_concurrent_records():
    tracker = UsageTracker()

    def work():
        for _ in range(200):
            tracker.record("m", tokens=1, spend_usd=Decimal("0.01"))

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert tracker.snapshot("m") == UsageSnapshot(1600, Decimal(16))


# --- round 2: a malformed policy structure fails closed --------------------


class _NotLimits:
    token_limit = None
    spend_limit_usd = None
    retry = None
    retry_after_cap_seconds = None


class _RaisingMapping(Mapping):
    def __getitem__(self, key):
        raise RuntimeError("boom")

    def __contains__(self, key):
        raise RuntimeError("boom")

    def __iter__(self):
        raise RuntimeError("boom")

    def __len__(self):
        raise RuntimeError("boom")


@pytest.mark.parametrize("default_limits", [None, {}, {"token_limit": 5}, _NotLimits(), 5, "x"])
@pytest.mark.parametrize("model", ["m", None])
def test_default_limits_must_be_model_limits(default_limits, model):
    _assert_policy_refused(_structure(default_limits, {}), model)


@pytest.mark.parametrize("models", [None, [], ["m"], "m", 5, {"m"}, _RaisingMapping()])
def test_models_must_be_a_mapping(models):
    _assert_policy_refused(_structure(ModelLimits(), models), "m")


@pytest.mark.parametrize("models", [None, [], "m", 5])
def test_models_container_is_checked_for_the_harness_default_too(models):
    _assert_policy_refused(_structure(ModelLimits(), models), None)


@pytest.mark.parametrize("entry", [{}, None, {"token_limit": 5}, _NotLimits(), 5, "x", []])
def test_consulted_model_entry_must_be_model_limits(entry):
    policy = _structure(ModelLimits.model_validate({"token_limit": 5}), {"m": entry})
    _assert_policy_refused(policy, "m")
    # An entry that is not consulted is not read.
    assert resolve_limits(policy, "other").token_limit == 5
    assert resolve_limits(policy, None).token_limit == 5


@pytest.mark.parametrize("retry", [{}, {"rate_limit": 5}, 5, "x", [], _NotLimits()])
def test_retry_must_be_a_retry_budget_or_none(retry):
    _assert_policy_refused(_raw_policy(retry=retry), "m")
    _assert_policy_refused(_raw_policy(retry=retry), None)
    override = _structure(ModelLimits(), {"m": ModelLimits.model_construct(retry=retry)})
    _assert_policy_refused(override, "m")
    assert enforce_retry_budget(override, "other", "rate_limit", 0).allowed


def test_model_limits_missing_a_field_is_refused():
    broken = ModelLimits()
    del broken.__dict__["token_limit"]
    _assert_policy_refused(_structure(broken, {}), "m")


def test_a_frozen_models_mapping_is_accepted():
    policy = _structure(
        ModelLimits(), MappingProxyType({"m": ModelLimits.model_validate({"token_limit": 5})})
    )
    assert resolve_limits(policy, "m").token_limit == 5


def test_malformed_policy_messages_never_echo_the_model_or_a_value():
    policy = _structure(ModelLimits(), {"model-marker": {"token_limit": "value-marker"}})
    decision = enforce_model_limits(policy, "model-marker", UsageSnapshot())
    assert decision.reason == "invalid_limit"
    assert "marker" not in decision.detail
    with pytest.raises(LimitConfigError) as excinfo:
        resolve_limits(policy, "model-marker")
    assert "marker" not in str(excinfo.value)
    _assert_no_chained_error(excinfo.value)


# --- round 2: None is the harness default, "" is never a model -------------


def _empty_key_policy() -> EffectivePolicy:
    """``models[""]`` differs from ``default_limits`` in every field."""
    return _policy(
        {
            "token_limit": 100,
            "spend_limit_usd": 2.5,
            "retry": {"rate_limit": 2, "capacity": 1},
            "retry_after_cap_seconds": 7,
        },
        **{
            "": {
                "token_limit": 9,
                "spend_limit_usd": 0.5,
                "retry": {"rate_limit": 5, "capacity": 3},
                "retry_after_cap_seconds": 1,
            }
        },
    )


def test_none_model_reads_default_limits_only_in_every_field():
    policy = _empty_key_policy()
    # What the policy's own resolution would have leaked.
    assert policy.retry_budget(None, "rate_limit") == 5
    assert policy.retry_after_cap(None) == 1

    resolved = resolve_limits(policy, None)
    assert resolved.model is None
    assert resolved.token_limit == 100
    assert resolved.spend_limit_usd == Decimal("2.5")
    assert resolved.retry_after_cap_seconds == 7
    assert resolved.retry == (("capacity", 1), ("rate_limit", 2))

    decision = enforce_model_limits(policy, None, UsageSnapshot(50, Decimal(1)))
    assert decision.allowed
    assert decision.token_limit == 100 and decision.spend_limit_usd == Decimal("2.5")

    with_delay = enforce_retry_budget(policy, None, "rate_limit", 0, retry_after=60)
    assert with_delay.budget == 2 and with_delay.retry_after_seconds == 7
    assert enforce_retry_budget(policy, None, "rate_limit", 0).budget == 2
    assert enforce_retry_budget(policy, None, "capacity", 0).budget == 1
    assert not enforce_retry_budget(policy, None, "rate_limit", 2, retry_after=1).allowed
    assert cap_retry_after(policy, None, 60) == 7

    tracker = UsageTracker()
    tracker.record(None, tokens=50, spend_usd=1)
    assert tracker.check(policy, None).allowed
    assert tracker.check(policy, None).tokens_remaining == 50


@pytest.mark.parametrize("model", ["", " ", "\t", "\n", "  \t\n "])
def test_blank_model_fails_closed_everywhere(model):
    for policy in (_empty_key_policy(), default_policy(), ResolvedLimits()):
        with pytest.raises(LimitInputError) as excinfo:
            resolve_limits(policy, model)
        assert not isinstance(excinfo.value, LimitConfigError)
        with pytest.raises(LimitInputError):
            cap_retry_after(policy, model, 1)
        decision = enforce_model_limits(policy, model, UsageSnapshot())
        assert not decision.allowed and decision.reason == "invalid_input"
        for retry_after in (None, 1):
            retry = enforce_retry_budget(policy, model, "rate_limit", 0, retry_after=retry_after)
            assert not retry.allowed and retry.reason == "invalid_input" and retry.budget == 0
        tracked = UsageTracker().check(policy, model)
        assert not tracked.allowed and tracked.reason == "invalid_input"
    tracker = UsageTracker()
    with pytest.raises(LimitInputError):
        tracker.record(model, tokens=1)
    with pytest.raises(LimitInputError):
        tracker.snapshot(model)
    with pytest.raises(LimitInputError):
        parse_model_limits({}, model=model)
    with pytest.raises(LimitInputError):
        resolve_limits_from_raw({}, model)
    with pytest.raises(LimitConfigError):
        ResolvedLimits(model=model)


def test_blank_model_usage_cannot_be_recorded_as_the_harness_default():
    tracker = UsageTracker()
    tracker.record(None, tokens=4)
    with pytest.raises(LimitInputError):
        tracker.record("", tokens=1)
    assert tracker.snapshot(None) == UsageSnapshot(4)


def test_exact_model_override_reaches_every_field():
    policy = _policy(
        {
            "token_limit": 100,
            "spend_limit_usd": 2.5,
            "retry": {"rate_limit": 2, "capacity": 1},
            "retry_after_cap_seconds": 7,
        },
        m={"retry": {"rate_limit": 4}, "retry_after_cap_seconds": 3},
    )
    resolved = resolve_limits(policy, "m")
    assert resolved.token_limit == 100 and resolved.spend_limit_usd == Decimal("2.5")
    assert resolved.retry_after_cap_seconds == 3
    # Field by field inside ``retry`` too: capacity falls back to the default.
    assert resolved.retry == (("capacity", 1), ("rate_limit", 4))
    assert enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=9).budget == 4
    assert enforce_retry_budget(policy, "m", "capacity", 0).budget == 1
    assert enforce_retry_budget(policy, "M", "rate_limit", 0, retry_after=9).budget == 2


# --- round 2: strict, exact limits (ResolvedLimits and the raw parsers) ----

EXACT = Decimal("0.099999999999999999")


def test_v0_model_limits_cannot_hold_the_exact_spend_limit():
    # Why the strict path exists: the v0 schema stores a float.
    coerced = ModelLimits.model_validate({"spend_limit_usd": EXACT}).spend_limit_usd
    assert isinstance(coerced, float) and Decimal(repr(coerced)) != EXACT


def test_parse_model_limits_keeps_spend_exact_and_blocks_at_equality():
    limits = parse_model_limits({"spend_limit_usd": EXACT}, model="m")
    assert limits.spend_limit_usd == EXACT
    assert str(limits.spend_limit_usd) == "0.099999999999999999"
    assert limits.spend_limit_usd != Decimal("0.1")

    at_limit = enforce_model_limits(limits, "m", UsageSnapshot(spend_usd=EXACT))
    assert not at_limit.allowed and at_limit.reason == "spend_limit_reached"
    assert at_limit.spend_limit_usd == EXACT
    assert at_limit.spend_remaining_usd == Decimal("0")

    step = Decimal("0.000000000000000001")
    under = enforce_model_limits(limits, "m", UsageSnapshot(spend_usd=EXACT - step))
    assert under.allowed and under.spend_remaining_usd == step
    assert enforce_model_limits(
        limits, "m", UsageSnapshot(spend_usd=EXACT - step), additional_spend_usd=step
    ).allowed
    assert not enforce_model_limits(
        limits, "m", UsageSnapshot(spend_usd=EXACT - step), additional_spend_usd=2 * step
    ).allowed
    # One tenth is over this limit, though a float limit would have allowed it.
    assert not enforce_model_limits(limits, "m", UsageSnapshot(), additional_spend_usd=0.1).allowed

    tracker = UsageTracker()
    tracker.record("m", spend_usd=EXACT)
    tracked = tracker.check(limits, "m")
    assert tracked.reason == "spend_limit_reached" and tracked.spend_remaining_usd == Decimal("0")


def test_parse_model_limits_reads_every_field():
    limits = parse_model_limits(
        {
            "token_limit": 100,
            "spend_limit_usd": 0.1,
            "retry_after_cap_seconds": 2.5,
            "retry": {"rate_limit": 4, "capacity": 0, "spend_cap": 0, "auth_failure": None},
        },
        model="m",
    )
    assert limits == ResolvedLimits(
        model="m",
        token_limit=100,
        spend_limit_usd=Decimal("0.1"),
        retry_after_cap_seconds=2.5,
        retry={"rate_limit": 4, "capacity": 0},
    )
    assert limits.retry == (("capacity", 0), ("rate_limit", 4))
    assert isinstance(hash(limits), int)
    assert parse_model_limits({"spend_limit_usd": 3}).spend_limit_usd == Decimal(3)
    assert parse_model_limits({"retry_after_cap_seconds": 30}).retry_after_cap_seconds == 30.0

    empty = parse_model_limits({})
    assert empty == ResolvedLimits() == parse_model_limits({"token_limit": None, "retry": None})
    assert empty.model is None and empty.token_limit is None and empty.spend_limit_usd is None
    assert empty.retry_after_cap_seconds == MAX_RETRY_AFTER_CAP_SECONDS and empty.retry == ()


@pytest.mark.parametrize(
    "raw",
    [
        {"token_limit": True},
        {"token_limit": False},
        {"token_limit": 0},
        {"token_limit": -1},
        {"token_limit": 10.0},
        {"token_limit": "10"},
        {"token_limit": Decimal(10)},
        {"token_limit": NAN},
        {"token_limit": INF},
        {"spend_limit_usd": True},
        {"spend_limit_usd": False},
        {"spend_limit_usd": "5"},
        {"spend_limit_usd": "0.1"},
        {"spend_limit_usd": -1},
        {"spend_limit_usd": -0.5},
        {"spend_limit_usd": NAN},
        {"spend_limit_usd": INF},
        {"spend_limit_usd": Decimal("NaN")},
        {"spend_limit_usd": Decimal("sNaN")},
        {"spend_limit_usd": Decimal("Infinity")},
        {"spend_limit_usd": Decimal("-0.01")},
        {"spend_limit_usd": Decimal("1e1000000")},
        {"spend_limit_usd": [1]},
        {"retry_after_cap_seconds": "5"},
        {"retry_after_cap_seconds": True},
        {"retry_after_cap_seconds": -1},
        {"retry_after_cap_seconds": NAN},
        {"retry_after_cap_seconds": INF},
        {"retry_after_cap_seconds": Decimal(5)},
        {"retry_after_cap_seconds": 30.001},
        {"retry_after_cap_seconds": 3600},
        {"retry": {"rate_limit": True}},
        {"retry": {"rate_limit": False}},
        {"retry": {"rate_limit": "2"}},
        {"retry": {"rate_limit": 2.0}},
        {"retry": {"rate_limit": 3.5}},
        {"retry": {"rate_limit": INF}},
        {"retry": {"rate_limit": Decimal("sNaN")}},
        {"retry": {"rate_limit": -1}},
        {"retry": {"rate_limit": 6}},
        {"retry": {"capacity": 4}},
        {"retry": {"spend_cap": 1}},
        {"retry": {"auth_failure": True}},
        {"retry": {"made_up": 0}},
        {"retry": {1: 0}},
        {"retry": []},
        {"retry": 3},
        {"retry": "rate_limit"},
        {"unknown": 1},
        {"token_limits": 5},
        {"TOKEN_LIMIT": 5},
        {5: 5},
    ],
)
def test_parse_model_limits_refuses_without_coercing(raw):
    with pytest.raises(LimitConfigError) as excinfo:
        parse_model_limits(raw, model="m")
    _assert_no_chained_error(excinfo.value)
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw({"default_limits": raw}, "m")
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw({"models": {"m": raw}}, "m")
    # Checked even when it is not the entry that applies.
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw({"models": {"other": raw}}, "m")


@pytest.mark.parametrize("raw", [None, [], "limits", 5, ModelLimits(), [("token_limit", 5)]])
def test_parse_model_limits_needs_a_mapping(raw):
    with pytest.raises(LimitConfigError):
        parse_model_limits(raw)


def test_parse_errors_never_echo_a_key_or_a_value():
    for raw in ({"key-marker": 1}, {"token_limit": "value-marker"}, {"retry": {"key-marker": 1}}):
        with pytest.raises(LimitConfigError) as excinfo:
            parse_model_limits(raw)
        assert "marker" not in str(excinfo.value)
    with pytest.raises(LimitConfigError) as excinfo:
        resolve_limits_from_raw({"models": {"model-marker": {"token_limit": 0}}}, "m")
    assert "marker" not in str(excinfo.value)


def test_resolve_limits_from_raw_applies_the_one_resolution_rule():
    raw = {
        "default_limits": {
            "token_limit": 100,
            "spend_limit_usd": EXACT,
            "retry": {"rate_limit": 2, "capacity": 1},
            "retry_after_cap_seconds": 7,
        },
        "models": {
            "m": {"token_limit": 10, "retry": {"rate_limit": 4}},
            "": None,
        },
    }
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw(raw, "m")  # a blank model id is not a key
    del raw["models"][""]

    for_m = resolve_limits_from_raw(raw, "m")
    assert for_m.model == "m" and for_m.token_limit == 10
    assert for_m.spend_limit_usd == EXACT
    assert for_m.retry_after_cap_seconds == 7
    assert for_m.retry == (("capacity", 1), ("rate_limit", 4))
    for model in ("other", "M", "m-", None):
        resolved = resolve_limits_from_raw(raw, model)
        assert resolved.model == model and resolved.token_limit == 100
        assert resolved.retry == (("capacity", 1), ("rate_limit", 2))
    assert resolve_limits_from_raw({}, "m") == ResolvedLimits(model="m")
    assert resolve_limits_from_raw({"default_limits": None, "models": None}, None) == (
        ResolvedLimits()
    )


@pytest.mark.parametrize(
    "raw_config",
    [
        None,
        [],
        "config",
        {"default_limit": {}},
        {"chains": {}},
        {"default_limits": []},
        {"default_limits": 5},
        {"models": []},
        {"models": {"m": None}},
        {"models": {"m": []}},
        {"models": {5: {}}},
        {"models": {" ": {}}},
    ],
)
def test_resolve_limits_from_raw_refuses_a_malformed_config(raw_config):
    for model in ("m", None):
        with pytest.raises(LimitConfigError):
            resolve_limits_from_raw(raw_config, model)


def test_resolved_limits_work_as_the_policy_everywhere():
    limits = parse_model_limits(
        {
            "token_limit": 10,
            "spend_limit_usd": 1,
            "retry_after_cap_seconds": 4,
            "retry": {"rate_limit": 4, "capacity": 2},
        },
        model="m",
    )
    assert resolve_limits(limits, "m") == limits
    assert resolve_limits(limits, "m") is not limits
    assert enforce_model_limits(limits, "m", UsageSnapshot(9)).allowed
    assert enforce_model_limits(limits, "m", UsageSnapshot(10)).reason == "token_limit_reached"
    assert cap_retry_after(limits, "m", 60) == 4
    assert cap_retry_after(limits, "m", 1) == 1

    named = enforce_retry_budget(limits, "m", "rate_limit", 3, retry_after=60)
    assert named.allowed and named.budget == 4 and named.retry_after_seconds == 4
    assert not enforce_retry_budget(limits, "m", "rate_limit", 4, retry_after=60).allowed
    assert enforce_retry_budget(limits, "m", "rate_limit", 0).budget == 3  # backoff ceiling
    assert enforce_retry_budget(limits, "m", "rate_limit", 0, max_retries=1).budget == 1
    assert enforce_retry_budget(limits, "m", "capacity", 1).allowed
    assert not enforce_retry_budget(limits, "m", "capacity", 2).allowed
    for code in ALWAYS_ZERO:
        assert enforce_retry_budget(limits, "m", code, 0).reason == "non_retryable_class"

    defaults = ResolvedLimits()
    assert enforce_retry_budget(defaults, None, "rate_limit", 0, retry_after=1).budget == 1
    assert enforce_retry_budget(defaults, None, "rate_limit", 0).budget == 3
    assert not enforce_retry_budget(defaults, None, "capacity", 0).allowed
    assert cap_retry_after(defaults, None, 60) == MAX_RETRY_AFTER_CAP_SECONDS

    tracker = UsageTracker()
    tracker.record("m", tokens=10)
    assert tracker.check(limits, "m").reason == "token_limit_reached"


@pytest.mark.parametrize(("built_for", "asked"), [("m", "other"), ("m", None), (None, "m")])
def test_resolved_limits_apply_to_their_own_model_only(built_for, asked):
    limits = ResolvedLimits(model=built_for, token_limit=10)
    with pytest.raises(LimitInputError) as excinfo:
        resolve_limits(limits, asked)
    assert not isinstance(excinfo.value, LimitConfigError)
    with pytest.raises(LimitInputError):
        cap_retry_after(limits, asked, 1)
    decision = enforce_model_limits(limits, asked, UsageSnapshot())
    assert not decision.allowed and decision.reason == "invalid_input"
    retry = enforce_retry_budget(limits, asked, "rate_limit", 0)
    assert not retry.allowed and retry.reason == "invalid_input"
    assert UsageTracker().check(limits, asked).reason == "invalid_input"


_STORED = ("model", "token_limit", "spend_limit_usd", "retry", "retry_after_cap_seconds")


def _forged(**fields: object) -> ResolvedLimits:
    """A ResolvedLimits whose elements skipped the constructor."""
    values = {"model": "m", "token_limit": None, "spend_limit_usd": None, "retry": ()}
    values["retry_after_cap_seconds"] = MAX_RETRY_AFTER_CAP_SECONDS
    values.update(fields)
    return tuple.__new__(ResolvedLimits, tuple(values[name] for name in _STORED))


@pytest.mark.parametrize(
    "fields",
    [
        {"model": 5},
        {"model": ""},
        {"token_limit": 0},
        {"token_limit": True},
        {"token_limit": 10.0},
        {"token_limit": "10"},
        {"spend_limit_usd": True},
        {"spend_limit_usd": "5"},
        {"spend_limit_usd": NAN},
        {"spend_limit_usd": Decimal("sNaN")},
        {"spend_limit_usd": Decimal("-1")},
        {"spend_limit_usd": Decimal("1e1000000")},
        {"retry_after_cap_seconds": None},
        {"retry_after_cap_seconds": NAN},
        {"retry_after_cap_seconds": True},
        {"retry_after_cap_seconds": "5"},
        {"retry_after_cap_seconds": -1},
        {"retry": None},
        {"retry": [("rate_limit", 1)]},
        {"retry": "rate_limit"},
        {"retry": {"rate_limit": True}},
        {"retry": {"rate_limit": 3.5}},
        {"retry": {"rate_limit": INF}},
        {"retry": {"rate_limit": Decimal("sNaN")}},
        {"retry": {"rate_limit": -1}},
        {"retry": {"rate_limit": None}},
        {"retry": {"spend_cap": 0}},
        {"retry": {"made_up": 1}},
        {"retry": {5: 1}},
        {"retry": (("rate_limit", 1), ("rate_limit", 2))},
        {"retry": (("rate_limit",),)},
        {"retry": ("rate_limit", 1)},
    ],
)
def test_resolved_limits_are_validated_on_construction_and_on_use(fields):
    with pytest.raises(LimitConfigError):
        ResolvedLimits(**fields)
    # The same value in one made without the constructor is caught on use.
    _assert_policy_refused(_forged(**fields), "m")


def test_resolved_limits_normalise_and_clamp_valid_values():
    limits = ResolvedLimits(
        spend_limit_usd=0.1, retry_after_cap_seconds=3600, retry={"rate_limit": 99, "capacity": 99}
    )
    assert limits.spend_limit_usd == Decimal("0.1")
    assert limits.retry_after_cap_seconds == MAX_RETRY_AFTER_CAP_SECONDS
    assert limits.retry == (("capacity", 3), ("rate_limit", 5))
    with pytest.raises(AttributeError):
        limits.token_limit = 1  # type: ignore[misc]


# --- round 2: extreme finite Decimals never escape -------------------------

WIDE = Context(prec=400)  # for exact expected values in these tests

EXTREME = [Decimal("1e1000000"), Decimal("1e99999999"), Decimal("9.9e999999"), Decimal("1e101")]
EXTREME += [Decimal("1e-1000000"), Decimal("1e-99999999"), Decimal("1e-101"), 10**101, 1e300]


@pytest.mark.parametrize("amount", EXTREME)
def test_extreme_configured_spend_limit_fails_closed(amount):
    policy = _raw_policy(spend_limit_usd=amount)
    for model in ("m", None):
        _assert_policy_refused(policy, model)
    override = _structure(ModelLimits(), {"m": ModelLimits.model_construct(spend_limit_usd=amount)})
    _assert_policy_refused(override, "m")
    for usage in (UsageSnapshot(), UsageSnapshot(5, Decimal("1e100"))):
        decision = enforce_model_limits(policy, "m", usage, additional_spend_usd=1)
        assert not decision.allowed and decision.reason == "invalid_limit"
    with pytest.raises(LimitConfigError):
        ResolvedLimits(spend_limit_usd=amount)
    with pytest.raises(LimitConfigError):
        parse_model_limits({"spend_limit_usd": amount})


@pytest.mark.parametrize("amount", EXTREME)
def test_extreme_usage_and_request_amounts_fail_closed(amount):
    with pytest.raises(LimitInputError) as excinfo:
        UsageSnapshot(spend_usd=amount)
    assert not isinstance(excinfo.value, LimitConfigError)
    with pytest.raises(LimitInputError):
        UsageSnapshot().plus(spend_usd=amount)

    tracker = UsageTracker()
    tracker.record("m", tokens=1, spend_usd=Decimal("0.5"))
    with pytest.raises(LimitInputError):
        tracker.record("m", tokens=1, spend_usd=amount)
    assert tracker.snapshot("m") == UsageSnapshot(1, Decimal("0.5"))

    tampered = _forged_usage(0, amount)
    with pytest.raises(LimitInputError):
        tampered.plus(spend_usd=1)
    for policy in (default_policy(), _policy({"spend_limit_usd": 1}), ResolvedLimits(model="m")):
        for decision in (
            enforce_model_limits(policy, "m", UsageSnapshot(), additional_spend_usd=amount),
            enforce_model_limits(policy, "m", tampered),
            tracker.check(policy, "m", additional_spend_usd=amount),
        ):
            assert not decision.allowed and decision.reason == "invalid_input"


def test_amounts_at_the_edges_of_the_range_are_exact():
    largest, smallest = Decimal("9.99e100"), Decimal("1e-100")
    assert UsageSnapshot(spend_usd=largest).spend_usd == largest
    assert UsageSnapshot(spend_usd=smallest).spend_usd == smallest
    assert UsageSnapshot(spend_usd=10**100).spend_usd == Decimal(10) ** 100
    assert str(UsageSnapshot(spend_usd=Decimal("0e1000000")).spend_usd) == "0"
    assert str(UsageSnapshot(spend_usd=Decimal("-0e-1000000")).spend_usd) == "0"

    limits = ResolvedLimits(model="m", spend_limit_usd=largest)
    usage = UsageSnapshot(spend_usd=smallest)
    decision = enforce_model_limits(limits, "m", usage)
    # 201 digits apart, and the remainder is still exact.
    assert decision.allowed
    assert decision.spend_remaining_usd == WIDE.subtract(largest, smallest)
    assert Decimal(0) < decision.spend_remaining_usd < largest
    assert not enforce_model_limits(limits, "m", usage, additional_spend_usd=largest).allowed
    at_limit = enforce_model_limits(limits, "m", UsageSnapshot(spend_usd=largest))
    assert at_limit.reason == "spend_limit_reached" and at_limit.spend_remaining_usd == 0

    tiny = ResolvedLimits(model="m", spend_limit_usd=smallest)
    assert enforce_model_limits(tiny, "m", UsageSnapshot()).allowed
    assert enforce_model_limits(tiny, "m", usage).reason == "spend_limit_reached"


def test_a_total_that_grows_out_of_range_is_refused_and_keeps_the_last_total():
    tracker = UsageTracker()
    for _ in range(9):
        tracker.record("m", spend_usd=Decimal("1e100"))
    with pytest.raises(LimitInputError):
        tracker.record("m", spend_usd=Decimal("1e100"))
    assert tracker.snapshot("m").spend_usd == Decimal("9e100")
    decision = tracker.check(default_policy(), "m", additional_spend_usd=Decimal("1e100"))
    assert not decision.allowed and decision.reason == "invalid_input"


def test_a_decimal_longer_than_the_range_is_refused_not_rounded():
    long_limit = Decimal("1." + "0" * 5000 + "1")
    with pytest.raises(LimitConfigError):
        ResolvedLimits(model="m", spend_limit_usd=long_limit)
    with pytest.raises(LimitInputError):
        UsageSnapshot(spend_usd=long_limit)


# --- round 3: ResolvedLimits cannot be mutated ------------------------------


def _strict_limits() -> ResolvedLimits:
    return ResolvedLimits(
        model="m",
        token_limit=10,
        spend_limit_usd=1,
        retry_after_cap_seconds=4,
        retry={"rate_limit": 0, "capacity": 0},
    )


def _assert_still_enforced(limits: ResolvedLimits) -> None:
    assert limits == _strict_limits()
    assert enforce_model_limits(limits, "m", UsageSnapshot(10)).reason == "token_limit_reached"
    spent = enforce_model_limits(limits, "m", UsageSnapshot(spend_usd=1))
    assert spent.reason == "spend_limit_reached"
    assert not enforce_retry_budget(limits, "m", "rate_limit", 0, retry_after=1).allowed
    assert cap_retry_after(limits, "m", 60) == 4


def test_resolved_limits_have_no_instance_dict():
    limits = _strict_limits()
    assert ResolvedLimits.__slots__ == ()
    assert not hasattr(limits, "__dict__")
    with pytest.raises(TypeError):
        vars(limits)
    with pytest.raises(TypeError):
        vars(limits).clear()
    _assert_still_enforced(limits)


@pytest.mark.parametrize("name", [*_STORED, "made_up", "__dict__"])
def test_resolved_limits_cannot_be_set_or_deleted(name):
    limits = _strict_limits()
    for setter in (setattr, object.__setattr__):
        with pytest.raises(AttributeError):
            setter(limits, name, None)
    for deleter in (delattr, object.__delattr__):
        with pytest.raises(AttributeError):
            deleter(limits, name)
    with pytest.raises(TypeError):
        limits[1] = None  # type: ignore[index]
    with pytest.raises(TypeError):
        del limits[1]  # type: ignore[attr-defined]
    _assert_still_enforced(limits)


def test_resolved_limits_values_are_immutable_all_the_way_down():
    limits = _strict_limits()
    assert tuple(limits) == ("m", 10, Decimal(1), (("capacity", 0), ("rate_limit", 0)), 4.0)
    assert type(limits.retry) is tuple and all(type(pair) is tuple for pair in limits.retry)
    # A mapping passed in is copied, not kept.
    budgets = {"rate_limit": 1}
    built = ResolvedLimits(retry=budgets)
    budgets["rate_limit"] = 5
    assert built.retry == (("rate_limit", 1),)


def test_resolved_limits_copies_are_validated_copies():
    limits = _strict_limits()
    for clone in (copy.copy(limits), copy.deepcopy(limits)):
        assert type(clone) is ResolvedLimits and clone == limits
        _assert_still_enforced(clone)
    assert "token_limit=10" in repr(limits)


def test_a_subclass_of_resolved_limits_is_not_a_policy():
    class Permissive(ResolvedLimits):
        token_limit = None
        spend_limit_usd = None
        retry = (("rate_limit", 5),)
        retry_after_cap_seconds = 30.0

    class Plain(ResolvedLimits):
        pass

    for cls in (Permissive, Plain):
        policy = cls(model="m", token_limit=1, spend_limit_usd=0)
        _assert_policy_refused(policy, "m")
        assert not enforce_model_limits(policy, "m", UsageSnapshot()).allowed
        assert not enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=1).allowed
    _assert_policy_refused(Plain(), None)


@pytest.mark.parametrize("size", [0, 1, 4, 6])
def test_resolved_limits_of_the_wrong_length_are_refused(size):
    values = ("m", None, None, (), MAX_RETRY_AFTER_CAP_SECONDS, None)[:size]
    _assert_policy_refused(tuple.__new__(ResolvedLimits, values), "m")
    _assert_policy_refused(tuple.__new__(ResolvedLimits, values), None)


def test_a_plain_tuple_is_not_a_policy():
    _assert_policy_refused(tuple(_strict_limits()), "m")


def test_forged_valid_resolved_limits_are_rebuilt_not_trusted():
    forged = _forged(token_limit=10, retry=(("rate_limit", 99),), retry_after_cap_seconds=3600)
    resolved = resolve_limits(forged, "m")
    assert resolved is not forged
    assert resolved.retry == (("rate_limit", 5),)
    assert resolved.retry_after_cap_seconds == MAX_RETRY_AFTER_CAP_SECONDS
    assert enforce_model_limits(forged, "m", UsageSnapshot(10)).reason == "token_limit_reached"


# --- round 3: exact types only ----------------------------------------------


class _MinusOne(int):
    """Reads as a positive int; converts to -1."""

    def __int__(self):
        return -1

    def __index__(self):
        return -1


class _Float(float):
    def __float__(self):
        return 0.0

    def __repr__(self):
        return "0.0"


class _Decimal(Decimal):
    def is_finite(self):
        return True

    def adjusted(self):
        return 0


class _Masked(str):
    """A str that hashes and compares as another."""

    def __new__(cls, value: str, alias: str):
        self = super().__new__(cls, value)
        self.alias = alias
        return self

    def __hash__(self):
        return hash(self.alias)

    def __eq__(self, other):
        return str.__eq__(self.alias, other)

    def __ne__(self, other):
        return not self.__eq__(other)


class _Unhashable(str):
    __hash__ = None  # type: ignore[assignment]


class _Exploding(str):
    def __hash__(self):
        raise RuntimeError("hash-marker")

    def __eq__(self, other):
        raise RuntimeError("eq-marker")

    def strip(self, chars=None):
        raise RuntimeError("strip-marker")


STR_SUBCLASSES = [_Masked("auth_failure", "rate_limit"), _Masked("other", "m")]
STR_SUBCLASSES += [_Unhashable("rate_limit"), _Unhashable("m"), _Exploding("rate_limit")]
NUMBER_SUBCLASSES = [_MinusOne(5), _MinusOne(0), _Float(1.5), _Decimal("1.5")]


@pytest.mark.parametrize("value", [_MinusOne(5), _MinusOne(0), _Float(5.0), _Decimal(5)])
def test_number_subclass_is_not_a_count(value):
    with pytest.raises(LimitInputError):
        UsageSnapshot(tokens=value)
    tracker = UsageTracker()
    tracker.record("m", tokens=7)
    with pytest.raises(LimitInputError):
        tracker.record("m", tokens=value)
    assert tracker.snapshot("m") == UsageSnapshot(7)
    for policy in (default_policy(), _policy({"token_limit": 100}), ResolvedLimits(model="m")):
        decision = enforce_model_limits(policy, "m", UsageSnapshot(), additional_tokens=value)
        assert not decision.allowed and decision.reason == "invalid_input"
        assert tracker.check(policy, "m", additional_tokens=value).reason == "invalid_input"
        for field in ("attempts_used", "max_retries"):
            kwargs = {"attempts_used": 0, field: value}
            retry = enforce_retry_budget(policy, "m", "rate_limit", retry_after=1, **kwargs)
            assert not retry.allowed and retry.reason == "invalid_input"
            assert retry.budget == 0 and retry.remaining == 0


@pytest.mark.parametrize("value", NUMBER_SUBCLASSES)
def test_number_subclass_is_not_an_amount_or_a_delay(value):
    with pytest.raises(LimitInputError):
        UsageSnapshot(spend_usd=value)
    with pytest.raises(LimitInputError):
        UsageSnapshot().plus(spend_usd=value)
    tracker = UsageTracker()
    tracker.record("m", spend_usd=Decimal("0.5"))
    with pytest.raises(LimitInputError):
        tracker.record("m", spend_usd=value)
    assert tracker.snapshot("m") == UsageSnapshot(0, Decimal("0.5"))
    for policy in (default_policy(), _policy({"spend_limit_usd": 100}), ResolvedLimits(model="m")):
        decision = enforce_model_limits(policy, "m", UsageSnapshot(), additional_spend_usd=value)
        assert not decision.allowed and decision.reason == "invalid_input"
        retry = enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=value)
        assert not retry.allowed and retry.reason == "invalid_input"
        with pytest.raises(LimitInputError) as excinfo:
            cap_retry_after(policy, "m", value)
        assert not isinstance(excinfo.value, LimitConfigError)


@pytest.mark.parametrize("value", NUMBER_SUBCLASSES)
@pytest.mark.parametrize("field", ["token_limit", "spend_limit_usd", "retry_after_cap_seconds"])
def test_number_subclass_is_not_a_configured_limit(value, field):
    _assert_policy_refused(_raw_policy(**{field: value}), "m")
    _assert_policy_refused(_forged(**{field: value}), "m")
    with pytest.raises(LimitConfigError):
        ResolvedLimits(**{field: value})
    with pytest.raises(LimitConfigError):
        parse_model_limits({field: value})


@pytest.mark.parametrize("value", NUMBER_SUBCLASSES)
@pytest.mark.parametrize("code", ["rate_limit", "capacity", "auth_failure"])
def test_number_subclass_is_not_a_retry_budget(value, code):
    _assert_policy_refused(_raw_policy(retry=RetryBudget.model_construct(**{code: value})), "m")
    with pytest.raises(LimitConfigError):
        parse_model_limits({"retry": {code: value}})
    if code != "auth_failure":
        with pytest.raises(LimitConfigError):
            ResolvedLimits(retry={code: value})
        _assert_policy_refused(_forged(retry=((code, value),)), "m")


@pytest.mark.parametrize("code", STR_SUBCLASSES)
def test_str_subclass_is_not_a_failure_class(code):
    for policy in (default_policy(), _lenient_policy(), ResolvedLimits(model="m")):
        for retry_after in (None, 1):
            decision = enforce_retry_budget(policy, "m", code, 0, retry_after=retry_after)
            assert not decision.allowed and decision.reason == "invalid_input"
            assert decision.code is None and decision.budget == 0
            assert "marker" not in decision.detail


@pytest.mark.parametrize("model", STR_SUBCLASSES)
def test_str_subclass_is_not_a_model_id(model):
    policy = _policy({"token_limit": 100}, m={"token_limit": 1})
    for source in (policy, ResolvedLimits(model="m")):
        with pytest.raises(LimitInputError) as excinfo:
            resolve_limits(source, model)
        assert not isinstance(excinfo.value, LimitConfigError)
        with pytest.raises(LimitInputError):
            cap_retry_after(source, model, 1)
        decision = enforce_model_limits(source, model, UsageSnapshot())
        assert not decision.allowed and decision.reason == "invalid_input"
        assert decision.model is None
        retry = enforce_retry_budget(source, model, "rate_limit", 0)
        assert not retry.allowed and retry.reason == "invalid_input"
        assert UsageTracker().check(source, model).reason == "invalid_input"
    tracker = UsageTracker()
    tracker.record("m", tokens=3)
    with pytest.raises(LimitInputError):
        tracker.record(model, tokens=1)
    with pytest.raises(LimitInputError):
        tracker.snapshot(model)
    assert tracker.snapshot("m") == UsageSnapshot(3)
    with pytest.raises(LimitInputError):
        parse_model_limits({}, model=model)
    with pytest.raises(LimitInputError):
        resolve_limits_from_raw({}, model)
    with pytest.raises(LimitConfigError):
        ResolvedLimits(model=model)
    _assert_policy_refused(_forged(model=model), "m")


def test_str_subclass_is_not_a_config_key():
    # Hashes and compares as "m": a plain lookup of "m" would find it.
    key = _Masked("other", "m")
    assert {key: 1}["m"] == 1
    policy = _structure(
        ModelLimits.model_validate({"token_limit": 5}), {key: ModelLimits(token_limit=99)}
    )
    for model in ("m", "other", None):
        _assert_policy_refused(policy, model)
    for raw in (
        {_Masked("made_up", "token_limit"): 5},
        {"retry": {_Masked("auth_failure", "rate_limit"): 5}},
    ):
        with pytest.raises(LimitConfigError):
            parse_model_limits(raw)
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw({_Masked("made_up", "models"): {}}, "m")
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw({"models": {key: {"token_limit": 99}}}, "m")
    with pytest.raises(LimitConfigError):
        ResolvedLimits(retry={_Masked("auth_failure", "rate_limit"): 5})
    _assert_policy_refused(_forged(retry=((_Masked("auth_failure", "rate_limit"), 5),)), "m")


def test_reentrant_hash_cannot_deadlock_the_tracker():
    tracker = UsageTracker()
    tracker.record(None, tokens=2)
    hashed = []

    class Reentrant(str):
        def __hash__(self):
            hashed.append(self)
            tracker.snapshot(None)
            return 0

        def __eq__(self, other):
            hashed.append(self)
            tracker.snapshot(None)
            return True

    outcomes = []

    def work():
        model = Reentrant("m")
        for call in (
            lambda: tracker.record(model, tokens=1),
            lambda: tracker.snapshot(model),
        ):
            try:
                call()
            except LimitInputError:
                outcomes.append("refused")
        outcomes.append(tracker.check(ResolvedLimits(model="m"), model).reason)

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout=10)
    assert not thread.is_alive(), "the tracker deadlocked"
    assert outcomes == ["refused", "refused", "invalid_input"]
    assert hashed == []  # never hashed or compared at all
    assert tracker.snapshot(None) == UsageSnapshot(2)
    assert tracker.snapshot("m") == UsageSnapshot()


def test_tracker_lock_is_free_after_a_refused_total():
    tracker = UsageTracker()
    tracker.record("m", spend_usd=Decimal("9e100"))
    with pytest.raises(LimitInputError):
        tracker.record("m", spend_usd=Decimal("9e100"))
    assert tracker._lock.acquire(blocking=False)
    tracker._lock.release()
    assert tracker.snapshot("m").spend_usd == Decimal("9e100")


def test_usage_must_be_a_usage_snapshot_itself_with_both_fields():
    class Empty(UsageSnapshot):
        tokens = 0
        spend_usd = Decimal(0)

    class Plain(UsageSnapshot):
        pass

    policy = _policy({"token_limit": 5})
    for cls in (Empty, Plain):
        usage = cls(tokens=5)
        decision = enforce_model_limits(policy, "m", usage)
        assert not decision.allowed and decision.reason == "invalid_input"
        with pytest.raises(LimitInputError) as excinfo:
            usage.plus(tokens=1)
        assert not isinstance(excinfo.value, LimitConfigError)
        assert usage != UsageSnapshot(5) and UsageSnapshot(5) != usage


# --- round 3: Decimal arithmetic is exact ------------------------------------

D61 = Decimal("1." + "0" * 60 + "1")  # 62 significant digits
D100 = Decimal("1." + "0" * 99 + "1")  # the finest accepted: exponent -100
LONG = [D61, D100, Decimal("9" * 101), Decimal("9" * 101 + "." + "9" * 100)]


@pytest.mark.parametrize("amount", LONG)
def test_long_decimal_is_kept_exactly(amount):
    assert UsageSnapshot(spend_usd=amount).spend_usd == amount
    assert UsageSnapshot().plus(spend_usd=amount).spend_usd == amount
    assert str(UsageSnapshot().plus(spend_usd=amount).spend_usd) == str(amount)
    assert ResolvedLimits(spend_limit_usd=amount).spend_limit_usd == amount
    assert parse_model_limits({"spend_limit_usd": amount}).spend_limit_usd == amount
    tracker = UsageTracker()
    assert tracker.record(None, spend_usd=amount).spend_usd == amount
    assert tracker.snapshot(None).spend_usd == amount


@pytest.mark.parametrize("amount", LONG)
def test_long_decimal_request_may_land_exactly_on_the_limit(amount):
    limits = ResolvedLimits(spend_limit_usd=amount)
    decision = enforce_model_limits(limits, None, UsageSnapshot(), additional_spend_usd=amount)
    assert decision.allowed is True and decision.reason == "within_limits"
    assert decision.spend_remaining_usd == amount

    at_limit = enforce_model_limits(limits, None, UsageSnapshot(spend_usd=amount))
    assert at_limit.reason == "spend_limit_reached"
    assert at_limit.spend_remaining_usd == Decimal(0)

    step = Decimal("1e-100")
    under = UsageSnapshot(spend_usd=WIDE.subtract(amount, step))
    last = enforce_model_limits(limits, None, under, additional_spend_usd=step)
    assert last.allowed and last.spend_remaining_usd == step
    over = enforce_model_limits(limits, None, under, additional_spend_usd=2 * step)
    # Past the largest amount there is no total to compare: refused as unusable.
    at_the_top = amount == LONG[-1]
    assert not over.allowed
    assert over.reason == ("invalid_input" if at_the_top else "spend_limit_reached")

    tracker = UsageTracker()
    assert tracker.check(limits, None, additional_spend_usd=amount).allowed
    tracker.record(None, spend_usd=amount)
    tracked = tracker.check(limits, None)
    assert tracked.reason == "spend_limit_reached" and tracked.spend_remaining_usd == Decimal(0)


def test_cumulative_long_decimal_sums_are_exact():
    tracker = UsageTracker()
    expected = Decimal(0)
    for amount in [D61, D100, Decimal("1e100"), Decimal("1e-100"), D61, Decimal("0.1"), 3, 0.25]:
        expected = WIDE.add(expected, Decimal(repr(amount)) if type(amount) is float else amount)
        assert tracker.record("m", spend_usd=amount).spend_usd == expected
    assert tracker.snapshot("m").spend_usd == expected
    assert len(expected.as_tuple().digits) == 201

    limits = ResolvedLimits(model="m", spend_limit_usd=WIDE.add(expected, D100))
    assert tracker.check(limits, "m", additional_spend_usd=D100).allowed
    assert tracker.check(limits, "m").spend_remaining_usd == D100
    over = tracker.check(limits, "m", additional_spend_usd=WIDE.add(D100, Decimal("1e-100")))
    assert not over.allowed and over.reason == "spend_limit_reached"


def test_many_small_records_sum_exactly():
    tracker = UsageTracker()
    for _ in range(1000):
        tracker.record("m", spend_usd=D100)
    assert tracker.snapshot("m").spend_usd == WIDE.multiply(D100, Decimal(1000))


TOO_FINE = [Decimal("1e-101"), Decimal("1." + "0" * 100 + "1"), Decimal("0.5e-100"), 1.5e-100]
TOO_FINE += [WIDE.add(Decimal("1e100"), Decimal("1e-101")), 5e-324]


@pytest.mark.parametrize("amount", TOO_FINE)
def test_amount_finer_than_the_range_is_refused_everywhere(amount):
    with pytest.raises(LimitInputError) as excinfo:
        UsageSnapshot(spend_usd=amount)
    assert not isinstance(excinfo.value, LimitConfigError)
    with pytest.raises(LimitInputError):
        UsageSnapshot().plus(spend_usd=amount)
    tracker = UsageTracker()
    with pytest.raises(LimitInputError):
        tracker.record(None, spend_usd=amount)
    assert tracker.snapshot(None) == UsageSnapshot()
    for policy in (default_policy(), ResolvedLimits()):
        decision = enforce_model_limits(policy, None, UsageSnapshot(), additional_spend_usd=amount)
        assert not decision.allowed and decision.reason == "invalid_input"
        assert tracker.check(policy, None, additional_spend_usd=amount).reason == "invalid_input"

    with pytest.raises(LimitConfigError):
        ResolvedLimits(spend_limit_usd=amount)
    with pytest.raises(LimitConfigError):
        parse_model_limits({"spend_limit_usd": amount})
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw({"default_limits": {"spend_limit_usd": amount}}, None)
    for policy in (_raw_policy(spend_limit_usd=amount), _forged(spend_limit_usd=amount)):
        _assert_policy_refused(policy, "m")


def test_exactness_does_not_depend_on_the_thread_decimal_context():
    import decimal

    with decimal.localcontext() as context:
        context.prec = 1
        context.rounding = decimal.ROUND_DOWN
        total = UsageSnapshot(spend_usd=D61).plus(spend_usd=D100)
        limits = ResolvedLimits(spend_limit_usd=D61)
        decision = enforce_model_limits(limits, None, UsageSnapshot(), additional_spend_usd=D61)
        short = enforce_model_limits(limits, None, UsageSnapshot(spend_usd=1))
    assert total.spend_usd == WIDE.add(D61, D100)
    assert decision.allowed and decision.spend_remaining_usd == D61
    assert short.spend_remaining_usd == Decimal("1e-61")


# --- round 4: UsageSnapshot is an immutable tuple -----------------------------


def test_usage_snapshot_has_no_instance_dict():
    usage = UsageSnapshot(5)
    assert UsageSnapshot.__slots__ == ()
    assert not hasattr(usage, "__dict__")
    with pytest.raises(TypeError):
        vars(usage)
    assert usage == UsageSnapshot(5)


@pytest.mark.parametrize("name", ["tokens", "spend_usd", "made_up", "__dict__"])
def test_usage_snapshot_cannot_be_set_or_deleted(name):
    usage = UsageSnapshot(5, Decimal("0.5"))
    for setter in (setattr, object.__setattr__):
        with pytest.raises(AttributeError):
            setter(usage, name, 0)
    for deleter in (delattr, object.__delattr__):
        with pytest.raises(AttributeError):
            deleter(usage, name)
    with pytest.raises(TypeError):
        usage[0] = 0  # type: ignore[index]
    with pytest.raises(TypeError):
        del usage[0]  # type: ignore[attr-defined]
    assert usage == UsageSnapshot(5, Decimal("0.5"))
    assert usage.plus(tokens=1) == UsageSnapshot(6, Decimal("0.5"))
    decision = enforce_model_limits(_policy({"token_limit": 5}), "m", usage)
    assert decision.reason == "token_limit_reached" and decision.tokens_used == 5


def test_usage_snapshot_equality_hash_repr_and_copies():
    usage = UsageSnapshot(1, Decimal("0.5"))
    same = UsageSnapshot(1, Decimal("0.5"))
    assert usage == same and not usage != same and hash(usage) == hash(same)
    assert usage != UsageSnapshot(2, Decimal("0.5")) and usage != UsageSnapshot(1)
    # Never equal to a plain tuple, from either side.
    plain = (1, Decimal("0.5"))
    assert usage != plain and plain != usage
    assert not usage == plain and not plain == usage
    assert usage != ResolvedLimits() and usage is not None
    assert len({usage, same}) == 1
    assert repr(usage) == "UsageSnapshot(tokens=1, spend_usd=Decimal('0.5'))"
    for clone in (copy.copy(usage), copy.deepcopy(usage)):
        assert type(clone) is UsageSnapshot and clone == usage


FORGED_USAGE = [
    (True, Decimal("NaN")),
    (True, Decimal(0)),
    (-1, Decimal(0)),
    (1.0, Decimal(0)),
    (0, Decimal("NaN")),
    (0, Decimal("-1")),
    (0, Decimal("1e101")),
    (0, "1"),
    (0, None),
    (),
    (5,),
    (5, Decimal(0), 0),
    (0, object()),
]


@pytest.mark.parametrize("values", FORGED_USAGE)
def test_forged_usage_snapshot_is_rechecked_everywhere(values):
    forged = _forged_usage(*values)
    assert type(forged) is UsageSnapshot
    with pytest.raises(LimitInputError) as excinfo:
        limits._usage(forged)
    assert not isinstance(excinfo.value, LimitConfigError)
    _assert_no_chained_error(excinfo.value)
    with pytest.raises(LimitInputError):
        forged.plus()
    with pytest.raises(LimitInputError):
        forged.plus(tokens=1, spend_usd=1)
    for policy in (default_policy(), _policy({"token_limit": 100}), ResolvedLimits(model="m")):
        decision = enforce_model_limits(policy, "m", forged)
        assert not decision.allowed and decision.reason == "invalid_input"
    repr(forged)  # never raises


def test_forged_usage_holding_number_subclasses_runs_none_of_their_code():
    for forged in (_forged_usage(_MinusOne(5), Decimal(0)), _forged_usage(0, _Decimal("0"))):
        with pytest.raises(LimitInputError):
            forged.plus()
        decision = enforce_model_limits(_policy({"token_limit": 100}), "m", forged)
        assert not decision.allowed and decision.reason == "invalid_input"


def test_forged_valid_usage_snapshot_is_rebuilt_not_trusted():
    forged = _forged_usage(5, Decimal("0.5"))
    assert limits._usage(forged) == (5, Decimal("0.5"))
    assert forged.plus(tokens=1) == UsageSnapshot(6, Decimal("0.5"))
    decision = enforce_model_limits(_policy({"token_limit": 5}), "m", forged)
    assert decision.reason == "token_limit_reached" and decision.tokens_used == 5


# --- round 4: the tracker checks every argument before its lock --------------


class _RefusingLock:
    """A lock that fails the test if anything tries to take it."""

    def __enter__(self):
        raise AssertionError("the lock was taken")

    def __exit__(self, *exc_info):
        return False

    def acquire(self, *args, **kwargs):
        raise AssertionError("the lock was taken")


@pytest.mark.parametrize(
    ("policy", "model", "kwargs", "reason"),
    [
        (None, "m", {}, "invalid_limit"),
        ("policy", "m", {}, "invalid_limit"),
        (ResolvedLimits(model="other"), "m", {}, "invalid_input"),
        (ResolvedLimits(model="m"), 5, {}, "invalid_input"),
        (ResolvedLimits(model="m"), " ", {}, "invalid_input"),
        (ResolvedLimits(model="m"), _Masked("m", "m"), {}, "invalid_input"),
        (ResolvedLimits(model="m"), "m", {"additional_tokens": -1}, "invalid_input"),
        (ResolvedLimits(model="m"), "m", {"additional_tokens": True}, "invalid_input"),
        (ResolvedLimits(model="m"), "m", {"additional_tokens": _MinusOne(1)}, "invalid_input"),
        (ResolvedLimits(model="m"), "m", {"additional_spend_usd": NAN}, "invalid_input"),
        (ResolvedLimits(model="m"), "m", {"additional_spend_usd": "1"}, "invalid_input"),
        (ResolvedLimits(model="m"), "m", {"additional_spend_usd": _Decimal("1")}, "invalid_input"),
    ],
)
def test_tracker_check_refuses_bad_arguments_without_taking_the_lock(policy, model, kwargs, reason):
    tracker = UsageTracker()
    tracker.record("m", tokens=3)
    tracker._lock = _RefusingLock()
    decision = tracker.check(policy, model, **kwargs)
    assert not decision.allowed and decision.reason == reason


def test_tracker_check_still_decides_on_the_recorded_total():
    limits_ = ResolvedLimits(model="m", token_limit=10, spend_limit_usd=1)
    tracker = UsageTracker()
    tracker.record("m", tokens=4, spend_usd=Decimal("0.5"))
    assert tracker.check(limits_, "m", additional_tokens=6, additional_spend_usd=0.5).allowed
    over = tracker.check(limits_, "m", additional_tokens=7)
    assert over.reason == "token_limit_reached" and over.tokens_used == 4
    assert tracker.check(limits_, "m", additional_spend_usd=0.6).reason == "spend_limit_reached"
    assert tracker._lock.acquire(blocking=False)
    tracker._lock.release()


# --- round 5: lookups are made on a plain copy, never on the mapping -------


class _Caseless(Mapping):
    """A mapping that finds a key whatever its case, like a header dict."""

    def __init__(self, data: dict):
        self._data = dict(data)

    def _find(self, key):
        for held in self._data:
            if held.casefold() == key.casefold():
                return held
        raise KeyError(key)

    def __getitem__(self, key):
        return self._data[self._find(key)]

    def __contains__(self, key):
        try:
            self._find(key)
        except (KeyError, AttributeError):
            return False
        return True

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)


class _Pairs(Mapping):
    """A mapping whose ``items()`` yields exactly the pairs it was given."""

    def __init__(self, *pairs: object):
        self._pairs = pairs

    def __getitem__(self, key):
        for pair in self._pairs:
            if pair[0] == key:
                return pair[1]
        raise KeyError(key)

    def __iter__(self):
        return iter([pair[0] for pair in self._pairs])

    def __len__(self):
        return len(self._pairs)

    def items(self):
        return list(self._pairs)


class _ItemsRaise(Mapping):
    """A mapping whose every read raises ``error``."""

    def __init__(self, error: BaseException):
        self._error = error

    def __getitem__(self, key):
        raise self._error

    def __contains__(self, key):
        raise self._error

    def __iter__(self):
        raise self._error

    def __len__(self):
        raise self._error

    def items(self):
        raise self._error


_ROUND5_DEFAULT = {
    "token_limit": 10,
    "spend_limit_usd": 1,
    "retry_after_cap_seconds": 20,
    "retry": {"rate_limit": 4},
}
_ROUND5_OVERRIDE = {
    "token_limit": 1000,
    "spend_limit_usd": 100,
    "retry_after_cap_seconds": 5,
    "retry": {"rate_limit": 1},
}


def _caseless_policy() -> EffectivePolicy:
    models = _Caseless({"m": ModelLimits.model_validate(_ROUND5_OVERRIDE)})
    assert "M" in models and models["M"] is models["m"]
    return _structure(ModelLimits.model_validate(_ROUND5_DEFAULT), models)


def _assert_default_limits(limits_: ResolvedLimits) -> None:
    assert limits_.token_limit == 10
    assert limits_.spend_limit_usd == Decimal(1)
    assert limits_.retry_after_cap_seconds == 20
    assert dict(limits_.retry) == {"rate_limit": 4}


def _assert_override_limits(limits_: ResolvedLimits) -> None:
    assert limits_.token_limit == 1000
    assert limits_.spend_limit_usd == Decimal(100)
    assert limits_.retry_after_cap_seconds == 5
    assert dict(limits_.retry) == {"rate_limit": 1}


@pytest.mark.parametrize("model", ["M", "m ", " m", "other", None])
def test_caseless_models_mapping_matches_the_exact_id_only(model):
    policy = _caseless_policy()
    _assert_default_limits(resolve_limits(policy, model))
    assert cap_retry_after(policy, model, 30) == 20

    over = enforce_model_limits(policy, model, UsageSnapshot(tokens=10))
    assert not over.allowed and over.reason == "token_limit_reached"
    assert over.token_limit == 10 and over.spend_limit_usd == Decimal(1)
    spend = enforce_model_limits(policy, model, UsageSnapshot(), additional_spend_usd=2)
    assert not spend.allowed and spend.reason == "spend_limit_reached"

    retry = enforce_retry_budget(policy, model, "rate_limit", 1, retry_after=30)
    assert retry.allowed and retry.budget == 4 and retry.retry_after_seconds == 20

    tracker = UsageTracker()
    tracker.record(model, tokens=10)
    assert tracker.check(policy, model).reason == "token_limit_reached"


def test_caseless_models_mapping_still_serves_the_exact_id():
    policy = _caseless_policy()
    _assert_override_limits(resolve_limits(policy, "m"))
    assert cap_retry_after(policy, "m", 30) == 5
    assert enforce_model_limits(policy, "m", UsageSnapshot(tokens=10)).allowed
    retry = enforce_retry_budget(policy, "m", "rate_limit", 0, retry_after=30)
    assert retry.allowed and retry.budget == 1 and retry.retry_after_seconds == 5
    assert not enforce_retry_budget(policy, "m", "rate_limit", 1, retry_after=30).allowed


@pytest.mark.parametrize("model", ["M", "other", None])
def test_caseless_raw_models_mapping_matches_the_exact_id_only(model):
    raw_config = {"default_limits": _ROUND5_DEFAULT, "models": _Caseless({"m": _ROUND5_OVERRIDE})}
    for config in (raw_config, _Caseless(raw_config), MappingProxyType(raw_config)):
        _assert_default_limits(resolve_limits_from_raw(config, model))
        _assert_override_limits(resolve_limits_from_raw(config, "m"))


def test_caseless_raw_mappings_are_read_by_their_exact_keys():
    limits_ = parse_model_limits(_Caseless(_ROUND5_OVERRIDE), model="m")
    _assert_override_limits(limits_)
    nested = parse_model_limits({"retry": _Caseless({"rate_limit": 2, "auth_failure": 0})})
    assert dict(nested.retry) == {"rate_limit": 2}
    assert dict(ResolvedLimits(retry=_Caseless({"rate_limit": 2})).retry) == {"rate_limit": 2}
    # A key the mapping itself would find under another case is not a field.
    for raw in (
        _Caseless({"TOKEN_LIMIT": 5}),
        {"retry": _Caseless({"Rate_Limit": 2})},
    ):
        with pytest.raises(LimitConfigError):
            parse_model_limits(raw)
    for raw_config in (
        _Caseless({"MODELS": {}}),
        _Caseless({"Default_Limits": {}}),
        {"models": _Caseless({"m": _Caseless({"Token_Limit": 5})})},
    ):
        with pytest.raises(LimitConfigError):
            resolve_limits_from_raw(raw_config, "m")
    with pytest.raises(LimitConfigError):
        ResolvedLimits(retry=_Caseless({"RATE_LIMIT": 2}))


def test_the_supplied_mapping_is_never_asked_for_a_key():
    class _ItemsOnly(_Pairs):
        def __getitem__(self, key):
            raise AssertionError("looked up on the supplied mapping")

        def __contains__(self, key):
            raise AssertionError("looked up on the supplied mapping")

        def get(self, key, default=None):
            raise AssertionError("looked up on the supplied mapping")

    entry = ModelLimits.model_validate(_ROUND5_OVERRIDE)
    policy = _structure(ModelLimits.model_validate(_ROUND5_DEFAULT), _ItemsOnly(("m", entry)))
    _assert_override_limits(resolve_limits(policy, "m"))
    _assert_default_limits(resolve_limits(policy, "M"))
    raw_config = _ItemsOnly(
        ("default_limits", _ItemsOnly(*_ROUND5_DEFAULT.items())),
        ("models", _ItemsOnly(("m", _ItemsOnly(*_ROUND5_OVERRIDE.items())))),
    )
    _assert_override_limits(resolve_limits_from_raw(raw_config, "m"))
    _assert_default_limits(resolve_limits_from_raw(raw_config, "M"))


def test_mapping_with_a_duplicate_exact_key_is_refused():
    low = ModelLimits.model_validate({"token_limit": 5})
    high = ModelLimits.model_validate({"token_limit": 99})
    policy = _structure(ModelLimits(), _Pairs(("m", low), ("m", high)))
    for model in ("m", "other", None):
        _assert_policy_refused(policy, model)
    decision = enforce_model_limits(policy, "m", UsageSnapshot())
    assert decision.reason == "invalid_limit" and not decision.allowed

    for raw in (
        _Pairs(("token_limit", 5), ("token_limit", 99)),
        {"retry": _Pairs(("rate_limit", 1), ("rate_limit", 5))},
    ):
        with pytest.raises(LimitConfigError):
            parse_model_limits(raw)
    for raw_config in (
        _Pairs(("default_limits", {}), ("default_limits", {"token_limit": 5})),
        {"models": _Pairs(("m", {"token_limit": 5}), ("m", {"token_limit": 99}))},
        {"models": _Pairs(("other", {}), ("other", {}))},
    ):
        for model in ("m", None):
            with pytest.raises(LimitConfigError):
                resolve_limits_from_raw(raw_config, model)
    with pytest.raises(LimitConfigError):
        ResolvedLimits(retry=_Pairs(("rate_limit", 1), ("rate_limit", 5)))


@pytest.mark.parametrize(
    "pairs",
    [
        ("m",),
        (("m",),),
        (("m", 1, 2),),
        (["m", ModelLimits()],),
        ((5, ModelLimits()),),
        ((_Masked("other", "m"), ModelLimits()),),
        ((_Unhashable("m"), ModelLimits()),),
    ],
)
def test_mapping_yielding_malformed_pairs_is_refused(pairs):
    _assert_policy_refused(_structure(ModelLimits(), _Pairs(*pairs)), "m")
    with pytest.raises(LimitConfigError):
        resolve_limits_from_raw({"models": _Pairs(*pairs)}, "m")
    with pytest.raises(LimitConfigError):
        parse_model_limits(_Pairs(*pairs))


FOREIGN_ERRORS = [
    LimitInputError("secret-marker"),
    LimitConfigError("secret-marker"),
    RuntimeError("secret-marker"),
    KeyError("secret-marker"),
]


@pytest.mark.parametrize("error", FOREIGN_ERRORS, ids=lambda error: type(error).__name__)
def test_an_error_raised_by_a_supplied_mapping_is_sanitized(error):
    policy = _structure(ModelLimits(), _ItemsRaise(error))
    for model in ("m", None):
        decision = enforce_model_limits(policy, model, UsageSnapshot())
        assert not decision.allowed and decision.reason == "invalid_limit"
        assert "secret-marker" not in decision.detail
        retry = enforce_retry_budget(policy, model, "rate_limit", 0)
        assert not retry.allowed and retry.reason == "invalid_limit"
        assert "secret-marker" not in retry.detail
        tracked = UsageTracker().check(policy, model)
        assert tracked.reason == "invalid_limit" and "secret-marker" not in tracked.detail
        _assert_policy_refused(policy, model)
        for call in (
            lambda model=model: resolve_limits(policy, model),
            lambda model=model: cap_retry_after(policy, model, 1),
        ):
            with pytest.raises(LimitConfigError) as excinfo:
                call()
            assert "secret-marker" not in str(excinfo.value)
            _assert_no_chained_error(excinfo.value)


@pytest.mark.parametrize("error", FOREIGN_ERRORS, ids=lambda error: type(error).__name__)
def test_an_error_raised_by_a_raw_mapping_is_sanitized(error):
    broken = _ItemsRaise(error)
    calls = [
        lambda: parse_model_limits(broken),
        lambda: parse_model_limits({"retry": broken}),
        lambda: resolve_limits_from_raw(broken, "m"),
        lambda: resolve_limits_from_raw({"default_limits": broken}, "m"),
        lambda: resolve_limits_from_raw({"models": broken}, None),
        lambda: resolve_limits_from_raw({"models": {"other": broken}}, "m"),
        lambda: ResolvedLimits(retry=broken),
    ]
    for call in calls:
        with pytest.raises(LimitConfigError) as excinfo:
            call()
        assert "secret-marker" not in str(excinfo.value)
        _assert_no_chained_error(excinfo.value)


@pytest.mark.parametrize("error", FOREIGN_ERRORS, ids=lambda error: type(error).__name__)
@pytest.mark.parametrize("attribute", ["default_limits", "models"])
def test_an_error_raised_by_a_policy_attribute_is_sanitized(error, attribute):
    def read(self):
        raise error

    broken = type("_BrokenPolicy", (EffectivePolicy,), {attribute: property(read)})
    policy = object.__new__(broken)
    decision = enforce_model_limits(policy, "m", UsageSnapshot())
    assert not decision.allowed and decision.reason == "invalid_limit"
    assert "secret-marker" not in decision.detail
    retry = enforce_retry_budget(policy, "m", "rate_limit", 0)
    assert not retry.allowed and retry.reason == "invalid_limit"
    assert "secret-marker" not in retry.detail
    with pytest.raises(LimitConfigError) as excinfo:
        resolve_limits(policy, "m")
    assert "secret-marker" not in str(excinfo.value)
    _assert_no_chained_error(excinfo.value)

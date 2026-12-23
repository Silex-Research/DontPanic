"""AFW-013 — per-model token, spend, retry and Retry-After limit enforcement."""

from __future__ import annotations

import dataclasses
from decimal import Decimal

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
    UsageSnapshot,
    UsageTracker,
    cap_retry_after,
    enforce_model_limits,
    enforce_retry_budget,
    resolve_limits,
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
    for near in ("m-", "M", "m-2-preview", " m", ""):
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


@pytest.mark.parametrize("policy", [None, {}, "policy", ModelLimits()])
def test_policy_of_the_wrong_type_is_refused(policy):
    with pytest.raises(LimitInputError):
        resolve_limits(policy, "m")
    with pytest.raises(LimitInputError):
        cap_retry_after(policy, "m", 1)
    assert enforce_model_limits(policy, "m", UsageSnapshot()).reason == "invalid_input"
    assert enforce_retry_budget(policy, "m", "rate_limit", 0).reason == "invalid_input"
    assert UsageTracker().check(policy, "m").reason == "invalid_input"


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
    with pytest.raises(dataclasses.FrozenInstanceError):
        snap.tokens = 1  # type: ignore[misc]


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


def test_spend_sum_rounds_up_never_down():
    # Beyond the working precision: the tiny amount must not vanish.
    total = UsageSnapshot(spend_usd=Decimal("1e40")).plus(spend_usd=Decimal("1e-40"))
    assert total.spend_usd > Decimal("1e40")


def test_spend_sum_out_of_range_is_refused():
    huge = Decimal("9e999999")
    with pytest.raises(LimitInputError):
        UsageSnapshot(spend_usd=huge).plus(spend_usd=huge)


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
def test_snapshot_tampered_after_construction_is_rechecked(field, value):
    usage = UsageSnapshot()
    object.__setattr__(usage, field, value)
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
    """A policy that (wrongly) answers 99 retries for every class."""

    class Lenient(EffectivePolicy):
        def retry_budget(self, model, code, *, retry_after=True):
            return 99

    return Lenient(chains={}, families={}, default_limits=ModelLimits(), models={}, sources={})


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
    assert enforce_retry_budget(policy, "m", "rate_limit", 0, max_retries=99).budget == 5
    assert not enforce_retry_budget(policy, "m", "rate_limit", 5).allowed
    assert enforce_retry_budget(policy, "m", "capacity", 0).budget == 3
    assert not enforce_retry_budget(policy, "m", "capacity", 3).allowed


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


@pytest.mark.parametrize("answer", [True, -1, 2.0, NAN, "3", None])
def test_unusable_configured_budget_never_retries(answer):
    class Broken(EffectivePolicy):
        def retry_budget(self, model, code, *, retry_after=True):
            return answer

    policy = Broken(chains={}, families={}, default_limits=ModelLimits(), models={}, sources={})
    decision = enforce_retry_budget(policy, "m", "rate_limit", 0)
    assert not decision.allowed and decision.reason == "invalid_limit"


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

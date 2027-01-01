"""Offline plan accounting across turns, lanes, failures and restarts."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from threading import Barrier
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.lane_idempotency import (
    InMemoryIdempotencyBackend,
    LaneIdempotency,
)
from dontpanic_orchestrate.muse_broker.lane_protocol import ProtocolDispatcher, encode_frame
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.usage_enforcement import (
    WEEK,
    InMemoryUsageLedgerStore,
    PolicyMode,
    UsageEnforcement,
    UsageWarning,
)

from .test_muse_broker_lanes import BOT, FIRST, JOB, OK, STEP, A, B, registry

POST = dict(
    mode=PolicyMode.POST_POLICY_PR, expected_policy_digest="a" * 64, approved_policy_digest="a" * 64
)


def broker(**options):
    return UsageEnforcement(InMemoryUsageLedgerStore(), lambda: 0, **options)


def silex(usage, amount, job="build", turn=1, **options):
    return usage.reserve("silex", job, turn, amount, workload="silex", **options)


def spend(usage, amount):
    reservation = silex(usage, 1)
    assert reservation.allowed
    assert usage.settle(reservation.reservation_id, amount).allowed


def test_weekly_boundary_and_isolation():
    usage = broker()
    assert usage.reserve(A, JOB, 1, 3001).code == "weekly_cap"
    assert usage.reserve(A, JOB, 1, 2999).allowed
    assert usage.reserve(A, JOB, 2, 2).code == "weekly_cap"
    assert usage.reserve(A, JOB, 2, 1).allowed
    assert usage.reserve(A, JOB, 3, 1).code == "weekly_cap"
    assert usage.reserve(B, JOB, 1, 3000).allowed


def test_rolling_week_restart_and_stale_pending():
    now = 0
    store = InMemoryUsageLedgerStore()
    usage = UsageEnforcement(store, lambda: now)
    first = usage.reserve(A, JOB, 1, 1000)
    assert usage.settle(first.reservation_id, 1000).allowed
    pending = usage.reserve(A, JOB, 2, 2000)
    snapshot = store.snapshot()
    usage = UsageEnforcement(InMemoryUsageLedgerStore(snapshot), lambda: now)
    snapshot.entries.clear()
    now = WEEK - 0.5
    assert not usage.reserve(A, JOB, 3, 1).allowed
    now = WEEK
    third = usage.reserve(A, JOB, 3, 1000)
    assert usage.settle(third.reservation_id, 1000).allowed
    assert not usage.reserve(A, JOB, 4, 1).allowed
    now += WEEK
    assert not usage.reserve(A, JOB, 4, 1001).allowed
    assert usage.settle(pending.reservation_id, 3000).allowed
    assert not usage.reserve(A, JOB, 4, 1).allowed
    now += WEEK
    assert usage.reserve(A, JOB, 4, 3000).allowed


@pytest.mark.parametrize("global_limit", [True, False])
def test_race_across_enforcers(global_limit):
    store = InMemoryUsageLedgerStore()
    gate = Barrier(12)
    if global_limit:
        spend(UsageEnforcement(store, lambda: 0), 7499)

    def reserve(index):
        usage = UsageEnforcement(store, lambda: 0)
        gate.wait(timeout=5)
        return usage.reserve(B if global_limit and index % 2 else A, JOB, index + 1, 1000)

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(reserve, range(12)))
    assert sum(d.allowed for d in results) == (1 if global_limit else 3)


def test_attempts_charge_actual_once_even_when_over_estimate():
    usage = broker()
    first = usage.reserve(A, JOB, 1, 3000)
    assert usage.settle(first.reservation_id, 2000, status="failed").allowed
    assert usage.settle(first.reservation_id, 0).code == "already_settled"
    assert usage.settle("missing", 1).code == "unknown_reservation"
    assert not usage.reserve(A, JOB, 1, 1001).allowed
    retry = usage.reserve(A, JOB, 1, 100)
    result = usage.settle(retry.reservation_id, 1100, status="partial")
    assert result.allowed and result.warnings[0].usage_bps == 3100
    assert usage.reserve(A, JOB, 1, 1).code == "weekly_cap"


def test_both_warnings_on_projection_and_settlement():
    sent = []
    usage = broker(notifier=sent.append)
    spend(usage, 4600)
    below = usage.reserve(A, JOB, 1, 2399)
    assert not below.warnings and not sent
    assert usage.settle(below.reservation_id, 0).allowed
    decision = usage.reserve(A, JOB, 2, 2400)
    assert decision.allowed and decision.warnings == (
        UsageWarning("user", A, 2400, 2400),
        UsageWarning("plan", A, 7000, 7000),
    )
    actual = usage.settle(decision.reservation_id, 2500)
    assert [w.usage_bps for w in actual.warnings] == [2500, 7100]
    assert sent == [*decision.warnings, *actual.warnings]


@pytest.mark.parametrize("options,user_stop,new_stop", [({}, 8500, 8500), (POST, 8500, 9500)])
def test_exact_global_stops(options, user_stop, new_stop):
    usage = broker(**options)
    spend(usage, user_stop - 2)
    assert usage.reserve(A, JOB, 1, 1).allowed
    assert usage.reserve(B, JOB, 1, 1).code == "subscription_cutoff"
    usage = broker(**options)
    spend(usage, new_stop - 2)
    assert silex(usage, 1, "other").allowed
    assert silex(usage, 1, "new").code == "global_stop"


@pytest.mark.parametrize("options", [{}, POST])
def test_only_running_silex_can_continue(options):
    usage = broker(**options)
    first = silex(usage, 1)
    assert not silex(usage, 1, turn=2).allowed
    assert usage.settle(first.reservation_id, 8500, status="partial").allowed
    assert not silex(usage, 1, turn=3).allowed
    second = silex(usage, 499, turn=2)
    assert second.allowed
    assert usage.settle(second.reservation_id, 499, status="partial").allowed
    if not options:
        assert silex(usage, 1, turn=3).code == "pause_all"
        assert usage.reserve(A, JOB, 1, 1).code == "pause_all"
        return
    assert not silex(usage, 501, "other", 3).allowed
    assert not silex(usage, 501, turn=3, stop_bps=9500).allowed
    last = silex(usage, 501, turn=3)
    assert last.allowed and usage.settle(last.reservation_id, 501).allowed
    assert silex(usage, 1, turn=4).code == "global_stop"


@pytest.mark.parametrize(
    "expected,approved",
    [(None, None), ("a" * 64, None), (None, "a" * 64), ("a" * 64, "b" * 64), ("bad", "bad")],
)
def test_requires_verified_pin(expected, approved):
    with pytest.raises(Denied):
        broker(
            mode=PolicyMode.POST_POLICY_PR,
            expected_policy_digest=expected,
            approved_policy_digest=approved,
        )


def test_override_cannot_loosen_or_bypass_weekly():
    usage = broker()
    assert usage.reserve(A, JOB, 1, 1, stop_bps=8501).code == "invalid_request"
    assert usage.reserve(A, JOB, 1, 100, stop_bps=100).code == "subscription_cutoff"
    assert usage.reserve(A, JOB, 1, 3001, stop_bps=8000).code == "weekly_cap"
    assert silex(usage, 100, stop_bps=99).code == "global_stop"


def test_preemption_at_next_turn():
    usage = broker()
    current = usage.reserve(A, JOB, 1, 1)
    assert usage.request_silex_preemption().allowed
    assert usage.settle(current.reservation_id, 1).allowed
    assert usage.reserve(A, JOB, 2, 1).code == "silex_preempted"
    active = silex(usage, 1)
    assert usage.clear_silex_preemption().allowed
    assert usage.reserve(B, JOB, 1, 1).code == "silex_preempted"
    assert usage.settle(active.reservation_id, 1).allowed
    assert usage.reserve(A, JOB, 2, 1).allowed


@pytest.mark.parametrize("flag", ["allow_paid_fallback", "metered", "purchase_credits"])
def test_subscription_only(flag):
    usage = broker()
    assert usage.reserve(A, JOB, 1, 1, **{flag: True}).code == "paid_fallback_forbidden"
    assert silex(usage, 1, adapter_subscription_compatible=False).code == "adapter_unsupported"
    assert not usage.reserve(A, JOB, 1, 1, workload="silex").allowed
    assert not usage.reserve("silex", JOB, 1, 1).allowed


@pytest.mark.parametrize("bad", [True, False, -1, 1.0, float("nan"), float("inf"), "1", 0])
def test_strict_numbers(bad):
    usage = broker()
    assert not usage.reserve(A, JOB, bad, 1).allowed
    assert not usage.reserve(A, JOB, 1, bad).allowed
    assert not usage.reserve(A, JOB, 1, 1, stop_bps=bad).allowed
    with pytest.raises(Denied):
        broker(user_warning_bps=bad)
    key = usage.reserve(A, JOB, 1, 1).reservation_id
    assert usage.settle(key, bad).allowed == (type(bad) is int and bad == 0)


def test_store_failures_reset_and_trigger_once_per_streak():
    store = InMemoryUsageLedgerStore()
    trigger = Mock()
    fault = "read"

    @contextmanager
    def transaction():
        if fault == "read":
            raise OSError
        with store.transaction() as state:
            if fault == "corrupt":
                state.preempt = 1
            yield state
            if fault == "write":
                raise OSError

    usage = UsageEnforcement(
        Mock(transaction=transaction), lambda: 0, on_accounting_failure=trigger
    )
    for failure in ("read", "write", "corrupt", "read"):
        fault = failure
        assert usage.reserve(A, JOB, 1, 3000).code == "accounting_unavailable"
    trigger.assert_called_once_with()
    assert not store.snapshot().entries
    fault = None
    key = usage.reserve(A, JOB, 1, 3000).reservation_id
    assert usage.consecutive_failures == 0
    fault = "write"
    for _ in range(3):
        assert usage.settle(key, 0).code == "accounting_unavailable"
    assert trigger.call_count == 2
    fault = None
    assert usage.reserve(A, JOB, 2, 1).code == "weekly_cap"
    assert usage.consecutive_failures == 0


def test_corrupt_entry_and_clock_rollback():
    store = InMemoryUsageLedgerStore()
    key = UsageEnforcement(store, lambda: 2).reserve(A, JOB, 1, 3000).reservation_id
    assert UsageEnforcement(store, lambda: 1).reserve(A, JOB, 2, 1).code == "accounting_unavailable"
    with store.transaction() as state:
        state.entries[key] = replace(state.entries[key], estimated_bps=False)
    assert UsageEnforcement(store, lambda: 2).reserve(A, JOB, 2, 1).code == "accounting_unavailable"
    with pytest.raises(Denied):
        InMemoryUsageLedgerStore(store.snapshot())


def test_dispatcher_rechecks_preflight_without_double_charging():
    usage = broker()

    def allow(_):
        return True

    dispatcher = ProtocolDispatcher(
        BOT,
        registry(),
        LaneIdempotency(InMemoryIdempotencyBackend(), lambda: 0),
        broker_uid=3,
        bot_uid=4,
        role=allow,
        cloud=allow,
        authorize=allow,
        redeem=allow,
        usage=usage.as_usage_hook(lambda _: 1000),
    )

    def execute(admission):
        assert usage.reserve(admission.lane.principal, JOB, admission.request["turn"], 1000).allowed
        return OK

    def dispatch():
        return dispatcher.dispatch(
            encode_frame(STEP), principal=A, caller_uid=FIRST.uid, server_uid=4, execute=execute
        )

    assert dispatch() == dispatch() == OK
    assert usage.reserve(A, JOB, 2, 2000).allowed
    with pytest.raises(Denied):
        dispatch()


def test_open_silex_turn_survives_restart_and_charge_expiry():
    store = InMemoryUsageLedgerStore()
    usage = UsageEnforcement(store, lambda: 0, **POST)
    first = silex(usage, 10)
    assert usage.settle(first.reservation_id, 10, status="partial").allowed
    store = InMemoryUsageLedgerStore(store.snapshot())
    usage = UsageEnforcement(store, lambda: WEEK, **POST)
    assert usage.reserve(A, JOB, 1, 1).code == "silex_preempted"
    assert store.snapshot().totals(A) == (0, 0)
    next_turn = silex(usage, 9500, turn=2)
    assert next_turn.allowed
    assert usage.settle(next_turn.reservation_id, 10).allowed
    assert usage.reserve(A, JOB, 1, 1).allowed
    assert first.reservation_id not in store.snapshot().entries


def test_notification_failure_does_not_lose_reservation():
    usage = broker(notifier=Mock(side_effect=OSError))
    decision = usage.reserve(A, JOB, 1, 3000)
    assert decision.allowed and decision.reservation_id
    assert usage.reserve(A, JOB, 2, 1).code == "weekly_cap"
    assert usage.settle(decision.reservation_id, 3000).allowed

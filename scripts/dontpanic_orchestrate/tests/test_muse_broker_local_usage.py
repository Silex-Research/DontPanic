"""The broker, two synthetic principals and a fake supervisor. No live transport."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import priority_ipc
from dontpanic_orchestrate.muse_broker.local_scheduler import GIB, LocalScheduler, Metrics
from dontpanic_orchestrate.muse_broker.local_usage import DAY, MINUTE, Attempt, LocalUsage
from dontpanic_orchestrate.muse_broker.model_policy import parse_policy
from dontpanic_orchestrate.muse_broker.usage_enforcement import CloudAttempt, Window

from ._model_lanes import CONFIG, document, policy
from .test_muse_broker_usage import POST

A, B = "user-a", "user-b"
RULES = policy()


def key(actor=A, n=1, attempt=1):
    return Attempt(actor, f"{n:032x}", 1, f"{attempt:032x}")


class Rig:
    now = 1_000_000
    ticks = 10_000
    shared = 0
    provider = 0
    generation = 1

    def __init__(self, path):
        self.path = path
        self.stores = []
        self.changes = {}
        self.authorize = Mock(return_value=True)
        self.abort = Mock()
        self.observe = Mock()
        self.readings = Mock(side_effect=self.windows)
        self.restart(create=True)

    def windows(self, provider):
        now = self.now / 1000
        return (Window(self.provider if provider else self.shared, now, now + 1),)

    def restart(self, rules=RULES, create=False, **options):
        self.store = LocalUsage(self.path, create=create)
        self.stores.append(self.store)
        self.s = LocalScheduler(
            self.store,
            rules,
            wall_ms=lambda: self.now,
            monotonic_ms=lambda: self.ticks,
            metrics=self.metrics,
            authorize=self.authorize,
            readings=self.readings,
            abort=self.abort,
            observe=self.observe,
            runner_uid=10,
            **options,
        )
        return self.s

    def metrics(self):
        return replace(
            Metrics(
                self.now,
                (99, 53.99, 99),
                "normal",
                112 * GIB,
                48 * GIB,
                211 * GIB,
                61 * GIB,
                False,
                self.now,
            ),
            **self.changes,
        )

    def feed(self, **changes):
        frame = dict(generation=self.generation, demand=0, active=0, stop=False, heartbeat=self.now)
        return self.s.priority.receive(None, json.dumps(frame | changes).encode())

    def wait(self, ms, refresh=True):
        self.now += ms
        self.ticks += ms
        if refresh:
            assert self.feed()

    def queue(self, k, slot="fast", **bounds):
        end = self.ticks + DAY
        return self.s.enqueue(
            k, slot, **(dict(job_end=end, grant_end=end, window_end=end) | bounds)
        )

    def launch(self, k, slot="fast"):
        assert self.queue(k, slot).allowed
        claim = self.s.claim()
        assert claim.allowed and claim.key == k
        for step in ("test",) if slot == "test" else ("boot", "connect", "infer"):
            assert self.s.advance(k, step).allowed

    def finish(self, k, success=True):
        return self.s.finish(k, verified_exit=True, success=success)

    def allowance(self, actor=A):
        return self.s.local_allowance(actor).allowance

    def cloud(self, k, purpose="build", amount=1, **options):
        provider = "codex" if purpose == "audit" else "claude"
        attempt = CloudAttempt(*k.key, provider, purpose)
        return self.s.reserve(*k.key[:3], amount, attempt=attempt, **options), attempt

    def subscription(self):
        return self.store.db.execute("SELECT data FROM subscription").fetchone()[0]


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(priority_ipc, "peer_uid", lambda _: 10)
    r = Rig(tmp_path.resolve() / "usage.db")
    assert r.feed()
    yield r
    for store in r.stores:
        store.close()


@pytest.mark.parametrize("mode", [{}, POST])
@pytest.mark.parametrize(
    "current,code",
    [
        (8498, None),
        (8499, "subscription_cutoff"),
        (8500, "subscription_cutoff"),
        (9000, "pause_all"),
    ],
)
def test_cutoff_and_shared_emergency(rig, mode, current, code):
    s = rig.restart(**mode)
    rig.shared = current
    k = key()
    assert rig.queue(k, "cloud").allowed
    answer, _ = rig.cloud(k)
    if mode and current == 9000:
        code = "subscription_cutoff"
    assert answer.code == code
    before = rig.subscription()
    if code == "pause_all":
        assert rig.queue(key(B)).code == "pause_all"
    else:
        rig.launch(key(B))
        rig.wait(1234, refresh=False)
        assert rig.finish(key(B)).actual_ms == 1234
    assert rig.subscription() == before
    assert s.reserve(A, k.job_id, 1, 1, stop_bps=8501).code == "invalid_request"


def test_separate_cloud_attempts_recheck_and_settle(rig):
    s = rig.s
    for i, purpose in enumerate(("build", "audit", "repair", "fallback", "plan", "advise"), 1):
        k = key(attempt=i)
        assert rig.queue(k, "cloud").allowed
        assert rig.cloud(k, purpose, metered=True)[0].code == "paid_fallback_forbidden"
        assert (
            rig.cloud(k, purpose, adapter_subscription_compatible=False)[0].code
            == "adapter_unsupported"
        )
        rig.authorize.return_value = False
        assert rig.cloud(k, purpose)[0].code == "cloud_denied"
        rig.authorize.return_value = True
        decision, attempt = rig.cloud(k, purpose, amount=50)
        assert decision.allowed and not rig.cloud(k, purpose)[0].allowed
        reservation = decision.reservation_id
        assert s.check_cloud(reservation, attempt).allowed
        rig.provider = 8450
        assert s.check_cloud(reservation, attempt).code == "subscription_cutoff"
        assert s.settle(reservation, 10, status="partial").allowed
        assert s.settle(reservation, 10).code == "already_settled"
        rig.provider = 0
    with rig.store.transaction() as state:
        assert state.totals(A) == (60, 60)


def test_each_window_counts_pending_only_when_unreflected(rig):
    assert rig.queue(key(), "cloud").allowed
    first, _ = rig.cloud(key(), amount=500)
    k = key(B)
    assert rig.queue(k, "cloud").allowed
    w = Window(7999, 1000, 1001)
    rig.readings.side_effect = lambda _: (Window(5, 1000, 1001), w)
    assert rig.cloud(k)[0].code == "subscription_cutoff"
    w = replace(w, reflected=frozenset((first.reservation_id,)))
    assert rig.cloud(k)[0].allowed


@pytest.mark.parametrize(
    "bad",
    [
        (),
        (Window(0, 999, 1000),),
        (Window(0, 1001, 1002),),
        (Window(-1, 1000, 1001),),
        (Window(1, 1000, 1001, frozenset(("unknown",))),),
    ],
)
def test_missing_provider_vs_missing_shared_readings(rig, bad):
    rig.readings.side_effect = lambda p: bad if p else rig.windows(None)
    assert rig.queue(key(), "cloud").allowed
    assert rig.cloud(key())[0].code == "usage_unknown"
    rig.launch(key(B))
    rig.readings.side_effect = lambda _: bad
    assert rig.s.advance(key(B), "tick").code == "usage_unknown"
    assert rig.finish(key(B)).code == "usage_unknown"


def test_tightened_policy_and_cloud_only_latch(rig):
    data = document()
    data["limits"]["usage"].update(cloud_user_week_bps=100, cloud_stop_bps=8000)
    data["limits"]["fairness"]["queued_per_principal"] = 1
    s = rig.restart(policy(data))
    assert rig.queue(key(), "cloud").allowed
    assert rig.queue(key(n=2)).code == "queue_full"
    assert rig.cloud(key(), amount=101)[0].code == "weekly_cap"
    rig.provider = 7999
    assert rig.cloud(key())[0].code == "subscription_cutoff"
    rig.provider = 0
    assert s.exhaust_cloud(A).allowed
    assert rig.cloud(key())[0].code == "weekly_cap"
    assert s.cancel(key()).allowed
    rig.launch(key(n=2))
    rig.authorize.return_value = False
    assert s.advance(key(n=2), "tick").code == "denied"


def test_single_host_lease_queue_and_fifo_survive_restart(rig):
    first = key()
    rig.launch(first)
    for n in range(2, 12):
        assert rig.queue(key(n=n)).allowed
    assert rig.queue(key(n=12), "cloud").code == "queue_full"
    assert rig.queue(key(B)).allowed
    assert not rig.queue(key(B, attempt=2)).allowed
    assert rig.s.claim().code == "busy"
    assert rig.finish(first).allowed
    s = rig.restart()
    assert s.claim().key == key(B)
    assert rig.queue(key(B, n=2)).allowed
    assert rig.finish(key(B), False).actual_ms == 0
    assert s.claim().key == key(n=2)
    assert not s.advance(key(B, n=2), "boot").allowed
    assert not rig.finish(key(B, n=2)).allowed
    assert rig.finish(key(n=2), False).actual_ms == 0
    assert s.claim().key == key(B, n=2)


def test_same_job_across_providers_and_expired_queue(rig):
    assert rig.queue(key(), "cloud").allowed
    first, _ = rig.cloud(key())
    assert first.allowed
    assert not rig.queue(key(attempt=2)).allowed
    assert rig.queue(key(n=2)).allowed
    assert rig.s.claim().code == "busy"
    rig.wait(120000)
    assert rig.s.settle(first.reservation_id, 2).allowed
    assert rig.s.claim().code == "busy"
    assert rig.s.status(key(n=2)).code == "expired"
    assert rig.allowance().local_gpu_minutes_used == 0
    assert rig.queue(key(n=2, attempt=2)).allowed


def test_two_database_connections_race_claim_and_settlement(rig):
    assert rig.queue(key()).allowed
    assert rig.queue(key(B)).allowed
    brokers = (rig.s, rig.restart())
    barrier = Barrier(2)

    def claim(s):
        barrier.wait(timeout=3)
        return s.claim()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, brokers))
        assert sorted(str(r.code) for r in results) == ["None", "busy"]
        s = brokers[next(i for i, r in enumerate(results) if r.allowed)]
        assert s.advance(key(), "boot").allowed
        rig.wait(1000)

        def finish(_):
            barrier.wait(timeout=3)
            return s.finish(key(), verified_exit=True, success=False)

        results = list(pool.map(finish, range(2)))
    assert {r.code for r in results} == {"failed", "already_settled"}
    assert rig.allowance().daily_remaining_ms == 30 * MINUTE - 1000


def test_exact_rolling_day_week_and_pending_reservations(rig):
    # Seven 4-minute turns and two 1-minute test slots fill each day.
    for day in range(4):
        if day:
            rig.wait(DAY - 26 * MINUTE)
        for n in range(9):
            k = key(n=10 * day + n)
            slot = "code" if n < 7 else "test"
            rig.launch(k, slot)
            duration = (4 if n < 7 else 1) * MINUTE
            if n == 8:
                assert rig.allowance().daily_remaining_ms == 0
            rig.wait(duration)
            assert rig.finish(k).actual_ms == duration
            if not day and not n:
                first = rig.now
        assert rig.queue(key(n=10 * day + 9)).allowed
        assert rig.s.claim().code == "local_cap"
    view = rig.allowance()
    assert view.weekly_remaining_ms == 0 and view.local_gpu_minutes_used == 120
    assert view.weekly_reset_ms == first + 7 * DAY
    assert rig.allowance(B).weekly_remaining_ms == 120 * MINUTE
    rig.wait(first + 7 * DAY - rig.now - 1)
    assert rig.queue(key(n=51)).allowed
    assert rig.s.claim().code == "local_cap"
    rig.wait(1)
    assert rig.allowance().weekly_remaining_ms == 4 * MINUTE
    rig.launch(key(n=52), "code")


def test_aggregate_rounding_wait_time_refund_and_exact_day(rig):
    k = key()
    assert rig.queue(k).allowed
    rig.wait(119999)
    assert rig.allowance().local_gpu_minutes_used == 0
    assert rig.s.claim().allowed
    rig.wait(5000)
    assert rig.s.advance(k, "boot").allowed
    rig.wait(100)
    assert rig.finish(k, False).actual_ms == 100
    first = rig.now
    k = key(n=2)
    rig.launch(k, "test")
    rig.wait(201)
    assert rig.s.cancel(k).allowed
    rig.wait(1000)
    assert rig.finish(k).code == "cancelled"
    assert rig.allowance().local_gpu_minutes_used == 1
    assert rig.allowance().daily_remaining_ms == 30 * MINUTE - 1301
    rig.wait(first + DAY - rig.now - 1)
    assert rig.allowance().daily_remaining_ms == 30 * MINUTE - 1301
    rig.wait(1)
    assert rig.allowance().daily_remaining_ms == 30 * MINUTE - 1201


@pytest.mark.parametrize("value", [54, 54.01, -1, float("nan"), float("inf"), True])
def test_bad_load_at_enqueue(rig, value):
    rig.changes["load_average"] = (0, value, 0)
    assert rig.queue(key()).code == "unhealthy"


def test_load_recovery_persists_needs_two_distinct_samples(rig):
    assert rig.queue(key()).allowed
    rig.changes["load_average"] = (0, 54, 0)
    assert rig.s.claim().code == "unhealthy"
    rig.changes["load_average"] = (0, 50, 0)
    assert rig.s.claim().code == "unhealthy"
    rig.changes["load_average"] = (0, 49.99, 0)
    assert rig.s.claim().code == "unhealthy"
    rig.wait(9999)
    s = rig.restart()
    assert s.claim().code == "unhealthy"
    rig.wait(1)
    assert s.claim().allowed
    rig.changes["load_average"] = (0, 54.01, 0)
    assert s.advance(key(), "boot").code == "unhealthy"
    assert rig.finish(key()).actual_ms == 0


@pytest.mark.parametrize(
    "change",
    [
        dict(pressure="warning"),
        dict(available_bytes=112 * GIB - 1),
        dict(footprint_bytes=48 * GIB + 1),
        dict(free_bytes=211 * GIB - 1),
        dict(reserved_bytes=-1),
        dict(oom=True),
        dict(supervisor_ms=998999),
        dict(sampled_ms=998999),
        dict(sampled_ms=1000001),
        dict(load_average=(0, 54, 0)),
    ],
)
def test_active_pressure_revokes_and_holds_until_verified(rig, change):
    rig.launch(key())
    rig.changes = change
    assert rig.s.advance(key(), "tick").code == "unhealthy"
    rig.abort.assert_called_with(key(), "unhealthy", rig.ticks + 5000)
    assert rig.s.finish(key(), verified_exit=False, success=True).code == "quarantined"
    assert not rig.s.claim().allowed
    assert rig.finish(key()).code == "unhealthy"


def test_priority_overlapping_leases_and_late_result(rig):
    rig.launch(key())
    rig.wait(50)
    assert rig.feed(generation=2, demand=1)
    rig.abort.assert_called_once_with(key(), "silex_preempted", rig.ticks + 5000)
    assert rig.feed(generation=3, demand=1, active=1)
    assert rig.feed(generation=4, active=1)
    assert not rig.feed(generation=4)
    assert not rig.feed(generation=2)
    assert rig.queue(key(B)).code == "silex_preempted"
    rig.changes["pressure"] = "critical"
    assert rig.feed(generation=5)
    assert rig.queue(key(B)).code == "silex_preempted"
    rig.changes.clear()
    assert rig.feed(generation=5)
    assert rig.s.claim().code == "busy"
    rig.wait(100, refresh=False)
    result = rig.finish(key())
    assert (result.code, result.actual_ms) == ("silex_preempted", 150)
    assert not rig.queue(key()).allowed
    rig.launch(key(B))


def test_priority_ipc_closed_schema_peer_stale_and_stop(rig, monkeypatch):
    assert not rig.feed(generation=True)
    assert not rig.feed(active=-1)
    assert not rig.feed(stop=1)
    assert not rig.feed(heartbeat=rig.now + 1)
    assert not rig.feed(extra=0)
    assert not rig.s.priority.receive(None, b'{"active":1,"active":0}')
    assert not rig.s.priority.receive(None, b" " * 513)
    with monkeypatch.context() as m:
        m.setattr(priority_ipc, "peer_uid", lambda _: 11)
        assert not rig.feed(generation=2, stop=True)
    rig.wait(5000, refresh=False)
    rig.launch(key())
    rig.wait(1, refresh=False)
    assert rig.s.advance(key(), "tick").code == "silex_preempted"
    assert rig.feed(generation=2, stop=True)
    assert rig.queue(key(B)).code == "silex_preempted"


def test_manual_preemption_and_latest_partial_cannot_be_cleared_by_feed(rig):
    s = rig.s
    assert s.request_silex_preemption().allowed
    assert rig.feed(generation=2, demand=1) and rig.feed(generation=3)
    assert rig.queue(key()).code == "silex_preempted"
    assert s.clear_silex_preemption().allowed
    first = s.reserve("silex", "build", 1, 1, workload="silex")
    assert rig.queue(key()).code == "silex_preempted"
    assert s.settle(first.reservation_id, 2, status="partial").allowed
    assert rig.queue(key()).code == "silex_preempted"
    second = s.reserve("silex", "build", 2, 1, workload="silex")
    assert s.settle(second.reservation_id, 1).allowed
    rig.launch(key())
    rig.shared = 9000
    assert s.advance(key(), "tick").code == "pause_all"


def test_interrupted_settlement_keeps_reservation_and_never_resumes(rig, monkeypatch):
    rig.launch(key(), "code")
    original = rig.store.settle_local

    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise OSError

    monkeypatch.setattr(rig.store, "settle_local", interrupted)
    rig.wait(200)
    assert rig.finish(key()).code == "accounting_unavailable"
    s = rig.restart()
    assert not s.advance(key(), "infer").allowed
    assert rig.queue(key(B)).allowed
    assert s.claim().code == "busy"
    rig.wait(8 * DAY)
    assert rig.allowance().local_gpu_minutes_used == 4
    result = rig.finish(key())
    assert result.code == "interrupted" and result.actual_ms == 4 * MINUTE
    assert rig.finish(key()).code == "already_settled"
    assert rig.allowance().local_gpu_minutes_used == 4


@pytest.mark.parametrize("bound", ["job_end", "grant_end", "window_end"])
def test_shortened_deadline_and_cleanup_overrun_quarantines(rig, bound):
    k = key()
    assert rig.queue(k, **{bound: rig.ticks + 15000}).allowed
    assert rig.s.claim().deadline_ms == rig.ticks + 15000
    assert rig.s.advance(k, "boot").deadline_ms == rig.ticks + 10000
    rig.wait(10000)
    assert rig.s.advance(k, "connect").code == "timeout"
    rig.wait(5001)
    assert rig.finish(k).actual_ms == 15001
    assert rig.restart().claim().code == "quarantined"


def test_disabled_file_and_single_use_transitions(rig):
    rig.restart(parse_policy(CONFIG.read_bytes()))
    assert rig.queue(key()).code == "disabled"
    s = rig.restart()
    assert rig.queue(key()).allowed and s.claim().allowed
    assert s.advance(key(), "boot").deadline_ms == rig.ticks + 20000
    assert not s.advance(key(), "boot").allowed
    assert s.advance(key(), "connect").deadline_ms == rig.ticks + 2000
    rig.changes["pressure"] = "unknown"
    assert s.advance(key(), "infer").code == "unhealthy"


@pytest.mark.parametrize("mode", [{}, POST])
def test_wire_allowance_and_hooks_share_cloud_limit_without_mutation(rig, mode):
    from types import SimpleNamespace

    from dontpanic_orchestrate.muse_broker.contracts import validate_result

    s = rig.restart(**mode)
    before = rig.subscription()
    rig.shared = 8500
    rig.launch(key(B))
    rig.wait(2001)
    assert rig.finish(key(B)).allowed
    assert rig.queue(key(), "cloud").allowed
    attempt = CloudAttempt(*key().key, "claude", "build")
    admission = SimpleNamespace(
        lane=SimpleNamespace(principal=A), request=dict(job_id=key().job_id, turn=1)
    )
    hook = s.as_usage_hook(resolve=lambda _: attempt)
    for rig.shared, expected in [(8498, True), (8499, False), (8500, False)]:
        result = s.my_usage(A, "claude")
        validate_result("my_usage", result.usage)
        assert result.usage["cloud_available"] is hook(admission) is expected
        assert result.usage["local_gpu_minutes_used"] == 0
        assert s.my_usage(B, "codex").usage["local_gpu_minutes_used"] == 1
    assert rig.subscription() == before
    assert not rig.abort.called


def test_active_stricter_cloud_stop_fences_late_output_without_killing_local(rig):
    rig.launch(key(B))
    assert rig.queue(key(), "cloud").allowed
    result, attempt = rig.cloud(key(), stop_bps=8000)
    rig.provider = 7999
    assert rig.s.check_cloud(result.reservation_id, attempt).code == "subscription_cutoff"
    rig.abort.assert_called_with(key(), "subscription_cutoff", rig.ticks)
    rig.provider = 0
    assert not rig.s.check_cloud(result.reservation_id, attempt).allowed
    assert rig.s.settle(result.reservation_id, 20).allowed
    assert rig.finish(key(B)).allowed


def test_active_rollback_aborts_even_when_accounting_cannot_commit(rig):
    rig.launch(key())
    rig.now -= 1
    assert rig.s.advance(key(), "tick").code == "accounting_unavailable"
    rig.abort.assert_called_with(None, "accounting_unavailable", 0)
    rig.now += 1
    assert not rig.s.advance(key(), "tick").allowed
    assert rig.finish(key()).code == "interrupted"


def test_attempt_deadlines_and_stale_queue_disposition(rig):
    k = key()
    assert rig.queue(k).allowed
    rig.wait(120000)
    assert rig.s.status(k).code == "expired"
    k = key(attempt=2)
    assert rig.queue(k).allowed and rig.s.claim().allowed
    assert rig.s.advance(k, "boot").allowed
    assert rig.s.advance(k, "connect").allowed
    rig.wait(2000)
    assert rig.s.advance(k, "infer").code == "timeout"
    assert rig.finish(k).actual_ms == 2000
    rig.launch(key(n=2), "test")
    rig.wait(55000)
    assert rig.s.advance(key(n=2), "tick").code == "timeout"
    rig.wait(5000)
    assert rig.finish(key(n=2)).actual_ms == MINUTE
    rig.launch(key(n=3))


def test_priority_race_with_claim_is_serialized_across_connections(rig):
    assert rig.queue(key()).allowed
    first = rig.s
    rig.restart()
    barrier = Barrier(2)

    def work(i):
        barrier.wait(timeout=3)
        return first.claim() if i == 0 else rig.feed(generation=2, demand=1)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claim, busy = pool.map(work, range(2))
    assert busy
    assert claim.allowed or claim.code == "silex_preempted"
    assert not first.advance(key(), "boot").allowed
    assert rig.s.claim().code == "silex_preempted"


def test_meter_and_queue_honor_tighter_policy_and_cross_user_binding(rig):
    data = document()
    data["limits"]["usage"].update(local_minutes_per_day=4, local_minutes_per_week=4)
    s = rig.restart(policy(data))
    rig.launch(key(), "code")
    assert rig.allowance().weekly_remaining_ms == 0
    assert rig.allowance(B).daily_remaining_ms == 4 * MINUTE
    assert not s.cancel(key(B)).allowed
    assert not rig.finish(key(B)).allowed
    assert s.advance(key(), "tick").allowed
    rig.wait(123)
    assert rig.finish(key()).actual_ms == 123
    assert rig.queue(key(n=2), "code").allowed
    assert s.claim().code == "local_cap"
    rig.launch(key(B), "code")


def test_authenticated_ipc_uses_kernel_peer_and_rejects_wrong_family():
    import socket
    import struct
    import sys

    publish = Mock(return_value=True)
    ipc = priority_ipc.PriorityIPC(10, publish)
    frame = b'{"generation":0,"heartbeat":0,"demand":0,"active":1,"stop":false}'
    sock = Mock(family=socket.AF_UNIX)
    if sys.platform == "darwin":
        sock.getsockopt.return_value = struct.pack("=II", 0, 10)
    else:
        sock.getsockopt.return_value = struct.pack("=iII", 1, 10, 2)
    assert ipc.receive(sock, frame)
    sock.family = socket.AF_INET
    assert not ipc.receive(sock, frame)
    publish.assert_called_once_with(priority_ipc.Priority(0, 0, 1, False, 0))


def test_private_store_refuses_replacement_and_missing_state(tmp_path):
    from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied

    path = tmp_path.resolve() / "usage.db"
    with pytest.raises(FileNotFoundError):
        LocalUsage(path)
    store = LocalUsage(path, create=True)
    store.close()
    with pytest.raises(FileExistsError):
        LocalUsage(path, create=True)
    link = path.with_suffix(".link")
    link.symlink_to(path)
    with pytest.raises(Denied):
        LocalUsage(link)
    path.chmod(0o644)
    with pytest.raises(Denied):
        LocalUsage(path)


def test_local_dispatch_hook_requires_matching_claim_and_no_subscription(rig):
    from types import SimpleNamespace

    rig.shared = 8500
    before = rig.subscription()
    k = key()
    check = rig.s.as_local_usage_hook(lambda _: k)
    request = SimpleNamespace(
        lane=SimpleNamespace(principal=A), request=dict(job_id=k.job_id, turn=1)
    )
    assert not check(request)
    rig.launch(k)
    assert check(request)
    request.lane.principal = B
    assert not check(request)
    request.lane.principal = A
    request.request["turn"] = 2
    assert not check(request)
    assert rig.finish(k).allowed
    request.request["turn"] = 1
    assert not check(request)
    assert rig.subscription() == before

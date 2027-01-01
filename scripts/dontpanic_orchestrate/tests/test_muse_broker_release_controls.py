"""Offline release and bidirectional isolation tests across WO-3b through WO-9."""

from secrets import token_hex
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.contracts import THREAD_STATUS
from dontpanic_orchestrate.muse_broker.drift_detector import SURFACES, DriftDetector
from dontpanic_orchestrate.muse_broker.emergency_controls import PeerCredentials
from dontpanic_orchestrate.muse_broker.fake_backend import FakeBackend
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.private_records import KINDS, PrivateRecords, UserKeys
from dontpanic_orchestrate.muse_broker.release_controls import ReleaseControls, ReleaseEvent
from dontpanic_orchestrate.muse_broker.usage_enforcement import (
    InMemoryUsageLedgerStore,
    UsageEnforcement,
)
from dontpanic_orchestrate.tests.test_muse_broker_oauth import UID, Harness, denied

A, B = "user-a", "user-b"
OWNER = PeerCredentials(1)
MISSING = "f" * 32
both = pytest.mark.parametrize(("actor", "other"), [(A, B), (B, A)])


@pytest.fixture(scope="module")
def keys():
    def generate(actor):
        phrase = token_hex(24)
        return UserKeys.unlock(UserKeys.generate(actor, phrase), phrase)

    return {actor: generate(actor) for actor in (A, B)}


@pytest.fixture
def rig(keys):
    clock = Mock(return_value=100)
    records = PrivateRecords(tuple(k.public() for k in keys.values()), clock)
    backend = FakeBackend()
    store = InMemoryUsageLedgerStore()
    service = ReleaseControls(backend, records, store, clock, owner_uid=OWNER.uid)
    return SimpleNamespace(
        s=service, clock=clock, records=records, store=store, lanes=backend._registries
    )


def task(pid, **fields):
    return (
        dict(project_id=pid, kind="build", prompt="Private prompt", idempotency_key=token_hex(8))
        | fields
    )


def seed(rig, actor):
    s = rig.s
    pid = s.call(
        actor, "new_project", dict(name="Orbit", kind="app", idempotency_key=token_hex(8))
    )["project_id"]
    args = task(pid)
    result = s.call(actor, "start_task", args)
    tid = rig.lanes[actor].current
    s.update(actor, tid, dict(name="Orbit " + actor, brief="Private brief"))
    rid = s.detail(actor, tid)["prompt_ids"][0]
    return SimpleNamespace(
        pid=pid, tid=tid, jid=result["job_id"], args=args, result=result, rid=rid
    )


def refused(fn, *args, status=403, **kwargs):
    reason = "paused" if status == 503 else "denied"
    with pytest.raises(Denied, match=f"^{reason}$") as exc:
        fn(*args, **kwargs)
    assert exc.value.status == status
    assert exc.value.__context__ is None


def blocked(rig, actor, x, status):
    s = rig.s
    lane = rig.lanes[actor]
    before = (
        lane.sequence,
        lane.current,
        rig.store.snapshot(),
        rig.records.list_records(actor, actor),
        rig.records.audit(actor),
    )
    for name, args in [
        ("new_project", dict(name="Orbit", kind="app", idempotency_key=token_hex(8))),
        ("list_projects", {}),
        ("ask", dict(prompt="Question", idempotency_key=token_hex(8))),
        ("start_task", x.args),
        ("start_task", task(x.pid)),
        ("list_threads", {}),
        ("open_thread", dict(ref="1")),
        ("my_usage", {}),
        ("task_status", dict(job_id=x.jid)),
        ("task_result", dict(job_id=x.jid)),
        ("cancel_task", dict(job_id=x.jid, idempotency_key=token_hex(8))),
        ("unknown", {}),
    ]:
        refused(s.call, actor, name, args, status=status)
    for method, args in [
        (s.board, (x.pid,)),
        (s.dashboard, ({},)),
        (s.detail, (x.tid,)),
        (s.update, (x.tid, dict(name="Changed"))),
        (s.start_child, (x.tid, task(x.pid, kind="review"))),
        (s.read, (x.rid,)),
        (s.list_records, (actor,)),
        (s.replay, (x.rid, None)),
    ]:
        refused(method, actor, *args, status=status)
    assert before == (
        lane.sequence,
        lane.current,
        rig.store.snapshot(),
        rig.records.list_records(actor, actor),
        rig.records.audit(actor),
    )
    assert lane.threads[x.tid]["name"] == "Orbit " + actor


@both
def test_soft_stop_cancels_only_target_immediately(rig, actor, other):
    s = rig.s
    x = seed(rig, actor)
    y = seed(rig, other)
    child = s.start_child(actor, x.tid, task(x.pid, kind="review"))["job_id"]
    s.child_turn(actor, child, "First step")
    jobs = rig.lanes[actor].jobs
    for _ in range(2):
        assert s.trigger(OWNER, "owner", level=1, subject=actor) == 1
    assert s.ledger(OWNER) == (ReleaseEvent(1, "owner", 100, actor, 2),)
    blocked(rig, actor, x, 403)
    assert jobs[x.jid].status == jobs[child].status == "cancelled"
    refused(s.advance_job, actor, x.jid, "done")
    refused(s.child_turn, actor, child, "Second step")
    assert jobs[x.jid].status == jobs[child].status == "cancelled"
    s.advance_job(other, y.jid, "done")
    assert rig.lanes[other].jobs[y.jid].status == "done"
    # The other principal's work went on and now waits for its audit.
    assert s.call(other, "task_status", dict(job_id=y.jid)) == dict(
        status="paused", step="awaiting independent audit", tokens_so_far=1
    )
    assert s.board(other, y.pid)["done"][0]["thread_id"] == y.tid
    assert len(s.dashboard(other, {})) == 1
    refused(s.detail, other, x.tid)
    refused(s.detail, other, MISSING)
    s.clear(OWNER, actor)
    assert s.detail(actor, jobs[child].thread["thread_id"])["brief"].endswith("First step")
    assert s.call(actor, "task_status", dict(job_id=x.jid))["status"] == "cancelled"


@pytest.mark.parametrize(
    "trigger,level",
    [
        ("owner", 2),
        ("owner", 3),
        ("usage_stop", 2),
        ("secret", 2),
        ("drift", 3),
        ("Private prompt", 3),
    ],
)
def test_stop_resume_preserves_finished_steps_and_replay(rig, trigger, level):
    s = rig.s
    x = seed(rig, A)
    y = seed(rig, B)
    s.advance_job(A, x.jid, "done")
    s.call(A, "task_status", dict(job_id=x.jid))
    child = s.start_child(A, x.tid, task(x.pid, kind="review"))["job_id"]
    s.child_turn(A, child, "First step")
    lane = rig.lanes[A]
    before = rig.store.snapshot()
    options = dict(level=level) if trigger == "owner" else {}
    assert s.trigger(OWNER, trigger, **options) == level
    assert s.closure_verified is (level == 3)
    assert s.public_open is (level == 2)
    assert lane.jobs[child].status == rig.lanes[B].jobs[y.jid].status == "paused"
    assert lane.jobs[x.jid].status == "done"
    for actor, item in [(A, x), (B, y)]:
        blocked(rig, actor, item, 503)
    refused(s.child_turn, A, child, "Skipped", status=503)
    refused(s.advance_job, B, y.jid, "done", status=503)
    refused(s.reopen, OWNER)
    s.clear(OWNER)
    refused(s.dashboard, A, {}, status=503)
    assert s.trigger(OWNER, trigger, **options) == level
    label = "unknown" if trigger == "Private prompt" else trigger
    assert s.ledger(OWNER) == (ReleaseEvent(level, label, 100, None, 2),)
    s.reopen(OWNER)
    refused(s.reopen, OWNER)
    assert s.public_open is (level == 2)
    assert rig.lanes[B].jobs[y.jid].status == "paused"
    refused(s.child_turn, A, child, "old invocation")
    refused(s.reauthorize, PeerCredentials(2), A, child)
    s.reauthorize(OWNER, A, child)
    s.reauthorize(OWNER, B, y.jid)
    refused(s.reauthorize, OWNER, B, y.jid)
    assert s.child_turn(A, child, "Second step")["turns"] == 2
    assert s.call(A, "start_task", x.args) == x.result
    assert s.detail(A, x.tid)["prompt_ids"] == [x.rid]
    assert len(lane.pulls) == 1 and len(lane.jobs) == 2
    assert rig.store.snapshot() == before
    s.advance_job(B, y.jid, "done")


@pytest.mark.parametrize("level", [2, 3])
def test_disable_during_stop_survives_reopen(rig, level):
    s = rig.s
    x = seed(rig, B)
    s.trigger(OWNER, "owner", level=level)
    assert s.trigger(OWNER, "owner", level=1, subject=B) == level
    s.clear(OWNER)
    assert s.trigger(OWNER, "owner", level=1, subject=B) == level
    assert s.trigger(OWNER, "owner", level=2) == level
    assert s.ledger(OWNER) == (
        ReleaseEvent(level, "owner", 100, None, 1),
        ReleaseEvent(1, "owner", 100, B, 1),
    )
    s.reopen(OWNER)
    assert s.dashboard(A, {}) == []
    refused(s.dashboard, B, {})
    refused(s.advance_job, B, x.jid, "done")
    assert rig.lanes[B].jobs[x.jid].status == "cancelled"
    s.clear(OWNER, B)
    assert len(s.dashboard(B, {})) == 1


@pytest.mark.parametrize(
    "trigger,level", [("owner", 2), ("owner", 3), ("unknown", 3), ("accounting_failure", 2)]
)
def test_unreadable_controls_still_checkpoint_and_lock_down(rig, trigger, level):
    s = rig.s
    x = seed(rig, A)
    s._controls._store.data = None
    with pytest.raises(Denied) as exc:
        s.trigger(OWNER, trigger, level=level)
    assert exc.value.status == 503
    assert s.ledger(OWNER) == (ReleaseEvent(level, trigger, 100, None, 1),)
    assert rig.lanes[A].jobs[x.jid].status == "paused"
    assert not s.public_open and s.closure_verified
    refused(s.dashboard, A, {}, status=503)


def test_escalation_never_weakens_stop_or_loses_soft_cancel(rig):
    s = rig.s
    x = seed(rig, A)
    s.trigger(OWNER, "owner", level=1, subject=A)
    s.trigger(OWNER, "secret")
    s.trigger(OWNER, "drift")
    for level in (3, 2):
        assert s.trigger(OWNER, "owner", level=level, subject=B) == 3
    assert [row.level for row in s.ledger(OWNER)] == [1, 2, 3]
    assert not s.public_open and s.closure_verified
    s.clear(OWNER)
    s.reopen(OWNER)
    refused(s.detail, A, x.tid)
    s.clear(OWNER, A)
    refused(s.advance_job, A, x.jid, "done")
    assert rig.lanes[A].jobs[x.jid].status == "cancelled"
    assert s.dashboard(B, {}) == []


def test_failed_closure_stays_stopped(rig):
    s = rig.s
    rig.clock.side_effect = [100, 100, 111]
    with pytest.raises(Denied) as exc:
        s.trigger(OWNER, "owner", level=3)
    assert exc.value.status == 503 and not s.closure_verified
    refused(s.dashboard, A, {}, status=503)
    assert len(s.ledger(OWNER)) == 1


@pytest.mark.parametrize(
    "peer", [A, B, None, "owner", PeerCredentials(2), PeerCredentials(True), PeerCredentials(99)]
)
def test_owner_only(rig, peer):
    s = rig.s
    for label in ("owner", "secret", "accounting_failure", "unknown"):
        refused(s.trigger, peer, label, level=3)
    refused(s.accounting_success, peer)
    refused(s.owner_view, peer)
    refused(s.ledger, peer)
    assert not s.ledger(OWNER) and s.public_open
    s.trigger(OWNER, "owner", level=1, subject=B)
    refused(s.clear, peer, B)
    s.trigger(OWNER, "secret")
    refused(s.clear, peer)
    s.clear(OWNER)
    refused(s.reopen, peer)
    refused(s.dashboard, A, {}, status=503)


def test_invalid_scope_and_level(rig):
    for level, subject in [(1, None), (1, "unknown"), (1, []), (True, A), (0, A), (4, B)]:
        refused(rig.s.trigger, OWNER, "owner", level=level, subject=subject)
    assert not rig.s.ledger(OWNER)


def test_consecutive_accounting_errors(rig, monkeypatch):
    s = rig.s
    original = rig.store.transaction
    for n in (2, 3):
        monkeypatch.setattr(rig.store, "transaction", Mock(side_effect=OSError))
        for i in range(n):
            refused(s.call, A, "my_usage", {}, status=503 if i == 2 else 403)
        monkeypatch.setattr(rig.store, "transaction", original)
        if n == 2:
            assert not s.ledger(OWNER)
            s.call(B, "my_usage", {})
    assert s.ledger(OWNER) == (ReleaseEvent(2, "accounting_failure", 100, None, 0),)
    refused(s.dashboard, B, {}, status=503)


@pytest.mark.parametrize("tool", ["ask", "my_usage"])
def test_plan_stop_from_usage_decision(rig, tool):
    usage = UsageEnforcement(rig.store, rig.clock)
    for actor, amount in [(A, 3000), (B, 3000)]:
        reservation = usage.reserve(actor, token_hex(8), 1, amount)
        assert usage.settle(reservation.reservation_id, amount + 1500).allowed
    args = dict(prompt="Question", idempotency_key=token_hex(8)) if tool == "ask" else {}
    refused(rig.s.call, A, tool, args, status=503)
    assert rig.s.ledger(OWNER) == (ReleaseEvent(2, "usage_stop", 100, None, 0),)
    assert not rig.records.list_records(A, A)


@both
def test_isolation_including_missing_references_and_replay(rig, keys, actor, other):
    s = rig.s
    own = seed(rig, actor)
    foreign = seed(rig, other)
    s.call(other, "ask", dict(prompt="Another question", idempotency_key=token_hex(8)))
    assert s.call(actor, "my_usage", {})["cloud_tokens_used"] == 1
    assert s.call(other, "my_usage", {})["cloud_tokens_used"] == 2
    assert [p["project_id"] for p in s.call(actor, "list_projects", {})["projects"]] == [own.pid]
    assert [t["thread_id"] for t in s.call(actor, "list_threads", {})["threads"]] == [own.tid]
    assert [t["thread_id"] for t in s.dashboard(actor, {})] == [own.tid]
    assert [t["thread_id"] for t in s.board(actor, own.pid)["active"]] == [own.tid]
    assert [r.record_id for r in s.list_records(actor, actor)] == [own.rid]
    grant = keys[other].consent(foreign.rid, "review", rig.clock)
    before = s.detail(other, foreign.tid)
    usage = rig.store.snapshot()
    missing = SimpleNamespace(pid=MISSING, tid=MISSING, jid=MISSING, rid=MISSING)
    for target, user in [(foreign, other), (missing, "unknown")]:
        for tool, args in [
            ("list_projects", dict(user_id=user)),
            ("my_usage", dict(user_id=user)),
            ("ask", dict(project_id=target.pid, prompt="Question", idempotency_key=token_hex(8))),
            ("start_task", task(target.pid)),
            ("start_task", task(own.pid, thread_id=target.tid)),
            ("start_task", task(target.pid, thread_id=target.tid)),
            ("task_status", dict(job_id=target.jid)),
            ("task_result", dict(job_id=target.jid)),
            ("cancel_task", dict(job_id=target.jid, idempotency_key=token_hex(8))),
            ("list_threads", dict(project_id=target.pid)),
            ("open_thread", dict(project_id=target.pid, ref="1")),
            ("open_thread", dict(ref="Orbit " + user)),
        ]:
            refused(s.call, actor, tool, args)
        refused(s.board, actor, target.pid)
        refused(s.dashboard, actor, dict(project_id=target.pid))
        refused(s.detail, actor, target.tid)
        refused(s.detail, actor, own.tid, grant=grant)
        refused(s.update, actor, target.tid, dict(name="Changed"))
        refused(s.start_child, actor, target.tid, task(own.pid, kind="review"))
        refused(s.advance_job, actor, target.jid, "done")
        refused(s.child_turn, actor, target.jid, "Changed")
        refused(s.read, actor, target.rid)
        refused(s.list_records, actor, user)
        refused(s.replay, actor, target.rid, grant)
        refused(s.replay, actor, target.rid, keys[actor].consent(target.rid, "review", rig.clock))
    assert rig.store.snapshot() == usage
    assert rig.lanes[actor].current == own.tid
    assert s.detail(other, foreign.tid) == before
    assert rig.lanes[other].jobs[foreign.jid].status == "queued"
    assert not rig.records.audit(other)
    envelope = s.replay(other, foreign.rid, grant)
    assert keys[other].decrypt(envelope, rig.clock)[1] == foreign.args["prompt"]


def test_owner_only_sees_suppressed_aggregates(rig):
    s = rig.s
    hidden = dict(count=None, suppressed=True)
    empty = s.owner_view(OWNER)
    assert empty == dict(
        threads=dict.fromkeys([*THREAD_STATUS["enum"], "total"], hidden),
        records=dict.fromkeys([*KINDS, "total"], hidden),
    )
    for actor in (A, B, A, B):
        x = seed(rig, actor)
        refused(s.detail, OWNER, x.tid)
        refused(s.read, OWNER, x.rid)
        refused(s.call, OWNER, "my_usage", {})
        assert s.owner_view(OWNER) == empty
    seed(rig, A)
    empty["threads"]["active"] = empty["records"]["prompt"] = dict(count=5, suppressed=False)
    assert s.owner_view(OWNER) == empty


def hooked(rig, **hooks):
    """Rebuild the rig's service with revocation hooks over the same stores."""
    rig.s = ReleaseControls(
        rig.s._backend, rig.records, rig.store, rig.clock, owner_uid=OWNER.uid, **hooks
    )
    return rig.s


def test_failed_closure_can_be_retried_without_a_second_row(rig):
    s = rig.s
    x = seed(rig, A)
    lockdown = Mock(wraps=s._controls.lockdown)
    s._controls.lockdown = lockdown
    # Ledger row, then start and end of a closure that takes eleven seconds.
    rig.clock.side_effect = [100, 100, 111]
    with denied(503):
        s.trigger(OWNER, "drift")
    assert not s.closure_verified
    rig.clock.side_effect = [200, 211]
    with denied(503):
        s.trigger(OWNER, "drift")
    assert not s.closure_verified
    rig.clock.side_effect = None
    assert s.trigger(OWNER, "drift") == 3
    assert s.closure_verified and lockdown.call_count == 3
    for trigger in ("drift", "unknown", "secret"):
        assert s.trigger(OWNER, trigger) == 3
    assert lockdown.call_count == 3
    assert s.ledger(OWNER) == (ReleaseEvent(3, "drift", 100, None, 1),)
    s.clear(OWNER)
    s.reopen(OWNER)
    assert rig.lanes[A].jobs[x.jid].status == "paused"
    s.reauthorize(OWNER, A, x.jid)
    assert rig.lanes[A].jobs[x.jid].status == "queued"


def test_level_two_does_not_retry_closure(rig):
    s = rig.s
    rig.clock.side_effect = [100, 100, 111]
    with denied(503):
        s.trigger(OWNER, "owner", level=3)
    rig.clock.side_effect = None
    assert s.trigger(OWNER, "owner", level=2) == 3
    assert not s.closure_verified


def test_detector_stop_without_a_ledger_row(rig):
    s = rig.s
    expected = dict.fromkeys(SURFACES, "a" * 64)
    detector = DriftDetector(expected, dict, rig.clock, s._controls, PeerCredentials(2), Mock())
    assert detector.check("minute") == SURFACES
    assert s.closure_verified
    assert s.trigger(OWNER, "drift") == 3
    assert not s.ledger(OWNER)


def detector(rig):
    expected = dict.fromkeys(SURFACES, "a" * 64)
    controls = rig.s._controls
    return DriftDetector(expected, dict, rig.clock, controls, PeerCredentials(2), Mock())


def test_detector_lockdown_raises_an_earlier_level_two_stop(rig):
    s = rig.s
    assert s.trigger(OWNER, "owner", level=2) == 2
    detector(rig).check("minute")
    lockdown = Mock(wraps=s._controls.lockdown)
    s._controls.lockdown = lockdown
    for trigger in ("secret", "drift", "usage_stop", "unknown"):
        assert s.trigger(OWNER, trigger) == 3
    # Clearing the marker leaves the level 3 stop pending.
    s.clear(OWNER)
    assert s.trigger(OWNER, "owner", level=2) == s.trigger(OWNER, "drift") == 3
    lockdown.assert_not_called()
    assert [row.level for row in s.ledger(OWNER)] == [2]
    # Reopening ends the transition, so the next stop starts from its own level.
    s.reopen(OWNER)
    assert s.trigger(OWNER, "owner", level=2) == 2


def test_failed_detector_closure_is_still_retried(rig):
    s = rig.s
    s.trigger(OWNER, "owner", level=2)
    # The detector's timestamp, then start and end of a closure that takes eleven seconds.
    rig.clock.side_effect = [100, 100, 111]
    with denied(503):
        detector(rig).check("minute")
    rig.clock.side_effect = None
    assert s.trigger(OWNER, "secret") == 3 and not s.closure_verified
    assert s.trigger(OWNER, "drift") == 3 and s.closure_verified


@pytest.mark.parametrize(
    ("trigger", "options", "scope"),
    [
        ("owner", dict(level=1, subject=A), A),
        ("owner", dict(level=1, subject=B), B),
        ("owner", dict(level=2), None),
        ("secret", {}, None),
        ("usage_stop", {}, None),
        ("owner", dict(level=3), None),
        ("drift", {}, None),
        ("unknown", {}, None),
    ],
)
def test_revocation_hooks_receive_exact_scope(rig, trigger, options, scope):
    grants, sessions = Mock(), Mock()
    s = hooked(rig, revoke_grants=grants, revoke_sessions=sessions)
    for _ in range(2):
        s.trigger(OWNER, trigger, **options)
    grants.assert_called_once_with(scope)
    sessions.assert_called_once_with(scope)
    assert s.revocation_verified


@pytest.mark.parametrize("bad", ["revoke_grants", "revoke_sessions"])
@pytest.mark.parametrize("level", [2, 3])
def test_failed_hook_contains_but_is_not_reported_as_contained(rig, bad, level):
    hooks = dict(revoke_grants=Mock(), revoke_sessions=Mock())
    hooks[bad].side_effect = OSError("hidden")
    s = hooked(rig, **hooks)
    x = seed(rig, A)
    for _ in range(2):
        with denied(503):
            s.trigger(OWNER, "owner", level=level)
        assert not s.revocation_verified
        # The other hook and every later containment step still ran.
        assert all(hook.called for hook in hooks.values())
        assert rig.lanes[A].jobs[x.jid].status == "paused"
        assert s.public_open is (level == 2) and s.closure_verified is (level == 3)
        refused(s.dashboard, A, {}, status=503)
    assert "hidden" not in str(s._controls.log)
    s.clear(OWNER)
    with denied(503):
        s.reopen(OWNER)
    hooks[bad].side_effect = None
    assert s.trigger(OWNER, "owner", level=level) == level
    assert s.revocation_verified and len(s.ledger(OWNER)) == 1
    calls = hooks[bad].call_count
    assert s.trigger(OWNER, "owner", level=level) == level
    assert hooks[bad].call_count == calls
    s.clear(OWNER)
    s.reopen(OWNER)
    assert len(s.dashboard(A, {})) == 1


@pytest.mark.parametrize("bad", ["revoke_grants", "revoke_sessions"])
def test_failed_subject_hook_retries_and_blocks_clear(rig, bad):
    hooks = dict(revoke_grants=Mock(), revoke_sessions=Mock())
    hooks[bad].side_effect = OSError
    s = hooked(rig, **hooks)
    with denied(503):
        s.trigger(OWNER, "owner", level=1, subject=A)
    refused(s.dashboard, A, {})
    assert s.dashboard(B, {}) == [] and not s.revocation_verified
    with denied(503):
        s.clear(OWNER, A)
    # Another subject's stop neither hides nor repairs the failure.
    with denied(503):
        s.trigger(OWNER, "owner", level=1, subject=B)
    hooks[bad].side_effect = None
    assert s.trigger(OWNER, "owner", level=1, subject=B) == 1
    assert not s.revocation_verified
    assert s.trigger(OWNER, "owner", level=1, subject=A) == 1
    assert s.revocation_verified
    assert [row.subject for row in s.ledger(OWNER)] == [A, B]
    s.clear(OWNER, A)
    assert s.dashboard(A, {}) == []


def test_global_revocation_covers_an_earlier_subject_failure(rig):
    grants = Mock(side_effect=OSError)
    s = hooked(rig, revoke_grants=grants)
    with denied(503):
        s.trigger(OWNER, "owner", level=1, subject=A)
    grants.side_effect = None
    assert s.trigger(OWNER, "owner", level=2) == 2
    assert s.revocation_verified


def test_hooks_do_not_change_owner_authorization(rig):
    grants = Mock()
    s = hooked(rig, revoke_grants=grants)
    for peer in (A, None, PeerCredentials(2)):
        refused(s.trigger, peer, "drift")
    grants.assert_not_called()


def test_hooks_revoke_real_grants_and_sessions(rig, tmp_path):
    h = Harness(tmp_path / "state.db")
    revoke = h.service.emergency_revoke
    s = hooked(rig, revoke_grants=revoke, revoke_sessions=revoke)
    job, worker, _ = h.running()
    other = h.service.submit(h.login(sub="sub-b", sid="two"), "project", "thread", ("model",))
    assert s.trigger(OWNER, "owner", level=1, subject=A) == 1
    with denied(403):
        h.service.renew(worker, job, caller_uid=UID)
    with denied(403):
        h.login()
    # The other principal keeps its job and session.
    other_worker = h.service.start_worker(other, caller_uid=102)
    h.service.renew(other_worker, other, caller_uid=102)
    assert s.trigger(OWNER, "drift") == 3
    with denied(403):
        h.service.renew(other_worker, other, caller_uid=102)
    with denied(403):
        h.login(sub="sub-b", sid="three")
    h.service.close()


def test_combined_hook_revokes_once_per_transition(rig, tmp_path):
    h = Harness(tmp_path / "state.db")

    def records():
        query = "SELECT p,epoch,reason FROM revocations ORDER BY revoked_at,p,epoch"
        return h.service._db.execute(query).fetchall()

    # The same hook for both, once directly and once behind two different wrappers.
    for revoke in (h.service.emergency_revoke, None):
        hooks = dict(
            revoke_grants=revoke or (lambda subject: h.service.emergency_revoke(subject)),
            revoke_sessions=revoke or (lambda subject: h.service.emergency_revoke(subject)),
        )
        s = hooked(rig, **hooks)
        base = len(records()) // 3
        before = {
            p: h.service._db.execute("SELECT epoch FROM controls WHERE p=?", (p,)).fetchone()[0]
            for p in (A, B)
        }
        assert s.trigger(OWNER, "owner", level=1, subject=A) == 1
        assert len(records()) == 3 * base + 1
        h.now += 1
        assert s.trigger(OWNER, "owner", level=2) == 2
        assert s.trigger(OWNER, "drift") == 3
        assert records()[3 * base :] == [
            (A, before[A] + 1, "disabled"),
            (A, before[A] + 2, "kill"),
            (B, before[B] + 1, "kill"),
        ]
        # Lifting the denials starts a new transition.
        h.service.clear_kill(owner=True)
        h.service.clear_denial(A, owner=True)
        h.now += 1
    h.service.close()


@pytest.mark.parametrize("used", [8499, 8500, 8998])
def test_routine_cutoff_does_not_stop_either_principal(rig, used):
    usage = UsageEnforcement(rig.store, rig.clock)
    key = usage.reserve("silex", "build", 1, 1, workload="silex").reservation_id
    assert usage.settle(key, used).allowed
    before = rig.store.snapshot()
    rig.clock.return_value += 1
    for principal in (A, B):
        assert rig.s.call(principal, "my_usage", {})["cloud_available"] is False
        assert rig.s.dashboard(principal, {}) == []
    assert rig.store.snapshot() == before
    assert not rig.s.ledger(OWNER)
    rig.s.trigger(OWNER, "usage_stop")
    rig.s._accounted("subscription_cutoff")
    refused(rig.s.dashboard, A, {}, status=503)


def test_global_stop_and_billing_are_still_emergencies(rig):
    refused(rig.s._accounted, "global_stop", status=503)
    assert rig.s.ledger(OWNER)[0].level == 2
    rig.s.clear(OWNER)
    rig.s.reopen(OWNER)
    assert rig.s.trigger(OWNER, "billing") == 2

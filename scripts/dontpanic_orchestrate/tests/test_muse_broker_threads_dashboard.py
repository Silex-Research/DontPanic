"""Offline WO-9 integration with private records and usage accounting."""

from dataclasses import replace
from secrets import token_hex
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.contracts import THREAD_STATUS, Rejected, validate_result
from dontpanic_orchestrate.muse_broker.fake_backend import FakeBackend
from dontpanic_orchestrate.muse_broker.model_policy import AuditGate
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.private_records import PrivateRecords, UserKeys
from dontpanic_orchestrate.muse_broker.threads_dashboard import ThreadsDashboard
from dontpanic_orchestrate.muse_broker.usage_enforcement import (
    InMemoryUsageLedgerStore,
    UsageEnforcement,
)
from dontpanic_orchestrate.tests._model_lanes import (
    candidate,
    claude,
    codex,
    digest,
    evidence,
    policy,
    slot,
)

A, B = "user-a", "user-b"
RULES = policy()
WAITING = "awaiting independent audit"
PROMPT = "private prompt canary"
MISSING = "f" * 32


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
    stop = Mock(return_value=False)
    rules, subject = Mock(return_value=RULES), Mock(return_value=None)
    proof = Mock(return_value=None)
    usage = UsageEnforcement(InMemoryUsageLedgerStore(), clock)
    gate = AuditGate(rules, subject, proof)
    service = ThreadsDashboard(backend, records, usage, stop, audit=gate)
    return SimpleNamespace(
        s=service,
        call=service.call,
        records=records,
        clock=clock,
        stop=stop,
        rules=rules,
        subject=subject,
        proof=proof,
        backend=backend,
        lanes=backend._registries,
    )


def project(rig, actor=A, name="Orbit"):
    return rig.call(
        actor, "new_project", dict(name=name, kind="app", idempotency_key=token_hex(8))
    )["project_id"]


def task(pid, **fields):
    return dict(project_id=pid, prompt=PROMPT, kind="build", idempotency_key=token_hex(8)) | fields


def start(rig, pid, actor=A, **fields):
    result = rig.call(actor, "start_task", task(pid))
    tid = rig.lanes[actor].current
    if fields:
        rig.s.update(actor, tid, fields)
    return tid, result["job_id"]


def denied(fn, *args, **kwargs):
    with pytest.raises(Denied, match="^denied$") as exc:
        fn(*args, **kwargs)
    assert exc.value.status == 403
    assert exc.value.__context__ is None


def test_principal_first(rig):
    for invalid in (None, [], 1, " user-a", "owner"):
        denied(rig.call, invalid, "list_threads", {})
        denied(rig.s.dashboard, invalid, {})
        denied(rig.s.board, invalid, MISSING)
        denied(rig.s.detail, invalid, MISSING)
        denied(rig.s.update, invalid, MISSING, {})
        denied(rig.s.start_child, invalid, MISSING, {})
    rig.stop.assert_not_called()


@pytest.mark.parametrize(
    "name", ["share", "ship", "export_thread", "unknown", "owner_view", "task_result"]
)
def test_closed_tools(rig, name):
    pid = project(rig)
    tid, jid = start(rig, pid)
    rig.backend.advance_job(A, jid, "done")
    args = dict(project_id=pid, pr_number=1, idempotency_key="actionkey")
    if name == "share":
        args.update(what="pr")
    if name == "export_thread":
        args = dict(thread_id=tid, idempotency_key="actionkey")
    lane = rig.lanes[A]
    before = lane.sequence
    denied(rig.call, A, name, args)
    assert not lane.shares and not lane.jobs[jid].merged and before == lane.sequence


def test_validate_before_effect(rig):
    pid = project(rig)
    for fields in (
        dict(extra=True),
        dict(prompt="x" * 20001),
        dict(prompt="x\x00"),
        dict(allow_cloud=1),
    ):
        denied(rig.call, A, "start_task", task(pid, **fields))
    for ref in ("x" * 81, "x\n", True, 1, []):
        denied(rig.call, A, "open_thread", dict(ref=ref))
    for bad in (dict(status="queued"), dict(project_id=1), dict(actor=B), None):
        denied(rig.call, A, "list_threads", bad)
        denied(rig.s.dashboard, A, bad)
    assert not rig.lanes[A].threads and not rig.records.list_records(A, A)
    tid, _ = start(rig, pid)
    for bad in (
        dict(name="a\nb"),
        dict(name="x" * 81),
        dict(brief=1),
        dict(pending_decisions=["\t"]),
        dict(prompt=PROMPT),
    ):
        denied(rig.s.update, A, tid, bad)


def test_isolation_and_uniform_misses(rig):
    pid, other = project(rig), project(rig, B)
    own, _ = start(rig, pid, name="Local")
    first, _ = start(rig, other, B)
    foreign, _ = start(rig, other, B, name="Distant", brief="foreign canary")
    for actor, expected in (
        (A, [own]),
        (B, [first, foreign]),
    ):
        result = rig.call(actor, "list_threads", {})
        validate_result("list_threads", result)
        assert [t["thread_id"] for t in result["threads"]] == expected
        assert [t["thread_id"] for t in rig.s.dashboard(actor, {})] == expected
    lane = rig.lanes[A]
    before = lane.sequence
    for wrong in (other, MISSING):
        denied(rig.s.board, A, wrong)
        denied(rig.s.dashboard, A, dict(project_id=wrong))
        denied(rig.call, A, "list_threads", dict(project_id=wrong))
        denied(rig.call, A, "open_thread", dict(project_id=wrong, ref="1"))
    for tid in (foreign, MISSING):
        denied(rig.s.detail, A, tid)
        denied(rig.s.update, A, tid, dict(status="done"))
        denied(rig.call, A, "start_task", task(pid, thread_id=tid))
        denied(rig.s.start_child, A, tid, task(pid, kind="review"))
    for ref in ("2", "Distant", "3", "Absent", foreign):
        denied(rig.call, A, "open_thread", dict(ref=ref))
    assert lane.current == own and lane.sequence == before and rig.lanes[B].current == foreign
    assert "foreign canary" not in str(rig.s.detail(A, own))


def test_filters_binding_and_choices(rig):
    first, second = project(rig), project(rig)
    one, _ = start(
        rig, first, name="Jump", status="waiting_on_you", pending_decisions=["Choose speed"]
    )
    two, _ = start(rig, second, name="Jump", brief="other project canary")
    three, _ = start(rig, first, name="Run", brief="same project canary")
    filters = dict(project_id=first, status="waiting_on_you")
    rows = rig.call(A, "list_threads", filters)
    validate_result("list_threads", rows)
    assert [t["thread_id"] for t in rows["threads"]] == [one]
    assert rig.s.dashboard(A, filters) == [dict(rows["threads"][0], tokens_used=0, pr_label=None)]
    with pytest.raises(Rejected) as error:
        rig.call(A, "open_thread", dict(ref="Jump"))
    assert error.value.code == "ambiguous_thread" and error.value.choices == [1, 2]
    assert rig.lanes[A].current == three
    denied(rig.call, A, "open_thread", dict(ref="jump"))
    for args, tid in (
        (dict(ref="2"), two),
        (dict(ref="Run"), three),
        (dict(ref="Jump", project_id=first), one),
    ):
        result = rig.call(A, "open_thread", args)
        validate_result("open_thread", result)
        assert result["thread_id"] == rig.lanes[A].current == tid
    assert result["brief"].splitlines()[0] == "Thread #1 Jump, fake-builder waiting_on_you"
    result["pending_decisions"].clear()
    detail = rig.s.detail(A, one)
    assert detail["pending_decisions"] == ["Choose speed"] and "canary" not in str(detail)


def test_continuation_and_resume(rig):
    pid = project(rig)
    tid, jid = start(rig, pid)
    rig.backend.advance_job(A, jid, "done")
    denied(rig.call, A, "start_task", task(project(rig), thread_id=tid))
    args = task(pid, thread_id=tid)
    result = rig.call(A, "start_task", args)
    rig.backend.advance_job(A, result["job_id"], "paused")
    rig.stop.return_value = True
    denied(rig.call, A, "start_task", args)
    rig.stop.return_value = False
    assert rig.call(A, "start_task", args) == result
    rig.backend.advance_job(A, result["job_id"], "done")
    assert len(rig.lanes[A].jobs) == 2
    assert len(rig.s.detail(A, tid)["prompt_ids"]) == 2
    (row,) = rig.s.dashboard(A, {})
    assert row["tokens_used"] == 2 and row["pr_label"] == "#2" and row["updated"]


def test_children(rig):
    pid = project(rig)
    parent, _ = start(rig, pid)
    other, _ = start(rig, pid)
    args = task(pid, kind="design")
    result = rig.s.start_child(A, parent, args)
    assert rig.s.start_child(A, parent, args) == result
    assert rig.lanes[A].current == other
    denied(rig.s.start_child, A, other, args)
    rig.backend.advance_job(A, result["job_id"], "done")
    (child,) = rig.s.detail(A, parent)["children"]
    assert child["owner_model"] == "fake-planner" and child["summary"] == "Fixture result."
    denied(rig.s.start_child, A, child["thread_id"], task(pid, kind="review"))
    denied(rig.s.start_child, A, parent, task(project(rig), kind="review"))
    assert not rig.s.detail(A, other)["children"]
    assert len(rig.lanes[A].threads) == 3


BIG, LOCAL, AUDITOR = claude(RULES), slot(RULES, "code"), codex(RULES)


@pytest.mark.parametrize(
    "builder,auditor,route,verdict,approved",
    [
        (None, None, None, None, False),
        (BIG, AUDITOR, "substantial_work", "pass", True),
        (LOCAL, AUDITOR, "small_edit", "pass", True),
        (BIG, AUDITOR, "substantial_work", "fail", False),
        (AUDITOR, BIG, "substantial_work", "pass", False),
        (AUDITOR, AUDITOR, "substantial_work", "pass", False),
        (LOCAL, BIG, "small_edit", "pass", False),
        (slot(RULES, "fast"), AUDITOR, "small_edit", "pass", False),
    ],
)
def test_board_and_audit(rig, builder, auditor, route, verdict, approved):
    pid = project(rig)
    tid, jid = start(rig, pid)
    start(rig, pid, status="waiting_on_you")
    start(rig, project(rig))
    rig.backend.advance_job(A, jid, "done")
    receipt = None
    if builder:
        now = candidate(project_id=pid, job_id=jid, route=route)
        rig.subject.return_value = now
        rig.proof.return_value = evidence(RULES, builder, auditor, now, verdict=verdict)
        receipt = dict(
            policy_version=2,
            builder=builder.model,
            auditor=auditor.model,
            verdict=verdict,
            historical=False,
        )
    board = rig.s.board(A, pid)
    assert set(board) == set(THREAD_STATUS["enum"])
    assert len(board["waiting_on_you"]) == 1 and not board["active"]
    (row,) = board["done"]
    for view in (row, rig.s.detail(A, tid)):
        assert view["pr_url"] == f"/projects/{pid}/pull/1"
        assert view["tests"]["passed"] == 1 and view["playtest"] is None
        assert view["audit_url"].endswith("#audit") and view["playtest_url"].endswith("#playtest")
        assert view["audit"] == ("approved" if approved else WAITING)
        assert view["audit_receipt"] == receipt
    # The status tool and the dashboard always agree.
    status = rig.call(A, "task_status", dict(job_id=jid))
    assert status["step"] == view["audit"]
    assert status["status"] == ("done" if approved else "paused")
    rig.subject.assert_called_with(A, jid)
    rig.proof.assert_called_with(A, jid)
    for bit in ("tests_passed", "audit_passed", "head_current"):
        setattr(rig.lanes[A].jobs[jid], bit, False)
        assert rig.s.detail(A, tid)["audit"] == WAITING
        setattr(rig.lanes[A].jobs[jid], bit, True)


def test_earlier_audits_are_shown_but_never_count(rig):
    pid = project(rig)
    tid, jid = start(rig, pid)
    unfinished = rig.s.detail(A, tid)
    assert unfinished["audit"] == WAITING and unfinished["audit_receipt"] is None
    rig.backend.advance_job(A, jid, "done")
    now = candidate(project_id=pid, job_id=jid)
    rig.subject.return_value = now
    current = evidence(RULES, subject=now)
    for old, version in (
        (("codex", "claude", "pass"), 1),
        (replace(current, policy_version=1), 1),
        (replace(current, policy_digest=digest("old file")), 2),
    ):
        rig.proof.return_value = old
        view = rig.s.detail(A, tid)
        assert view["audit"] == WAITING
        receipt = view["audit_receipt"]
        assert receipt["historical"] is True and receipt["policy_version"] == version
        assert receipt["verdict"] == "pass"
    # A new head makes the same receipt stale, without hiding it.
    rig.proof.return_value = current
    assert rig.s.detail(A, tid)["audit"] == "approved"
    rig.subject.return_value = replace(now, head_sha=digest("moved")[:40])
    view = rig.s.detail(A, tid)
    assert view["audit"] == WAITING and view["audit_receipt"]["historical"] is False


def test_a_restriction_withdraws_approval_but_keeps_the_record(rig):
    pid = project(rig)
    tid, jid = start(rig, pid)
    rig.backend.advance_job(A, jid, "done")
    now = candidate(project_id=pid, job_id=jid)
    rig.subject.return_value, rig.proof.return_value = now, evidence(RULES, subject=now)
    approved = rig.s.detail(A, tid)
    assert approved["audit"] == "approved"
    for features in (["small_edit"], ["independent_review"], []):
        rig.rules.return_value = RULES.restrict({A: features})
        (row,) = rig.s.board(A, pid)["done"]
        for view in (row, rig.s.detail(A, tid)):
            assert view["audit"] == WAITING
            assert view["audit_receipt"] == approved["audit_receipt"]
        assert rig.call(A, "task_status", dict(job_id=jid))["status"] == "paused"
    rig.rules.return_value = RULES
    assert rig.s.detail(A, tid) == approved


def test_a_receipt_of_another_job_is_not_shown(rig):
    """The lookup is trusted. If it is wrong all the same, the record stays hidden."""
    pid = project(rig)
    tid, jid = start(rig, pid)
    rig.backend.advance_job(A, jid, "done")
    for foreign in (dict(principal=B, job_id=jid), dict(job_id="e5" * 16)):
        rig.subject.return_value = candidate(project_id=pid, job_id=jid)
        rig.proof.return_value = evidence(RULES, subject=candidate(project_id=pid, **foreign))
        view = rig.s.detail(A, tid)
        assert view["audit"] == WAITING and view["audit_receipt"] is None


def test_no_gate_means_no_approval(rig):
    usage = UsageEnforcement(InMemoryUsageLedgerStore(), rig.clock)
    rig.s = ThreadsDashboard(rig.backend, rig.records, usage, rig.stop)
    rig.call = rig.s.call
    tid, jid = start(rig, project(rig))
    rig.backend.advance_job(A, jid, "done")
    view = rig.s.detail(A, tid)
    assert view["audit"] == WAITING and view["audit_receipt"] is None


def test_replay_bound_to_message_and_thread(rig, keys, caplog):
    pid = project(rig)
    tid, _ = start(rig, pid)
    neighbor, _ = start(rig, pid)
    detail = rig.s.detail(A, tid)
    assert "message" not in detail
    for view in (
        detail,
        rig.s.dashboard(A, {}),
        rig.s.board(A, pid),
        rig.call(A, "open_thread", dict(ref="1")),
        rig.s.owner_view(),
    ):
        assert PROMPT not in str(view)
    (rid,) = detail["prompt_ids"]
    grant = keys[A].consent(rid, "review", rig.clock)
    denied(rig.s.detail, A, neighbor, grant=grant)
    denied(rig.s.detail, B, tid, grant=grant)
    denied(rig.s.detail, A, tid, grant=keys[B].consent(rid, "review", rig.clock))
    denied(rig.s.detail, A, tid, grant=keys[A].consent(rid, "resume", rig.clock))
    message = rig.s.detail(A, tid, grant=grant)["message"]
    assert keys[A].decrypt(message, rig.clock) == (None, PROMPT)
    denied(rig.s.detail, A, tid, grant=grant)
    assert "message" not in rig.s.detail(A, tid) and PROMPT not in caplog.text


def test_owner_cells_and_total(rig):
    projects = {actor: project(rig, actor) for actor in (A, B)}
    for status in THREAD_STATUS["enum"]:
        for actor in (A, A, A, A, B):
            start(
                rig,
                projects[actor],
                actor,
                status=status,
                name="Jump",
                brief="private summary",
                pending_decisions=["Choose speed"],
            )
        if status == "active":
            report = rig.s.owner_view()
            assert report["active"] == dict(suppressed=False, count=5)
            assert report["total"] == report["done"] == dict(suppressed=True, count=None)
    report = rig.s.owner_view()
    assert report == {s: dict(suppressed=False, count=5) for s in THREAD_STATUS["enum"]} | {
        "total": dict(suppressed=False, count=20)
    }
    rig.s.update(A, rig.lanes[A].current, dict(status="active"))
    report = rig.s.owner_view()
    assert report["archived"]["suppressed"] and report["total"]["suppressed"]


def test_owner_suppresses_single_contributor_even_at_five_per_status(rig):
    pid = project(rig)
    for status in THREAD_STATUS["enum"]:
        for _ in range(5):
            start(rig, pid, status=status)
    assert rig.s.owner_view() == {
        s: dict(suppressed=True, count=None) for s in (*THREAD_STATUS["enum"], "total")
    }


def test_owner_requires_two_contributors_in_each_status(rig):
    first, second = project(rig), project(rig, B)
    for status in THREAD_STATUS["enum"]:
        for _ in range(5):
            start(rig, first, status=status)
        if status != "done":
            start(rig, second, B, status=status)
    report = rig.s.owner_view()
    assert report["active"] == dict(suppressed=False, count=6)
    assert report["done"] == report["total"] == dict(suppressed=True, count=None)

    tid, _ = start(rig, second, B, status="done")
    report = rig.s.owner_view()
    assert report["done"] == dict(suppressed=False, count=6)
    assert report["total"] == dict(suppressed=False, count=24)

    # Moving the only second contributor leaves five threads in this status.
    rig.s.update(B, tid, dict(status="active"))
    report = rig.s.owner_view()
    assert report["active"] == dict(suppressed=False, count=7)
    assert report["done"] == report["total"] == dict(suppressed=True, count=None)


@pytest.mark.parametrize("stop", [True, 0, "", RuntimeError(PROMPT)])
def test_stop_before_effects(rig, stop):
    pid = project(rig)
    tid, _ = start(rig, pid)
    other, _ = start(rig, pid)
    if isinstance(stop, Exception):
        rig.stop.side_effect = stop
    else:
        rig.stop.return_value = stop
    denied(rig.call, A, "open_thread", dict(ref="1"))
    denied(rig.call, A, "start_task", task(pid))
    denied(rig.s.update, A, tid, dict(status="done"))
    denied(rig.s.start_child, A, tid, task(pid, kind="review"))
    denied(rig.s.detail, A, tid)
    denied(rig.s.board, A, pid)
    denied(rig.s.dashboard, A, {})
    denied(rig.s.owner_view)
    assert rig.lanes[A].current == other and rig.lanes[A].threads[tid]["status"] == "active"
    assert len(rig.records.list_records(A, A)) == 2


def test_child_cap_keeps_partial_result(rig):
    pid = project(rig)
    parent, root_job = start(rig, pid)
    jid = rig.s.start_child(A, parent, task(pid, kind="review"))["job_id"]
    denied(rig.s.child_turn, A, root_job, "Review")
    denied(rig.s.child_turn, B, jid, "Review")
    for turn in range(1, 9):
        summary = f"Review step {turn}"
        result = rig.s.child_turn(A, jid, summary)
        assert result == dict(summary=summary, turns=turn, partial=turn == 8)
    denied(rig.s.child_turn, A, jid, "Further work")
    assert rig.call(A, "task_status", dict(job_id=jid))["status"] == "paused"
    (row,) = rig.s.detail(A, parent)["children"]
    assert row["partial"] and row["summary"] == "Review step 8"
    assert row["status"] == "waiting_on_you"


def test_unmanaged_prompt_titles_are_private(rig):
    pid = project(rig)
    rig.backend.call(A, "start_task", task(pid, allow_cloud=False))
    tid = rig.lanes[A].current
    assert rig.s.dashboard(A, {}) == []
    denied(rig.call, A, "open_thread", dict(ref=PROMPT))
    denied(rig.call, A, "start_task", task(pid, thread_id=tid))
    denied(rig.s.detail, A, tid)

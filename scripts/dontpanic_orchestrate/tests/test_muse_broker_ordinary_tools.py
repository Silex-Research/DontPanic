"""WO-8 offline service tests with real WO-6 and WO-7 stores."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from secrets import token_hex
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.contracts import validate_result
from dontpanic_orchestrate.muse_broker.fake_backend import FakeBackend
from dontpanic_orchestrate.muse_broker.model_policy import AuditGate
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.ordinary_tools import OrdinaryTools
from dontpanic_orchestrate.muse_broker.private_records import PrivateRecords, UserKeys
from dontpanic_orchestrate.muse_broker.usage_enforcement import (
    USER_CAP,
    WEEK,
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
ASK = dict(prompt="private question", idempotency_key="question1")
PROJECT = dict(name="Orbit", kind="app", description="private note", idempotency_key="project1")
TASK = dict(kind="build", prompt="private task text", idempotency_key="startjob")
MISSING = "f" * 32
RULES = policy()
WAITING = dict(status="paused", step="awaiting independent audit", tokens_so_far=1)
APPROVED = dict(status="done", step="approved", tokens_so_far=1)


@pytest.fixture(scope="module")
def keys():
    def generate(actor):
        phrase = token_hex(24)
        return UserKeys.unlock(UserKeys.generate(actor, phrase), phrase)

    return {actor: generate(actor) for actor in (A, B)}


@pytest.fixture
def rig(keys):
    clock = Mock(return_value=100)
    backend = FakeBackend()
    backend.call = Mock(wraps=backend.call)
    ledger = InMemoryUsageLedgerStore()
    usage = UsageEnforcement(ledger, clock)
    records = PrivateRecords(tuple(k.public() for k in keys.values()), clock)
    stop = Mock(return_value=None)
    rules, subject = Mock(return_value=RULES), Mock(return_value=None)
    proof = Mock(return_value=None)
    service = OrdinaryTools(backend, records, usage, stop, audit=AuditGate(rules, subject, proof))
    return SimpleNamespace(
        call=service.call,
        backend=backend,
        ledger=ledger,
        usage=usage,
        records=records,
        stop=stop,
        clock=clock,
        rules=rules,
        subject=subject,
        proof=proof,
    )


def denied(rig, actor, tool, args):
    with pytest.raises(Denied, match="^denied$") as error:
        rig.call(actor, tool, args)
    assert error.value.status == 403
    assert error.value.__context__ is None


def project(rig, actor=A):
    return rig.call(actor, "new_project", PROJECT)["project_id"]


def start(rig, actor=A):
    return rig.call(actor, "start_task", dict(TASK, project_id=project(rig, actor)))["job_id"]


def requests(pid=MISSING, jid=MISSING):
    return {
        "ask": ASK,
        "new_project": PROJECT,
        "list_projects": {},
        "start_task": dict(TASK, project_id=pid),
        "task_status": dict(job_id=jid),
        "cancel_task": dict(job_id=jid, idempotency_key="canceljob"),
        "my_usage": {},
    }


def test_auth_first_and_closed_slice(rig):
    for name, args in requests().items():
        for actor in (None, [], "invalid-principal", " user-a"):
            denied(rig, actor, name, args)
    for name in (
        "ship",
        "share",
        "export_thread",
        "list_threads",
        "open_thread",
        "task_result",
        "unknown",
        [],
        None,
    ):
        denied(rig, A, name, {})
    rig.stop.assert_not_called()
    rig.backend.call.assert_not_called()
    assert not rig.ledger.snapshot().entries
    assert not rig.records.list_records(A, A)


def test_emergency_before_all_calls_including_replay(rig):
    args = requests(project(rig), start(rig))
    rig.call(A, "ask", ASK)
    before = rig.ledger.snapshot(), rig.records.list_records(A, A)
    rig.backend.call.reset_mock()
    for signal in (True, Denied(503), RuntimeError()):
        rig.stop.side_effect = signal if signal is not True else None
        rig.stop.return_value = True
        for name, fields in args.items():
            denied(rig, A, name, fields)
    rig.backend.call.assert_not_called()
    assert before == (rig.ledger.snapshot(), rig.records.list_records(A, A))


def test_strict_inputs(rig):
    for name, fields in requests().items():
        denied(rig, A, name, dict(fields, principal=B))
        denied(rig, A, name, [])
    for prompt in ("", "a\nb", "a\x00", "\x85", "x" * 8001, True, 4, None):
        denied(rig, A, "ask", dict(ASK, prompt=prompt))
    for name in ("x" * 61, "x\t", "a@b", "token=value"):
        denied(rig, A, "new_project", dict(PROJECT, name=name))
    denied(rig, A, "new_project", dict(PROJECT, description="x" * 2001))
    denied(rig, A, "ask", dict(ASK, idempotency_key="short"))
    denied(rig, A, "ask", dict(ASK, allow_paid_fallback=True))
    rig.backend.call.assert_not_called()
    pid = project(rig)
    for changes in (dict(allow_cloud=1), dict(prompt="🌊" * 10000), dict(prompt="x" * 20001)):
        denied(rig, A, "start_task", dict(TASK, project_id=pid) | changes)
    assert not rig.ledger.snapshot().entries
    assert len(rig.records.list_records(A, A)) == 1


def test_records_replay_and_isolation(rig, keys, caplog):
    for owner, other in ((A, B), (B, A)):
        pid = project(rig, owner)
        question = dict(ASK, project_id=pid)
        answer = rig.call(owner, "ask", question)
        validate_result("ask", answer)
        answer.clear()
        assert rig.call(owner, "ask", question)["answer"] == "Fixture answer."
        jid = start(rig, owner)
        assert start(rig, owner) == jid
        listing = rig.call(owner, "list_projects", {})
        assert [p["project_id"] for p in listing["projects"]] == [pid]
        assert rig.call(owner, "task_status", {"job_id": jid})["status"] == "queued"
        records = rig.records.list_records(owner, owner)
        assert [r.record_kind for r in records] == ["project_note", "prompt", "prompt"]
        expected = (PROJECT["description"], ASK["prompt"], TASK["prompt"])
        for metadata, content in zip(records, expected, strict=True):
            assert metadata.project_id == pid
            grant = keys[owner].consent(metadata.record_id, "review", rig.clock)
            record = rig.records.replay(owner, metadata.record_id, "review", grant)
            assert keys[owner].decrypt(record, rig.clock)[1] == content
            with pytest.raises(Denied):
                keys[other].decrypt(record, rig.clock)
        for text in (PROJECT["description"], ASK["prompt"], TASK["prompt"]):
            assert text not in repr((listing, records, rig.backend._registries, caplog.text))
        assert rig.ledger.snapshot().totals(owner)[0] == 2
    assert project(rig, A) != project(rig, B)


def test_missing_and_foreign_references_have_no_effect(rig):
    pid, jid = project(rig), start(rig)
    tid = rig.backend._registries[A].current
    own = project(rig, B)
    before = rig.ledger.snapshot(), rig.records.list_records(B, B)
    rig.backend.call.reset_mock()
    for ref in (pid, MISSING):
        denied(rig, B, "ask", dict(ASK, project_id=ref))
        denied(rig, B, "start_task", dict(TASK, project_id=ref))
    for ref in (tid, MISSING):
        denied(rig, B, "start_task", dict(TASK, project_id=own, thread_id=ref))
    for ref in (jid, MISSING):
        denied(rig, B, "task_status", dict(job_id=ref))
        denied(rig, B, "cancel_task", dict(job_id=ref, idempotency_key="canceljob"))
    rig.backend.call.assert_not_called()
    assert before == (rig.ledger.snapshot(), rig.records.list_records(B, B))
    assert rig.call(A, "task_status", dict(job_id=jid))["status"] == "queued"


def test_conflicts_cancel_and_settlement(rig):
    pid, jid = project(rig), start(rig)
    rig.call(A, "ask", ASK)
    cancel = requests(pid, jid)["cancel_task"]
    for _ in range(2):
        assert rig.call(A, "cancel_task", cancel) == {"status": "cancelled"}
    assert rig.call(A, "task_status", dict(job_id=jid))["status"] == "cancelled"
    other = rig.call(A, "start_task", dict(TASK, project_id=pid, idempotency_key="otherjob"))
    rig.backend.call.reset_mock()
    denied(rig, A, "ask", dict(ASK, prompt="changed"))
    denied(rig, A, "start_task", dict(TASK, project_id=pid, kind="design"))
    denied(rig, A, "new_project", dict(PROJECT, description="changed"))
    denied(rig, A, "cancel_task", dict(cancel, job_id=other["job_id"]))
    rig.backend.call.assert_not_called()
    assert [e.status for e in rig.ledger.snapshot().entries.values()] == [
        "failed",
        "completed",
        None,
    ]


def test_concurrent_ask(rig):
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: rig.call(A, "ask", ASK), range(10)))
    assert all(r == results[0] for r in results)
    rig.backend.call.assert_called_once()
    assert len(rig.records.list_records(A, A)) == 1
    assert rig.ledger.snapshot().totals(A) == (1, 1)


def charge(rig, actor, amount):
    workload = "user_cloud" if actor in (A, B) else "silex"
    decision = rig.usage.reserve(actor, "fixture", 1, amount, workload=workload)
    assert decision.allowed
    assert rig.usage.settle(decision.reservation_id, amount).allowed


@pytest.mark.parametrize("reason", ["cap", "threshold", "paid", "accounting", "preempt"])
def test_denied_before_records_and_backend(rig, reason):
    pid = project(rig)
    if reason == "cap":
        charge(rig, A, USER_CAP)
    elif reason == "threshold":
        charge(rig, "silex", 8499)
    elif reason == "paid":
        refusal = rig.usage.reserve(A, "fixture", 1, 1, allow_paid_fallback=True)
        assert refusal.code == "paid_fallback_forbidden"
        rig.usage.reserve = Mock(return_value=refusal)
    elif reason == "accounting":
        rig.ledger.transaction = Mock(side_effect=RuntimeError())
        denied(rig, A, "my_usage", {})
    else:
        rig.usage.request_silex_preemption()
    before = rig.ledger.snapshot(), rig.records.list_records(A, A)
    rig.backend.call.reset_mock()
    denied(rig, A, "ask", ASK)
    denied(rig, A, "start_task", dict(TASK, project_id=pid))
    rig.backend.call.assert_not_called()
    assert before == (rig.ledger.snapshot(), rig.records.list_records(A, A))


@pytest.mark.parametrize("malformed", [True, False])
def test_failed_ask_charged_and_sanitized(rig, malformed, caplog):
    charge(rig, A, USER_CAP - 1)
    if malformed:
        rig.backend.call.return_value = {"answer": ASK["prompt"]}
    else:
        rig.backend.call.side_effect = RuntimeError(ASK["prompt"])
    denied(rig, A, "ask", ASK)
    denied(rig, A, "ask", ASK)
    denied(rig, A, "ask", dict(ASK, idempotency_key="another1"))
    rig.backend.call.assert_called_once()
    assert ASK["prompt"] not in caplog.text
    entry = list(rig.ledger.snapshot().entries.values())[-1]
    assert entry.status == "failed" and entry.actual_bps == 1
    assert rig.ledger.snapshot().totals(A)[0] == USER_CAP


def test_usage_rolling_window_and_private_warning(rig):
    charge(rig, A, USER_CAP - 1)
    charge(rig, B, 17)
    charge(rig, "silex", 4200)
    view = rig.call(A, "my_usage", {})
    assert view == dict(
        cloud_tokens_used=USER_CAP - 1,
        cloud_cap=USER_CAP,
        remaining=1,
        cloud_available=True,
        local_gpu_minutes_used=0,
        period_end="1970-01-08T00:01:40+00:00",
        reason="Near weekly allowance.",
    )
    rig.call(A, "ask", ASK)
    capped = rig.call(A, "my_usage", {})
    assert capped["remaining"] == 0 and not capped["cloud_available"]
    other = rig.call(B, "my_usage", {})
    assert other["cloud_tokens_used"] == 17 and "reason" not in other
    rig.clock.return_value += WEEK
    assert rig.call(A, "my_usage", {})["remaining"] == USER_CAP


def audited(rig, jid, builder=None, auditor=None, route="substantial_work"):
    """Record a complete pass for the current change of one finished job."""
    project_id = rig.backend._registries[A].jobs[jid].thread["project"]
    now = candidate(project_id=project_id, job_id=jid, route=route)
    rig.subject.return_value = now
    rig.proof.return_value = evidence(RULES, builder, auditor, now)
    return now


def test_status_requires_independent_evidence(rig):
    jid = start(rig)
    args = dict(job_id=jid)
    big, local, auditor = claude(RULES), slot(RULES, "code"), codex(RULES)
    audited(rig, jid)
    assert rig.call(A, "task_status", args) == dict(WAITING, status="queued", tokens_so_far=0)
    job = rig.backend._registries[A].jobs[jid]
    job.tests_passed = job.audit_passed = job.head_current = True
    assert rig.call(A, "task_status", args)["step"] == WAITING["step"]
    rig.proof.assert_not_called()
    rig.backend.advance_job(A, jid, "done")
    for builder, reviewer, route in (
        (auditor, big, "substantial_work"),
        (auditor, auditor, "substantial_work"),
        (big, big, "substantial_work"),
        (local, big, "small_edit"),
        (local, local, "small_edit"),
        (slot(RULES, "fast"), auditor, "small_edit"),
        (local, auditor, "substantial_work"),
    ):
        audited(rig, jid, builder, reviewer, route)
        assert rig.call(A, "task_status", args) == WAITING
    for builder, route in ((big, "substantial_work"), (local, "small_edit")):
        audited(rig, jid, builder, auditor, route)
        assert rig.call(A, "task_status", args) == APPROVED
    rig.subject.assert_called_with(A, jid)
    rig.proof.assert_called_with(A, jid)
    assert [e.status for e in rig.ledger.snapshot().entries.values()] == ["completed"]
    denied(rig, A, "task_result", args)


def test_approval_is_checked_again_at_every_use(rig):
    jid = start(rig)
    args = dict(job_id=jid)
    cancel = dict(job_id=jid, idempotency_key="canceljob")
    rig.backend.advance_job(A, jid, "done")
    now = audited(rig, jid)
    passed = rig.proof.return_value
    assert rig.call(A, "task_status", args) == APPROVED
    for stale in (
        replace(now, head_sha=digest("moved")[:40]),
        replace(now, candidate_digest=digest("edited")),
        None,
    ):
        rig.subject.return_value = stale
        assert rig.call(A, "task_status", args) == WAITING
    rig.subject.return_value = now
    # Receipts of the earlier, reversed pair were plain tuples.
    for worthless in (None, ("codex", "claude", "pass"), replace(passed, policy_version=1)):
        rig.proof.return_value = worthless
        assert rig.call(A, "task_status", args) == WAITING
    assert rig.call(A, "cancel_task", cancel) == dict(status="paused")
    rig.proof.return_value = passed
    assert rig.call(A, "task_status", args) == APPROVED


def finished(rig):
    """A finished, approved job with the arguments to ask for it and to cancel it."""
    jid = start(rig)
    rig.backend.advance_job(A, jid, "done")
    return jid, audited(rig, jid), dict(job_id=jid, idempotency_key="canceljob")


def test_cancel_replay_follows_the_audit(rig):
    """The effect of a cancellation is stored. Whether the change is approved never is."""
    jid, now, cancel = finished(rig)
    later = dict(cancel, idempotency_key="canceltwo")

    def answers():
        status = rig.call(A, "task_status", dict(job_id=jid))["status"]
        return {status, *(rig.call(A, "cancel_task", c)["status"] for c in (cancel, later))}

    assert rig.call(A, "cancel_task", cancel) == dict(status="done")
    # Withdrawn. The first key was answered while the change was approved.
    rig.subject.return_value = replace(now, head_sha=digest("moved")[:40])
    assert rig.call(A, "cancel_task", cancel) == dict(status="paused")
    # A key first used now must not get stuck on this answer either.
    assert rig.call(A, "cancel_task", later) == dict(status="paused")
    assert answers() == {"paused"}
    rig.subject.return_value = now
    assert answers() == {"done"}
    passed = rig.proof.return_value
    for worthless in (None, replace(passed, verdict="fail"), ("codex", "claude", "pass")):
        rig.proof.return_value = worthless
        assert answers() == {"paused"}
    rig.proof.return_value = passed
    assert answers() == {"done"}
    # Two keys, two calls to the backend, however often they were replayed.
    cancels = [c for c in rig.backend.call.call_args_list if c.args[1] == "cancel_task"]
    assert len(cancels) == 2
    assert [e.status for e in rig.ledger.snapshot().entries.values()] == ["completed"]


def test_a_real_cancellation_is_final(rig):
    """Evidence that turns up later cannot turn a cancelled job into an approved one."""
    jid = start(rig)
    cancel = dict(job_id=jid, idempotency_key="canceljob")
    assert rig.call(A, "cancel_task", cancel) == dict(status="cancelled")
    audited(rig, jid)
    job = rig.backend._registries[A].jobs[jid]
    job.tests_passed = job.audit_passed = job.head_current = True
    for _ in range(2):
        assert rig.call(A, "cancel_task", cancel) == dict(status="cancelled")
        assert rig.call(A, "task_status", dict(job_id=jid))["step"] == WAITING["step"]


def test_cancel_survives_an_outage_of_the_audit_store(rig):
    """Without an answer from the store nothing is shown, and the effect is not run twice."""
    jid, _, cancel = finished(rig)
    for lookup in (rig.proof, rig.subject, rig.rules):
        lookup.side_effect = RuntimeError("private audit detail")
        denied(rig, A, "cancel_task", cancel)
        denied(rig, A, "task_status", dict(job_id=jid))
        lookup.side_effect = None
        assert rig.call(A, "cancel_task", cancel) == dict(status="done")
    cancels = [c for c in rig.backend.call.call_args_list if c.args[1] == "cancel_task"]
    assert len(cancels) == 1


def test_an_installation_restriction_withdraws_approval(rig):
    """In the running service and for a stored cancellation, until the restriction is lifted."""
    jid, _, cancel = finished(rig)
    args = dict(job_id=jid)
    assert rig.call(A, "cancel_task", cancel) == dict(status="done")
    for features in (["small_edit"], ["independent_review"], ["substantial_work"], []):
        rig.rules.return_value = RULES.restrict({A: features, B: RULES.bindings[B]["features"]})
        assert rig.call(A, "task_status", args) == WAITING
        assert rig.call(A, "cancel_task", cancel) == dict(status="paused")
    rig.rules.return_value = RULES.restrict({A: ["substantial_work", "independent_review"]})
    assert rig.call(A, "task_status", args) == APPROVED
    assert rig.call(A, "cancel_task", cancel) == dict(status="done")


def test_no_gate_means_no_approval(rig):
    service = OrdinaryTools(rig.backend, rig.records, rig.usage, rig.stop)
    jid = start(rig)
    rig.backend.advance_job(A, jid, "done")
    audited(rig, jid)
    assert service.call(A, "task_status", dict(job_id=jid)) == WAITING


def test_settlement_outage_keeps_estimate_and_blocks_reexecution(rig):
    rig.usage.settle = Mock(side_effect=RuntimeError())
    for _ in range(2):
        denied(rig, A, "ask", ASK)
    rig.backend.call.assert_called_once()
    assert rig.ledger.snapshot().totals(A) == (1, 1)


def test_private_write_failure_cannot_queue_or_leave_a_project(rig):
    pid = project(rig)
    rig.records.store = Mock(side_effect=Denied())
    denied(rig, A, "new_project", dict(PROJECT, idempotency_key="project2"))
    assert [p["project_id"] for p in rig.call(A, "list_projects", {})["projects"]] == [pid]
    rig.backend.call.reset_mock()
    denied(rig, A, "start_task", dict(TASK, project_id=pid))
    rig.backend.call.assert_not_called()
    assert [e.status for e in rig.ledger.snapshot().entries.values()] == ["failed"]


@pytest.mark.parametrize("bit", ["tests_passed", "audit_passed", "head_current"])
def test_failed_job_cannot_be_overridden(rig, bit):
    jid = start(rig)
    rig.backend.advance_job(A, jid, "done", **{bit: False})
    audited(rig, jid)
    assert rig.call(A, "task_status", dict(job_id=jid)) == WAITING

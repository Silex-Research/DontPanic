"""Slice G uses fixture transfers, isolated descriptor roots, C's real ledger and fake peers."""

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import priority_ipc
from dontpanic_orchestrate.muse_broker.contracts import Rejected
from dontpanic_orchestrate.muse_broker.job_store import freeze
from dontpanic_orchestrate.muse_broker.lane_idempotency import payload_digest
from dontpanic_orchestrate.muse_broker.lane_protocol import Admission, decode_frame, encode_frame
from dontpanic_orchestrate.muse_broker.local_usage import Attempt
from dontpanic_orchestrate.muse_broker.model_policy import CloudChoice, EditScope, WorkRequest
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.patch_stage import (
    BuildResult,
    CheckResult,
    PatchStage,
    ProjectScope,
    check_paths,
)
from dontpanic_orchestrate.muse_broker.patch_validator import changed_lines
from dontpanic_orchestrate.muse_broker.provider_adapters import (
    Attestation,
    Endpoint,
    Grant,
    ProviderAdapters,
    Receipt,
    Task,
)
from dontpanic_orchestrate.muse_broker.repo_transfer import Snapshot, SourceFile, tree_digest
from dontpanic_orchestrate.muse_broker.review_evidence import Reviews
from dontpanic_orchestrate.muse_broker.usage_enforcement import CloudAttempt

from ._model_lanes import AUDIT_JOB, claude, codex, digest, execution, policy, provider_proof, slot
from .test_muse_broker_lanes import JOB, OTHER, PROJECT, REQUEST, SHA, A, B, manifest
from .test_muse_broker_local_usage import Rig
from .test_muse_broker_model_policy import REFUSED_FOR_ALL, STEERING_FILES
from .test_muse_broker_scoped_jobs import PROFILE, lanes

MAIN, SECOND = "src/main.py", "src/view.py"
ORIGINAL = b"score = 1\n"
EDIT = "score = 2\n"
FILES = (SourceFile(MAIN, ORIGINAL), SourceFile(SECOND, b"view = 1\n"))
YES, NO, DEFAULT = CloudChoice(True, True), CloudChoice(False, False), CloudChoice(True, False)
FALLBACK = "ef" * 16


class Fixture:
    active = ready_ok = empty_ok = True
    head = SHA
    failure = "test"
    during = None
    after_send = None
    verdict = "pass"

    def __init__(self, tmp):
        self.root = tmp / "workspace"
        self.root.mkdir(mode=0o700)
        self.rules = policy()
        self.registry = lanes(
            self.rules, uid=os.geteuid(), roles=frozenset({"plan", "advise", "build", "audit"})
        )
        self.ledger = Rig(tmp / "usage.db")
        assert self.ledger.feed()
        self.incident = Mock()
        self.db = sqlite3.connect(tmp / "claims.db")
        self.proofs, self.sent, self.stages = [], [], []
        self.proof_changes, self.receipt_changes, self.check_changes = {}, {}, {}
        self.start()
        self.build()

    def start(self):
        self.providers = ProviderAdapters(
            self.registry,
            self,
            self.ledger.s,
            self.db,
            self,
            claude=Endpoint(digest("builder"), Mock(run=self.send)),
            codex=Endpoint(digest("reviewer"), Mock(run=self.send)),
        )
        self.reviews = Reviews(self.providers, lambda task: self.stage.tested(task))

    def build(self, choice=DEFAULT, kind="build", large=False, files=FILES):
        self.source = Snapshot.prepare(SHA, files)
        paths = tuple(f.path for f in files)
        self.scope = ProjectScope(
            A, PROJECT, 1, frozenset(paths), frozenset(), frozenset(), frozenset(paths)
        )
        prompt = "Update score"
        self.payload = (
            self.source.payload(prompt, {f.path: (0, len(f.content)) for f in files})
            if kind == "build"
            else {"context": prompt}
        )
        args = dict(kind=kind, prompt=prompt, project_id=PROJECT, idempotency_key="original")
        if choice != DEFAULT:
            args["allow_cloud"] = choice.allowed
        work = WorkRequest(
            A,
            "start_task",
            PROFILE,
            choice,
            20000 if large else 100,
            kind,
            edit=EditScope(paths, 10, 2) if kind == "build" else None,
            prompt=prompt,
        )
        plan = freeze(
            self.rules,
            self.registry,
            A,
            PROJECT,
            "start_task",
            args,
            work,
            self.payload,
            digest("generation"),
            None,
            True,
        )
        self.task = self.original = Task(A, PROJECT, JOB, 1, plan, work)
        self.result = dict(
            finish="stop",
            tokens=8,
            base_digest=self.source.base_digest,
            replacements=[dict(file=self.source.handles[0], text=EDIT)],
        )
        self.run_as = execution(claude(self.rules) if large else slot(self.rules, "code"), JOB)
        self.reply = self.result

    def policy(self):
        return self.rules

    def current(self, subject):
        task = subject.task if isinstance(subject, Grant) else subject
        return self.active and self.head == SHA and task == self.task

    def renewal(self, grant):
        return self.renewed, digest("fresh request")

    def failed_local(self, principal, job):
        assert (principal, job) == (A, JOB)
        return self.original, self.failure

    @contextmanager
    def fence(self, subject):
        assert self.current(subject)
        yield

    def open(self):
        fd = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY)
        try:
            self.stage = PatchStage(
                self.task,
                self.registry,
                self,
                self.scope,
                self.source,
                fd,
                lambda task: BuildResult(task, self.run_as, encode_frame(self.result)),
                lambda _: self.head,
                excerpts={f.path: (0, len(f.content)) for f in self.source.files},
            )
            self.stages.append(self.stage)
        finally:
            os.close(fd)

    def stage_base(self):
        self.open()
        parts = [self.source.wire()]
        self.stage.stage_manifest(REQUEST, manifest(parts) | dict(job_id=self.task.job_id), parts)
        self.base = next(self.root.iterdir())
        self.args = self.stage.propose()

    def apply(self, **changes):
        key = Attempt(A, self.task.job_id, 3, REQUEST)
        assert self.ledger.queue(key, "test").allowed
        assert self.ledger.s.claim().key == key
        return self.stage.apply_patch(
            **(self.args | changes), key=key, scheduler=self.ledger.s, runner=self
        )

    def ready(self, key, limits):
        assert limits.profile_digest == self.rules.bindings[A]["test_profile_digest"]
        assert limits.cpu_seconds <= 60 and limits.output_bytes <= 131072
        return self.ready_ok

    def run(self, key, fd, limits, tick):
        self.ledger.wait(25)
        trial = next(path for path in self.root.iterdir() if path != self.base)
        assert os.path.samestat(trial.stat(), os.fstat(fd))
        assert (self.base / MAIN).read_bytes() == ORIGINAL
        files = tuple(SourceFile(f.path, (trial / f.path).read_bytes()) for f in self.source.files)
        if self.during:
            self.during(trial)
        tick()
        return replace(CheckResult(tree_digest(SHA, files), True, True), **self.check_changes)

    def empty(self, key):
        return self.empty_ok

    def confirm(self, contract):
        assert contract.billing == "subscription_only" and not contract.capabilities
        assert contract.egress == "provider_only" and contract.challenge not in self.proofs
        self.proofs.append(contract.challenge)
        model = (codex if contract.provider == "codex" else claude)(self.rules)
        return Attestation(
            contract, provider_proof(self.rules, model, **self.proof_changes), model.family
        )

    def send(self, frame, check):
        check()
        self.sent.append(frame)
        if self.after_send:
            self.after_send()
        self.raw = encode_frame(self.reply)
        return self.raw

    def receipt(self, contract, attempt):
        model = (codex if attempt.provider == "codex" else claude)(self.rules)
        assert decode_frame(self.sent[-1])["nonce"] == contract.challenge
        receipt = Receipt(
            contract,
            attempt,
            sha256(self.sent[-1]).hexdigest(),
            sha256(self.raw).hexdigest(),
            execution(model, attempt.job_id),
            model.family,
            2,
            self.reply["tokens"],
            True,
        )
        return replace(receipt, **self.receipt_changes)

    def queue(self, job, purpose):
        k = Attempt(A, job, 1, digest(job)[:32])
        assert self.ledger.queue(k, "cloud").allowed
        return CloudAttempt(*k.key, "codex" if purpose == "audit" else "claude", purpose)

    def grant(self):
        purpose = "fallback" if self.task.fallback_from else self.task.plan.role
        return Grant(self.task, self.queue(self.task.job_id, purpose), payload_digest(self.payload))

    def fallback(self, reason="test", job=FALLBACK):
        self.task = replace(self.original, job_id=job, fallback_from=JOB, failure=reason)
        self.failure = reason
        return self.grant()

    def audit(self, fresh=None):
        self.reply = dict(finish="stop", tokens=4, verdict=self.verdict)
        order = self.reviews.order(self.task, self.queue(AUDIT_JOB, "audit"), fresh=fresh)
        self.renewed = order.review
        self.reviews.audit(order, 3)

    def approved(self):
        return self.reviews.approved(A, PROJECT, self.task.job_id)


@pytest.fixture
def fx(tmp_path, monkeypatch):
    monkeypatch.setattr(priority_ipc, "peer_uid", lambda _: 10)
    fixture = Fixture(tmp_path.resolve())
    yield fixture
    fixture.db.close()
    for stage in fixture.stages:
        stage.close()
    for store in fixture.ledger.stores:
        store.close()


def test_transfer_identity_bytes_and_canonical_manifest(fx):
    source = fx.source
    assert MAIN not in fx.payload["context"] and source.handles[0] in fx.payload["context"]
    assert source.base_digest == Snapshot.prepare(SHA, FILES[::-1]).base_digest
    assert source.base_digest != Snapshot.prepare("0" * 40, FILES).base_digest
    fx.open()
    parts = [source.wire()]
    for change in (
        dict(principal=B),
        dict(project_id=OTHER),
        dict(job_id=OTHER),
        dict(repo_id=2),
        dict(commit_sha="0" * 40),
        dict(manifest_id=OTHER),
        dict(final_sha256=digest("wrong")),
    ):
        with pytest.raises(Denied):
            fx.stage.stage_manifest(REQUEST, manifest(parts) | change, parts)
    with pytest.raises(Denied):
        fx.stage.stage_manifest(REQUEST, manifest(parts), [parts[0] + b"x"])
    assert not list(fx.root.iterdir())


@pytest.mark.parametrize(
    "paths",
    [
        ("a.py", "A.py"),
        ("a/b.py", "A/c.py"),
        ("café.py", "cafe\u0301.py"),
        ("ＳＥＴＵＰ.py",),
        ("a\u200b.py",),
        ("a／x.py",),
        ("a.py", "a.py/x.py"),
        ("a/../b.py",),
    ],
)
def test_aliases(paths):
    with pytest.raises(Denied):
        Snapshot.prepare(SHA, tuple(SourceFile(path, b"ok") for path in paths))


def test_real_paths_are_checked_on_both_routes(fx):
    for large in (False, True):
        fx.build(large=large)
        route = fx.task.route(fx.rules, fx.registry)
        for path in STEERING_FILES + [
            p for group in REFUSED_FOR_ALL.values() for p in group.split()
        ]:
            for prefix in ("", "nested/"):
                name = prefix + path.swapcase()
                paths = (MAIN, name)
                scope = replace(fx.scope, allowed=frozenset(paths), substantial=frozenset(paths))
                work = replace(fx.task.work, edit=EditScope(paths, 10, 2))
                with pytest.raises(Denied):
                    check_paths(paths, fx.rules, route, work, scope)


@pytest.mark.parametrize("field", ["symlinks", "protected", "allowed", "substantial"])
def test_project_policy(fx, field):
    fx.build(large=field == "substantial")
    fx.scope = replace(fx.scope, **{field: frozenset({"src"})})
    with pytest.raises(Denied):
        fx.open()


@pytest.mark.parametrize(
    "text",
    [
        "payment = 1",
        "updateLogin()",
        "Ａｕｔｈ = 1",
        "deploy()",
        "setPermissions()",
        "billing()",
        "kill_switch = 1",
        "api_key = 'fixture'",
        "npm install something",
        "postinstall: run",
        "score = 1\n",
        "x\n" * 100,
        "é" * 8193,
        "\0",
        "a\u200bb",
    ],
)
@pytest.mark.parametrize("cloud", [False, True])
def test_actual_content_even_mixed(fx, text, cloud):
    fx.build(large=cloud)
    fx.result["replacements"].append(dict(file=fx.source.handles[1], text=text))
    if text == ORIGINAL.decode():
        fx.result["replacements"][0]["text"] = text
    with pytest.raises((Denied, Rejected)):
        fx.stage_base()


def test_count_both_sides_and_unchanged_lines():
    assert changed_lines(b"a\nb\n", b"x\na\nc\n", 3) == 3
    assert changed_lines(b"a\n" * 50, b"b\n" * 50, 100) == 100
    with pytest.raises(Denied):
        changed_lines(b"a\n" * 50, b"b\n" * 51, 100)


@pytest.mark.parametrize(
    "case", ["wrong_base", "unknown", "duplicate", "tokens", "extra", "identity", "executable"]
)
def test_replacement_contract(fx, case):
    if case == "wrong_base":
        fx.result["base_digest"] = digest(case)
    if case == "unknown":
        fx.result["replacements"][0]["file"] = OTHER
    if case == "duplicate":
        fx.result["replacements"] *= 2
    if case == "tokens":
        fx.result["tokens"] = fx.rules.limits["profiles"]["code"]["output_tokens"] + 1
    if case == "extra":
        fx.result["verdict"] = "pass"
    if case == "identity":
        fx.run_as = replace(fx.run_as, revision=digest("wrong"))
    if case == "executable":
        fx.source = replace(fx.source, files=(replace(FILES[0], mode="100755"), FILES[1]))
    with pytest.raises((Denied, Rejected)):
        fx.stage_base()


@pytest.mark.parametrize(
    "case",
    ["file", "directory", "hardlink", "fifo", "mode", "modified", "extra", "stale", "wrong_patch"],
)
def test_swaps_before_apply(fx, case):
    fx.stage_base()
    path = fx.base / MAIN
    if case == "directory":
        (fx.base / "src").rename(fx.base / "old")
        (fx.base / "src").symlink_to(fx.base / "old")
    elif case in ("file", "hardlink", "fifo"):
        path.unlink()
        if case == "file":
            path.symlink_to(fx.base / SECOND)
        elif case == "hardlink":
            os.link(fx.base / SECOND, path)
        else:
            os.mkfifo(path)
    elif case == "mode":
        path.chmod(0o700)
    elif case == "modified":
        path.write_bytes(b"score = 9\n")
    elif case == "extra":
        (fx.base / "extra").touch()
    elif case == "stale":
        fx.head = "0" * 40
    with pytest.raises((Denied, OSError)):
        fx.apply(**({"patch_id": OTHER} if case == "wrong_patch" else {}))
    assert fx.stage._selected is None and list(fx.root.iterdir()) == [fx.base]
    assert fx.ledger.allowance().local_gpu_minutes_used == 0


@pytest.mark.parametrize(
    "case",
    [
        "test",
        "prescan",
        "digest",
        "head",
        "base",
        "mode",
        "extra",
        "hardlink",
        "link",
        "mutation",
        "cancel",
        "timeout",
        "profile",
        "lost_exit",
        "error",
    ],
)
def test_atomic_rollback(fx, case):
    fx.stage_base()
    fx.ready_ok = case != "profile"
    fx.empty_ok = case != "lost_exit"
    fx.check_changes = {
        "test": dict(tests_passed=False),
        "prescan": dict(prescan_passed=1),
        "digest": dict(tree_digest=digest("wrong")),
    }.get(case, {})

    def during(tree):
        if case == "head":
            fx.head = "0" * 40
        if case == "base":
            (fx.base / SECOND).write_text("changed")
        if case == "mode":
            (tree / MAIN).chmod(0o700)
        if case == "extra":
            (tree / "extra").touch()
        if case in ("link", "hardlink"):
            (tree / SECOND).unlink()
            if case == "link":
                (tree / SECOND).symlink_to(fx.base / MAIN)
            else:
                os.link(tree / MAIN, tree / SECOND)
        if case == "mutation":
            (tree / SECOND).write_text("changed")
        if case == "cancel":
            fx.active = False
        if case == "timeout":
            fx.ledger.wait(61000)
        if case == "error":
            raise OSError

    fx.during = during
    with pytest.raises((Denied, OSError)):
        fx.apply()
    assert (fx.base / MAIN).read_bytes() == ORIGINAL and list(fx.root.iterdir()) == [fx.base]
    assert fx.stage._selected is None
    if case == "lost_exit":
        fx.incident.assert_called_once_with(A, "unverified_isolation")


@pytest.mark.parametrize("large", [False, True])
def test_end_to_end_build_test_audit_and_drift(fx, large):
    fx.build(large=large)
    if large:
        answer = fx.providers.reserve(fx.grant(), 5).execute(fx.payload)
        fx.run_as, fx.result = answer.receipt.execution, answer.result
    fx.stage_base()
    before = fx.ledger.subscription()
    assert fx.apply() == fx.args
    assert fx.ledger.subscription() == before
    assert fx.ledger.allowance().local_gpu_minutes_used == 1
    assert not fx.approved()
    with pytest.raises(Denied):
        fx.stage.tested(replace(fx.task, principal=B))
    fx.audit()
    assert fx.approved() and not fx.reviews.approved(B, PROJECT, JOB)
    assert not fx.reviews.approved(A, OTHER, JOB)
    assert fx.reviews.receipt(A, JOB)["verdict"] == "pass"
    assert decode_frame(fx.sent[-1])["role"] == "audit"
    assert EDIT.strip() in decode_frame(fx.sent[-1])["payload"]["context"]
    original = fx.rules
    for feature in ("independent_review", fx.stage.tested(fx.task).candidate.route):
        fx.rules = original.restrict({A: set(original.bindings[A]["features"]) - {feature}})
        assert not fx.approved()
    fx.rules = original
    assert fx.approved()
    fx.active = False
    assert not fx.approved()
    fx.active = True
    fx.head = "0" * 40
    assert not fx.approved()
    fx.head = SHA
    fx.proof_changes["immutable"] = False
    assert not fx.approved()
    fx.proof_changes.clear()
    assert fx.approved()
    (next(path for path in fx.root.iterdir() if path != fx.base) / SECOND).write_bytes(b"drift")
    assert not fx.approved()
    effect = Mock()
    with pytest.raises(Denied):
        fx.reviews.use(A, PROJECT, JOB, effect)
    effect.assert_not_called()


@pytest.mark.parametrize("fresh", [None, NO, DEFAULT, YES])
def test_local_only_requires_fresh_explicit_independent_job(fx, fresh):
    fx.build(choice=NO)
    fx.stage_base()
    fx.apply()
    if fresh == YES:
        fx.audit(fresh)
        assert fx.approved()
    else:
        with pytest.raises(Denied):
            fx.audit(fresh)
        assert not fx.approved() and not fx.sent


def test_fail_is_a_receipt_never_approval(fx):
    fx.stage_base()
    fx.apply()
    fx.verdict = "fail"
    fx.audit()
    assert not fx.approved()
    assert fx.reviews.receipt(A, JOB)["verdict"] == "fail"


@pytest.mark.parametrize(
    "case", ["same_job", "crossed", "changed", "advisory", "revoked", "no_proof"]
)
def test_audit_failures(fx, case):
    fx.stage_base()
    fx.apply()
    attempt = fx.queue(AUDIT_JOB, "audit")
    order = fx.reviews.order(fx.task, attempt)
    fx.reply = dict(finish="stop", tokens=4, verdict="pass")
    if case == "same_job":
        order = replace(order, attempt=replace(attempt, job_id=JOB))
    if case == "crossed":
        order = replace(order, attempt=replace(attempt, principal=B))
    if case == "changed":
        order = replace(order, payload_hash=digest("changed"))
    if case == "advisory":
        fx.reply = dict(finish="stop", tokens=4, standing="advisory", summary="pass", findings=[])
    if case == "revoked":
        fx.after_send = lambda: setattr(fx, "active", False)
    if case == "no_proof":
        fx.proof_changes["policy_digest"] = digest("other")
    with pytest.raises(Denied):
        fx.reviews.audit(order, 3)
    assert not fx.approved()
    assert bool(fx.sent) == (case in ("advisory", "revoked"))


def test_oversized_review_only_advisory(fx):
    fx.build(kind="review", large=True)
    fx.reply = dict(finish="stop", tokens=2, standing="advisory", summary="pass", findings=[])
    grant = fx.grant()
    answer = fx.providers.reserve(grant, 3).execute(fx.payload)
    assert answer.result == fx.reply and decode_frame(fx.sent[0])["role"] == "advise"
    with pytest.raises(Denied):
        fx.reviews.audit(grant, 3)
    assert not fx.approved()


@pytest.mark.parametrize("kind", ["design", "build"])
@pytest.mark.parametrize("reason", ["quality", "format", "test", "unavailable"])
def test_one_fallback_from_original_even_across_restart(fx, kind, reason):
    fx.build(kind=kind, choice=YES)
    if kind == "design":
        fx.reply = dict(finish="stop", tokens=4, summary="ok", steps=["next"])
    grant = fx.fallback(reason)
    turn = fx.providers.reserve(grant, 3)
    answer = turn.execute(fx.payload)
    assert answer.result == fx.reply
    assert decode_frame(fx.sent[0])["payload"] == fx.payload
    with pytest.raises(Denied):
        turn.execute(fx.payload)
    if kind == "build":
        fx.run_as, fx.result = answer.receipt.execution, answer.result
        fx.stage_base()
        fx.apply()
        fx.audit()
        assert fx.approved()
    count = len(fx.sent)
    fx.start()
    with pytest.raises(Denied):
        fx.providers.reserve(fx.fallback(reason, OTHER), 3)
    assert len(fx.sent) == count


@pytest.mark.parametrize(
    "reason",
    [
        "quota",
        "safety",
        "integrity",
        "stop",
        "accounting",
        "preemption",
        "authorization",
        "isolation",
        "unknown",
    ],
)
def test_no_unsafe_escalation(fx, reason):
    fx.build(choice=YES)
    with pytest.raises(Denied):
        fx.providers.reserve(fx.fallback(reason), 3)
    assert not fx.sent


@pytest.mark.parametrize("choice", [NO, DEFAULT])
def test_child_cannot_elevate_ancestor(fx, choice):
    fx.build(choice=YES.under(choice))
    with pytest.raises(Denied):
        fx.providers.reserve(fx.fallback(), 3)
    assert not fx.sent


def test_failure_context_is_never_forwarded(fx):
    fx.build(choice=YES)
    turn = fx.providers.reserve(fx.fallback(), 3)
    with pytest.raises(Denied):
        turn.execute(fx.payload | {"context": "failed content"})
    assert not fx.sent


@pytest.mark.parametrize(
    "case",
    [
        "revision",
        "model",
        "immutable",
        "policy_digest",
        "missing",
        "stale",
        "cutoff",
        "revoked",
        "secret",
        "restriction",
    ],
)
def test_denied_before_content(fx, case):
    fx.build(large=True)
    if case == "secret":
        fx.payload["context"] = "password = 'fixture'"
        fx.task = replace(
            fx.task, plan=replace(fx.task.plan, payload_digest=payload_digest(fx.payload))
        )
    grant = fx.grant()
    if case == "cutoff":
        fx.ledger.provider = 8497
        with pytest.raises(Denied):
            fx.providers.reserve(grant, 3)
    else:
        turn = fx.providers.reserve(grant, 3)
        if case in ("revision", "model", "policy_digest"):
            fx.proof_changes[case] = digest(case)
        if case == "immutable":
            fx.proof_changes[case] = 1
        if case == "missing":
            fx.confirm = lambda _: None
        if case == "stale":
            proof = fx.confirm
            fx.confirm = lambda c: proof(replace(c, challenge=OTHER))
        if case == "revoked":
            fx.active = False
        if case == "restriction":
            fx.rules = fx.rules.restrict({})
        with pytest.raises(Denied):
            turn.execute(fx.payload)
        if case == "secret":
            fx.incident.assert_called_once_with(A, "secret")
    assert not fx.sent


@pytest.mark.parametrize(
    "case",
    [
        "unknown_model",
        "wrong_job",
        "revision",
        "family",
        "write",
        "request",
        "response",
        "spend",
        "malformed",
        "tool",
        "tokens",
        "stop",
        "cutoff",
    ],
)
def test_execution_receipt_and_late_controls(fx, case):
    fx.build(large=True)
    model = claude(fx.rules)
    fx.receipt_changes = {
        "unknown_model": dict(execution=replace(execution(model, JOB), model="unknown")),
        "wrong_job": dict(execution=execution(model, OTHER)),
        "revision": dict(execution=execution(model, JOB, revision=digest("wrong"))),
        "family": dict(family="other"),
        "write": dict(read_only=1),
        "request": dict(request_hash=digest("changed")),
        "response": dict(response_hash=digest("changed")),
        "spend": dict(actual_bps=True),
        "tokens": dict(output_tokens=1),
    }.get(case, {})
    if case == "malformed":
        fx.reply["finish"] = "length"
    if case == "tool":
        fx.reply["tool_calls"] = []
    if case == "stop":
        fx.after_send = lambda: setattr(fx, "active", False)
    if case == "cutoff":
        fx.after_send = lambda: setattr(fx.ledger, "provider", 8500)
    turn = fx.providers.reserve(fx.grant(), 3)
    with pytest.raises(Denied):
        turn.execute(fx.payload)
    assert len(fx.sent) == 1 and not fx.approved()


def test_repo_read_scoped_manifest_and_chunk_boundaries(fx):
    source = Snapshot.prepare(SHA, (SourceFile(MAIN, b"x" * 70000),))
    plan = replace(fx.task.plan, base_digest=source.base_digest)
    payload = {"commit_sha": SHA}
    request = dict(
        v=2,
        principal=A,
        project_id=PROJECT,
        job_id=JOB,
        turn=1,
        request_id=REQUEST,
        capability="fixture",
        operation="repo_read",
        payload=payload,
    )
    admission = Admission(
        "worker_to_bot",
        fx.registry.binding(A),
        fx.registry.resolve(A, PROJECT),
        request,
        payload_digest(payload),
        plan,
    )
    info, parts = source.repo_read(admission, lambda: True)
    assert len(parts) == 2
    source.receive(
        info,
        parts,
        principal=A,
        project_id=PROJECT,
        job_id=JOB,
        repo_id=1,
        manifest_id=info["manifest_id"],
        current=lambda: True,
    )
    for crossed in (
        replace(admission, lane=fx.registry.binding(B)),
        replace(admission, repo=fx.registry.resolve(B, OTHER)),
        replace(admission, plan=fx.task.plan),
        replace(admission, request=request | dict(principal=B)),
    ):
        with pytest.raises(Denied):
            source.repo_read(crossed, lambda: True)


def test_fresh_choice_cannot_be_rebound(fx):
    fx.build(choice=NO)
    fx.stage_base()
    fx.apply()
    grant = fx.reviews.order(fx.task, fx.queue(AUDIT_JOB, "audit"), fresh=YES)
    fx.renewed = replace(grant.review, patch_id=OTHER)
    with pytest.raises(Denied):
        fx.reviews.audit(grant, 3)
    assert not fx.sent


def test_handle_mapping_is_pinned_before_transfer(fx):
    fx.source = replace(fx.source, handles=fx.source.handles[::-1])
    with pytest.raises(Denied):
        fx.open()


def test_two_file_edit_and_selection_failure(fx):
    fx.result["replacements"].append(dict(file=fx.source.handles[1], text="view = 2\n"))
    fx.stage_base()

    @contextmanager
    def failing_fence(subject):
        yield
        raise OSError

    fx.fence = failing_fence
    with pytest.raises(OSError):
        fx.apply()
    assert list(fx.root.iterdir()) == [fx.base] and fx.stage._selected is None
    assert (fx.base / MAIN).read_bytes() == ORIGINAL and (fx.base / SECOND).read_bytes() == FILES[
        1
    ].content


def test_startup_discards_previous_provider_verification(fx):
    assert fx.providers.refresh().verified == fx.rules.verified
    fx.proof_changes["immutable"] = False
    fx.start()
    assert not fx.providers.refresh().verified
    fx.proof_changes.clear()
    confirm = fx.confirm
    fx.confirm = lambda c: confirm(c) if c.provider == "codex" else None
    assert fx.providers.refresh().verified == {codex(fx.rules).key}
    assert not fx.sent


def test_disabled_has_no_probes_or_content(fx):
    fx.build(large=True)
    fx.rules = replace(fx.rules, enabled=False)
    assert not fx.providers.refresh().verified
    with pytest.raises(Denied):
        fx.providers.reserve(fx.grant(), 3)
    assert not fx.proofs and not fx.sent


def test_wrong_worker_root_and_crossed_repo(fx):
    fx.root.chmod(0o750)
    with pytest.raises(Denied):
        fx.open()
    fx.root.chmod(0o700)
    fx.scope = replace(fx.scope, principal=B, project_id=OTHER, repo_id=2)
    with pytest.raises(Denied):
        fx.open()


def test_two_edits_must_share_one_line_budget(fx):
    fx.result["replacements"] = [dict(file=h, text="x\n" * 50) for h in fx.source.handles]
    with pytest.raises(Denied):
        fx.stage_base()

"""Two offline principals and one transaction boundary for both lane hops."""

import os
import socket
import stat
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.authz_service import AuthorizationService
from dontpanic_orchestrate.muse_broker.contracts import Rejected
from dontpanic_orchestrate.muse_broker.lane_idempotency import payload_digest
from dontpanic_orchestrate.muse_broker.lane_protocol import (
    ProtocolDispatcher,
    encode_frame,
    validate_request,
    validate_response,
)
from dontpanic_orchestrate.muse_broker.lane_registry import LaneRegistry
from dontpanic_orchestrate.muse_broker.model_policy import (
    CloudChoice,
    EditScope,
    ProjectProfile,
    WorkRequest,
)
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.worker_ipc import Endpoint, WorkerAuthority, peer_uid
from dontpanic_orchestrate.tests._model_lanes import document, policy
from dontpanic_orchestrate.tests.test_muse_broker_lanes import (
    BOT,
    BROKER,
    DIGEST,
    FIRST,
    JOB,
    OTHER,
    PROJECT,
    REQUEST,
    SECOND,
    SHA,
    A,
    B,
    allow,
)
from dontpanic_orchestrate.tests.test_muse_broker_oauth import Harness

OPS = frozenset({"model_infer", "model_plan", "model_audit", "model_patch", "repo_read"})
PROFILE = ProjectProfile(OPS, True, False)
SCRATCH = ProjectProfile(frozenset({"model_infer"}))
ASK = {"prompt": "private input"}
ANSWER = dict(answer="private output", tokens=5, finish="stop")
KEY = "fixture1"
THREAD = "e" * 32


def lanes(rules, **changes):
    bindings = [
        replace(
            lane,
            uid=lane.uid + 100,
            proxy_path=f"/run/{lane.principal}.proxy",
            policy_digest=rules.digest,
            roles=frozenset({"infer", "plan", "advise", "build"}),
        )
        for lane in (FIRST, SECOND)
    ]
    bindings[0] = replace(bindings[0], **changes)
    profiles = {b["scratch_project_id"]: SCRATCH for b in rules.bindings.values()}
    return LaneRegistry(
        tuple(bindings),
        {PROJECT: (1, "org-1/game"), OTHER: (2, "org-2/game")},
        policy_digest=rules.digest,
        pinned_commit=SHA,
        policy=rules,
        profiles=profiles | {PROJECT: PROFILE, OTHER: PROFILE},
    )


def reply(r, result=ANSWER):
    return {
        k: r[k]
        for k in ("v", "principal", "job_id", "project_id", "operation", "turn", "request_id")
    } | dict(status="ok", error_code=None, result=result)


def error_reply(request):
    return reply(request, None) | dict(status="error", error_code="unavailable")


def dispatch(d, request, execute=None, **overrides):
    caller, server = (103, 101) if "arguments" in request else (101, 104)
    options = dict(
        principal=A,
        caller_uid=caller,
        server_uid=server,
        execute=execute or (lambda _: reply(request)),
    )
    return d.dispatch(encode_frame(request), **(options | overrides))


class Lane(Harness):
    def __init__(self, path, data=None):
        self.rules = policy(data)
        self.registry = lanes(self.rules)
        self.tick = 0
        self.reserve = Mock(return_value=True)
        self.tools = frozenset({"ask", "start_task"})
        super().__init__(path)
        self.verifier._clients["client"] = self.tools
        self.scratch = self.registry.scratch(A)

    def restart(self):
        return AuthorizationService(
            self.caps,
            self.verifier,
            database=str(self.path),
            worker_uids={A: 101, B: 102},
            enabled=self.tools,
            policy={A: self.tools, B: self.tools},
            operations={A: OPS, B: OPS},
            registry=self.registry,
            model_policy=lambda: self.rules,
            monotonic=lambda: self.tick,
        )

    def dispatcher(self, direction, **hooks):
        return ProtocolDispatcher(
            direction,
            self.registry,
            None,
            broker_uid=103,
            bot_uid=104,
            **(
                dict(
                    role=allow,
                    cloud=allow,
                    usage=allow,
                    authorize=allow,
                    service=self.service,
                    reserve=self.reserve,
                )
                | hooks
            ),
        )

    def submit(
        self,
        *,
        kind=None,
        key=KEY,
        project=None,
        parent=None,
        payload=None,
        who=A,
        read_repo=False,
        cloud=None,
        context_tokens=1,
        **extra,
    ):
        tool = "start_task" if kind else "ask"
        cap = self.service.login(
            self.external(sub="sub-a" if who == A else "sub-b", sid=who), (tool,)
        )
        args = dict(ASK, idempotency_key=key, **extra)
        if kind:
            args.update(kind=kind, project_id=project or PROJECT)
        elif project:
            args.update(project_id=project)
        target = args.get("project_id", self.registry.scratch(who))
        work = WorkRequest(
            who,
            tool,
            self.registry.project(who, target)[1],
            CloudChoice.from_arguments(args) if cloud is None else cloud,
            context_tokens,
            kind=kind,
            prompt=args["prompt"],
            edit=EditScope(("main.py",), 5, 1) if kind == "build" else None,
        )
        return self.service.submit(
            cap,
            target,
            THREAD,
            work=work,
            arguments=args,
            payload=payload or ({"context": "private context"} if kind else ASK),
            deadline=self.now + 600,
            parent_id=parent,
            read_repo=read_repo,
        )

    def command(self, job, op="start_infer", args=ASK, turn=1, project=None):
        cap = self.service.issue_dispatch(A, job, op, args)
        if turn == 1:
            self.dispatch_token = cap
        return dict(
            v=2,
            principal=A,
            project_id=project or self.scratch,
            request_id=REQUEST,
            job_id=job,
            capability=cap,
            operation=op,
            turn=turn,
            arguments=args,
            idempotency_key=KEY,
        )

    def step(self, job, op="model_infer", payload=ASK, turn=1, project=None):
        if turn == 1:
            self.authority = WorkerAuthority(self.service, A, job, 101)
            self.worker = self.authority.start(self.dispatch_token)
        cap = self.authority.step(self.worker, turn, op, payload_digest(payload))
        return dict(
            v=2,
            principal=A,
            project_id=project or self.scratch,
            request_id=REQUEST,
            job_id=job,
            capability=cap,
            operation=op,
            turn=turn,
            payload=payload,
        )

    def start(self):
        self.job = self.submit()
        self.start_frame = self.command(self.job)

        def stop_after_start(_):
            self.bot = self.step(self.job)
            raise InterruptedError

        with pytest.raises(InterruptedError):
            dispatch(self.dispatcher(BROKER), self.start_frame, stop_after_start)


@pytest.fixture
def lane(tmp_path):
    h = Lane(tmp_path / "jobs.db")
    yield h
    h.service.close()


def test_infer_only_through_both_boundaries(lane):
    h = lane
    h.service.close()
    h.tools = frozenset({"ask"})
    h.service = h.restart()
    job = h.submit()
    with pytest.raises(Denied):
        h.service.start_worker(job, caller_uid=101)
    start = h.command(job)

    def worker(_):
        with pytest.raises(Denied):
            h.service.start_worker(job, caller_uid=102, dispatch=start["capability"])
        with pytest.raises(Denied):
            WorkerAuthority(h.service, A, job, 102)
        with pytest.raises(Denied):
            WorkerAuthority(h.service, A, JOB, 101).start(start["capability"])
        req = h.step(job)
        assert h.caps.verify(h.worker)["scope"] == ["model_infer"]
        with pytest.raises(Denied):
            h.service.redeem(req["capability"], payload_digest(ASK))
        response = dispatch(h.dispatcher(BOT), req)
        assert dispatch(h.dispatcher(BOT), req, Mock(side_effect=AssertionError)) == response
        return reply(start, response["result"])

    assert dispatch(h.dispatcher(BROKER), start, worker) == reply(start)
    assert h.service.queue_state(A, job) == "done"
    assert dispatch(h.dispatcher(BROKER), start, Mock(side_effect=AssertionError)) == reply(start)
    h.reserve.assert_called_once()
    data = h.path.read_bytes()
    for marker in (ASK["prompt"], ANSWER["answer"], h.worker, start["capability"], KEY):
        assert marker.encode() not in data
    h.service.apply_stops({A: "changed"})
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BROKER), start)


@pytest.mark.parametrize(
    "kind,role", [("design", "plan"), ("research", "plan"), ("review", "audit")]
)
def test_task_roles(lane, kind, role):
    h = lane
    job = h.submit(kind=kind)
    args = dict(ASK, kind=role, allow_cloud=True)
    req = h.command(job, "start_task", args, project=PROJECT)
    result = dict(finish="stop", tokens=1, summary="text")
    result.update(
        dict(standing="advisory", findings=[]) if role == "audit" else dict(steps=["step"])
    )

    def worker(_):
        step = h.step(job, "model_" + role, dict(context="private context"), project=PROJECT)
        res = dispatch(h.dispatcher(BOT), step, lambda _: reply(step, result))
        return reply(req, res["result"])

    assert dispatch(h.dispatcher(BROKER), req, worker) == reply(req, result)


@pytest.mark.parametrize(
    "kind,operation",
    [
        (None, "model_infer"),
        ("design", "model_plan"),
        ("review", "model_audit"),
        ("build", "model_patch"),
        ("build", "repo_read"),
        ("build", "stage_manifest"),
    ],
)
def test_inner_error_holds_slot_until_outer_error(lane, kind, operation):
    h = lane
    read_repo = operation in ("repo_read", "stage_manifest")
    payload = dict(context="approved") if kind else ASK
    if kind == "build":
        payload["base_digest"] = DIGEST
    job = h.submit(kind=kind, payload=payload, read_repo=read_repo)
    second = h.submit(key="fixture2")
    waiting = h.command(second) | dict(idempotency_key="fixture2")
    if kind:
        role = h.service._load(job).plan.role
        args = dict(ASK, kind="audit" if role == "advise" else role, allow_cloud=True)
        if kind == "build":
            args["base_digest"] = DIGEST
        start = h.command(job, "start_task", args, project=PROJECT)
    else:
        start = h.command(job)
    outer = (A, job, BROKER, 1)
    inner = (A, job, BROKER, 2) if operation == "stage_manifest" else (A, job, BOT, 1)

    def worker(_):
        if read_repo:
            step = h.step(job, "repo_read", dict(commit_sha=SHA), project=PROJECT)
            if operation == "stage_manifest":
                manifest = dict(manifest_id=JOB)
                dispatch(h.dispatcher(BOT), step, lambda _: reply(step, manifest))
                step = h.command(job, operation, manifest, 2, PROJECT)
        else:
            step = h.step(job, operation, payload, project=start["project_id"])
        dispatcher = h.dispatcher(inner[2])
        assert dispatch(dispatcher, step, lambda _: error_reply(step)) == error_reply(step)
        assert h.service._jobs.claim(inner)[1] == "error"
        assert h.service._jobs.claim(outer)[1] == "spent"
        assert h.service.queue_state(A, job) == "running"
        with pytest.raises(Denied):
            dispatch(dispatcher, step, Mock(side_effect=AssertionError))
        if read_repo:
            with pytest.raises(Denied):
                h.step(job, "model_patch", payload, 2, PROJECT)
        with pytest.raises(Denied):
            dispatch(h.dispatcher(BROKER), waiting, Mock(side_effect=AssertionError))
        assert h.service.queue_state(A, second) == "queued"
        return error_reply(start)

    assert dispatch(h.dispatcher(BROKER), start, worker) == error_reply(start)
    assert h.service.queue_state(A, job) == "failed"
    for key in (inner, outer):
        assert h.service._jobs.claim(key)[1] == "error"
        with pytest.raises(Denied):
            h.service._replies.get(key, payload_digest(None))
    dispatch(h.dispatcher(BROKER), waiting, lambda _: error_reply(waiting))
    assert h.service.queue_state(A, second) == "failed"


@pytest.mark.parametrize("apply_error", [False, True])
def test_stage_and_apply_have_separate_broker_turns(lane, apply_error):
    h = lane
    payload = dict(base_digest=DIGEST, context="approved")
    args = dict(ASK, kind="build", allow_cloud=False, base_digest=DIGEST)
    work = WorkRequest(
        A,
        "start_task",
        PROFILE,
        CloudChoice(False, False),
        1,
        kind="build",
        prompt=ASK["prompt"],
        edit=EditScope(("main.py",), 5, 1),
    )
    cap = h.service.login(h.external(), ("start_task",))
    job = h.service.submit(
        cap,
        PROJECT,
        THREAD,
        work=work,
        arguments=dict(
            ASK, kind="build", project_id=PROJECT, allow_cloud=False, idempotency_key=KEY
        ),
        payload=payload,
        deadline=h.now + 500,
        read_repo=True,
    )
    start = h.command(job, "start_task", args, project=PROJECT)
    result = dict(
        base_digest=DIGEST, replacements=[dict(file=JOB, text="new")], tokens=4, finish="stop"
    )
    manifest = dict(manifest_id=JOB)

    def worker(_):
        read = h.step(job, "repo_read", dict(commit_sha=SHA), project=PROJECT)
        dispatch(h.dispatcher(BOT), read, lambda _: reply(read, manifest))
        with pytest.raises(Denied):
            h.step(job, "model_patch", payload, 2, PROJECT)
        with pytest.raises(Denied):
            h.command(job, "stage_manifest", dict(manifest_id=OTHER), 2, PROJECT)
        stage = h.command(job, "stage_manifest", manifest, 2, PROJECT)
        dispatch(h.dispatcher(BROKER), stage, lambda _: reply(stage, manifest))
        patch = h.step(job, "model_patch", payload, 2, PROJECT)
        dispatch(h.dispatcher(BOT), patch, lambda _: reply(patch, result))
        return reply(start, result)

    dispatch(h.dispatcher(BROKER), start, worker)
    patch = dict(patch_id=JOB, base_digest=DIGEST)
    apply = h.command(job, "apply_patch", patch, 3, PROJECT)
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BROKER), dict(apply, arguments=dict(patch, patch_id=OTHER)))
    response = error_reply(apply) if apply_error else reply(apply, patch)
    assert dispatch(h.dispatcher(BROKER), apply, lambda _: response) == response
    h.reserve.assert_called_once()
    assert h.service.queue_state(A, job) == ("failed" if apply_error else "done")
    if apply_error:
        key = (A, job, BROKER, 3)
        assert h.service._jobs.claim(key)[1] == "error"
        with pytest.raises(Denied):
            h.service._replies.get(key, payload_digest(None))


@pytest.mark.parametrize("cloud", [False, True])
@pytest.mark.parametrize("case", ["files", "bytes", "boundary"])
def test_patch_policy_limits_on_both_routes(tmp_path, cloud, case):
    data = document()
    data["limits"]["edit"].update(files=1 if case == "files" else 2, replacement_bytes=5)
    h = Lane(tmp_path / "jobs.db", data)
    profile = h.rules.limits["profiles"]["code"]
    payload = dict(base_digest=DIGEST, context="approved")
    job = h.submit(
        kind="build", payload=payload, context_tokens=profile["context_tokens"] if cloud else 1
    )
    args = dict(ASK, kind="build", allow_cloud=True, base_digest=DIGEST)
    start = h.command(job, "start_task", args, project=PROJECT)
    edits = [dict(file=JOB, text="éé"), dict(file=OTHER, text="é" if case == "bytes" else "a")]
    tokens = profile["output_tokens"] + int(cloud)
    result = dict(base_digest=DIGEST, replacements=edits, tokens=tokens, finish="stop")

    def worker(admission):
        assert admission.plan.slot == (None if cloud else "code")
        step = h.step(job, "model_patch", payload, project=PROJECT)
        if case == "boundary":
            dispatch(h.dispatcher(BOT), step, lambda _: reply(step, result))
            return reply(start, result)
        with pytest.raises(Denied):
            dispatch(h.dispatcher(BOT), step, lambda _: reply(step, result))
        assert h.service._jobs.claim((A, job, BOT, 1))[1] == "spent"
        return error_reply(start)

    try:
        expected = reply(start, result) if case == "boundary" else error_reply(start)
        assert dispatch(h.dispatcher(BROKER), start, worker) == expected
    finally:
        h.service.close()


def test_trusted_restriction_removes_explicit_consent_across_restart(lane):
    h = lane
    restricted = CloudChoice(True, False)
    job = h.submit(kind="design", allow_cloud=True, cloud=restricted)
    h.service.close()
    h.service = h.restart()
    assert h.submit(kind="design", allow_cloud=True, cloud=restricted) == job
    with pytest.raises(Rejected):
        h.submit(kind="design", allow_cloud=True)
    child = h.submit(kind="design", key="childkey", allow_cloud=True, parent=job)
    for item in (job, child):
        plan = h.service._load(item).plan
        assert plan.original_cloud is True and plan.requested_cloud is True
        assert plan.effective_cloud is True and plan.explicit_cloud is False


@pytest.mark.parametrize("original", [None, True, False])
def test_consent_and_child_survive_restart(lane, original):
    h = lane
    options = {} if original is None else dict(allow_cloud=original)
    job = h.submit(kind="design", **options)
    h.service.close()
    h.service = h.restart()
    assert h.submit(kind="design", **options) == job
    child = h.submit(kind="design", key="childkey", allow_cloud=True, parent=job)
    for item in (job, child):
        plan = h.service._load(item).plan
        assert plan.original_cloud is original and plan.effective_cloud is (original is not False)
        assert plan.explicit_cloud is (original is True)
    with pytest.raises(Rejected):
        h.submit(kind="design", allow_cloud=original is not True)
    with pytest.raises(Denied):
        h.submit(kind="design", key="childkey", parent=job, who=B, project=OTHER)


def test_racing_submission_and_queue(tmp_path):
    data = document()
    data["limits"]["fairness"]["queued_per_principal"] = 2
    data["limits"]["deadlines"]["queue_seconds"] = 8
    h = Lane(tmp_path / "state", data)
    with ThreadPoolExecutor(8) as pool:
        ids = set(pool.map(lambda _: h.submit(), range(20)))
    assert len(ids) == 1
    first = ids.pop()
    other = h.submit(key="fixture2")
    with pytest.raises(Denied):
        h.submit(key="fixture3")
    assert h.submit(who=B) != first
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BROKER), h.command(other))
    assert h.service.queue_state(A, first) == "queued"
    h.tick += 8
    restarted = h.restart()
    assert restarted.queue_state(A, first) == "retryable"
    assert restarted.queue_state(A, other) == "retryable"
    h.submit(key="fixture3")


def test_scratch_and_crossed_authorities(lane):
    h = lane
    for project in (h.registry.scratch(B), OTHER, "0" * 32):
        with pytest.raises(Denied):
            h.submit(project=project)
    with pytest.raises(Denied):
        h.registry.resolve(A, h.scratch)
    with pytest.raises(Denied):
        lanes(h.rules, proxy_path=SECOND.socket_path.upper())
    h.start()
    r = h.bot
    for changes in (
        dict(project_id=PROJECT),
        dict(principal=B),
        dict(turn=2),
        dict(job_id=OTHER),
        dict(capability=h.worker),
        dict(capability=h.start_frame["capability"]),
        dict(payload=dict(prompt="changed")),
        dict(operation="repo_read", payload=dict(commit_sha=SHA)),
    ):
        with pytest.raises(Denied):
            dispatch(h.dispatcher(BOT), r | changes)
    for changes in (dict(caller_uid=102), dict(server_uid=101), dict(principal=B)):
        with pytest.raises(Denied):
            dispatch(h.dispatcher(BOT), r, **changes)
    with pytest.raises(Denied):
        h.service.issue_step(h.worker, h.job, 1, "repo_read", DIGEST, caller_uid=101)
    h.reserve.assert_not_called()


def test_race_exactly_one_spend_across_connections(lane):
    h = lane
    h.start()
    gate = Barrier(6)
    services = [h.restart() for _ in range(6)]
    effect = Mock(return_value=reply(h.bot))

    def race(service):
        gate.wait()
        try:
            dispatch(h.dispatcher(BOT, service=service), h.bot, effect)
        except Denied:
            return False
        return True

    with ThreadPoolExecutor(6) as pool:
        assert sum(pool.map(race, services)) == 1
    h.reserve.assert_called_once()
    effect.assert_called_once()
    for service in services:
        service.close()


def test_crash_leaves_spent_turn_and_no_reexecution(lane):
    h = lane
    h.start()
    with pytest.raises(InterruptedError):
        dispatch(h.dispatcher(BOT), h.bot, Mock(side_effect=InterruptedError))
    h.service.close()
    h.service = h.restart()
    assert h.service._jobs.claim((A, h.job, BOT, 1))[1] == "spent"
    for r in (h.bot, dict(h.bot, request_id=OTHER), h.start_frame):
        with pytest.raises(Denied):
            dispatch(
                h.dispatcher(BROKER if "arguments" in r else BOT),
                r,
                Mock(side_effect=AssertionError),
            )
    with pytest.raises(Denied):
        h.service.issue_step(h.worker, h.job, 1, "model_infer", payload_digest(ASK), caller_uid=101)
    h.reserve.assert_called_once()


def test_reservation_rollback_and_replay_checks(lane):
    h = lane
    h.start()

    def refuse(db, key, plan):
        db.execute("CREATE TABLE unused(x)")
        return False

    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT, reserve=refuse), h.bot)
    assert not h.service._db.execute("SELECT 1 FROM sqlite_master WHERE name='unused'").fetchall()
    assert h.service._jobs.claim((A, h.job, BOT, 1)) is None
    dispatch(h.dispatcher(BOT), h.bot)
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), dict(h.bot, request_id=OTHER))
    for check in ("usage", "role", "cloud", "authorize"):
        with pytest.raises(Denied):
            dispatch(h.dispatcher(BOT, **{check: lambda _: False}), h.bot)
    h.rules = h.rules.restrict({})
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot)


@pytest.mark.parametrize("stop", ["kill", "logout", "disabled", "expiry", "cancel", "exhaust"])
def test_fence_late_output_and_replay(lane, stop):
    h = lane
    h.start()

    def execute(_):
        assert not h.service._db.in_transaction
        if stop == "expiry":
            h.now += 300
        elif stop == "cancel":
            h.service.cancel(A, h.job)
        elif stop == "exhaust":
            h.service.exhaust(A)
        else:
            h.service.revoke(stop, None if stop == "kill" else A)
        return reply(h.bot)

    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot, execute)
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot)
    assert h.service._jobs.claim((A, h.job, BOT, 1))[1] == "spent"


def test_typed_correlated_frames_both_ways(lane):
    h = lane
    h.start()
    for req in (h.start_frame, h.bot):
        with pytest.raises(Rejected):
            validate_request(dict(req, v=1), BROKER if "arguments" in req else BOT)
        for bad in (
            dict(turn=2),
            dict(principal=B),
            dict(request_id=OTHER),
            dict(project_id=PROJECT),
            dict(job_id=OTHER),
            dict(operation="model_patch"),
            dict(result={}),
            dict(result=dict(ANSWER, finish="length")),
            dict(result=dict(ANSWER, tools=[])),
        ):
            with pytest.raises(Rejected):
                validate_response(reply(req) | bad, req)
    with pytest.raises(Rejected):
        dispatch(h.dispatcher(BOT), h.bot, lambda _: reply(h.bot, dict(ANSWER, extra=True)))
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot)


@pytest.mark.skipif(
    sys.platform != "darwin" or os.geteuid() == 0, reason="non-root Darwin kernel peer IDs"
)
def test_kernel_peers_on_both_ends(lane):
    uid = os.geteuid()
    left, right = socket.socketpair()
    with left, right:
        assert peer_uid(left) == peer_uid(right) == uid
    # macOS sun_path is shorter than many pytest temporary paths.
    with tempfile.TemporaryDirectory(dir="/private/tmp") as root:
        check_stream(uid, root + "/a", lane.command(lane.submit()))


def check_stream(uid, path, request):
    endpoint = Endpoint(A, BROKER, path, uid, uid, 131072)
    with socket.socket(socket.AF_UNIX) as server, socket.socket(socket.AF_UNIX) as client:
        server.bind(path)
        server.listen(1)
        client.connect(path)
        conn, _ = server.accept()
        with conn:
            for stream, accepting in ((client, False), (conn, True)):
                assert endpoint.verify(stream, accepting=accepting) == uid
                for wrong in (
                    replace(endpoint, path=path + "b"),
                    replace(
                        endpoint, **({"client": uid + 1} if accepting else {"server": uid + 1})
                    ),
                ):
                    with pytest.raises(Denied):
                        wrong.verify(stream, accepting=accepting)
            deadline = time.monotonic() + 5

            def handle(raw, **identity):
                assert raw == encode_frame(request)
                assert identity == dict(principal=A, caller_uid=uid, server_uid=uid)
                return reply(request)

            with ThreadPoolExecutor(1) as pool:
                received = pool.submit(endpoint.receive, conn, handle, deadline)
                assert endpoint.exchange(client, request, deadline) == reply(request)
                received.result()


def test_broker_key_scope_and_queue_claim(lane):
    h = lane
    job = h.submit()
    assert h.service.next_queued(A) == job
    req = h.command(job)
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BROKER), dict(req, idempotency_key="otherkey"))
    assert h.service.queue_state(A, job) == "queued"
    with pytest.raises(InterruptedError):
        dispatch(h.dispatcher(BROKER), req, Mock(side_effect=InterruptedError))
    second = h.submit(key="fixture2")
    command = h.command(second) | {"idempotency_key": "fixture2"}
    assert h.service.next_queued(A) == second
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BROKER), command)
    assert h.service.queue_state(A, second) == "queued"


def test_expired_and_restricted_grants(lane):
    h = lane
    h.start()
    h.now += 300
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot)
    h.reserve.assert_not_called()


def test_private_reply_loss_and_principal_stop(lane):
    h = lane
    h.start()
    other = h.submit(who=B)
    dispatch(h.dispatcher(BOT), h.bot)
    h.service.close()
    h.service = h.restart()
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot)
    h.service.revoke("disabled", A)
    assert h.service.next_queued(B) == other
    assert h.service.queue_state(A, h.job) == "cancelled"
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot)
    h.reserve.assert_called_once()


def test_expiry_preserves_approved_payload(lane):
    h = lane
    job = h.submit()
    start = h.command(job)

    def work(_):
        worker = h.service.start_worker(job, caller_uid=101, dispatch=start["capability"])
        with pytest.raises(Denied):
            h.service.issue_step(worker, job, 1, "model_infer", DIGEST, caller_uid=101)
        req = h.service.issue_step(
            worker, job, 1, "model_infer", payload_digest(ASK), caller_uid=101
        )
        h.service.check(req, "model_infer", payload_digest(ASK), job_id=job, sub=A, turn=1)
        with pytest.raises(Denied):
            h.service.check(req, "model_infer", payload_digest(ASK), job_id=job, sub=B, turn=1)
        h.now += 200
        worker = h.service.renew(worker, job, caller_uid=101)
        h.now += 100
        with pytest.raises(Denied):
            h.service.issue_step(worker, job, 1, "model_infer", DIGEST, caller_uid=101)
        raise InterruptedError

    with pytest.raises(InterruptedError):
        dispatch(h.dispatcher(BROKER), start, work)


def test_start_cannot_substitute_valid_but_different_result(lane):
    h = lane
    job = h.submit()
    request = h.command(job)

    def worker(admission):
        assert admission.plan.role == "infer" and admission.plan.slot == "fast"
        dispatch(h.dispatcher(BOT), h.step(job))
        return reply(request, dict(ANSWER, answer="substitution"))

    with pytest.raises(Denied):
        dispatch(h.dispatcher(BROKER), request, worker)


def test_cancel_fences_descendants(lane):
    h = lane
    root = h.submit(kind="design", allow_cloud=False)
    child = h.submit(kind="design", parent=root, key="childkey", allow_cloud=True)
    h.service.cancel(A, root)
    assert h.service.queue_state(A, child) == "cancelled"
    with pytest.raises(Denied):
        h.command(child, "start_task", dict(ASK, kind="plan", allow_cloud=False), project=PROJECT)


def test_profile_and_endpoint_pins(monkeypatch):
    data = document()
    root = Path(__file__).resolve().parents[3] / "deploy/kids-harness/profiles"
    profiles = {}
    for name in ("worker", "test"):
        body = (root / f"{name}.sb").read_bytes()
        assert b"(deny default" in body and b"(allow process-exec" not in body
        if name == "test":
            assert b"(allow network" not in body
        profiles[name + "_profile"] = body
        data["bindings"][A][name + "_profile_digest"] = "sha256:" + sha256(body).hexdigest()
    rules = policy(data)
    registry = lanes(rules)
    args = dict(
        profiles, broker=103, proxy=104, owner=105, verify_acl=lambda *a: True, probes=allow
    )

    def pin(**extra):
        return Endpoint.pinned(registry, rules, A, BOT, **(args | extra))

    directory = SimpleNamespace(st_uid=0, st_mode=stat.S_IFDIR | 0o755)
    sock = SimpleNamespace(st_uid=105, st_mode=stat.S_IFSOCK | 0o660, st_nlink=1)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", lambda _: directory)
        patch.setattr(os, "lstat", lambda _: sock)
        assert pin().path == registry.binding(A).proxy_path
        for change in (
            dict(broker=102),
            dict(owner=101),
            dict(proxy=101),
            dict(worker_profile=b""),
            dict(test_profile=b""),
            dict(probes=lambda _: False),
            dict(verify_acl=lambda *a: False),
        ):
            with pytest.raises(Denied):
                pin(**change)
        sock.st_mode |= 0o002
        with pytest.raises(Denied):
            pin()
        sock.st_mode &= ~0o002
        directory.st_mode |= 0o020
        with pytest.raises(Denied):
            pin()


def test_policy_output_limit_and_disabled_gate(lane):
    h = lane
    h.rules = policy(document(enabled=False))
    with pytest.raises(Denied):
        h.submit()
    h.rules = policy()
    h.start()
    limit = h.rules.limits["profiles"]["fast"]["output_tokens"]
    with pytest.raises(Denied):
        dispatch(h.dispatcher(BOT), h.bot, lambda _: reply(h.bot, dict(ANSWER, tokens=limit + 1)))


@pytest.mark.parametrize("field", ["tick", "now"])
def test_clock_rollback_closes_turn(lane, field):
    lane.start()
    setattr(lane, field, getattr(lane, field) - 1)
    with pytest.raises(Denied):
        dispatch(lane.dispatcher(BOT), lane.bot)
    lane.reserve.assert_not_called()

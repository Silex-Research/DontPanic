"""Offline lane boundaries, replay, staging and isolation."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.contracts import Rejected
from dontpanic_orchestrate.muse_broker.lane_idempotency import (
    InMemoryIdempotencyBackend,
    LaneIdempotency,
    payload_digest,
)
from dontpanic_orchestrate.muse_broker.lane_protocol import (
    ProtocolDispatcher,
    decode_frame,
    encode_frame,
    validate_request,
    validate_response,
    verify_peer_uid,
)
from dontpanic_orchestrate.muse_broker.lane_registry import (
    InMemorySlotStore,
    LaneBinding,
    LaneRegistry,
    LaneScheduler,
)
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.patch_validator import FileChange, PatchSet, PatchValidator
from dontpanic_orchestrate.muse_broker.repo_transfer import (
    CHUNK_SIZE,
    InMemoryTransferStore,
    RepoTransferReceiver,
)

A, B = "user-a", "user-b"
PROJECT, OTHER, JOB, REQUEST = ("a" * 32, "b" * 32, "c" * 32, "d" * 32)
SHA, DIGEST = "a" * 40, "b" * 64
BROKER, BOT = "broker_to_worker", "worker_to_bot"
COMMON = dict(v=1, request_id=REQUEST, project_id=PROJECT, job_id=JOB, capability="fixture")
ARGS = dict(kind="build", prompt="build", allow_cloud=False)
START = dict(**COMMON, operation="start_task", idempotency_key="fixture1", arguments=ARGS)
STEP = dict(
    **COMMON, operation="model_patch", turn=1, payload=dict(base_digest=DIGEST, context="text")
)
OK = dict(v=1, request_id=REQUEST, job_id=JOB, status="ok", result={}, error_code=None)


def raw(data):
    return len(data).to_bytes(4, "big") + data


def test_frame_limit():
    data = b"{}" + b" " * (131072 - 2)
    assert decode_frame(raw(data)) == {}
    msg = {"x": "x" * (131072 - 8)}
    assert len(encode_frame(msg)) == 131076
    assert decode_frame(encode_frame({"x": "☃"})) == {"x": "☃"}
    with pytest.raises(Rejected):
        decode_frame(raw(data + b" "))
    with pytest.raises(Rejected):
        encode_frame({"x": msg["x"] + "x"})


@pytest.mark.parametrize(
    "frame",
    [
        b"",
        b"\x00" * 3,
        raw(b""),
        raw(b"{}")[:-1],
        raw(b"{}") + b" ",
        raw(b'{"x":"\xff"}'),
        raw(b"{"),
        raw(b"[]"),
        raw(b"true"),
        raw(b'{"x":1,"x":2}'),
        raw(b'{"x":[{"y":1,"y":2}]}'),
        raw(b'{"x":' + b"[" * 100 + b"]" * 100 + b"}"),
        *[
            raw(b'{"x":' + value + b"}")
            for value in (b"NaN", b"Infinity", b"-Infinity", b"1e999", b"1" * 21, rb'"\ud800"')
        ],
    ],
)
def test_bad_frames(frame):
    with pytest.raises(Rejected):
        decode_frame(frame)


@pytest.mark.parametrize(
    "op,args",
    [
        ("start_task", ARGS),
        ("cancel_task", {}),
        ("get_task_status", {}),
        ("stage_manifest", {"manifest_id": PROJECT}),
        ("apply_patch", dict(patch_id=JOB, base_digest=DIGEST)),
        ("model_patch", STEP["payload"]),
        ("model_plan", dict(context="text")),
        ("model_audit", dict(context="text")),
        ("model_infer", dict(prompt="text")),
        ("repo_read", dict(commit_sha=SHA)),
        ("repo_branch_update", dict(branch="build", commit_sha=SHA, patch_id=JOB)),
        ("repo_create_pr", dict(branch="build", title="title", body="")),
    ],
)
def test_strict_operations(op, args):
    bot = op.startswith(("model_", "repo_"))
    direction = BOT if bot else BROKER
    field = "payload" if bot else "arguments"
    request = {**(STEP if bot else START), "operation": op, field: args}
    validate_request(request, direction)
    for bad in [
        dict(request, v=True),
        dict(request, extra=1),
        {**request, field: dict(args, extra=1)},
        {k: v for k, v in request.items() if k != "capability"},
    ]:
        with pytest.raises(Rejected):
            validate_request(bad, direction)
    with pytest.raises(Rejected):
        validate_request(request, BROKER if bot else BOT)


@pytest.mark.parametrize(
    "op", ["shell", "admin", "secret", "filesystem", "billing", "unknown", "repo_delete"]
)
def test_forbidden_operations(op):
    for request, direction in [(STEP, BOT), (START, BROKER)]:
        with pytest.raises(Rejected):
            validate_request(dict(request, operation=op), direction)


@pytest.mark.parametrize(
    "args", [dict(kind="run"), dict(prompt=""), dict(prompt="x" * 20001), dict(allow_cloud=1)]
)
def test_bad_arguments(args):
    with pytest.raises(Rejected):
        validate_request(dict(START, arguments={**ARGS, **args}), BROKER)


def test_response_and_turn():
    validate_response(OK)
    validate_response(dict(OK, status="error", result=None, error_code="denied"))
    for bad in [
        dict(v=True),
        dict(status="error"),
        dict(status="other"),
        dict(result=[]),
        dict(error_code="bad"),
        dict(extra=1),
        dict(status="error", result=None, error_code=1),
    ]:
        with pytest.raises(Rejected):
            validate_response({**OK, **bad})
    for turn in [True, 0, -1, 1.0]:
        with pytest.raises(Rejected):
            validate_request(dict(STEP, turn=turn), BOT)


def binding(p, n):
    return LaneBinding(
        f"kids-{p}",
        p,
        n,
        f"/run/{p}.sock",
        f"org-{n}",
        n,
        f"registry-{n}",
        frozenset({(n, f"org-{n}/game")}),
        frozenset({"build"}),
        DIGEST,
        SHA,
    )


FIRST, SECOND = binding(A, 1), binding(B, 2)


def registry(first=FIRST, second=SECOND, projects=None):
    return LaneRegistry(
        (first, second),
        projects
        if projects is not None
        else {PROJECT: (1, "org-1/game"), OTHER: (2, "org-2/game")},
        policy_digest=DIGEST,
        pinned_commit=SHA,
    )


@pytest.mark.parametrize(
    "change",
    [
        dict(uid=0),
        dict(uid=True),
        dict(uid=2),
        dict(socket_path=SECOND.socket_path.upper()),
        dict(installation_id=2),
        dict(github_org="ORG-2"),
        dict(registry_id=SECOND.registry_id),
        dict(allowed_repos=frozenset({(2, "org-1/game")})),
        dict(allowed_repos=frozenset({(1, "org-1/game"), (3, "ORG-1/GAME")})),
        dict(principal=""),
        dict(lane_id="kids-user-b"),
        dict(max_running=True),
        dict(max_running=2),
        dict(max_queued=11),
        dict(policy_digest="0" * 64),
        dict(pinned_commit="0" * 40),
        dict(roles=frozenset()),
    ],
)
def test_bad_binding(change):
    with pytest.raises(Denied):
        registry(replace(FIRST, **change), projects={})


@pytest.mark.parametrize(
    "name", ["Silex-Research", "silex-holdings", "SILEX-ops", "silex", "SilexGame"]
)
def test_repository_denial(name):
    for org, repo in [(name, "game"), ("org-1", name)]:
        with pytest.raises(Denied):
            registry(
                replace(FIRST, github_org=org, allowed_repos=frozenset({(1, f"{org}/{repo}")})),
                projects={},
            )
    with pytest.raises(Denied):
        registry(projects={PROJECT: (1, "org-1/other")})


def test_scheduler():
    store = InMemorySlotStore()
    a, b = LaneScheduler(registry(), store), LaneScheduler(registry(), store)
    for p in (A, B):
        a.enqueue(p, JOB)
        assert b.start(p) == JOB
        for i in range(10):
            a.enqueue(p, str(i))
        with pytest.raises(Denied):
            b.enqueue(p, "overflow")
        with pytest.raises(Denied):
            b.start(p)
    a.cancel(A, "0")
    a.finish(A, JOB)
    assert a.start(A) == "1"
    with pytest.raises(Denied):
        a.finish(B, "1")
    b.cancel(B, JOB)
    assert b.start(B) == "0"


def test_concurrent_queue():
    scheduler = LaneScheduler(registry(), InMemorySlotStore())

    def enqueue(i):
        try:
            scheduler.enqueue(A, str(i))
            return True
        except Denied:
            return False

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(enqueue, range(40))) == 10


def allow(_):
    return True


def dispatcher(direction=BOT, **hooks):
    checks = dict(role=allow, cloud=allow, usage=allow, authorize=allow, redeem=allow)
    return ProtocolDispatcher(
        direction,
        registry(),
        LaneIdempotency(InMemoryIdempotencyBackend(), lambda: 0),
        broker_uid=3,
        bot_uid=4,
        **{**checks, **hooks},
    )


def dispatch(d, request=STEP, **options):
    args = dict(principal=A, caller_uid=1, server_uid=4, execute=lambda _: dict(OK))
    return d.dispatch(encode_frame(request), **{**args, **options})


@pytest.mark.parametrize("name", ["role", "cloud", "usage", "authorize", "redeem"])
@pytest.mark.parametrize(
    "hook", [None, lambda _: False, lambda _: 1, Mock(side_effect=RuntimeError)]
)
def test_fail_closed(name, hook):
    execute = Mock()
    with pytest.raises(Denied):
        dispatch(dispatcher(**{name: hook}), execute=execute)
    execute.assert_not_called()


def test_dispatch():
    auth = Mock(side_effect=[True, True, False])
    redeem = Mock(return_value=True)
    execute = Mock(return_value=dict(OK))
    d = dispatcher(authorize=auth, redeem=redeem)
    assert dispatch(d, execute=execute) == dispatch(d, execute=execute) == OK
    with pytest.raises(Denied):
        dispatch(d, execute=execute)
    execute.assert_called_once()
    redeem.assert_called_once()
    admission = execute.call_args.args[0]
    assert admission.digest == payload_digest(STEP["payload"]) and admission.repo == (
        1,
        "org-1/game",
    )
    with pytest.raises(Denied):
        dispatch(dispatcher(), execute=lambda _: dict(OK, job_id=OTHER))
    with pytest.raises(Denied):
        dispatch(dispatcher(), dict(STEP, project_id=OTHER))
    for uid in [True, 0, -1, 1.0]:
        with pytest.raises(Denied):
            verify_peer_uid(uid, uid)
    for override in [
        dict(caller_uid=True),
        dict(caller_uid=2),
        dict(server_uid=3),
        dict(principal=B),
    ]:
        with pytest.raises(Denied):
            dispatch(dispatcher(), **override)


def test_broker_replay():
    d = dispatcher(BROKER)
    peers = dict(caller_uid=3, server_uid=1)
    assert dispatch(d, START, **peers) == OK
    assert dispatch(d, dict(START, request_id=OTHER), **peers)["request_id"] == OTHER
    with pytest.raises(Rejected) as error:
        dispatch(d, dict(START, job_id=OTHER), **peers)
    assert error.value.code == "idempotency_conflict"


def test_restart_expiry_capacity():
    now = 0
    backend = InMemoryIdempotencyBackend()
    cache = LaneIdempotency(backend, lambda: now, 1)
    args = (A, "start_task", "fixture1")
    execute = Mock(side_effect=[{"a": [1]}, {"b": []}, {"c": []}])
    with pytest.raises(RuntimeError):
        cache.run(*args, ARGS, Mock(side_effect=RuntimeError))
    cache.run(*args, ARGS, execute)["a"].append(2)
    now = 86399
    cache = LaneIdempotency(InMemoryIdempotencyBackend(backend.snapshot()), lambda: now, 1)
    cache.run(*args, dict(reversed(list(ARGS.items()))), execute)["a"].clear()
    assert cache.run(*args, ARGS, execute) == {"a": [1]}
    with pytest.raises(Rejected) as error:
        cache.run(A, "cancel_task", "fixture1", ARGS, execute)
    assert error.value.code == "idempotency_capacity"
    assert cache.run(B, *args[1:], ARGS, execute) == {"b": []}
    now = 86400
    assert cache.run(*args, {}, execute) == {"c": []}


def test_atomic_replay():
    store = InMemoryIdempotencyBackend()
    execute = Mock(return_value={})

    def run(_):
        return LaneIdempotency(store, lambda: 0).run(A, "start_task", "fixture1", ARGS, execute)

    with ThreadPoolExecutor(8) as pool:
        assert list(pool.map(run, range(30))) == [{}] * 30
    execute.assert_called_once()


def digest(data):
    return sha256(data).hexdigest()


FULL = b"a" * 65536
TAIL = b"b"


def manifest(parts=(FULL, TAIL)):
    data = b"".join(parts)
    return dict(
        v=1,
        manifest_id=REQUEST,
        principal=A,
        project_id=PROJECT,
        job_id=JOB,
        repo_id=1,
        commit_sha=SHA,
        total_bytes=len(data),
        chunk_size=65536,
        chunk_count=len(parts),
        chunks=[dict(seq=i, size=len(part), sha256=digest(part)) for i, part in enumerate(parts)],
        final_sha256=digest(data),
    )


def receiver(data=None, authorize=allow, store=None):
    return RepoTransferReceiver(
        data or manifest(),
        store or InMemoryTransferStore(),
        max_total_bytes=65537,
        authorize=authorize,
    )


@pytest.mark.parametrize("parts", [(FULL, TAIL), (FULL,), (TAIL,)])
def test_transfer(parts):
    assert CHUNK_SIZE == 65536
    r = receiver(manifest(parts), lambda m: m.principal == A and m.repo_id == 1)
    for i, part in enumerate(parts):
        r.accept(i, part, digest(part))
    assert r.read() == b"".join(parts)
    with pytest.raises(Denied):
        r.accept(0, FULL, digest(FULL))
    with pytest.raises(Denied):
        r.read()


@pytest.mark.parametrize(
    "change",
    [
        dict(v=True),
        dict(extra=1),
        dict(principal=""),
        dict(repo_id=True),
        dict(total_bytes=0),
        dict(total_bytes=65538),
        dict(chunk_size=65535),
        dict(chunk_count=1),
        dict(commit_sha=SHA.upper()),
        dict(final_sha256="x" * 64),
        dict(chunks=[]),
    ],
)
def test_bad_manifest(change):
    with pytest.raises(Denied):
        receiver({**manifest(), **change})


@pytest.mark.parametrize(
    "change", [dict(seq=True), dict(seq=0), dict(size=2), dict(sha256=""), dict(extra=0)]
)
def test_bad_metadata(change):
    m = manifest()
    m["chunks"][1].update(change)
    with pytest.raises(Denied):
        receiver(m)


def test_authorization_and_corruption():
    for check in (None, lambda _: 1, lambda _: False):
        with pytest.raises(Denied):
            receiver(authorize=check)
    store = InMemoryTransferStore()
    r = receiver(manifest((FULL,)), store=store)
    r.accept(0, FULL, digest(FULL))
    store.append(TAIL)
    with pytest.raises(Denied):
        r.read()


@pytest.mark.parametrize(
    "failure", ["early", "duplicate", "order", "size", "overrun", "type", "digest", "data", "final"]
)
def test_poison(failure):
    m = manifest()
    if failure == "final":
        m["final_sha256"] = "0" * 64
    r = receiver(m)
    if failure not in ("order", "size"):
        r.accept(0, FULL, digest(FULL))
    with pytest.raises(Denied):
        if failure == "early":
            r.read()
        else:
            seq, part, checksum = {
                "duplicate": (0, FULL, digest(FULL)),
                "order": (1, TAIL, digest(TAIL)),
                "size": (0, FULL + TAIL, digest(FULL)),
                "overrun": (1, b"bb", digest(TAIL)),
                "type": (True, TAIL, digest(TAIL)),
                "digest": (1, TAIL, digest(FULL)),
                "data": (1, b"c", digest(TAIL)),
                "final": (1, TAIL, digest(TAIL)),
            }[failure]
            r.accept(seq, part, checksum)
    seq, part = (0, FULL) if failure in ("order", "size") else (1, TAIL)
    with pytest.raises(Denied):
        r.accept(seq, part, digest(part))
    with pytest.raises(Denied):
        r.read()


VALIDATOR = PatchValidator(
    {"game": DIGEST, "old": DIGEST}, symlinks=frozenset({"link"}), protected=frozenset({"private"})
)
DIFF = b"--- a/game\n+++ b/game\n@@ -1 +1 @@\n-old\n+new\n"


def test_valid_patches():
    VALIDATOR.validate(
        PatchSet(
            (
                FileChange("game", "modify", DIGEST, b"text"),
                FileChange("old", "delete", DIGEST),
                FileChange("src/new", "create"),
            )
        )
    )
    VALIDATOR.validate_unified_diff(
        b"diff --git a/game b/game\nindex a00..b00 100644\n" + DIFF, {"game": DIGEST}
    )
    VALIDATOR.validate_unified_diff(
        b"--- /dev/null\n+++ b/src/new\n@@ -0,0 +1 @@\n+text\n"
        b"--- a/old\n+++ /dev/null\n@@ -1 +0,0 @@\n-old\n",
        {"old": DIGEST},
    )


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/a",
        "../a",
        "a/..",
        "a/./b",
        "a//b",
        "a/",
        "a\\b",
        "C:abc",
        "D:/x",
        "a\0",
        "a\x1f",
        "a\tb",
        ".GIT",
        ".git/config",
        ".GitHub/workflows/a",
        ".gitmodules",
        ".gitattributes",
        ".ENV.local",
        "org/Policy/a",
        "ORG/standards/PROJECT-registry.MD",
        "TOOLS/lane-runner/a",
        "tools/a",
        "src/x.PEM",
        "src/x.key",
        "ID_RSA.pub",
        "src/id_ed25519.old",
        "Private/a",
        "LINK/child",
        "link",
        "GAME",
    ],
)
def test_unsafe_paths(path):
    with pytest.raises(Denied):
        VALIDATOR.validate(PatchSet((FileChange(path, "create"),)))
    with pytest.raises(Denied):
        VALIDATOR.validate_unified_diff(
            f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1 @@\n+x\n".encode(), {}
        )


@pytest.mark.parametrize(
    "change",
    [
        FileChange("game", "create"),
        FileChange("game", "delete"),
        FileChange("game", "modify", "0" * 64),
        FileChange("game", "modify", DIGEST[:-1]),
        FileChange("new", "create", mode="120000"),
        FileChange("new", "create", symlink=True),
        FileChange("new", "create", content=b"\xff"),
        FileChange("new", "create", content=b"\0"),
    ],
)
def test_unsafe_changes(change):
    with pytest.raises(Denied):
        VALIDATOR.validate(PatchSet((change,)))


@pytest.mark.parametrize(
    "data",
    [
        b"",
        DIFF[:-6],
        DIFF.replace(b"b/game", b"b/other"),
        b"diff --git a/game b/game\nnew file mode 120000\n" + DIFF,
        b"diff --git a/game b/game\nindex abc..def 120000\n" + DIFF,
        DIFF + b"--- a/.git/config\n+++ b/.git/config\n@@ -1 +1 @@\n-a\n+b\n",
        *[
            DIFF.replace(b"new", bad)
            for bad in (
                b"GIT binary patch",
                b"Binary files a and b differ",
                b"\0",
                b"\xff",
                b"\x01",
            )
        ],
    ],
)
def test_bad_diff(data):
    with pytest.raises(Denied):
        VALIDATOR.validate_unified_diff(data, {"game": DIGEST})


def test_diff_preimage():
    for base in [{}, {"game": "0" * 64}]:
        with pytest.raises(Denied):
            VALIDATOR.validate_unified_diff(DIFF, base)


def test_same_uid_still_requires_authorization():
    check = Mock(return_value=False)
    d = ProtocolDispatcher(
        BROKER,
        registry(),
        LaneIdempotency(InMemoryIdempotencyBackend(), lambda: 0),
        broker_uid=1,
        bot_uid=4,
        role=allow,
        cloud=allow,
        usage=allow,
        authorize=check,
    )
    with pytest.raises(Denied):
        dispatch(d, START, caller_uid=1, server_uid=1)
    check.assert_called_once()


def test_store_failure_is_permanent():
    store = Mock()
    store.append.side_effect = OSError
    r = receiver(manifest((TAIL,)), store=store)
    with pytest.raises(OSError):
        r.accept(0, TAIL, digest(TAIL))
    with pytest.raises(Denied):
        r.accept(0, TAIL, digest(TAIL))
    with pytest.raises(Denied):
        r.read()
    store.read.assert_not_called()


def test_bot_changed_turn_conflicts():
    d = dispatcher()
    dispatch(d)
    with pytest.raises(Rejected) as error:
        dispatch(d, dict(STEP, turn=2))
    assert error.value.code == "idempotency_conflict"

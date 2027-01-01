"""WO-2 contracts, exercised through raw requests without any transport."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import sleep
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import contracts, protocol
from dontpanic_orchestrate.muse_broker.dispatcher import Dispatcher
from dontpanic_orchestrate.muse_broker.idempotency import IdempotencyStore

A, B = "user-a", "user-b"
RID = "a0" * 16
MISSING = "0" * 32
KEY = "Test_0-1"
WRITE = {"ask", "new_project", "start_task", "cancel_task", "ship", "share", "export_thread"}
READ = {
    "ask",
    "list_projects",
    "list_threads",
    "open_thread",
    "task_status",
    "task_result",
    "my_usage",
}
TOOLS = READ | WRITE
PROJECT = dict(name="Game", kind="web_game", idempotency_key=KEY)
QUESTION = dict(prompt="Question", idempotency_key=KEY)
TASK = dict(prompt="Puzzle", kind="build", idempotency_key=KEY)
FIELDS = {"ok", "status", "v", "request_id", "job_id", "tool", "result", "error"}


def raw(name, args, rid=RID):
    return json.dumps(dict(tool=name, arguments=args, request_id=rid))


def error(reply, code):
    assert set(reply) == FIELDS and reply["v"] == 1
    assert reply["ok"] is False and reply["result"] is None and reply["status"] == "error"
    assert reply["error"] == dict(code=code, message=contracts.MESSAGES[code])


def call(d, name, /, user=A, **args):
    reply = d.dispatch(raw(name, args), principal=user)
    assert set(reply) == FIELDS and reply["v"] == 1 and reply["request_id"] == RID
    assert reply["tool"] == name and reply["ok"] is True and reply["status"] == "ok"
    result = reply["result"]
    assert reply["error"] is None and reply["job_id"] == args.get("job_id", result.get("job_id"))
    contracts.validate_result(name, result)
    return result


@pytest.fixture
def setup_task():
    d = Dispatcher()
    pid = call(d, "new_project", **PROJECT)["project_id"]
    jid = call(d, "start_task", project_id=pid, **TASK)["job_id"]
    tid = call(d, "list_threads")["threads"][0]["thread_id"]
    return d, pid, jid, tid


def test_inventory():
    tools = contracts.list_tools()
    assert len(tools) == 13 and {t["name"] for t in tools} == TOOLS
    for t in tools:
        name = t["name"]
        assert t["description"]
        assert t["annotations"] == dict(readOnlyHint=name in READ, destructiveHint=name == "ship")
        schema = t["inputSchema"]
        assert "oneOf" not in schema
        assert ("idempotency_key" in schema["required"]) == (name in WRITE)
        assert schema["additionalProperties"] is t["outputSchema"]["additionalProperties"] is False
        assert set(schema["properties"]).isdisjoint(
            {"path", "url", "command", "model", "repo", "api_key", "principal", "user", "token"}
        )
        required = {
            k: prop.get("enum", ["x"])[0]
            for k, prop in schema["properties"].items()
            if k in schema["required"]
        }
        for k in required:
            if k.endswith("_id"):
                required[k] = RID
        if name in WRITE:
            required["idempotency_key"] = KEY
        if name == "ship":
            required["pr_number"] = 1
        contracts.validate_arguments(name, required)
        for field in schema["required"]:
            args = required.copy()
            del args[field]
            error(Dispatcher().dispatch(raw(name, args), principal=A), "invalid_arguments")
        error(Dispatcher().dispatch(raw(name, {"path": "private"}), principal=A), "unknown_field")
    tools[0]["inputSchema"]["properties"].clear()
    assert call(Dispatcher(), "ask", **QUESTION)["answer"]
    status, probe = protocol.dispatch(dict(jsonrpc="2.0", id=1, method="tools/list"))
    assert status == 200 and sorted(t["name"] for t in probe["result"]["tools"]) == ["echo", "ping"]


def test_all_tools(setup_task):
    d, pid, jid, tid = setup_task
    assert call(d, "ask", project_id=pid, **QUESTION)["tokens"] == 1
    assert call(d, "list_projects")["projects"][0]["name"] == "Game"
    for ref in ("1", "Puzzle"):
        assert call(d, "open_thread", ref=ref, project_id=pid)["thread_id"] == tid
    export = call(d, "export_thread", thread_id=tid, idempotency_key=KEY)
    assert len(export["files"]) == 2
    export["files"].clear()
    assert len(call(d, "export_thread", thread_id=tid, idempotency_key=KEY)["files"]) == 2
    assert (
        len(
            call(
                d,
                "export_thread",
                thread_id=tid,
                idempotency_key=KEY + "x",
                include_transcript=False,
            )["files"]
        )
        == 1
    )
    for status in ("queued", "running", "paused", "done"):
        if status != "queued":
            d.backend.advance_job(A, jid, status)
        assert call(d, "task_status", job_id=jid)["status"] == status
    assert call(d, "list_threads", project_id=pid, status="done")["threads"][0]["thread_id"] == tid
    assert call(d, "task_result", job_id=jid)["tests"]["failed"] == 0
    assert call(d, "ship", project_id=pid, pr_number=1, idempotency_key=KEY)["merged"]
    share = dict(project_id=pid, thread_id=tid, what="thread")
    assert call(d, "share", **share, idempotency_key=KEY)["shared"]
    assert call(d, "share", **share, revoke=True, idempotency_key=KEY + "x")["visible_to"] == []
    continued = call(
        d, "start_task", thread_id=tid, project_id=pid, **(TASK | dict(idempotency_key=KEY + "x"))
    )
    assert len(call(d, "list_threads")["threads"]) == 1
    assert (
        call(d, "cancel_task", job_id=continued["job_id"], idempotency_key=KEY)["status"]
        == "cancelled"
    )
    assert call(d, "my_usage")["cloud_tokens_used"] == 1
    assert call(d, "my_usage", B)["cloud_tokens_used"] == 0


@pytest.mark.parametrize("gate", ["tests_passed", "audit_passed", "head_current"])
def test_ship_requires_current_gates(setup_task, gate):
    d, pid, jid, _ = setup_task
    error(d.dispatch(raw("task_result", dict(job_id=jid)), principal=A), "not_ready")
    d.backend.advance_job(A, jid, "done", **{gate: False})
    assert not call(d, "ship", project_id=pid, pr_number=1, idempotency_key=KEY)["merged"]


def test_local_job_can_ship():
    d = Dispatcher()
    pid = call(d, "new_project", **PROJECT)["project_id"]
    jid = call(d, "start_task", project_id=pid, allow_cloud=False, **TASK)["job_id"]
    d.backend.advance_job(A, jid, "done")
    assert call(d, "task_result", job_id=jid)["audit_verdict"] == "pass"
    assert call(d, "ship", project_id=pid, pr_number=1, idempotency_key=KEY)["merged"]
    assert call(d, "my_usage")["cloud_tokens_used"] == 0


def test_isolation(setup_task):
    d, pid, jid, tid = setup_task
    assert call(d, "list_projects", B) == {"projects": []}
    assert call(d, "list_threads", B) == {"threads": []}
    own = call(d, "new_project", B, **PROJECT)["project_id"]
    assert own != pid
    for name, field, value, args in [
        ("ask", "project_id", pid, QUESTION),
        ("start_task", "project_id", pid, TASK),
        ("start_task", "thread_id", tid, TASK | dict(project_id=own)),
        ("list_threads", "project_id", pid, {}),
        ("open_thread", "project_id", pid, dict(ref="1")),
        ("share", "thread_id", tid, dict(project_id=own, what="thread", idempotency_key=KEY)),
        ("share", "project_id", pid, dict(what="project", idempotency_key=KEY)),
        ("ship", "project_id", pid, dict(pr_number=1, idempotency_key=KEY)),
        ("export_thread", "thread_id", tid, dict(idempotency_key=KEY)),
        ("task_status", "job_id", jid, {}),
        ("task_result", "job_id", jid, {}),
        ("cancel_task", "job_id", jid, dict(idempotency_key=KEY)),
    ]:
        replies = [d.dispatch(raw(name, args | {field: v}), principal=B) for v in (value, MISSING)]
        for reply in replies:
            error(reply, "not_found")
        assert replies[0]["error"] == replies[1]["error"]
    assert call(d, "task_status", job_id=jid)["status"] == "queued"


def test_project_binding(setup_task):
    d, pid, _, tid = setup_task
    other = call(d, "new_project", **(PROJECT | dict(idempotency_key=KEY + "x")))["project_id"]
    args = TASK | dict(project_id=other, idempotency_key=KEY + "x")
    error(d.dispatch(raw("start_task", args | dict(thread_id=tid)), principal=A), "not_found")
    call(d, "start_task", **args)
    error(d.dispatch(raw("open_thread", dict(ref="Puzzle")), principal=A), "ambiguous_thread")
    assert call(d, "open_thread", project_id=pid, ref="Puzzle")["thread_id"] == tid


@pytest.mark.parametrize(
    "name", "ping echo fetch url http browse shell exec read_file private".split()
)
def test_unknown_before_args(name):
    reply = Dispatcher().dispatch(raw(name, ["private"]), principal=A)
    error(reply, "unknown_tool")
    assert reply["tool"] is None and "private" not in json.dumps(reply)


@pytest.mark.parametrize(
    "raw_data",
    [
        "{",
        "null",
        "[]",
        "true",
        "1",
        '""',
        "{}",
        "{}{}",
        b"\xff",
        "[" * 2000 + "]" * 2000,
        "NaN",
        "Infinity",
        "-Infinity",
        '{"a":NaN}',
        None,
        {},
        raw([], {}),
        raw("ask", {}, "private"),
        json.dumps(dict(tool="ask", request_id=RID)),
        json.dumps(dict(arguments={}, request_id=RID)),
        json.dumps(dict(tool="ask", arguments={})),
    ],
)
def test_bad_request(raw_data):
    error(Dispatcher().dispatch(raw_data, principal=A), "invalid_request")


@pytest.mark.parametrize(
    "body", ['{"a":1,"a":2}', r'{"arguments":{"a":0,"\u0061":1}}', '{"a":[{"x":{"b":1,"b":1}}]}']
)
def test_duplicates(body):
    error(Dispatcher().dispatch(body, principal=A), "duplicate_key")


@pytest.mark.parametrize("principal", [None, [], True, "", "private", "user-a "])
def test_principal(principal):
    error(Dispatcher().dispatch(raw("list_projects", {}), principal=principal), "invalid_principal")


def test_fields_and_inert_text():
    d = Dispatcher()
    data = json.loads(raw("ask", QUESTION))
    error(d.dispatch(json.dumps(data | dict(principal=B)), principal=A), "unknown_field")
    for key in ("url", "model", "command", "repo", "api_key", "principal"):
        error(d.dispatch(raw("ask", QUESTION | {key: "private"}), principal=A), "unknown_field")
    result = call(d, "ask", prompt="../private $(private) file:///private", idempotency_key=KEY)
    assert "private" not in json.dumps(result)


@pytest.mark.parametrize("binary", [True, False])
def test_bytes(binary):
    data = raw("ask", QUESTION).replace("Question", "☃").encode().ljust(128 * 1024)
    body = data if binary else data.decode()
    d = Dispatcher()
    assert d.dispatch(body, principal=A)["ok"]
    error(d.dispatch(body + (b" " if binary else " "), principal=A), "payload_too_large")


@pytest.mark.parametrize(
    "bad", ["a" * 31, "a" * 33, "A" * 32, "g" * 32, "0" * 31 + "\n", True, {}, None, 123]
)
def test_ids(bad):
    d = Dispatcher()
    error(d.dispatch(raw("ask", QUESTION, bad), principal=A), "invalid_request")
    for name, args in [
        ("ask", QUESTION | dict(project_id=bad)),
        ("task_status", dict(job_id=bad)),
        ("export_thread", dict(thread_id=bad, idempotency_key=KEY)),
    ]:
        error(d.dispatch(raw(name, args), principal=A), "invalid_arguments")


@pytest.mark.parametrize(
    "bad", ["a" * 7, "a" * 65, KEY + "\n", KEY + ".", KEY + "/", KEY + "é", 1, False, None]
)
def test_keys(bad):
    error(
        Dispatcher().dispatch(raw("ask", QUESTION | dict(idempotency_key=bad)), principal=A),
        "invalid_arguments",
    )


@pytest.mark.parametrize(
    "name,args,field,low,high",
    [
        ("ask", QUESTION, "prompt", 1, 8000),
        ("ask", QUESTION, "idempotency_key", 8, 64),
        ("start_task", TASK | dict(project_id=RID), "prompt", 1, 20000),
        ("new_project", PROJECT, "name", 1, 60),
        ("new_project", PROJECT, "description", 0, 2000),
        ("open_thread", {}, "ref", 1, 80),
        ("task_result", dict(job_id=RID), "cursor", 1, 128),
    ],
)
def test_lengths(name, args, field, low, high):
    char = "x" if field in ("idempotency_key", "cursor") else "☃"
    for size in (low, high):
        contracts.validate_arguments(name, args | {field: char * size})
    for value in [None, True, [], char * (high + 1)] + ([""] if low else []):
        error(
            Dispatcher().dispatch(raw(name, args | {field: value}), principal=A),
            "invalid_arguments",
        )


@pytest.mark.parametrize("bad", [True, False, 1.0, 0, -1, 2**31, "1", None])
def test_numbers(bad):
    args = dict(project_id=RID, idempotency_key=KEY)
    for number in (1, 2**31 - 1):
        contracts.validate_arguments("ship", args | dict(pr_number=number))
    error(
        Dispatcher().dispatch(raw("ship", args | dict(pr_number=bad)), principal=A),
        "invalid_arguments",
    )


@pytest.mark.parametrize(
    "name,args",
    [
        ("ask", None),
        ("ask", []),
        ("ask", QUESTION | dict(prompt="\ud800")),
        ("new_project", PROJECT | dict(kind="unknown")),
        ("start_task", TASK | dict(project_id=RID, allow_cloud=1)),
        ("start_task", TASK | dict(project_id=RID, kind="other")),
        ("list_threads", dict(status="queued")),
        ("export_thread", dict(thread_id=RID, idempotency_key=KEY, include_transcript=0)),
        ("share", dict(project_id=RID, what="project", revoke="false", idempotency_key=KEY)),
        ("task_result", dict(job_id=RID, cursor="../private")),
    ],
)
def test_bad_args(name, args):
    error(Dispatcher().dispatch(raw(name, args), principal=A), "invalid_arguments")


@pytest.mark.parametrize("sign", [1, -1])
def test_integer_digit_limit(sign):
    d = Dispatcher()
    for digits, code in [(20, "invalid_arguments"), (21, "invalid_request")]:
        args = dict(project_id=RID, pr_number=sign * (10**digits - 1), idempotency_key=KEY)
        error(d.dispatch(raw("ship", args), principal=A), code)


def test_replay_conflict_validation_and_scope():
    d = Dispatcher()
    error(d.dispatch(raw("ask", QUESTION | dict(prompt="")), principal=A), "invalid_arguments")
    original = d.dispatch(raw("ask", QUESTION), principal=A)
    assert original["ok"]
    retry = raw("ask", dict(reversed(list(QUESTION.items()))), MISSING)
    assert d.dispatch(retry, principal=A) == original | dict(request_id=MISSING)
    changed = raw("ask", QUESTION | dict(prompt="private"))
    error(d.dispatch(changed, principal=A), "idempotency_conflict")
    assert d.dispatch(retry, principal=A) == original | dict(request_id=MISSING)
    assert call(d, "my_usage")["local_gpu_minutes_used"] == 1
    assert d.dispatch(changed, principal=B)["ok"]
    assert call(d, "new_project", **PROJECT)["project_id"]


def test_default_replay(setup_task):
    d, pid, jid, _ = setup_task
    assert call(d, "start_task", project_id=pid, allow_cloud=True, **TASK)["job_id"] == jid
    assert len(call(d, "list_threads")["threads"]) == 1


def test_expiration_at_capacity():
    now = 0
    d = Dispatcher(store=IdempotencyStore(max_entries=1, clock=lambda: now))
    first = call(d, "ask", **QUESTION)
    now = 86399
    assert call(d, "ask", **QUESTION) == first
    now = 86400
    second = call(d, "ask", **QUESTION)
    assert second != first
    assert call(d, "ask", **QUESTION) == second


def test_cross_principal_flood():
    d = Dispatcher(store=IdempotencyStore(max_entries=4))
    project = call(d, "new_project", **PROJECT)
    for i in range(32):
        reply = d.dispatch(raw("ask", QUESTION | dict(idempotency_key=f"{KEY}{i}")), principal=B)
        if i < 4:
            assert reply["ok"]
        else:
            error(reply, "idempotency_capacity")
    assert call(d, "new_project", **PROJECT) == project
    assert len(call(d, "list_projects")["projects"]) == 1
    assert call(d, "my_usage", B)["local_gpu_minutes_used"] == 4


def test_capacity_rejection_leaves_key_unused():
    now = 0
    d = Dispatcher(store=IdempotencyStore(max_entries=1, clock=lambda: now))
    first = call(d, "ask", **QUESTION)
    now = 86399
    rejected = d.dispatch(raw("new_project", PROJECT | dict(name="private")), principal=A)
    error(rejected, "idempotency_capacity")
    assert "private" not in json.dumps(rejected)
    assert call(d, "list_projects")["projects"] == []
    assert call(d, "ask", **QUESTION) == first
    error(
        d.dispatch(raw("ask", QUESTION | dict(prompt="changed")), principal=A),
        "idempotency_conflict",
    )
    now = 86400
    assert call(d, "new_project", **PROJECT)["project_id"]


def run_concurrently(workers, work):
    start = Barrier(workers)

    def submit(i):
        start.wait(timeout=5)
        work(i)

    interval = sys.getswitchinterval()
    try:
        sys.setswitchinterval(0.00001)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(submit, range(workers)))
    finally:
        sys.setswitchinterval(interval)


def start_job(d, pid, i):
    args = TASK | dict(project_id=pid, idempotency_key=f"{KEY}{i}")
    return call(d, "start_task", **args)["job_id"]


def test_concurrent_reads_and_starts(setup_task):
    d, pid, jid, tid = setup_task

    def work(i):
        for j in range(100):
            if i < 5:
                start_job(d, pid, i * 100 + j)
            elif j % 25 == 0:
                threads = call(d, "list_threads", project_id=pid)["threads"]
                assert all("status" in thread for thread in threads)
            elif j % 5 == 1:
                call(d, "list_projects")
            elif j % 5 == 2:
                call(d, "task_status", job_id=jid)
            elif j % 5 == 3:
                call(d, "my_usage")
            else:
                thread = call(d, "open_thread", project_id=pid, ref="1")
                assert thread["dashboard_url"] == f"/threads/{tid}"

    run_concurrently(17, work)
    assert len(call(d, "list_threads")["threads"]) == 501


def test_concurrent_completions():
    d = Dispatcher()
    pid = call(d, "new_project", **PROJECT)["project_id"]
    jobs = [start_job(d, pid, i) for i in range(500)]

    def complete(i):
        for jid in jobs[i::20]:
            d.backend.advance_job(A, jid, "done")

    run_concurrently(20, complete)
    assert call(d, "list_projects")["projects"][0]["open_prs"] == len(jobs)
    urls = {call(d, "task_result", job_id=jid)["pr_url"] for jid in jobs}
    assert urls == {f"/projects/{pid}/pull/{n}" for n in range(1, len(jobs) + 1)}


def test_backend_listing_snapshots(setup_task):
    d, _, _, _ = setup_task
    d.backend.call(A, "list_threads", {})["threads"][0]["status"] = "done"
    d.backend.call(A, "list_projects", {})["projects"][0]["open_prs"] = 1
    assert call(d, "list_threads")["threads"][0]["status"] == "active"
    assert call(d, "list_projects")["projects"][0]["open_prs"] == 0


def test_concurrent_retries_execute_once():
    d = Dispatcher()
    start = Barrier(8)
    original = d.backend.call

    def slow_call(*args):
        sleep(0.02)
        return original(*args)

    d.backend.call = Mock(side_effect=slow_call)

    def submit(i):
        rid = f"{i:032x}"
        start.wait(timeout=5)
        reply = d.dispatch(raw("new_project", PROJECT, rid), principal=A)
        assert reply["ok"] and reply["request_id"] == rid
        return reply["result"]["project_id"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert len(set(pool.map(submit, range(8)))) == 1
    d.backend.call.assert_called_once()


@pytest.mark.parametrize(
    "name,args,result",
    [
        ("ask", QUESTION, dict(answer="private", model="x", tokens=True, trace_id=RID)),
        ("ask", QUESTION, dict(answer="x" * 131072, model="x", tokens=1, trace_id=RID)),
        ("list_projects", {}, dict(projects=[{"private": 1}])),
        ("task_status", dict(job_id=RID), dict(status="private", step="x", tokens_so_far=1)),
        ("my_usage", {}, None),
    ],
)
def test_malformed_backend(name, args, result):
    backend = Mock()
    backend.call.return_value = result
    reply = Dispatcher(backend).dispatch(raw(name, args), principal=A)
    error(reply, "invalid_result")
    assert "private" not in json.dumps(reply)


def test_result_bounds_and_nested_fields(setup_task):
    d, _, jid, _ = setup_task
    d.backend.advance_job(A, jid, "done")
    for name, args, field, limit in [
        ("open_thread", dict(ref="1"), "brief", 3000),
        ("task_result", dict(job_id=jid), "summary", 4000),
    ]:
        result = call(d, name, **args)
        contracts.validate_result(name, result | {field: "x" * limit})
        with pytest.raises(contracts.Rejected):
            contracts.validate_result(name, result | {field: "x" * (limit + 1)})
    result["tests"]["extra"] = True
    with pytest.raises(contracts.Rejected):
        contracts.validate_result("task_result", result)


@pytest.mark.parametrize("answer", [None, "x" * contracts.MAX_BYTES])
def test_invalid_result_replays_after_mutation(answer):
    d = Dispatcher()
    original = d.backend.call

    def malformed(*args):
        return original(*args) | dict(answer=answer)

    d.backend.call = Mock(side_effect=malformed)
    first = d.dispatch(raw("ask", QUESTION), principal=A)
    error(first, "invalid_result")
    retry = d.dispatch(raw("ask", QUESTION, MISSING), principal=A)
    assert retry == first | dict(request_id=MISSING)
    error(
        d.dispatch(raw("ask", QUESTION | dict(prompt="changed")), principal=A),
        "idempotency_conflict",
    )
    d.backend.call.assert_called_once()


def test_backend_error_does_not_leak_or_consume():
    backend = Mock()
    backend.call.side_effect = [
        RuntimeError("private"),
        dict(answer="x", model="x", tokens=0, trace_id=RID),
    ]
    d = Dispatcher(backend)
    reply = d.dispatch(raw("ask", QUESTION), principal=A)
    error(reply, "internal_error")
    assert "private" not in json.dumps(reply)
    assert call(d, "ask", **QUESTION)["tokens"] == 0


@pytest.mark.parametrize(
    "what,selector",
    [
        ("project", {}),
        ("pr", {"pr_number": 1}),
        ("preview", {"pr_number": 1}),
        ("thread", {"thread_id": RID}),
    ],
)
def test_share_selectors(what, selector):
    args = dict(what=what, project_id=RID, idempotency_key=KEY)
    contracts.validate_arguments("share", args | selector)
    for invalid in ({}, {"pr_number": 1}, {"thread_id": RID}, {"pr_number": 1, "thread_id": RID}):
        if invalid != selector:
            error(
                Dispatcher().dispatch(raw("share", args | invalid), principal=A),
                "invalid_arguments",
            )


def test_replay_every_write(setup_task):
    d, pid, jid, tid = setup_task
    d.backend.advance_job(A, jid, "done")
    queued = call(d, "start_task", project_id=pid, **(TASK | dict(idempotency_key=KEY + "x")))
    for name, args in [
        ("ask", QUESTION),
        ("new_project", PROJECT),
        ("start_task", TASK | dict(project_id=pid)),
        ("export_thread", dict(thread_id=tid)),
        ("cancel_task", dict(job_id=queued["job_id"])),
        ("ship", dict(project_id=pid, pr_number=1)),
        ("share", dict(project_id=pid, what="pr", pr_number=1)),
    ]:
        message = raw(name, args | dict(idempotency_key=KEY))
        original = d.dispatch(message, principal=A)
        assert original["ok"]
        backend = d.backend
        d.backend = Mock()
        assert d.dispatch(message, principal=A) == original
        d.backend.call.assert_not_called()
        d.backend = backend


def start_sibling(d, pid, tid):
    return call(
        d, "start_task", project_id=pid, thread_id=tid, **(TASK | dict(idempotency_key=KEY + "x"))
    )["job_id"]


@pytest.mark.parametrize("sibling_status", ("queued", "running", "paused"))
def test_thread_stays_active_while_another_job_is_pending(setup_task, sibling_status):
    d, pid, jid, tid = setup_task
    second = start_sibling(d, pid, tid)
    if sibling_status != "queued":
        d.backend.advance_job(A, second, sibling_status)
    d.backend.advance_job(A, jid, "done")
    assert call(d, "task_status", job_id=second)["status"] == sibling_status
    assert call(d, "list_threads", status="done")["threads"] == []
    assert call(d, "list_threads")["threads"][0]["status"] == "active"
    d.backend.advance_job(A, second, "done")
    assert call(d, "list_threads", status="done")["threads"][0]["thread_id"] == tid


@pytest.mark.parametrize("termination", ("failed", "cancelled", "cancel_task"))
@pytest.mark.parametrize("completed_sibling", (True, False))
def test_thread_status_after_failure_or_cancellation(setup_task, termination, completed_sibling):
    d, pid, jid, tid = setup_task
    if completed_sibling:
        second = start_sibling(d, pid, tid)
        d.backend.advance_job(A, jid, "done")
        jid = second

    if termination == "cancel_task":
        assert call(d, "cancel_task", job_id=jid, idempotency_key=KEY)["status"] == "cancelled"
    else:
        d.backend.advance_job(A, jid, termination)

    done = call(d, "list_threads", status="done")["threads"]
    if completed_sibling:
        assert done[0]["thread_id"] == tid
    else:
        assert done == []
        assert call(d, "list_threads")["threads"][0]["status"] == "active"


BASE, FILE, OTHER_FILE = "ab" * 32, "1" * 32, "2" * 32
FINDING = dict(severity="high", title="Bug", detail="It fails.", file=FILE, line=3)
MODEL_RESULTS = {
    "model_infer": dict(finish="stop", tokens=5, answer="An answer.\n\tDone é 🎮"),
    "model_plan": dict(finish="stop", tokens=5, summary="Plan", steps=["One", "Two"]),
    "model_patch": dict(
        finish="stop",
        tokens=5,
        base_digest=BASE,
        replacements=[dict(file=FILE, text="a = 1\r\n"), dict(file=OTHER_FILE, text="")],
    ),
    "model_audit": dict(
        finish="stop", tokens=5, standing="advisory", summary="Fine", findings=[FINDING]
    ),
}
PAYLOAD = dict(base_digest=BASE, context="Context")


def model_result(operation, value, payload=PAYLOAD):
    raw = value if type(value) is not dict else json.dumps(value).encode()
    return contracts.parse_model_result(operation, raw, payload)


def bad_model_result(operation, value, payload=PAYLOAD):
    with pytest.raises(contracts.Rejected) as caught:
        model_result(operation, value, payload)
    assert caught.value.code == "invalid_result" and caught.value.__context__ is None


@pytest.mark.parametrize("operation", MODEL_RESULTS)
def test_model_results_are_typed_and_closed(operation):
    good = MODEL_RESULTS[operation]
    assert model_result(operation, good) == good
    for other in set(MODEL_RESULTS) - {operation}:
        bad_model_result(other, good)
    for key in good:
        bad_model_result(operation, {k: v for k, v in good.items() if k != key})
        for wrong in (None, True, 1.5, [], {}):
            # An audit may find nothing.
            if (key, wrong) != ("findings", []):
                bad_model_result(operation, good | {key: wrong})
    for extra in ("tool_calls", "verdict", "pass", "approved", "model", "thinking", "path", "url"):
        bad_model_result(operation, good | {extra: "pass"})
    # Cut off at the output limit, or stopped to ask for a tool.
    for finish in ("length", "tool_calls", "load", "", "STOP"):
        bad_model_result(operation, good | {"finish": finish})


@pytest.mark.parametrize("operation", MODEL_RESULTS)
def test_model_results_decode_strictly(operation):
    raw = json.dumps(MODEL_RESULTS[operation]).encode()
    assert model_result(operation, raw.ljust(contracts.MAX_BYTES))
    for broken in (
        b"",
        raw[:-1],
        raw[: len(raw) // 2],
        raw + b"{}",
        b"\xff" + raw,
        b"\xef\xbb\xbf" + raw,
        raw.replace(b'"tokens": 5', b'"tokens": 5, "tokens": 5'),
        raw.replace(b'"tokens": 5', b'"tokens": NaN'),
        raw.replace(b'"tokens": 5', b'"tokens": -5'),
        raw.replace(b'"tokens": 5', b'"tokens": 5' + b"0" * 30),
        raw.ljust(contracts.MAX_BYTES + 1),
        b"[" * 100_000,
        raw.decode(),
        None,
    ):
        bad_model_result(operation, broken)
    for unknown in ("repo_read", "", None, [], 1):
        with pytest.raises(contracts.Rejected) as caught:
            contracts.parse_model_result(unknown, raw, PAYLOAD)
        assert caught.value.code == "unknown_tool"


@pytest.mark.parametrize("char", ["\x00", "\x1b", "\x7f", "\x85", "\ud800"])
def test_model_text_has_no_control_characters(char):
    for operation, key in (("model_infer", "answer"), ("model_plan", "summary")):
        bad_model_result(operation, MODEL_RESULTS[operation] | {key: f"a{char}b"})
    bad_model_result("model_plan", MODEL_RESULTS["model_plan"] | {"steps": ["a", char]})


def test_patch_result_bounds():
    patch = MODEL_RESULTS["model_patch"]

    def edits(*texts, files=(FILE, OTHER_FILE, "3" * 32)):
        rows = [dict(file=f, text=t) for f, t in zip(files, texts, strict=False)]
        return patch | {"replacements": rows}

    limit = contracts.EDIT_BYTES
    assert limit == 16384 and contracts.EDIT_FILES == 2
    assert model_result("model_patch", edits("x" * limit))
    assert model_result("model_patch", edits("x" * (limit - 2), "é"))
    for wrong in (
        edits(),
        edits("a", "b", "c"),
        edits("a", "b", files=(FILE, FILE)),
        edits("x" * (limit + 1)),
        edits("x" * limit, "y"),
        edits("x" * (limit - 1), "é"),
        edits("a", files=("src/main.lua",)),
        patch | {"replacements": [dict(file=FILE, text="a", mode="100755")]},
        patch | {"replacements": [dict(file=FILE)]},
        patch | {"base_digest": "cd" * 32},
    ):
        bad_model_result("model_patch", wrong)
    bad_model_result("model_patch", patch, PAYLOAD | {"base_digest": "cd" * 32})


def test_audit_result_is_advisory_only():
    audit = MODEL_RESULTS["model_audit"]
    assert model_result("model_audit", audit | {"findings": []})
    optional = {k: v for k, v in FINDING.items() if k not in ("file", "line")}
    assert model_result("model_audit", audit | {"findings": [optional]})
    for standing in ("independent", "pass", "approved"):
        bad_model_result("model_audit", audit | {"standing": standing})
    bad_model_result("model_audit", audit | {"findings": [optional] * 33})
    bad_model_result("model_audit", audit | {"findings": [FINDING | {"verdict": "pass"}]})

"""Only pipes, fake HTTP, synthetic policy pins and fresh stub processes. Never boot a VM."""

import importlib.util
import io
import json
import signal
import subprocess
import sys
import time
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import pytest

from dontpanic_orchestrate.muse_broker import contracts
from dontpanic_orchestrate.muse_broker.lane_idempotency import payload_digest
from dontpanic_orchestrate.muse_broker.lane_protocol import decode_frame, encode_frame
from dontpanic_orchestrate.muse_broker.local_proxy import (
    Lease,
    LocalProxy,
    Unavailable,
    runtime_spec,
)
from dontpanic_orchestrate.tests._model_lanes import CONFIG, JOB, PROJECT, digest, document, policy

SOURCE = CONFIG.parents[1] / "local-runtime"


def load(path):
    spec = importlib.util.spec_from_file_location(Path(path).stem, SOURCE / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


with patch.dict(sys.modules, contracts=contracts):
    bridge = load("guest/bridge.py")
    with patch.dict(sys.modules, bridge=bridge):
        guest = load("guest/init.py")

supervisor = load("supervisor.py")
with patch.object(sys, "path", [str(SOURCE), *sys.path]):
    builder = load("build_images.py")
RULES = policy()
SPEC = runtime_spec(RULES, "fast")
REQUEST = dict(nonce=JOB, operation="model_infer", payload={"prompt": "private"}, tokens=10)
BASE = digest("base")
RESULTS = {
    "model_infer": dict(answer="ok"),
    "model_plan": dict(summary="plan", steps=["one"]),
    "model_patch": dict(base_digest=BASE, replacements=[dict(file=JOB, text="change")]),
    "model_audit": dict(standing="advisory", findings=[], summary="summary"),
}


def frame_for(operation="model_infer", principal="user-a", rules=RULES, slot="fast", **extra):
    payload = dict(prompt="private") if operation == "model_infer" else dict(context="private")
    if operation == "model_patch":
        payload.update(base_digest=BASE)
    payload.update(extra)
    lease = Lease(
        principal,
        rules.digest,
        PROJECT,
        JOB,
        JOB,
        1,
        operation,
        payload_digest(payload),
        slot,
        10,
        time.monotonic() + 30,
    )
    return lease, encode_frame(
        dict(
            v=1,
            request_id=JOB,
            project_id=PROJECT,
            job_id=JOB,
            capability="sensitive",
            operation=operation,
            turn=1,
            payload=payload,
        )
    )


class Controls:
    def __init__(self):
        self.claimed = set()
        self.events = []
        self.exits = []
        self.clear = self.live = self.paid = True
        self.metrics = {}

    def claim(self, lease):
        if lease in self.claimed:
            return False
        self.claimed.add(lease)
        self.events.append("claim")
        return True

    def ready(self, lease):
        assert self.current(lease)

    def current(self, lease):
        return self.live

    def health(self, lease):
        return replace(
            supervisor.Health(time.monotonic(), 53.99, 64 << 30, 150 << 30, 48 << 30, True),
            **self.metrics,
        )

    def empty(self, lease):
        self.events.append("inventory")
        return self.clear

    def settle(self, lease, evidence):
        self.exits.append(evidence)
        self.events.append("settle")
        return self.paid

    def quarantine(self, lease):
        self.events.append("quarantine")


# Separate ephemeral process, real guest one_turn and real framed pipes. The stub
# has no TCP implementation. It rejects any second call or leaked worker data.
STUB = """
import os, sys, json, signal, time
sys.path[:0] = sys.argv[1:3]
import bridge
mode = sys.argv[3]
assert "TEST_CANARY" not in os.environ
source = sys.stdin.buffer
sink = sys.stdout.buffer
spec, result = json.loads(source.readline())
class Pipes:
    def recv(self, size):
        data = source.read(size)
        assert b"sensitive" not in data and b"capability" not in data
        return data
    def sendall(self, raw):
        sink.write(raw)
        sink.flush()
calls = []
def post(body, cap, timeout):
    assert not calls
    calls.append(body)
    if mode == "hang":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(15)
    return bridge.encode(dict(model=spec["model"], done=True, done_reason="stop",
        message=dict(role="assistant", content=json.dumps(result)), prompt_eval_count=10,
        eval_count=2))
bridge.post = post
if mode == "oversize":
    Pipes().sendall((spec["frame_bytes"] + 1).to_bytes(4, "big"))
elif mode == "wrong":
    bridge.send(Pipes(), {"ready":"wrong"}, spec["frame_bytes"])
else:
    bridge.one_turn(Pipes(), spec, lambda: None, lambda body: 10)
    assert len(calls) == 1
    Pipes().sendall({"normal":b"X", "late":b"XX", "missing":b""}[mode])
"""


class Stub:
    def __init__(self, mode="normal", operation="model_infer"):
        self.mode, self.operation = mode, operation
        self.children = []

    def start(self, rules, slot, heartbeat):
        child = subprocess.Popen(
            [
                sys.executable,
                "-ISB",
                "-c",
                STUB,
                SOURCE / "guest",
                Path(contracts.__file__).parent,
                self.mode,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=(heartbeat,),
            env={},
            cwd="/",
            bufsize=0,
        )
        self.children.append(child)
        child.stdin.write(
            json.dumps([runtime_spec(rules, slot), RESULTS[self.operation]]).encode() + b"\n"
        )
        return child


def proxy(lease, controls, stub, rules=RULES):
    return LocalProxy(lease.principal, rules, lease, supervisor.Supervisor(controls, stub))


@pytest.mark.parametrize(
    ("op", "slot"),
    [
        ("model_infer", "fast"),
        ("model_plan", "fast"),
        ("model_plan", "code"),
        ("model_patch", "code"),
        ("model_audit", "code"),
    ],
)
def test_disposable_typed_turn_and_no_replay(op, slot, monkeypatch):
    monkeypatch.setenv("TEST_CANARY", "not for child")
    controls, stub = Controls(), Stub(operation=op)
    for user in ("user-a", "user-a", "user-b"):
        lease, frame = frame_for(op, user, slot=slot)
        instance = proxy(lease, controls, stub)
        answer = instance.execute(frame)
        result = decode_frame(answer.frame)
        assert result["result"] == dict(RESULTS[op], finish="stop", tokens=2)
        assert result["job_id"] == lease.job_id
        assert answer.execution.revision == runtime_spec(RULES, slot)["revision"]
        assert "private" not in repr(answer)
        assert controls.events[-3:] == ["claim", "inventory", "settle"]
        assert controls.exits[-1].stopped and controls.exits[-1].empty
        for again in (instance, proxy(lease, controls, stub)):
            with pytest.raises(Unavailable):
                again.execute(frame)
    assert len({p.pid for p in stub.children}) == 3
    assert all(p.poll() == 0 for p in stub.children)


@pytest.mark.parametrize("mode", ["oversize", "wrong", "late", "missing"])
def test_no_result_without_exact_readiness_and_stop(mode):
    controls, stub = Controls(), Stub(mode)
    lease, raw = frame_for()
    with pytest.raises(Unavailable):
        proxy(lease, controls, stub).execute(raw)
    assert len(controls.exits) == 1 and controls.exits[0].reaped
    if mode == "wrong":
        assert "quarantine" in controls.events


def test_timeout_forces_exit_and_settles_once():
    controls, stub = Controls(), Stub("hang")
    lease, raw = frame_for()
    lease = replace(lease, deadline=time.monotonic() + 6)
    with pytest.raises(Unavailable):
        proxy(lease, controls, stub).execute(raw)
    assert len(controls.exits) == 1
    exit_info = controls.exits[0]
    assert exit_info.forced and exit_info.reaped and not exit_info.stopped
    assert stub.children[0].poll() == -signal.SIGKILL
    assert exit_info.elapsed_ms < 5000


@pytest.mark.parametrize("failure", ["clear", "paid", "revoked", "mid_turn", "lost_observer"])
def test_stop_fences_and_uncertain_exit(failure):
    controls, stub = Controls(), Stub()
    if failure in {"clear", "paid"}:
        setattr(controls, failure, False)
    elif failure == "revoked":
        controls.current = lambda lease: not controls.exits
    elif failure == "mid_turn":
        controls.current = lambda lease: not stub.children
    else:
        controls.empty = lambda lease: 1 / 0
    lease, raw = frame_for()
    with pytest.raises(Unavailable):
        proxy(lease, controls, stub).execute(raw)
    assert stub.children[0].poll() is not None
    assert len(controls.exits) == 1
    assert ("quarantine" in controls.events) == (failure in {"clear", "paid", "lost_observer"})


@pytest.mark.parametrize(
    "metrics",
    [
        dict(load5=54),
        dict(load5=float("nan")),
        dict(observed=1),
        dict(normal_pressure=False),
        dict(memory_free=(64 << 30) - 1),
        dict(footprint=(48 << 30) + 1),
        dict(disk_free=(150 << 30) - 1),
    ],
)
def test_no_boot_on_breach(metrics):
    controls, stub = Controls(), Stub()
    controls.metrics = metrics
    lease, raw = frame_for()
    with pytest.raises(Unavailable):
        proxy(lease, controls, stub).execute(raw)
    assert not stub.children


def test_closed_admission_and_redacted_errors():
    controls, stub = Controls(), Stub()
    lease, raw = frame_for()
    for changes in (
        dict(principal="user-b"),
        dict(operation="model_plan"),
        dict(turn=True),
        dict(policy_digest=BASE),
        dict(digest=BASE),
        dict(deadline=float("nan")),
        dict(job_id=PROJECT),
        dict(project_id=JOB),
        dict(slot="code"),
        dict(rendered_tokens=3457),
        dict(rendered_tokens=True),
    ):
        with pytest.raises(Unavailable) as error:
            LocalProxy("user-a", RULES, replace(lease, **changes), None).execute(raw)
        assert not str(error.value) and error.value.__context__ is None
    for extra in (dict(url="/api/pull"), dict(tools=[]), dict(prompt="界" * 11000)):
        changed, data = frame_for(**extra)
        with pytest.raises(Unavailable):
            proxy(changed, controls, stub).execute(data)
    for rules in (policy(document(enabled=False)), RULES.restrict({})):
        with pytest.raises(Unavailable):
            proxy(replace(lease, policy_digest=rules.digest), controls, stub, rules).execute(raw)
    assert not controls.claimed


def test_fixed_transport():
    for key, value in (("vsock_port", 5201), ("guest_authority", "127.0.0.1:5200")):
        data = document()
        data["transport"][key] = value
        with pytest.raises(Unavailable):
            runtime_spec(policy(data), "fast")


def native(content='{"answer":"ok"}', **changes):
    return bridge.encode(
        dict(
            model=SPEC["model"],
            done=True,
            done_reason="stop",
            eval_count=1,
            prompt_eval_count=10,
            message=dict(role="assistant", content=content),
        )
        | changes
    )


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff",
        b"{}{}",
        b"[" * 1500,
        b"x" * 131073,
        native()[:-1],
        native(done=False),
        native(done_reason="length"),
        native(eval_count=True),
        native(eval_count=513),
        native(prompt_eval_count=9),
        native(model=""),
        native(tool_calls=[]),
        native(message=dict(role="assistant", content="{}", thinking="private")),
        native('{"answer":"x","answer":"y"}'),
        native('{"answer":"x","tokens":1}'),
        native('{"answer":"x","pass":true}'),
        native('{"answer":"\\ud800"}'),
        native().replace(b'"done":', b'"done":true,"done":'),
    ],
)
def test_malformed_native_output(raw):
    with pytest.raises((ValueError, contracts.Rejected, RecursionError)):
        bridge.result(SPEC, REQUEST, raw)


def test_guest_template_and_server_environment():
    for slot in ("fast", "code"):
        spec = runtime_spec(RULES, slot)
        op = "model_plan"
        data = bridge.native_request(
            spec, REQUEST | dict(operation=op, payload={"context": "text"})
        )
        assert set(data) <= {
            "model",
            "stream",
            "messages",
            "format",
            "options",
            "keep_alive",
            "think",
        }
        assert data["model"] == spec["model"]
        assert data["stream"] is False and data["keep_alive"] == 0
        assert data.get("think", False) is False
        profile = spec["profile"]
        assert data["options"] == dict(
            num_ctx=profile["context_tokens"],
            num_gpu=0,
            num_thread=profile["vcpus"],
            num_predict=profile["output_tokens"],
        )
        env = guest.engine_env(spec)
        assert env["OLLAMA_HOST"] == "127.0.0.1:11434"
        assert env["OLLAMA_KEEP_ALIVE"] == "0"
        for key in ("NO_CLOUD", "MAX_QUEUE", "NUM_PARALLEL", "MAX_LOADED_MODELS"):
            assert env["OLLAMA_" + key] == "1"
    for key in ("url", "options", "tools", "model", "path", "headers", "images", "context"):
        with pytest.raises(ValueError):
            bridge.native_request(SPEC, REQUEST | {key: "x"})
    with pytest.raises(ValueError):
        bridge.native_request(SPEC, REQUEST | dict(operation="pull"))


@pytest.mark.parametrize(
    "status,headers,success",
    [
        (200, "Content-Length: 2", True),
        (307, "Location: /api/pull", False),
        (200, "Content-Length: 1000", False),
        (200, "Content-Length: 3", False),
        (200, "Content-Length: 2\r\nContent-Length: 2", False),
        (200, "Transfer-Encoding: gzip", False),
    ],
)
def test_fake_http(status, headers, success, monkeypatch):
    calls = []

    class Fake:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("127.0.0.1", 11434, 1)

        def request(self, method, path, body, headers):
            calls.append((method, path, body, headers))

        def getresponse(self):
            response = bridge.http.client.HTTPResponse(self)
            response.begin()
            return response

        def makefile(self, *args):
            return io.BytesIO(
                f"HTTP/1.1 {status} -\r\nContent-Type: application/json\r\n"
                f"{headers}\r\n\r\n{{}}".encode()
            )

        def close(self):
            return None

    monkeypatch.setattr(bridge.http.client, "HTTPConnection", Fake)
    if success:
        assert bridge.post(b"request", 20, 1) == b"{}"
    else:
        with pytest.raises(ValueError):
            bridge.post(b"request", 20, 1)
    assert calls == [
        (
            "POST",
            "/api/chat",
            b"request",
            {"Content-Type": "application/json", "Connection": "close"},
        )
    ]


def test_listener_inventory_requires_exact_address_uid_and_inode():
    def row(address="0100007F", port=11434, uid=guest.SERVER, inode=11):
        return f"0: {address}:{port:04X} peer 0A q t r {uid} x {inode}\n"

    def inspect(tcp, tcp6=""):
        return guest.listeners(
            "header\n" + tcp, "header\n" + tcp6, {"socket:[11]"}, {"socket:[12]"}
        )

    runner = row(port=45000, inode=12)
    assert inspect(row() + runner)
    assert not inspect(runner)
    for bad in (
        row("00000000"),
        row(uid=guest.BRIDGE),
        row(inode=12),
        row() * 2,
        row() + row(port=22),
        row() + row(port=45000, inode=13),
    ):
        with pytest.raises(ValueError):
            inspect(bad)
    with pytest.raises(ValueError):
        inspect(row(), row("0" * 32, 45000, inode=12))
    rules = guest.rules().decode()
    assert rules.count("policy drop") == 2
    assert f"skuid {guest.BRIDGE} tcp dport 11434" in rules
    assert f"skuid {guest.SERVER} tcp dport 32768-60999" in rules


def test_counter_disagreement_stops_before_post(monkeypatch):
    stream = io.BytesIO(encode_frame(REQUEST))
    sent = []
    stream.recv = stream.read
    stream.sendall = sent.append
    monkeypatch.setattr(bridge, "post", lambda *_: pytest.fail("unexpected HTTP"))
    with pytest.raises(ValueError):
        bridge.one_turn(stream, SPEC, lambda: None, lambda _: 11)
    assert [decode_frame(item) for item in sent] == [{"ready": payload_digest(SPEC)}]


def test_model_chain_rejects_missing_changed_or_extra_files(tmp_path):
    spec = runtime_spec(RULES, "fast")
    name, tag = spec["model"].split(":")
    manifest = tmp_path / "store/manifests/registry.ollama.ai/library" / name / tag
    manifest.parent.mkdir(parents=True)
    blobs = tmp_path / "store/blobs"
    blobs.mkdir()

    def blob(kind, data):
        key = sha256(data).hexdigest()
        (blobs / ("sha256-" + key)).write_bytes(data)
        return dict(
            mediaType="application/vnd.ollama.image." + kind, digest="sha256:" + key, size=len(data)
        )

    config = blob("config", bridge.encode({"file_type": spec["local"]["quantization"]}))
    model, template = blob("model", b"stub"), blob("template", b"template")
    (tmp_path / "tokenizer.json").write_bytes(b"tokenizer")
    layout = {key: spec["local"][key] for key in ("template_digest", "tokenizer_digest")}
    (tmp_path / "render.json").write_bytes(bridge.encode(layout | {"fragments": ["a", "b", "c"]}))
    manifest.write_bytes(
        bridge.encode(dict(schemaVersion=2, config=config, layers=[model, template]))
    )
    spec["revision"] = builder.digest(manifest)
    spec["local"]["expected_size_bytes"] = sum(r["size"] for r in (config, model, template))
    for path in tmp_path.rglob("*"):
        if path.is_file():
            path.chmod(0o644)
    builder.verify_store(tmp_path, spec)
    for key, value in (
        ("quantization", "wrong"),
        ("tokenizer_digest", "wrong"),
        ("template_digest", "wrong"),
        ("expected_size_bytes", 0),
    ):
        with pytest.raises((Unavailable, ValueError)):
            builder.verify_store(tmp_path, spec | {"local": spec["local"] | {key: value}})
    extra = tmp_path / "extra"
    extra.write_bytes(b"unapproved")
    with pytest.raises(Unavailable):
        builder.verify_store(tmp_path, spec)
    with pytest.raises(Unavailable):
        builder.build(tmp_path, tmp_path / "out", builder.parse_policy(CONFIG.read_bytes()), "")
    assert not (tmp_path / "out").exists()


def test_launcher_spawn_isolated_and_rechecks_pins(monkeypatch, tmp_path):
    monkeypatch.setattr(supervisor, "ROOT", tmp_path)
    for name in ("launcher", "kernel", "root.sqfs", "fast.sqfs", "code.sqfs"):
        (tmp_path / name).write_bytes(b"pinned")
    for principal in RULES.bindings:
        folder = tmp_path / "profiles" / principal
        folder.mkdir(parents=True)
        for role in ("worker", "test"):
            (folder / f"{role}.sb").touch()
    monkeypatch.setattr(supervisor, "pinned", lambda path, expected: path.stat())
    with patch.object(subprocess, "run") as verify, patch.object(subprocess, "Popen") as spawn:
        launcher = supervisor.Launcher(
            RULES,
            policy_digest=RULES.digest,
            kernel=BASE,
            images={"fast": digest("fast"), "code": digest("code")},
            uid=101,
            gid=101,
        )
        verify.assert_called_once()
        launcher.start(RULES, "fast", 12)
        args, kw = spawn.call_args
        assert args[0] == [tmp_path / "launcher", "fast", "4", "12", "20", "2", "55", "12"]
        assert kw["pass_fds"] == (12,) and kw["close_fds"] and kw["env"] == {}
        assert kw["umask"] == 0o077 and kw["extra_groups"] == () and kw["user"] == 101
        assert kw["stderr"] == subprocess.DEVNULL
        (tmp_path / "kernel").write_bytes(b"changed")
        with pytest.raises(Unavailable):
            launcher.start(RULES, "code", 12)
        spawn.assert_called_once()


def test_vz_configuration_has_no_writable_or_host_network_path():
    source = (SOURCE / "Launcher.m").read_text()
    for setting in (
        "networkDevices = @[]",
        "directorySharingDevices = @[]",
        "serialPorts = @[]",
        "readOnly:YES",
        "connectToPort:5200",
        "vm.state != VZVirtualMachineStateStopped",
        "socketDevices = @[[[VZVirtioSocketDeviceConfiguration alloc] init]]",
    ):
        assert setting in source
    assert "setSocketListener" not in source and "11434" not in source
    assert "readOnly:NO" not in source
    assert "network." not in (SOURCE / "launcher.entitlements").read_text()


def test_pinned_two_message_count_includes_fixed_template_and_generation_prefix():
    body = bridge.native_request(SPEC, REQUEST)

    class Tokenizer:
        def encode(self, text, add_special_tokens):
            system, user = body["messages"]
            assert text == "a" + system["content"] + "b" + user["content"] + "c"
            assert add_special_tokens is False
            self.ids = range(3456)
            return self

    assert builder.renderer.count(bridge.encode(body), Tokenizer(), ["a", "b", "c"]) == 3456
    with pytest.raises(ValueError):
        builder.renderer.validate({"fragments": []}, SPEC)

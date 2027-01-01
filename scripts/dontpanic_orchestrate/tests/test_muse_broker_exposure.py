"""Slice E. Synthetic sockets, process identities, control state and status text only."""

import hashlib
import json
import os
import plistlib
from dataclasses import replace
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import exposure_preflight, funnel_watchdog, model_listeners
from dontpanic_orchestrate.muse_broker.control_directory import (
    VERSION,
    ControlDirectory,
    ExposureVerdicts,
)
from dontpanic_orchestrate.muse_broker.exposure_observer import (
    Evidence,
    ExposureObserver,
    ExposurePins,
    artifact_pins,
)
from dontpanic_orchestrate.muse_broker.funnel_watchdog import EDGE_TARGET, exact_mapping
from dontpanic_orchestrate.muse_broker.model_listeners import (
    Guest,
    HostPins,
    Listener,
    Runtime,
    host_safe,
    inspect_host,
    runtime_safe,
)
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.tests._model_lanes import digest, policy
from dontpanic_orchestrate.tests.test_muse_broker_watchdog import foreground, funnel, web

POLICY = policy()
ORIGIN = "https://host.example"
EMPTY = ("{}", "{}")
HOST = Listener("127.0.0.1", 11434, 12, 101, digest("host executable"), 1)
DAEMON = replace(HOST, executable_digest=digest("private executable"))
RUNNER = Listener("127.0.0.1", 32768, 13, 101, digest("runner"), DAEMON.pid)
GUEST = Guest("first", "user-a", 101, DAEMON.pid, (RUNNER.pid,))
IDLE = Runtime(None, False, 0, (), True, ())
ACTIVE = Runtime(GUEST.lease, False, 0, (5200,), True, (DAEMON, RUNNER))
PRIVATE = (DAEMON.executable_digest, RUNNER.executable_digest)
UNSAFE = [
    {"address": address}
    for address in (
        "0.0.0.0",  # noqa: S104  # synthetic rejected address
        "*",
        "192.0.2.1",
        "127.0.0.2",
        "::",
        "::1",
        "::ffff:127.0.0.1",
        "localhost",
    )
] + [{"uid": True}, {"uid": 102}, {"pid": 0}, {"executable_digest": digest("other")}]


def service(executable, authority):
    return plistlib.dumps(
        dict(
            ProgramArguments=[str(executable), "serve"],
            EnvironmentVariables={"OLLAMA_HOST": authority},
        )
    )


@pytest.fixture
def pins(tmp_path):
    path = tmp_path / "executable"
    path.write_bytes(b"host executable")
    raw = service(path, POLICY.transport["host_monitor_authority"])
    definition = tmp_path / "service.plist"
    definition.write_bytes(raw)
    return HostPins(
        definition, hashlib.sha256(raw).hexdigest(), path, HOST.executable_digest, HOST.uid
    )


def test_host_stopped_safe_only_with_pinned_definition(pins):
    raw = pins.service.read_bytes()
    for sockets in ((), (HOST,), (HOST, replace(RUNNER, executable_digest=HOST.executable_digest))):
        assert host_safe(POLICY, pins, raw, sockets)
    for sockets in ((HOST, HOST), (replace(HOST, port=8443),), (HOST, RUNNER), None):
        assert not host_safe(POLICY, pins, raw, sockets)
    for bind in ("0.0.0.0:11434", "[::1]:11434", "127.0.0.1:8443"):
        unsafe = service(pins.executable, bind)
        assert not host_safe(
            POLICY, replace(pins, service_digest=hashlib.sha256(unsafe).hexdigest()), unsafe, ()
        )
    assert not host_safe(POLICY, pins, raw + b" ", ())


@pytest.mark.parametrize("change", UNSAFE)
def test_host_guest_and_runner_are_private(pins, change):
    assert not host_safe(POLICY, pins, pins.service.read_bytes(), (replace(HOST, **change),))
    for index in (0, 1):
        sockets = list(ACTIVE.listeners)
        sockets[index] = replace(sockets[index], **change)
        assert not runtime_safe(POLICY, GUEST, replace(ACTIVE, listeners=tuple(sockets)), *PRIVATE)


@pytest.mark.parametrize(
    "change",
    [
        {"forwarding": True},
        {"forwarding": 0},
        {"network_devices": 1},
        {"network_devices": False},
        {"peers_restricted": False},
        {"vsock_ports": ()},
        {"vsock_ports": (5200, 5201)},
        {"lease": "second"},
        {"listeners": ()},
        {"listeners": (DAEMON,)},
        {"listeners": (DAEMON, RUNNER, RUNNER)},
        {"listeners": (DAEMON, replace(RUNNER, parent=1))},
        {"listeners": (DAEMON, replace(RUNNER, port=11434))},
        {"listeners": (DAEMON, replace(RUNNER, pid=14))},
    ],
)
def test_exact_supervisor_inventory(change):
    assert runtime_safe(POLICY, GUEST, ACTIVE, *PRIVATE)
    assert runtime_safe(POLICY, None, IDLE, *PRIVATE)
    assert not runtime_safe(POLICY, GUEST, replace(ACTIVE, **change), *PRIVATE)
    assert not runtime_safe(POLICY, None, ACTIVE, *PRIVATE)
    assert not runtime_safe(POLICY, GUEST, IDLE, *PRIVATE)


ROW = "p12\nR1\ncollama\nu101\nf6\ntIPv4\nn127.0.0.1:11434\n"


@pytest.mark.parametrize(
    "rows, ok",
    [
        (ROW, True),
        (ROW + ROW, False),
        (ROW + "f7\ntIPv4\nn127.0.0.1:11434\n", False),
        (ROW.replace("127.0.0.1", "*"), False),
        (ROW.replace("11434", "5200"), False),
        (ROW + "f7\ntIPv6\nn[::1]:11434\n", False),
        (ROW.replace("u101", "u102"), False),
        (ROW + "p13\nR12\ncollama\nu101\nf3\ntIPv4\nn127.0.0.1:32768\n", True),
    ],
)
def test_read_only_listener_inventory(monkeypatch, pins, rows, ok):
    monkeypatch.setattr(model_listeners.os, "geteuid", lambda: 0)
    identity = Mock(return_value=pins.executable)
    monkeypatch.setattr(model_listeners, "_path", identity)
    run = Mock(return_value=Mock(returncode=0, stdout=rows, stderr=""))
    monkeypatch.setattr(model_listeners.subprocess, "run", run)
    assert inspect_host(POLICY, pins) is ok
    assert run.call_args.args[0][0] == "/usr/sbin/lsof"
    identity.return_value = pins.executable.with_name("other")
    assert not inspect_host(POLICY, pins)
    run.return_value = Mock(returncode=1, stdout="", stderr="")
    assert inspect_host(POLICY, pins)
    for code, output, warning in ((1, ROW, ""), (0, "", ""), (0, ROW, "warning"), (0, "p1\n", "")):
        run.return_value = Mock(returncode=code, stdout=output, stderr=warning)
        with pytest.raises(OSError):
            inspect_host(POLICY, pins)


@pytest.mark.parametrize("session", [lambda config: config, foreground])
def test_strict_serve_and_funnel_admission(session):
    exact = json.dumps(session(funnel()))
    assert exact_mapping((exact, exact), ORIGIN)
    assert not exact_mapping(EMPTY, ORIGIN)
    bad = [
        funnel(port=8443),
        funnel("other.example"),
        funnel(TCP={"443": {"TCPForward": "127.0.0.1:11434"}}),
        funnel(Web=web({"/": {"Proxy": EDGE_TARGET}, "/extra": {"Proxy": EDGE_TARGET}})),
        funnel(AllowFunnel={"host.example:443": 1}),
        foreground(foreground(funnel())),
        funnel(Services={}),
    ]
    bad.extend(
        funnel(Web=web({"/": {"Proxy": "http://" + target}}))
        for target in ("127.0.0.1:11434", "localhost:8443", "[::1]:8443", "127.0.0.1:8443/")
    )
    for raw in [
        "",
        "null",
        "{",
        '{"a":1,"a":2}',
        exact.replace('"Proxy":', '"Proxy": "", "Proxy":'),
        *[json.dumps(session(config)) for config in bad],
    ]:
        for pair in ((raw, raw), (raw, exact), (exact, raw), (raw, "{}")):
            with pytest.raises(OSError):
                exact_mapping(pair, ORIGIN)
    with pytest.raises(OSError):
        exact_mapping(("{}", exact), ORIGIN)


def test_preflight_requires_both_empty(monkeypatch, capsys):
    run = Mock()
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", run)
    for serve, public, result in (
        ("{}", "{}", "empty"),
        ("{}", json.dumps(funnel()), "mapped"),
        (json.dumps(funnel()), "{}", "mapped"),
        ("", "{}", ""),
        ('{"x":1,"x":2}', "{}", ""),
    ):
        run.side_effect = [Mock(stdout=s, stderr="") for s in (serve, public)]
        assert exposure_preflight.main(["routes", "/fixture"]) == int(not result)
        assert capsys.readouterr().out.strip() == result
        assert [call.args[0] for call in run.call_args_list[-2:]] == [
            ["/fixture", name, "status", "--json"] for name in ("serve", "funnel")
        ]


class Rig:
    def __init__(self, root, pins):
        self.now, self.up = 1000.0, 100.0
        self.control = root / "control"
        self.control.mkdir()
        self.mark("STATE", VERSION.decode())
        self.mark("CLOSED", "CLOSED\n")
        self.store = ControlDirectory(self.control, os.geteuid())
        self.verdict = ExposureVerdicts(self.store, POLICY, lambda: self.now, lambda: self.up)
        self.pins = ExposurePins(ORIGIN, pins, *PRIVATE)
        self.alert, self.controls = Mock(), Mock()
        self.routes, self.host = Mock(return_value=EMPTY), Mock(return_value=True)
        self.expected = None
        self.runtime = IDLE
        self.changes = {}
        self.observer = ExposureObserver(
            self.verdict,
            self.pins,
            guest=lambda: self.expected,
            inspect=self.sample,
            controls=self.controls,
            peer=Mock(),
            alert=self.alert,
            routes=self.routes,
            origin=lambda: ORIGIN,
            host=self.host,
        )

    def sample(self):
        return replace(
            Evidence(
                self.now,
                self.up,
                artifact_pins(POLICY, self.pins),
                "127.0.0.1:11434",
                "127.0.0.1:11434",
                5200,
                EDGE_TARGET,
                self.runtime,
            ),
            **self.changes,
        )

    def mark(self, name, data):
        (self.control / name).write_text(data)

    def open(self, mode="staging"):
        self.mark("WINDOW", f"2800 {mode}\n")
        self.mark("REVOKE-all", "ab" * 16 + "\n")
        self.mark("HEARTBEAT", "2800 1000\n")
        self.mark("OPENED", "1000\n")
        (self.control / "CLOSED").unlink()

    def advance(self, seconds):
        self.now += seconds
        self.up += seconds


@pytest.fixture
def rig(tmp_path, pins):
    return Rig(tmp_path, pins)


def test_disarmed_observer_keeps_polling_and_checks_nightly(rig):
    rig.now = 86400 - 62
    delays = []

    def wait(seconds):
        delays.append(seconds)
        rig.advance(seconds)
        return len(delays) == 32

    rig.observer.run(wait)
    assert delays == [2] * 32
    assert rig.host.call_count == rig.routes.call_count == 32
    assert [event["schedule"] for event in rig.observer.detector.log] == [
        "startup",
        *(["poll"] * 29),
        "minute",
        "nightly",
    ]
    rig.verdict.check_closed()
    with pytest.raises(Denied):
        rig.verdict.check("user-a")
    rig.controls.lockdown.assert_not_called()
    rig.routes.return_value = (json.dumps(funnel()),) * 2
    assert not rig.observer.check("poll")
    rig.controls.lockdown.assert_called_once()
    with pytest.raises(Denied):
        rig.verdict.check_closed()


def test_public_setup_staging_and_loss(rig):
    rig.observer.check("startup")
    rig.mark("WINDOW", "2800 public\n")
    assert not rig.observer.check("poll")
    rig.controls.lockdown.assert_not_called()
    rig.routes.return_value = (json.dumps(foreground(funnel())),) * 2
    rig.open("public")
    assert rig.observer.check("lease")
    rig.verdict.check("user-b")
    rig.routes.return_value = EMPTY
    assert not rig.observer.check("poll")
    rig.controls.lockdown.assert_called_once()
    rig.routes.return_value = (json.dumps(funnel()),) * 2
    assert not rig.observer.check("poll")  # no verified closure yet
    rig.mark("CLOSED", "CLOSED\n")
    for name in ("WINDOW", "HEARTBEAT"):
        (rig.control / name).unlink()
    rig.routes.return_value = EMPTY
    rig.observer.check("poll")
    rig.verdict.check_closed()
    rig.open()
    assert rig.observer.check("lease")
    rig.routes.return_value = (json.dumps(funnel()),) * 2
    assert not rig.observer.check("poll")


def test_lease_dispatch_and_result_need_distinct_observations(rig):
    rig.observer.check("startup")
    rig.open()
    assert rig.observer.check("lease")
    rig.expected, rig.runtime = GUEST, ACTIVE
    with pytest.raises(Denied):
        rig.verdict.check("user-a", lease=GUEST.lease)
    assert rig.observer.check("poll")
    rig.verdict.check("user-a", lease=GUEST.lease)
    for subject, lease in (("user-b", GUEST.lease), ("user-a", "second"), ("user-a", None)):
        with pytest.raises(Denied):
            rig.verdict.check(subject, lease=lease)
    rig.expected, rig.runtime = None, IDLE
    assert rig.observer.check("poll")
    rig.verdict.check("user-a")
    rig.mark("DISABLE-user-a", "stop\n")
    with pytest.raises(Denied):
        rig.verdict.check("user-a")
    rig.verdict.check("user-b")
    rig.mark("REVOKE-all", "ba" * 16 + "\n")
    with pytest.raises(Denied):
        rig.verdict.check("user-b")


@pytest.mark.parametrize(
    "fault",
    [
        "expired",
        "future",
        "rollback",
        "stopped",
        "writable",
        "link",
        "window",
        "missing",
        "heartbeat",
    ],
)
def test_protected_fresh_verdict(rig, fault):
    rig.observer.check("startup")
    rig.open()
    assert rig.observer.check("lease")
    rig.advance(5)
    rig.verdict.check("user-a")
    path = rig.control.parent / "EXPOSURE"
    if fault == "expired":
        rig.advance(0.001)
    elif fault == "future":
        rig.now -= 6
    elif fault == "rollback":
        rig.up -= 6
    elif fault == "stopped":
        rig.mark("KILL", "stop\n")
    elif fault == "writable":
        path.chmod(0o666)
    elif fault == "link":
        path.rename(path.with_suffix(".old"))
        path.symlink_to(path.with_suffix(".old"))
    elif fault == "missing":
        path.unlink()
    elif fault == "heartbeat":
        rig.mark("HEARTBEAT", "2800 900\n")
    else:
        rig.mark("WINDOW", "2800 public\n")
    with pytest.raises(Denied):
        rig.verdict.check("user-a")


@pytest.mark.parametrize(
    "fault,surface",
    [
        ("owner", "listener"),
        ("forwarding", "listener"),
        ("endpoint", "target"),
        ("policy", "policy"),
        ("unknown", "route_manifest"),
        ("error", "route_manifest"),
        ("old", "listener"),
        ("future", "listener"),
    ],
)
def test_drift_invalidates_before_lockdown_and_redacts(rig, fault, surface):
    rig.observer.check("startup")
    rig.open()
    assert rig.observer.check("lease")
    if fault == "owner":
        rig.host.return_value = None
    elif fault == "forwarding":
        rig.runtime = replace(IDLE, forwarding=True)
    elif fault == "endpoint":
        rig.changes["edge_target"] = "untrusted"
    elif fault == "policy":
        rig.changes["artifacts"] = {}
    elif fault == "unknown":
        rig.routes.return_value = ("{}", "untrusted")
    elif fault == "error":
        rig.routes.side_effect = OSError("untrusted")
    elif fault == "old":
        rig.changes["uptime"] = rig.up - 6
    else:
        rig.changes["wall"] = rig.now + 1

    def blocked(_peer):
        with pytest.raises(Denied):
            rig.verdict.check("user-a")

    rig.controls.lockdown.side_effect = blocked
    assert not rig.observer.check("poll")
    rig.controls.lockdown.assert_called_once()
    event = rig.alert.call_args.args[0]
    assert surface in event["surfaces"]
    assert event.keys() == {"schedule", "at", "surfaces"} and "untrusted" not in str(event)


def test_sample_age_is_not_reset_and_revocation_race_denies(rig):
    rig.observer.check("startup")
    rig.open()
    rig.changes["uptime"] = rig.up - 4
    assert rig.observer.check("lease")
    rig.advance(2)
    with pytest.raises(Denied):
        rig.verdict.check("user-a")
    rig.changes.clear()

    def revoke():
        rig.mark("REVOKE-all", "bc" * 16 + "\n")
        return EMPTY

    rig.routes.side_effect = revoke
    assert not rig.observer.check("lease")
    with pytest.raises(Denied):
        rig.verdict.check("user-a")


def test_preflight_binds_closed_evidence_to_installed_bytes(rig, tmp_path, monkeypatch):
    from dontpanic_orchestrate.tests._model_lanes import document, encode

    path = tmp_path / "model-lanes.json"
    assert exposure_preflight.local(path, rig.control) == "absent"
    path.write_bytes(encode(document()))
    path.chmod(0o444)
    rig.observer.check("startup")
    original = os.fstat
    monkeypatch.setattr(exposure_preflight, "ControlDirectory", lambda _: rig.store)
    monkeypatch.setattr(
        exposure_preflight, "time", Mock(time=lambda: rig.now, monotonic=lambda: rig.up)
    )
    # Synthetic root identity for both the verdict and the catalog.
    rig.store._owner = 0
    monkeypatch.setattr(
        os,
        "fstat",
        lambda fd: Mock(
            st_uid=0, st_mode=original(fd).st_mode, st_size=original(fd).st_size, st_nlink=1
        ),
    )
    assert exposure_preflight.local(path, rig.control) == "closed"
    path.chmod(0o644)
    with pytest.raises(PermissionError):
        exposure_preflight.local(path, rig.control)
    path.write_bytes(encode(document()) + b" ")
    path.chmod(0o444)
    with pytest.raises(Denied):
        exposure_preflight.local(path, rig.control)
    path.unlink()
    with pytest.raises(FileNotFoundError):
        exposure_preflight.local(path, rig.control)


def test_unwritable_verdict_still_locks_down(rig, monkeypatch):
    rig.routes.return_value = ("malformed", "{}")
    monkeypatch.setattr(rig.verdict, "invalidate", Mock(side_effect=PermissionError))
    with pytest.raises(PermissionError):
        rig.observer.check("startup")
    rig.controls.lockdown.assert_called_once()
    rig.alert.assert_called_once()


def test_running_guest_fenced_by_scoped_generation_and_clock(rig):
    rig.observer.check("startup")
    rig.open()
    rig.expected, rig.runtime = GUEST, ACTIVE
    assert rig.observer.check("poll")
    rig.mark("REVOKE-user-b", "be" * 16 + "\n")
    rig.verdict.check("user-a", lease=GUEST.lease)
    rig.mark("REVOKE-user-a", "ac" * 16 + "\n")
    with pytest.raises(Denied):
        rig.verdict.check("user-a", lease=GUEST.lease)
    rig.up -= 1
    assert not rig.observer.check("poll")
    rig.controls.lockdown.assert_called_once()


@pytest.mark.parametrize(
    "config",
    [
        funnel(port=8443),
        funnel("other.example"),
        funnel(Web=web({"/": {"Proxy": "http://127.0.0.1:11434"}})),
        foreground(funnel(Web=web({"/": {"Proxy": "http://127.0.0.1:11434"}}))),
    ],
)
def test_window_watchdog_uses_strict_path_by_default(rig, monkeypatch, config):
    routes = Mock(return_value=EMPTY)
    monkeypatch.setattr(funnel_watchdog, "read_routes", routes)
    monkeypatch.setattr(funnel_watchdog, "pinned_origin", lambda: ORIGIN)
    expire = Mock()
    dog = funnel_watchdog.FunnelWatchdog(
        rig.control,
        owner_uid=os.geteuid(),
        clock=lambda: rig.now,
        monotonic=lambda: rig.up,
        expire=expire,
    )
    dog.tick()
    rig.mark("WINDOW", "2800 public\n")
    dog.tick()
    expire.assert_not_called()
    routes.return_value = (json.dumps(config),) * 2
    dog.tick()
    expire.assert_called_once()

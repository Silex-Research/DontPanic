"""Live entrypoint tests. Sockets are loopback on ephemeral ports only."""

import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import live, live_http
from dontpanic_orchestrate.muse_broker.control_directory import (
    VERSION,
    ControlDirectory,
    ExposureWindow,
)
from dontpanic_orchestrate.muse_broker.edge_policy import EdgeRequest
from dontpanic_orchestrate.muse_broker.emergency_controls import _State
from dontpanic_orchestrate.muse_broker.live_http import LoopbackServer, Reply
from dontpanic_orchestrate.muse_broker.oauth_boundary import encode
from dontpanic_orchestrate.muse_broker.redaction import MASK
from dontpanic_orchestrate.tests.test_muse_broker_oauth import A, B, compact, denied, generate

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")

SCRIPTS = Path(__file__).resolve().parents[2]
EXAMPLE = SCRIPTS.parent / "deploy/kids-harness/config/live.example.json"
SUB_A = "00000000-0000-4000-8000-00000000000a"
SUB_B = "00000000-0000-4000-8000-00000000000b"
UID = os.geteuid()
SECRET = "introspection-hidden"  # noqa: S105  # fixture


class Rig:
    def __init__(self, root: Path) -> None:
        self.now = 1000.0
        self.control = root / "control"
        self.control.mkdir(mode=0o755)
        self.mark("STATE", VERSION)
        self.reopen()
        self.private = root / "private"
        self.private.mkdir(mode=0o700)
        self.key = generate()
        self.config_file = root / "live.json"
        self.data = json.loads(EXAMPLE.read_text())
        self.data["control_dir"] = str(self.control)
        self.data["uids"] = dict(owner=1, bot=2, broker=UID) | {A: 3, B: 4}
        self.data["broker"] |= dict(
            jwks_file=str(self.private / "jwks.json"),
            introspection_secret_file=str(self.private / "introspection"),
            database=str(self.private / "authorization.db"),
        )
        x = encode(self.key.public_key().public_bytes_raw())
        self.write(
            "jwks.json",
            json.dumps(
                dict(
                    keys=[
                        dict(kty="RSA", use="enc", kid="encryption", alg="RSA-OAEP"),
                        dict(kty="OKP", crv="Ed25519", x=x, kid="external", use="sig"),
                    ]
                )
            ),
        )
        self.write("introspection", SECRET + "\n")
        self.events: list[dict[str, object]] = []
        self.active = True
        self.calls: list[tuple[Any, ...]] = []
        self.auth_clock: Callable[[], float] = time.time

    def clock(self) -> float:
        return self.now

    def write(self, name: str, text: str) -> None:
        path = self.private / name
        path.write_text(text)
        path.chmod(0o600)

    def mark(self, name: str, content: bytes = b"set\n") -> None:
        path = self.control / name
        path.write_bytes(content)
        path.chmod(0o644)

    def reopen(self) -> None:
        self.mark("OPENED", b"%d\n" % self.now)
        self.arm(int(self.now) + 1800)
        (self.control / "CLOSED").unlink(missing_ok=True)

    def arm(self, deadline: int, beat: float | None = None) -> None:
        """What the helper and a living watchdog would have written."""
        self.mark("WINDOW", b"%d staging\n" % deadline)
        self.mark("HEARTBEAT", b"%d %d\n" % (deadline, self.now if beat is None else beat))

    def persist(self, armed: int = 990, beat: float | None = None) -> None:
        """The same for a persistent window."""
        self.mark("WINDOW", b"persistent %d\n" % armed)
        self.mark("HEARTBEAT", b"%d %d\n" % (armed, self.now if beat is None else beat))

    def stop(self, marker: str, generation: str) -> None:
        """The two writes of the helper's stop commands that outlive each other."""
        scope = marker.removeprefix("DISABLE-") if marker.startswith("DISABLE-") else "all"
        self.mark("REVOKE-" + scope, generation.encode() + b"\n")
        self.mark(marker)

    @property
    def store(self) -> ControlDirectory:
        return ControlDirectory(self.control, UID)

    def config(self) -> live.Config:
        self.config_file.write_text(json.dumps(self.data))
        self.config_file.chmod(0o644)
        return live.load_config(self.config_file)

    def claims(self, **extra: Any) -> dict[str, Any]:
        config = self.config()
        now = int(self.auth_clock())
        return (
            dict(
                iss=config.endpoints.issuer,
                aud=config.endpoints.resource,
                sub=SUB_A,
                sid="one",
                azp="muse-connector",
                scope="kids.tools",
                iat=now,
                nbf=now,
                auth_time=now,
                exp=now + 300,
                acr="kids-mfa",
                amr=["pwd", "otp"],
            )
            | extra
        )

    def token(self, **extra: Any) -> str:
        header = dict(alg="EdDSA", kid="external", typ="at+jwt")
        return compact(header, self.claims(**extra), self.key)

    def introspection(self, port: int, *call: Any) -> Reply:
        self.calls.append((port, *call))
        return Reply(200, body=json.dumps(dict(active=self.active)).encode())


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


PREFIX = "/" + "A" * 43
MCP = PREFIX + "/mcp"
REALM = PREFIX + "/realms/silex-kids"
OIDC = REALM + "/.well-known/openid-configuration"
PROTOCOL = REALM + "/protocol/openid-connect/"
DCR = REALM + "/clients-registrations/openid-connect"
LOGIN = REALM + "/login-actions/authenticate"
RESOURCE = "/.well-known/oauth-protected-resource"
ORIGIN = "https://kids-harness.example.invalid"
HOST = ("Host", "kids-harness.example.invalid")
JSON = ("Content-Type", "application/json")


def rpc(method: str, **params: Any) -> bytes:
    return json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode()


def request(
    target: str = MCP,
    method: str = "POST",
    body: bytes | None = None,
    headers: tuple[tuple[str, str], ...] = (),
) -> EdgeRequest:
    body = (rpc("ping") if method == "POST" else b"") if body is None else body
    base: tuple[tuple[str, str], ...] = (HOST,)
    if method == "POST":
        base += (JSON, ("Content-Length", str(len(body))))
    return EdgeRequest(method, target, (*base, *headers), "127.0.0.1", body)


# Control directory


def test_control_labels(rig: Rig) -> None:
    now = rig.store.snapshot()
    assert (now.label, now.pending, now.opened) == ("OPEN", False, 1000)
    for name, label in [("CLOSED", "CLOSED"), ("KILL", "KILL"), ("LOCKDOWN", "LOCKDOWN")]:
        rig.mark(name)
        now = rig.store.snapshot()
        assert now.label == label and now.pending
    rig.mark("DISABLE-user-b")
    rig.mark("DISABLE-user-a", b"")
    assert rig.store.snapshot().disabled == (A, B)
    state = _State.decode(rig.store.read())
    assert state.marker == "LOCKDOWN" and state.disabled == [A, B] and state.pending
    with pytest.raises(PermissionError):
        rig.store.write(b"")


def remove(name: str) -> Callable[[Rig], None]:
    return lambda rig: (rig.control / name).unlink()


def link(rig: Rig) -> None:
    (rig.control / "KILL").symlink_to(rig.control / "STATE")


def link_directory(rig: Rig) -> None:
    real = rig.control.rename(rig.control.with_name("real"))
    rig.control.symlink_to(real)


@pytest.mark.parametrize(
    "damage",
    [
        remove("STATE"),
        remove("OPENED"),
        lambda rig: rig.mark("STATE", b"kids-harness-control v2\n"),
        lambda rig: rig.mark("STATE", VERSION + b"\n"),
        lambda rig: rig.mark("STATE", b""),
        lambda rig: rig.mark("OPENED", b"soon\n"),
        lambda rig: rig.mark("OPENED", b"0\n"),
        lambda rig: rig.mark("OPENED", b"1000"),
        lambda rig: rig.mark("OTHER"),
        lambda rig: rig.mark("DISABLE-unknown-user"),
        lambda rig: rig.mark("REVOKE-unknown-user", b"0" * 32 + b"\n"),
        lambda rig: rig.mark("REVOKE-all", b"1\n"),
        lambda rig: rig.mark("REVOKE-user-a", b"g" * 32 + b"\n"),
        lambda rig: rig.mark("WINDOW", b"2800\n"),
        lambda rig: rig.mark("WINDOW", b"2800 persistent\n"),
        lambda rig: rig.mark("WINDOW", b"persistent\n"),
        lambda rig: rig.mark("WINDOW", b"persistent \n"),
        lambda rig: rig.mark("WINDOW", b"persistent 0\n"),
        lambda rig: rig.mark("WINDOW", b"persistent -990\n"),
        lambda rig: rig.mark("WINDOW", b"persistent 990"),
        lambda rig: rig.mark("WINDOW", b"persistent 990\n\n"),
        lambda rig: rig.mark("WINDOW", b"persistent 990 public\n"),
        lambda rig: rig.mark("WINDOW", b"persistent staging\n"),
        lambda rig: rig.mark("WINDOW", b"PERSISTENT 990\n"),
        lambda rig: rig.mark("WINDOW", b"persistent 990\n2800 public\n"),
        lambda rig: rig.mark("HEARTBEAT", b"2800\n"),
        lambda rig: (rig.control / "STATE").chmod(0o664),
        lambda rig: (rig.control / "STATE").chmod(0),
        lambda rig: rig.control.chmod(0o777),
        lambda rig: rig.control.chmod(0),
        lambda rig: (rig.control / "KILL").mkdir(),
        lambda rig: os.mkfifo(rig.control / "KILL", 0o644),
        lambda rig: rig.control.rename(rig.control.with_name("moved")),
        link,
        link_directory,
    ],
)
def test_unusable_control_state_denies_everywhere(rig: Rig, damage: Callable) -> None:
    forward = Mock()
    edge = live.Edge(rig.config(), rig.store, log=Mock(), forward=forward, clock=rig.clock)
    authenticate = Mock()
    broker = live.Broker(rig.config(), rig.store, authenticate, Mock(), log=Mock(), clock=rig.clock)
    damage(rig)
    try:
        with pytest.raises(OSError):
            rig.store.snapshot()
        assert edge.respond(request()).status == 503
        assert broker.respond(request()).status == 503
        assert live.main(["edge", "--config", str(rig.config_file)], control_uid=UID) == 3
        forward.assert_not_called()
        authenticate.assert_not_called()
    finally:
        if not rig.control.is_symlink() and rig.control.exists():
            rig.control.chmod(0o755)


def test_marker_that_is_being_removed_is_no_damage(rig: Rig, monkeypatch: Any) -> None:
    """The helper removes markers while the services and the watchdog read them."""
    listing, looks = os.listdir, []

    def listdir(directory: int) -> list[str]:
        names = listing(directory)
        looks.append(names)
        if "KILL" in names and len(looks) == 1:
            (rig.control / "KILL").unlink()
        return names

    monkeypatch.setattr(os, "listdir", listdir)
    rig.mark("KILL")
    assert rig.store.snapshot().label == "OPEN" and len(looks) == 2
    # A marker that is still there counts at the first look.
    looks.append([])
    rig.mark("KILL")
    assert rig.store.snapshot().label == "KILL"
    # Names that never lead to a file end in an error, not in a loop.
    monkeypatch.setattr(os, "listdir", lambda directory: [*listing(directory), "LOCKDOWN"])
    with pytest.raises(FileNotFoundError):
        rig.store.snapshot()


def test_control_directory_needs_the_pinned_owner(rig: Rig) -> None:
    with pytest.raises(PermissionError):
        ControlDirectory(rig.control).snapshot()


def test_window_counts_from_reopen_not_from_restart(rig: Rig) -> None:
    def check(minutes: int = 30) -> None:
        ExposureWindow(rig.store, rig.clock, minutes).check()

    rig.arm(5000)
    for now in (1000, 2799.9):
        rig.now = now
        rig.arm(5000)
        check()
    for now in (2800, 999):
        rig.now = now
        rig.arm(5000)
        with denied(503):
            check()
    rig.now = 4999
    rig.arm(5000)
    check(0)
    with denied(503):
        check(1)
    (rig.control / "OPENED").unlink()
    rig.mark("CLOSED")
    with denied(503):
        check(0)
    for minutes in (-1, 31, True):
        with denied(403):
            check(minutes)


@pytest.mark.parametrize("minutes", [0, 30])
def test_window_needs_a_deadline_and_a_living_watchdog(rig: Rig, minutes: int) -> None:
    window = ExposureWindow(rig.store, rig.clock, minutes)

    def admitted() -> bool:
        try:
            window.check()
        except live.Denied as error:
            assert error.status == 503
            return False
        return True

    rig.now = 1100.5
    for deadline, beat, expected in [
        (2800, 1100, True),
        (2800, 1091, True),
        # Silent for more than ten seconds, or a beat from the future.
        (2800, 1090, False),
        (2800, 1101, False),
        # The armed deadline rules, even though REOPEN was a moment ago.
        (1101, 1100, True),
        (1100, 1100, False),
    ]:
        rig.arm(deadline, beat)
        assert admitted() is expected, (deadline, beat)
    # A heartbeat for another window proves nothing.
    rig.arm(2800)
    rig.mark("WINDOW", b"2801 staging\n")
    assert not admitted()
    for name in ("WINDOW", "HEARTBEAT"):
        rig.arm(2800)
        assert admitted()
        (rig.control / name).unlink()
        assert not admitted()


@pytest.mark.parametrize("minutes", [0, 1, 30])
def test_persistent_window_lives_by_the_heartbeat_alone(rig: Rig, minutes: int) -> None:
    window = ExposureWindow(rig.store, rig.clock, minutes)

    def admitted() -> bool:
        try:
            window.check()
        except live.Denied as error:
            assert error.status == 503
            return False
        return True

    # Neither thirty minutes nor window_minutes ends it.
    for now in (1001, 2799, 2800, 2801, 1000 + 400 * 86400):
        rig.now = now
        rig.persist()
        assert admitted(), now
    for armed, beat, expected in [
        (990, rig.now - 10, True),
        # A dead watchdog, or a beat from the future.
        (990, rig.now - 11, False),
        (990, rig.now + 1, False),
        # Armed after the last REOPEN, so nobody has opened this one.
        (1000, rig.now, True),
        (1001, rig.now, False),
    ]:
        rig.persist(armed, beat)
        assert admitted() is expected, (armed, beat)
    # A heartbeat for another window proves nothing.
    rig.persist()
    rig.mark("HEARTBEAT", b"991 %d\n" % rig.now)
    assert not admitted()
    for name in ("WINDOW", "HEARTBEAT"):
        rig.persist()
        assert admitted()
        (rig.control / name).unlink()
        assert not admitted()
    rig.now = 999
    rig.persist()
    assert not admitted()


def test_persistent_heartbeat_must_follow_arming_and_reopen(rig: Rig) -> None:
    window = ExposureWindow(rig.store, rig.clock, 30)
    rig.now = 1001
    for beat in (999, 1000):  # Fresh, but before arming or in the REOPEN second.
        rig.persist(1000, beat)
        with denied(503):
            window.check()
    rig.persist(1000, 1001)
    window.check()
    rig.now = 1011
    window.check()
    rig.now += 0.01
    with denied(503):
        window.check()


@pytest.mark.parametrize(
    "content, window",
    [
        (b"2800 staging\n", (2800, False, False, 2800)),
        (b"2800 public\n", (2800, True, False, 2800)),
        (b"persistent 990\n", (990, True, True, None)),
    ],
)
def test_window_marker(rig: Rig, content: bytes, window: tuple[Any, ...]) -> None:
    rig.mark("WINDOW", content)
    now = rig.store.snapshot().window
    assert now is not None
    assert (now.number, now.public, now.persistent, now.deadline) == window
    # Installations from before WO-11 know this pattern only. A marker that they do not know
    # makes their whole control state unreadable, which denies everything.
    old = re.fullmatch(rb"([1-9][0-9]{0,11}) (staging|public)\n", content)
    assert (old is None) is now.persistent


def test_stops_keep_their_meaning_in_a_persistent_window(rig: Rig) -> None:
    rig.data["window_minutes"] = 30
    app, front = broker(rig), edge(rig, Mock(return_value=Reply(200)))

    def statuses(sid: str = "one") -> tuple[int, int, int]:
        rig.persist()
        users = [call(app, rig, rpc("ping"), sid=sid, sub=sub)[0] for sub in (SUB_A, SUB_B)]
        return users[0], users[1], front.respond(request()).status

    rig.now += 5 * 3600
    assert statuses() == (200, 200, 200)
    for name in ("CLOSED", "KILL", "LOCKDOWN"):
        rig.mark(name)
        assert statuses() == (503, 503, 503)
        (rig.control / name).unlink()
    for name, expected in [("user-a", (403, 200, 200)), ("user-b", (200, 403, 200))]:
        rig.mark("DISABLE-" + name)
        assert statuses() == expected
        (rig.control / ("DISABLE-" + name)).unlink()
    assert statuses() == (200, 200, 200)


# Configuration


def test_shipped_example_is_valid() -> None:
    config = live.load_config(EXAMPLE)
    assert config.window_minutes == 30 and not config.funnel_overwrites_verified
    assert sorted(config.broker.subjects.values()) == [A, B]
    assert config.endpoints.resource == ORIGIN + MCP


@pytest.mark.parametrize(
    "path, value",
    [
        (("version",), 2),
        (("version",), True),
        (("extra",), 1),
        (("origin",), "https://kids-harness.example.invalid:8443"),
        (("origin",), "https://kids-harness.example.invalid:443"),
        (("origin",), "http://kids-harness.example.invalid"),
        (("origin",), "https://127.0.0.1"),
        (("prefix",), "short"),
        (("control_dir",), "relative/control"),
        (("control_dir",), "/a/../control"),
        (("window_minutes",), 31),
        (("window_minutes",), -1),
        (("window_minutes",), "30"),
        (("funnel_overwrites_verified",), "yes"),
        (("reviewed_routes",), {"/admin": ["GET"]}),
        (("reviewed_routes",), {"/realms/master/login-actions/authenticate": ["POST"]}),
        (("reviewed_routes",), {"/realms/silex-kids/login-actions/x": ["DELETE"]}),
        (("reviewed_routes",), {"/realms/silex-kids/login-actions/x": []}),
        (("reviewed_routes",), {"/realms/silex-kids/login-actions/../x": ["GET"]}),
        (("uids", "bot"), 1),
        (("uids", "owner"), 0),
        (("uids", "guest"), 9),
        (("broker", "subjects"), {SUB_A: A}),
        (("broker", "subjects"), {SUB_A: A, SUB_B: A}),
        (("broker", "subjects"), {SUB_A: A, SUB_B: 1}),
        (("broker", "subjects"), {SUB_A: A, " ": B}),
        (("broker", "clients"), []),
        (("broker", "clients"), ["kids-broker"]),
        (("broker", "approved_acr"), []),
        (("broker", "token_type"), "none"),
        (("broker", "database"), "authorization.db"),
        (("broker", "password"), "x"),
    ],
)
def test_invalid_config(rig: Rig, path: tuple[str, ...], value: object, capsys: Any) -> None:
    target = rig.data
    for name in path[:-1]:
        target = target[name]
    target[path[-1]] = value
    with pytest.raises(live.ConfigError):
        rig.config()
    assert live.main(["edge", "--config", str(rig.config_file), "--check-config"]) == 1
    output = capsys.readouterr()
    assert output.err.startswith("Invalid configuration: ") and "Traceback" not in output.err


def test_untrusted_config_files(rig: Rig, tmp_path: Path) -> None:
    rig.config()
    text = rig.config_file.read_text()
    for mode in (0o664, 0o646):
        rig.config_file.chmod(mode)
        with pytest.raises(live.ConfigError, match="permissions"):
            live.load_config(rig.config_file)
    rig.config_file.chmod(0o644)
    for bad in ('{"version":1,' + text[1:], text + "x", "[]", '{"a":NaN}', "\xff", " " * 200000):
        rig.config_file.write_text(bad, encoding="latin-1")
        with pytest.raises(live.ConfigError):
            live.load_config(rig.config_file)
    link = tmp_path / "link.json"
    link.symlink_to(EXAMPLE)
    for path in (link, tmp_path, tmp_path / "absent"):
        with pytest.raises(live.ConfigError):
            live.load_config(path)


def test_check_config_never_binds_or_writes(rig: Rig, monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setattr(live, "LoopbackServer", Mock(side_effect=AssertionError))
    rig.config()
    before = sorted(rig.private.iterdir())
    for command in ("edge", "broker"):
        args = [command, "--config", str(rig.config_file), "--check-config"]
        assert live.main(args, control_uid=UID) == 0
        assert "control state: OPEN" in capsys.readouterr().out
        rig.mark("KILL")
        assert live.main(args, control_uid=UID) == 0
        assert "control state: KILL" in capsys.readouterr().out
        # The default owner is root, so this directory cannot be trusted.
        assert live.main(args) == live.CONTROL_UNUSABLE
        assert "missing or malformed" in capsys.readouterr().out
        (rig.control / "KILL").unlink()
    assert sorted(rig.private.iterdir()) == before
    rig.write("introspection", "")
    assert live.main(args, control_uid=UID) == 1
    rig.data["uids"]["broker"] = UID + 1
    rig.config()
    # Skipped file checks are never reported as success, with or without usable controls.
    for uid in (UID, 0):
        assert live.main(args, control_uid=uid) == live.FILES_UNCHECKED
        assert "NOT CHECKED" in capsys.readouterr().out
    assert live.main(["edge", *args[1:]], control_uid=UID) == 0


@pytest.mark.parametrize(
    "extra, uid, message",
    [
        (["--host", "0.0.0.0"], UID, "127.0.0.1"),  # noqa: S104  # must be refused
        (["--host", "::1"], UID, "127.0.0.1"),
        (["--host", "localhost"], UID, "127.0.0.1"),
        (["--dcr-window-seconds", "601"], UID, "600"),
        (["--dcr-window-seconds", "60"], UID, "dcr_callbacks"),
        ([], UID + 1, "pinned broker account"),
    ],
)
def test_refuse_to_serve(
    rig: Rig, monkeypatch: Any, capsys: Any, extra: list[str], uid: int, message: str
) -> None:
    monkeypatch.setattr(live, "LoopbackServer", Mock(side_effect=AssertionError))
    rig.data["uids"]["broker"] = uid
    rig.config()
    args = ["edge", "--config", str(rig.config_file), *extra]
    assert live.main(args, control_uid=UID) == 1
    assert message in capsys.readouterr().err


# Edge routing, without sockets


def edge(rig: Rig, forward: Any, **options: Any) -> live.Edge:
    return live.Edge(
        rig.config(),
        rig.store,
        log=rig.events.append,
        forward=forward,
        clock=rig.clock,
        **options,
    )


@pytest.mark.parametrize(
    "target, method, port",
    [
        (MCP, "POST", 8791),
        (PREFIX + RESOURCE, "GET", 8791),
        (RESOURCE + MCP, "GET", 8791),
        (PROTOCOL + "auth?state=hidden", "GET", 8080),
        (PROTOCOL + "certs", "GET", 8080),
        (PROTOCOL + "token", "POST", 8080),
        (PROTOCOL + "revoke", "POST", 8080),
        (LOGIN, "GET", 8080),
        (LOGIN, "POST", 8080),
        (REALM + "/login-actions/action-token?key=hidden", "GET", 8080),
    ],
)
def test_allowed_routes(rig: Rig, target: str, method: str, port: int) -> None:
    forward = Mock(return_value=Reply(200, body=b"ok"))
    app = edge(rig, forward)
    assert app.respond(request(target, method)).body == b"ok"
    assert forward.call_args.args[:3] == (port, method, target)
    assert "hidden" not in app.label(target) and "A" * 43 not in app.label(target)


@pytest.mark.parametrize(
    "target, method, status",
    [
        ("/", "GET", 400),
        (PREFIX, "GET", 404),
        (PREFIX + "/admin", "GET", 404),
        (PREFIX + "/admin/master/console", "GET", 404),
        (PREFIX + "/realms/master/protocol/openid-connect/token", "POST", 404),
        (PROTOCOL + "token/introspect", "POST", 404),
        (PROTOCOL + "userinfo", "GET", 404),
        (REALM + "/account", "GET", 404),
        (PREFIX + "/metrics", "GET", 404),
        ("//" + MCP, "POST", 400),
        (PREFIX + "/%6dcp", "POST", 400),
        (PREFIX + "/x/../mcp", "POST", 400),
        ("http://other.invalid" + MCP, "POST", 400),
        (MCP, "GET", 405),
        (MCP, "DELETE", 405),
        (PROTOCOL + "auth", "POST", 405),
        (DCR, "POST", 403),
    ],
)
def test_denied_routes_never_reach_upstream(
    rig: Rig, target: str, method: str, status: int
) -> None:
    forward = Mock()
    app = edge(rig, forward)
    assert app.respond(request(target, method)).status == status
    forward.assert_not_called()
    if status in (400, 404):
        assert app.label(target) == "[unlisted]"


def test_forwarded_request_is_rebuilt(rig: Rig) -> None:
    forward = Mock(return_value=Reply(200))
    app = edge(rig, forward)
    extra = (
        ("X-Forwarded-For", "192.0.2.9"),
        ("X-Forwarded-Host", "other.invalid"),
        ("X-Forwarded-Proto", "http"),
        ("Forwarded", "for=192.0.2.9"),
        ("Tailscale-User-Login", "hidden"),
        ("Cookie", "KC=hidden"),
        ("Authorization", "Bearer token"),
    )
    app.respond(request(headers=extra))
    names = [name for name, _ in forward.call_args.args[3]]
    assert names == ["Host", "Content-Type", "Content-Length", "Authorization"]
    app.respond(request(LOGIN, headers=extra))
    assert ("Cookie", "KC=hidden") in forward.call_args.args[3]
    for bad in ((HOST,), (("Origin", "https://other.invalid"),), (("Transfer-Encoding", "x"),)):
        assert app.respond(request(headers=bad)).status in (400, 403)
    assert app.respond(request(body=b"x" * (128 * 1024 + 1))).status == 413
    assert forward.call_count == 2


def test_control_state_is_read_for_every_request(rig: Rig) -> None:
    forward = Mock(return_value=Reply(200))
    app = edge(rig, forward)
    assert app.respond(request()).status == 200
    for name in ("CLOSED", "KILL", "LOCKDOWN"):
        rig.mark(name)
        assert app.respond(request()).status == 503
        (rig.control / name).unlink()
        assert app.respond(request()).status == 200
    # A disabled user does not close the edge for the other one.
    rig.mark("DISABLE-user-a")
    assert app.respond(request()).status == 200
    count = forward.call_count
    rig.now += 1800
    assert app.respond(request()).status == 503
    assert forward.call_count == count


def test_responses_are_filtered(rig: Rig) -> None:
    forward = Mock()
    app = edge(rig, forward)
    cookies = (("Set-Cookie", "a=1"), ("Set-Cookie", "b=2"))
    forward.return_value = Reply(
        302, (("Server", "x"), ("Via", "y"), ("X-Internal", "z"), *cookies)
    )
    assert app.respond(request(LOGIN)).headers == cookies
    for value, status in [
        (ORIGIN + PREFIX, 302),
        ("https://callback.invalid/code?code=1", 302),
        (LOGIN, 302),
        ("http://127.0.0.1:8080/", 502),
        ("//other.invalid/", 502),
        ("javascript:x", 502),
    ]:
        forward.return_value = Reply(302, (("location", value),))
        reply = app.respond(request(LOGIN))
        assert reply.status == status
        app.policy._limiter._login.clear()
    for error in (ConnectionRefusedError, TimeoutError, live.HTTPException):
        forward.side_effect = error
        assert app.respond(request()).status == 502


def test_discovery_is_projected(rig: Rig) -> None:
    config = rig.config()
    document = {
        "issuer": config.endpoints.issuer,
        "token_endpoint": "http://127.0.0.1:8080/x",
        "introspection_endpoint": "http://127.0.0.1:8080/y",
        "registration_endpoint": "http://127.0.0.1:8080/z",
        "code_challenge_methods_supported": ["S256"],
    }
    forward = Mock(return_value=Reply(200, body=json.dumps(document).encode()))
    app = edge(rig, forward)
    for target in (OIDC, "/.well-known/oauth-authorization-server" + REALM):
        reply = app.respond(request(target, "GET"))
        assert forward.call_args.args[:3] == (8080, "GET", OIDC)
        assert reply.status == 200 and b"127.0.0.1" not in reply.body
        result = json.loads(reply.body)
        assert result["token_endpoint"] == ORIGIN + PROTOCOL + "token"
        assert result["code_challenge_methods_supported"] == ["S256"]
        assert "registration_endpoint" not in result
    for body in (b"{}", b"[]", b"x", json.dumps(document | dict(issuer="http://x")).encode()):
        forward.return_value = Reply(200, body=body)
        assert app.respond(request(OIDC, "GET")).status == 502


def test_registration_window(rig: Rig, monkeypatch: Any) -> None:
    now = [50.0]
    monkeypatch.setattr(live, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    callback = "https://callback.invalid/code"
    rig.data["dcr_callbacks"] = [callback]
    forward = Mock(return_value=Reply(201))
    metadata = dict(
        redirect_uris=[callback],
        token_endpoint_auth_method="none",  # noqa: S106  # public client metadata
        grant_types=["authorization_code"],
        response_types=["code"],
        scope="kids.tools",
    )
    app = edge(rig, forward, dcr_seconds=600)
    for change in (dict(redirect_uris=["https://other.invalid/"]), dict(scope="*"), dict(x=1)):
        body = json.dumps(metadata | change).encode()
        assert app.respond(request(DCR, body=body)).status == 403
    for body in (b"[]", b"{", b'{"a":1,"a":2}'):
        assert app.respond(request(DCR, body=body)).status == 400
    forward.assert_not_called()
    good = request(DCR, body=json.dumps(metadata).encode())
    assert app.respond(good).status == 201
    assert dict(event="client_registration_forwarded") in rig.events
    # One registration per window, and none after it.
    assert app.respond(good).status == 403
    app = edge(rig, forward, dcr_seconds=600)
    now[0] += 600
    assert app.respond(good).status == 403
    assert forward.call_count == 1


# Broker


def broker(rig: Rig) -> live.Broker:
    config = rig.config()
    service = live.build_service(config, rig.introspection, clock=lambda: rig.auth_clock())
    app = live.Broker(
        config,
        rig.store,
        service.authenticate,
        service.apply_stops,
        log=rig.events.append,
        clock=rig.clock,
    )
    app.service = service  # type: ignore[attr-defined]
    return app


def bearer(token: str) -> tuple[tuple[str, str], ...]:
    return (("Authorization", "Bearer " + token),)


def test_metadata_and_challenge(rig: Rig) -> None:
    app = broker(rig)
    for target in (PREFIX + RESOURCE, RESOURCE + MCP):
        reply = app.respond(request(target, "GET"))
        assert json.loads(reply.body)["resource"] == ORIGIN + MCP
        assert app.respond(request(target)).status == 405
    reply = app.respond(request())
    challenge = dict(reply.headers)["WWW-Authenticate"]
    assert reply.status == 401 and not reply.body
    assert f'resource_metadata="{ORIGIN}{RESOURCE}{MCP}"' in challenge
    assert "error" not in challenge
    for headers in (
        bearer("bad"),
        (("Authorization", "Basic x"),),
        (("Authorization", "Bearer  x"),),
        bearer(rig.token()) * 2,
    ):
        reply = app.respond(request(headers=headers))
        assert reply.status == 401
        assert 'error="invalid_token"' in dict(reply.headers)["WWW-Authenticate"]
    assert app.respond(request(MCP, "GET")).status == 405
    assert app.respond(request(MCP + "?x=1")).status == 404
    assert app.respond(request("/other")).status == 404


def call(app: live.Broker, rig: Rig, body: bytes, **claims: Any) -> tuple[int, Any]:
    reply = app.respond(request(body=body, headers=bearer(rig.token(**claims))))
    return reply.status, json.loads(reply.body) if reply.body else None


def test_only_authenticated_ping_is_exposed(rig: Rig) -> None:
    app = broker(rig)
    status, data = call(app, rig, rpc("initialize", protocolVersion="2025-11-25"))
    assert status == 200 and data["result"]["serverInfo"]["name"] == "kids-harness"
    status, data = call(app, rig, rpc("tools/list"))
    assert [tool["name"] for tool in data["result"]["tools"]] == ["ping"]
    status, data = call(app, rig, rpc("tools/call", name="ping", arguments={}))
    assert data["result"]["content"][0]["text"].startswith("pong ")
    for name in ("echo", "ask", "start_task", "new_project"):
        status, data = call(app, rig, rpc("tools/call", name=name, arguments={"text": "x"}))
        assert data["error"]["code"] == -32602 and "result" not in data
    assert call(app, rig, b"{")[1]["error"]["code"] == -32700
    assert call(app, rig, b"[]")[1]["error"]["code"] == -32600
    notification = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
    assert call(app, rig, notification) == (202, None)
    # Introspection stays on loopback and uses the confidential client.
    port, method, target, headers, body = rig.calls[0]
    assert (port, method, target) == (8080, "POST", PROTOCOL + "token/introspect")
    assert dict(headers)["Authorization"].startswith("Basic ") and b"token=" in body


@pytest.mark.parametrize(
    "claims, status",
    [
        (dict(sub="sub-unknown"), 403),
        (dict(azp="kids-broker"), 401),
        (dict(azp="other"), 401),
        (dict(aud="account"), 401),
        (dict(iss="https://other.invalid"), 401),
        (dict(scope="openid kids.tools"), 403),
        (dict(acr="1"), 403),
        (dict(amr=["pwd"]), 403),
        (dict(exp=lambda: int(time.time()) + 3000), 401),
        (dict(auth_time=None), 401),
        (dict(auth_time=lambda: int(time.time()) + 60), 401),
    ],
)
def test_token_requirements(rig: Rig, claims: dict[str, Any], status: int) -> None:
    # Times are relative to the test itself, not to its collection minutes earlier.
    claims = {name: value() if callable(value) else value for name, value in claims.items()}
    assert call(broker(rig), rig, rpc("ping"), **claims)[0] == status


def test_token_without_a_sign_in_time_is_refused(rig: Rig) -> None:
    # Otherwise a refreshed token of a session from before a stop could pass as new.
    app = broker(rig)
    for name, status in [("nbf", 200), ("auth_time", 401)]:
        claims = rig.claims()
        del claims[name]
        token = compact(dict(alg="EdDSA", kid="external", typ="at+jwt"), claims, rig.key)
        assert app.respond(request(headers=bearer(token))).status == status


def test_broker_follows_controls_and_sessions(rig: Rig) -> None:
    app = broker(rig)
    ping = rpc("ping")
    assert call(app, rig, ping)[0] == 200
    rig.mark("DISABLE-user-a")
    assert call(app, rig, ping)[0] == 403
    assert call(app, rig, ping, sub=SUB_B, sid="two")[0] == 200
    (rig.control / "DISABLE-user-a").unlink()
    rig.active = False
    assert call(app, rig, ping)[0] == 401
    rig.active = True
    rig.mark("KILL")
    before = len(rig.calls)
    assert call(app, rig, ping)[0] == 503
    assert app.respond(request(PREFIX + RESOURCE, "GET")).status == 503
    assert len(rig.calls) == before
    (rig.control / "KILL").unlink()
    app.service.close()
    assert call(app, rig, ping)[0] == 503


def test_revocation_survives_a_restart(rig: Rig) -> None:
    app = broker(rig)
    app.service.emergency_revoke(A)
    app.service.close()
    app = broker(rig)
    assert call(app, rig, rpc("ping"))[0] == 403
    assert call(app, rig, rpc("ping"), sub=SUB_B, sid="two")[0] == 200


def revocations(app: live.Broker) -> list[tuple[str, int, str]]:
    query = "SELECT p, epoch, reason FROM revocations ORDER BY p, epoch"
    return app.service._db.execute(query).fetchall()  # type: ignore[attr-defined]


ONE, TWO = "1" * 32, "2" * 32


@pytest.mark.parametrize("marker", ["KILL", "LOCKDOWN", "DISABLE-user-a"])
def test_stop_revokes_once_and_needs_a_fresh_sign_in(rig: Rig, marker: str) -> None:
    everyone = not marker.startswith("DISABLE-")
    now = [5000]
    rig.auth_clock = lambda: now[0]
    app = broker(rig)
    ping = rpc("ping")
    other = dict(sub=SUB_B, sid="two")
    signed_in = dict(auth_time=5000)
    assert call(app, rig, ping, **signed_in)[0] == 200
    assert call(app, rig, ping, **other, **signed_in)[0] == 200
    now[0] += 10
    rig.stop(marker, ONE)
    for _ in range(3):
        assert call(app, rig, ping, **signed_in)[0] == (503 if everyone else 401)
    # A new sign-in does not help while the marker stands.
    now[0] += 1
    assert call(app, rig, ping, sid="early", auth_time=5011)[0] == (503 if everyone else 403)
    reason = "kill" if everyone else "disabled"
    expected = [(p, 1, reason) for p in ((A, B) if everyone else (A,))]
    assert revocations(app) == expected
    scope = "all" if everyone else A
    assert rig.events.count(dict(event="revoked", scopes=[scope])) == 1
    # The owner clears the marker. The generation stays, and so does the revocation.
    (rig.control / marker).unlink()
    now[0] += 10
    for restarted in (False, True):
        if restarted:
            app.service.close()  # type: ignore[attr-defined]
            app = broker(rig)
        # A refreshed token of the old session is no fresh authorization.
        assert call(app, rig, ping, **signed_in)[0] == 401
        assert call(app, rig, ping, sid="unseen", **signed_in)[0] == 401
        status = call(app, rig, ping, **other, **signed_in)[0]
        assert status == (401 if everyone else 200)
        assert call(app, rig, ping, sid="fresh", auth_time=5015)[0] == 200
        assert revocations(app) == expected
    # The next stop is a new generation.
    rig.stop(marker, TWO)
    app.sync()
    assert len(revocations(app)) == 2 * len(expected)


@pytest.mark.parametrize("marker", ["KILL", "LOCKDOWN", "DISABLE-user-a"])
def test_stop_during_a_broker_outage_still_revokes(rig: Rig, marker: str) -> None:
    now = [5000]
    rig.auth_clock = lambda: now[0]
    app = broker(rig)
    assert call(app, rig, rpc("ping"), auth_time=5000)[0] == 200
    app.service.close()  # type: ignore[attr-defined]
    # Two stops, both cleared again before the broker comes back.
    for generation in (ONE, TWO):
        rig.stop(marker, generation)
        (rig.control / marker).unlink()
    now[0] += 10
    app = broker(rig)
    assert call(app, rig, rpc("ping"), auth_time=5000)[0] == 401
    assert [row[:2] for row in revocations(app) if row[0] == A] == [(A, 1)]
    now[0] += 10
    assert call(app, rig, rpc("ping"), sid="fresh", auth_time=5015)[0] == 200


def test_failed_revocation_denies_until_it_succeeds(rig: Rig, monkeypatch: Any) -> None:
    app = broker(rig)
    service = app.service  # type: ignore[attr-defined]
    ping = rpc("ping")
    assert call(app, rig, ping)[0] == 200
    rig.stop("KILL", ONE)
    (rig.control / "KILL").unlink()
    # The marker is gone already, so only the failed revocation can deny.
    with monkeypatch.context() as patch:
        patch.setattr(service, "_revoke", Mock(side_effect=live.sqlite3.OperationalError))
        for target, method in ((MCP, "POST"), (PREFIX + RESOURCE, "GET")):
            headers = bearer(rig.token())
            body = ping if method == "POST" else b""
            assert app.respond(request(target, method, body, headers)).status == 503
        assert revocations(app) == []
    assert call(app, rig, ping)[0] == 401
    assert len(revocations(app)) == 2
    for error in (ValueError, live.Denied):
        app._apply_stops = Mock(side_effect=error)
        assert app.respond(request()).status == 503


def test_follower_applies_stops_without_requests(rig: Rig, monkeypatch: Any) -> None:
    monkeypatch.setattr(live, "STOP_POLL_SECONDS", 0.01)
    app = broker(rig)
    done = threading.Event()
    thread = threading.Thread(target=app.follow, args=(done,))

    def wait_for(event: dict[str, object]) -> None:
        end = time.monotonic() + 5
        while event not in rig.events and time.monotonic() < end:
            time.sleep(0.005)
        assert rig.events.count(event) == 1

    rig.stop("DISABLE-user-b", ONE)
    thread.start()
    try:
        wait_for(dict(event="revoked", scopes=[B]))
        rig.mark("STATE", b"damaged\n")
        wait_for(dict(event="revocation_failed"))
        rig.mark("STATE", VERSION)
        rig.stop("KILL", TWO)
        wait_for(dict(event="revoked", scopes=["all"]))
    finally:
        done.set()
        thread.join(5)
    assert not thread.is_alive()
    assert revocations(app) == [(A, 1, "kill"), (B, 1, "disabled"), (B, 2, "kill")]


@pytest.mark.parametrize("reply", [Reply(500), Reply(200, body=b"[]"), Reply(200, body=b"x")])
def test_failed_introspection_denies(rig: Rig, reply: Reply) -> None:
    rig.introspection = lambda *call: reply  # type: ignore[method-assign]
    assert call(broker(rig), rig, rpc("ping"))[0] == 503


@pytest.mark.parametrize(
    "damage, message",
    [
        (lambda r: r.write("introspection", " \n"), "introspection secret"),
        (lambda r: (r.private / "introspection").chmod(0o640), "introspection secret"),
        (lambda r: (r.private / "introspection").unlink(), "introspection secret"),
        (lambda r: r.write("jwks.json", "{}"), "signing key"),
        (lambda r: r.write("jwks.json", '{"keys":[{"use":"enc"}]}'), "signing key"),
        (lambda r: r.write("jwks.json", '{"keys":[{"use":"sig","kid":"x"}]}'), "JWKS"),
        (lambda r: r.write("jwks.json", "x"), "JWKS"),
        (lambda r: r.private.chmod(0o755), "database directory"),
        (lambda r: (r.private / "authorization.db").mkdir(), "database"),
    ],
)
def test_broker_refuses_unusable_inputs(rig: Rig, damage: Callable, message: str) -> None:
    config = rig.config()
    damage(rig)
    with pytest.raises(live.ConfigError, match=message) as error:
        live.build_service(config)
    assert SECRET not in str(error.value)


# Transport


@contextmanager
def serving(app: Any, log: Any = None, **options: Any) -> Iterator[int]:
    server = LoopbackServer(app, log or Mock(), port=0, **options)
    thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.01))
    thread.start()
    try:
        assert server.server_address[0] == "127.0.0.1"
        yield server.server_address[1]
    finally:
        server.shutdown()
        thread.join(2)
        server.server_close()


def raw(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(data)
        result = b""
        while chunk := client.recv(65536):
            result += chunk
        return result


def echo(**fields: Any) -> Any:
    respond = Mock(side_effect=lambda r: Reply(200, (("X-Method", r.method),), r.body))
    return SimpleNamespace(respond=respond, label=lambda target: "[route]", **fields)


HEAD = b"POST /x HTTP/1.1\r\nHost: h\r\n"


@pytest.mark.parametrize(
    "data, status",
    [
        (HEAD + b"Content-Length: 2\r\n\r\nok", 200),
        (HEAD + b"Content-Length: 2\r\n\r\nok!", 400),
        (HEAD + b"\r\nextra", 400),
        (HEAD + b" folded: x\r\n\r\n", 400),
        (HEAD + b"Name : x\r\n\r\n", 400),
        (HEAD + b"no-colon\r\n\r\n", 400),
        (HEAD + b"A: b\nTransfer-Encoding: chunked\r\n\r\n", 400),
        (HEAD + b"A: b\rc\r\n\r\n", 400),
        (b"POST /x HTTP/1.0\r\n\r\n", 400),
        (b"POST  /x HTTP/1.1\r\n\r\n", 400),
        (b"post /x HTTP/1.1\r\n\r\n", 400),
        (b"\r\n\r\n", 400),
        (HEAD + b"A: " + b"x" * 70000 + b"\r\n\r\n", 431),
    ],
)
def test_framing(data: bytes, status: int) -> None:
    app = echo()
    with serving(app) as port:
        reply = raw(port, data)
    assert reply.startswith(b"HTTP/1.1 %d " % status)
    assert b"\r\nConnection: close\r\n" in reply and b"Server" not in reply
    assert app.respond.called is (status == 200)


@pytest.mark.parametrize(
    "extra", [b"Content-Length: 999999", b"Content-Length: 1\r\nContent-Length: 1", b"TE: x"]
)
def test_unusable_length_reaches_policy_without_a_body(extra: bytes) -> None:
    app = echo()
    with serving(app) as port:
        raw(port, HEAD + extra + b"\r\n\r\n")
    assert app.respond.call_args.args[0].body == b""


def test_transport_limits() -> None:
    log = Mock()
    gate = threading.Event()
    app = echo()
    app.respond = Mock(side_effect=lambda r: gate.wait(5) and Reply(200))
    with serving(app, log, connections=1) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as first:
            first.sendall(HEAD + b"\r\n")
            end = time.monotonic() + 5
            while not app.respond.called and time.monotonic() < end:
                time.sleep(0.005)
            assert raw(port, b"").startswith(b"HTTP/1.1 503 ")
            gate.set()
            assert first.recv(100).startswith(b"HTTP/1.1 200 ")
    with serving(app, log, seconds=0.1) as port:
        assert raw(port, HEAD).startswith(b"HTTP/1.1 408 ")
    app.respond = Mock(side_effect=RuntimeError("hidden"))
    with serving(app, log) as port:
        reply = raw(port, HEAD + b"\r\n")
    assert reply.startswith(b"HTTP/1.1 500 ") and b"hidden" not in reply
    assert "hidden" not in str(log.call_args_list)


@pytest.mark.parametrize("host", ["0.0.0.0", "", "::", "localhost", "192.0.2.1"])  # noqa: S104
def test_server_refuses_other_binds(host: str) -> None:
    with pytest.raises(ValueError):
        LoopbackServer(echo(), Mock(), port=0, host=host)


def test_forward_is_bounded(monkeypatch: Any) -> None:
    app = echo()
    with serving(app) as port:
        reply = live_http.forward(
            port, "POST", "/x?y=1", (("Host", "h"), CL := ("Content-Length", "2")), b"ok"
        )
        assert reply.status == 200 and reply.body == b"ok"
        seen = app.respond.call_args.args[0]
        assert seen.headers == (("Host", "h"), CL, ("Connection", "close"))
        monkeypatch.setattr(live_http, "RESPONSE_LIMIT", 1)
        with denied(502):
            live_http.forward(port, "POST", "/x", (CL,), b"ok")


def test_whole_chain(rig: Rig, monkeypatch: Any, capsys: Any) -> None:
    """Client, edge, broker and introspection over real loopback sockets."""
    rig.now = time.time()
    rig.reopen()
    config = rig.config()
    keycloak = SimpleNamespace(
        label=lambda target: "[keycloak]",
        respond=lambda r: Reply(200, body=json.dumps(dict(active=rig.active)).encode()),
    )
    service = live.build_service(config)
    log = live.logger("test", config.endpoints.prefix)
    backend = live.Broker(config, rig.store, service.authenticate, service.apply_stops, log=log)
    front = live.Edge(config, rig.store, log=log)
    token = rig.token()

    def send(*headers: tuple[str, str]) -> bytes:
        lines = [f"{k}: {v}" for k, v in request(headers=headers).headers]
        head = "\r\n".join([f"POST {MCP} HTTP/1.1", *lines])
        return raw(edge_port, head.encode() + b"\r\n\r\n" + rpc("ping"))

    with serving(keycloak) as keycloak_port, serving(backend, log) as broker_port:
        monkeypatch.setattr(live, "KEYCLOAK_PORT", keycloak_port)
        monkeypatch.setattr(live, "BROKER_PORT", broker_port)
        with serving(front, log) as edge_port:
            reply = send(*bearer(token))
            assert reply.startswith(b"HTTP/1.1 200 ") and b'"result": {}' in reply
            reply = send()
            assert reply.startswith(b"HTTP/1.1 401 ") and b"resource_metadata=" in reply
            rig.active = False
            assert send(*bearer(token)).startswith(b"HTTP/1.1 401 ")
            rig.active = True
            rig.mark("KILL")
            assert send(*bearer(token)).startswith(b"HTTP/1.1 503 ")
    service.close()
    output = capsys.readouterr().err
    assert '"status": 200' in output and "/mcp" in output
    for private in (token, config.endpoints.prefix, SECRET, SUB_A):
        assert private not in output


def test_log_is_capped_and_redacted(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setattr(live, "LOG_LINES_PER_MINUTE", 3)
    log = live.logger("edge", "PRIVATE")
    for _ in range(10):
        log({"event": "x", "route": "/PRIVATE/mcp", "token": "hidden", "status_code": 503})
    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert [line["event"] for line in lines] == ["x", "x", "log_capped"]
    assert lines[0]["token"] == MASK and lines[0]["status_code"] == 503
    assert "PRIVATE" not in str(lines)


@pytest.mark.parametrize("command", ["edge", "broker"])
def test_process_starts_and_stops_on_sigterm(rig: Rig, command: str) -> None:
    rig.config()
    code = (
        "import sys; from dontpanic_orchestrate.muse_broker import live; "
        "live.EDGE_PORT = live.BROKER_PORT = 0; "
        "sys.exit(live.main(sys.argv[2:], control_uid=int(sys.argv[1])))"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(UID), command, "--config", str(rig.config_file)],
        cwd=SCRIPTS,
        env=os.environ | {"PYTHONPATH": str(SCRIPTS)},
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stderr is not None
        line = json.loads(process.stderr.readline())
        assert line["event"] == "serving" and line["service"] == command
        process.send_signal(signal.SIGTERM)
        assert process.wait(10) == 0
    finally:
        process.kill()
        process.communicate()


def test_edge_process_loads_no_signing_code() -> None:
    code = (
        "import sys; import dontpanic_orchestrate.muse_broker.live; "
        "sys.exit(any(m.split('.')[0] == 'cryptography' for m in sys.modules))"
    )
    env = os.environ | {"PYTHONPATH": str(SCRIPTS)}
    assert subprocess.run([sys.executable, "-c", code], env=env, cwd=SCRIPTS).returncode == 0

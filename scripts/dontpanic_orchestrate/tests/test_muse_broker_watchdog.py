"""Decision logic of the root watchdog. No Tailscale, no helper and no privileges here."""

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import funnel_watchdog
from dontpanic_orchestrate.muse_broker.control_directory import (
    VERSION,
    ControlDirectory,
    ExposureWindow,
)
from dontpanic_orchestrate.muse_broker.funnel_watchdog import FunnelWatchdog
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")

UID = os.geteuid()
DEADLINE = 2800


class Rig:
    def __init__(self, root: Path) -> None:
        self.control = root / "control"
        self.control.mkdir(mode=0o755)
        self.now = 1000.0
        self.uptime = 50.0
        self.mapped = Mock(return_value=False)
        self.closes = True
        self.expired = 0
        self.events: list[str] = []
        self.mark("STATE", VERSION)
        self.mark("CLOSED", b"CLOSED\n")
        self.dog = self.start()

    def start(self) -> FunnelWatchdog:
        self.dog = FunnelWatchdog(
            self.control,
            owner_uid=UID,
            clock=lambda: self.now,
            monotonic=lambda: self.uptime,
            mapped=self.mapped,
            expire=self.expire,
            log=self.events.append,
        )
        return self.dog

    def mark(self, name: str, content: bytes) -> None:
        (self.control / name).write_bytes(content)
        (self.control / name).chmod(0o644)

    def expire(self) -> None:
        """Stands in for the helper's EXPIRE, which writes KILL even if Funnel stays on."""
        self.expired += 1
        self.mark("KILL", b"KILL\n")
        if not self.closes:
            raise OSError
        for name in ("WINDOW", "HEARTBEAT"):
            (self.control / name).unlink(missing_ok=True)

    def arm(self, mode: str = "public", deadline: int = DEADLINE) -> None:
        self.mark("WINDOW", b"%d %s\n" % (deadline, mode.encode()))

    def tick(self, seconds: float = 0) -> None:
        self.now += seconds
        self.uptime += seconds
        self.dog.tick()

    def guarded(self, mode: str = "public") -> None:
        """Bring an armed and adopted window into being."""
        self.tick()
        self.arm(mode)
        self.tick(2)
        assert self.heartbeat == (DEADLINE, int(self.now)) and not self.expired

    @property
    def heartbeat(self) -> tuple[int, int] | None:
        return ControlDirectory(self.control, UID).snapshot().heartbeat

    @property
    def names(self) -> set[str]:
        return set(os.listdir(self.control))


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


def test_idle_watchdog_does_nothing(rig: Rig) -> None:
    for _ in range(3):
        rig.tick(2)
    # Not even an unreadable state matters, because the services deny on their own.
    rig.mark("STATE", b"damaged\n")
    rig.tick(2)
    assert not rig.expired and rig.names == {"STATE", "CLOSED"}
    rig.mapped.assert_not_called()


@pytest.mark.parametrize("mode", ["staging", "public"])
def test_window_lives_until_its_deadline_only(rig: Rig, mode: str) -> None:
    rig.guarded(mode)
    window = ExposureWindow(ControlDirectory(rig.control, UID), lambda: rig.now, 30)
    rig.mark("OPENED", b"1002\n")
    while rig.now < DEADLINE - 2:
        rig.tick(2)
        window.check()
    assert rig.now == DEADLINE - 2 and not rig.expired
    rig.tick(2)
    assert rig.expired == 1 and rig.names == {"STATE", "CLOSED", "OPENED", "KILL"}
    with pytest.raises(Denied):
        window.check()
    rig.tick(2)
    assert rig.expired == 1
    assert rig.events == ["armed_" + mode, "closed"]


def unreadable(rig: Rig) -> None:
    rig.mark("STATE", b"damaged\n")


def broken_clock(rig: Rig) -> None:
    rig.now = float("nan")


@pytest.mark.parametrize(
    "fault",
    [
        # The deadline is immutable. Any other window file ends this one.
        lambda rig: rig.arm(deadline=DEADLINE + 1),
        lambda rig: rig.arm(deadline=DEADLINE - 1),
        lambda rig: rig.arm("staging"),
        lambda rig: rig.mark("WINDOW", b"soon public\n"),
        lambda rig: (rig.control / "WINDOW").unlink(),
        lambda rig: (rig.control / "WINDOW").chmod(0o666),
        unreadable,
        broken_clock,
        # The watchdog slept, hung or lost its clock.
        lambda rig: setattr(rig, "now", rig.now + 10.1),
        lambda rig: setattr(rig, "now", rig.now - 1),
        # Setting the wall clock back gains no time against the monotonic deadline.
        lambda rig: setattr(rig, "uptime", rig.uptime + 1800),
        lambda rig: setattr(rig.mapped, "side_effect", subprocess.TimeoutExpired("x", 4)),
        lambda rig: setattr(rig.mapped, "side_effect", OSError),
    ],
)
def test_every_fault_closes_the_window(rig: Rig, fault: Callable[[Rig], Any]) -> None:
    rig.guarded()
    fault(rig)
    rig.dog.tick()
    assert rig.expired == 1 and "KILL" in rig.names


def test_short_pause_is_tolerated(rig: Rig) -> None:
    rig.guarded()
    rig.tick(10)
    assert not rig.expired


@pytest.mark.parametrize("answer", [True, None])
def test_staging_never_becomes_public(rig: Rig, answer: object) -> None:
    rig.guarded("staging")
    rig.mapped.return_value = answer
    rig.tick(2)
    assert rig.expired == 1


def test_public_window_may_have_a_mapping(rig: Rig) -> None:
    rig.guarded()
    rig.mapped.return_value = True
    rig.tick(2)
    assert not rig.expired


def test_restart_closes_a_window_it_did_not_see_being_armed(rig: Rig) -> None:
    rig.guarded()
    rig.start()
    rig.tick(1)
    assert rig.expired == 1
    # The new process is fit for the next window.
    (rig.control / "KILL").unlink()
    rig.arm(deadline=DEADLINE - 100)
    rig.tick(1)
    assert rig.expired == 1 and rig.heartbeat == (DEADLINE - 100, int(rig.now))


@pytest.mark.parametrize("leftover", [unreadable, lambda rig: rig.mark("HEARTBEAT", b"1 1\n")])
def test_restart_finishes_an_interrupted_closure(rig: Rig, leftover: Callable) -> None:
    leftover(rig)
    rig.tick()
    assert rig.expired == 1


@pytest.mark.parametrize("deadline", [999, 1000, 2803])
def test_window_outside_thirty_minutes_is_never_adopted(rig: Rig, deadline: int) -> None:
    rig.tick()
    rig.arm(deadline=deadline)
    rig.tick(2)
    assert rig.expired == 1 and "HEARTBEAT" not in rig.names


def test_unconfirmed_closure_is_retried_until_it_succeeds(rig: Rig) -> None:
    rig.guarded()
    beat = rig.heartbeat
    rig.closes = False
    rig.now = rig.uptime = DEADLINE
    for count in range(1, 4):
        rig.tick(2)
        assert rig.expired == count and "WINDOW" in rig.names
        # A tripped window never beats again, whatever the clock says.
        assert rig.heartbeat == beat
    rig.now, rig.uptime = 1010, 60
    rig.tick(2)
    assert rig.expired == 4 and rig.heartbeat == beat
    rig.closes = True
    rig.tick(2)
    rig.tick(2)
    assert rig.expired == 5 and "WINDOW" not in rig.names
    assert rig.events == ["armed_public", "closure_failed", "closed"]


def test_unwritable_heartbeat_closes(rig: Rig, tmp_path: Path) -> None:
    rig.guarded()
    # Only the parent directory holds the temporary file.
    tmp_path.chmod(0o500)
    try:
        for _ in range(5):
            rig.tick(2)
            assert not rig.expired
        rig.tick(2)
        assert rig.expired == 1
    finally:
        tmp_path.chmod(0o700)


def test_orderly_stop_closes_an_armed_window(rig: Rig) -> None:
    rig.tick()
    rig.dog.stop()
    assert not rig.expired
    rig.guarded()
    rig.closes = False
    rig.dog.stop()
    assert rig.expired == 1 and rig.events[-1] == "closure_failed"
    rig.closes = True
    rig.dog.stop()
    assert rig.events[-1] == "closed"


def test_stop_after_a_confirmed_disarm_leaves_funnel_alone(rig: Rig) -> None:
    rig.guarded()
    # DISARM removes the window first. Until the heartbeat is gone, nothing is confirmed.
    (rig.control / "WINDOW").unlink()
    rig.closes = False
    rig.dog.stop()
    assert rig.expired == 1
    (rig.control / "HEARTBEAT").unlink()
    rig.dog.stop()
    assert rig.expired == 1
    # Damaged state confirms nothing either.
    unreadable(rig)
    rig.dog.stop()
    assert rig.expired == 2


EDGE = {"Proxy": "http://127.0.0.1:8443"}


def web(handlers: dict[str, Any], entry: str = "host.example:443") -> dict[str, Any]:
    return {entry: {"Handlers": handlers}}


def funnel(host: str = "host.example", port: int = 443, **changes: Any) -> dict[str, Any]:
    """The serve config of one Funnel, as "funnel status --json" prints it."""
    entry = f"{host}:{port}"
    return {
        "TCP": {str(port): {"HTTPS": True}},
        "Web": web({"/": EDGE}, entry),
        "AllowFunnel": {entry: True},
    } | changes


def foreground(*configs: Any) -> dict[str, Any]:
    """The status while each config is held by its own foreground session."""
    return {"Foreground": {f"{number:016x}": config for number, config in enumerate(configs)}}


TAILNET_ONLY = {name: value for name, value in funnel().items() if name != "AllowFunnel"}
UNRECOGNIZED = {
    "empty": "",
    "text": "No serve config\n",
    "truncated": json.dumps(funnel())[:-1],
    "trailing text": "{}\nwarning",
} | {
    name: json.dumps(status)
    for name, status in {
        "null": None,
        "list": [],
        "two sessions": foreground(funnel(), funnel(port=8443)),
        "same session twice": foreground(funnel(), funnel()),
        "background and foreground": funnel(port=8443) | foreground(funnel()),
        "background and empty foreground": funnel(Foreground={}),
        "no session": {"Foreground": {}},
        "foreground list": {"Foreground": [funnel()]},
        "foreground null": {"Foreground": None},
        "empty session": foreground({}),
        "null session": foreground(None),
        "nested session": foreground(foreground(funnel())),
        "tailnet only": TAILNET_ONLY,
        "tailnet only session": foreground(TAILNET_ONLY),
        "funnel false": funnel(AllowFunnel={"host.example:443": False}),
        "funnel number": funnel(AllowFunnel={"host.example:443": 1}),
        "https number": funnel(TCP={"443": {"HTTPS": 1}}),
        "plain http": funnel(TCP={"443": {"HTTP": True}}),
        "tcp forward": {
            "TCP": {"443": {"TCPForward": "127.0.0.1:8443"}},
            "AllowFunnel": {"host.example:443": True},
        },
        "other port": funnel(port=9443),
        "other port session": foreground(funnel(port=9443)),
        "second port": funnel(TCP={"443": {"HTTPS": True}, "8443": {"HTTPS": True}}),
        "mismatched port": funnel(TCP={"8443": {"HTTPS": True}}),
        "mismatched host": funnel(AllowFunnel={"other.example:443": True}),
        "second host": funnel(
            AllowFunnel={"host.example:443": True, "other.example:443": True},
        ),
        "second site": funnel(Web=web({"/": EDGE}) | web({"/": EDGE}, "other.example:443")),
        "extra handler": funnel(Web=web({"/": EDGE, "/admin": {"Proxy": "http://127.0.0.1:8080"}})),
        "extra handler key": funnel(Web=web({"/": EDGE | {"AcceptAppCaps": ["x"]}})),
        "file handler": funnel(Web=web({"/": {"Path": "/"}})),
        "remote target": funnel(Web=web({"/": {"Proxy": "http://192.0.2.1:8443"}})),
        "disguised target": funnel(Web=web({"/": {"Proxy": "http://127.0.0.1:8443@192.0.2.1"}})),
        "unknown key": funnel(Services={}),
        "unknown key in session": foreground(funnel(Services={})),
        "unknown key beside session": foreground(funnel()) | {"Services": {}},
        "only an unknown key": {"Services": {}},
    }.items()
}


@pytest.mark.parametrize("output", UNRECOGNIZED.values(), ids=UNRECOGNIZED.keys())
@pytest.mark.parametrize("mode", ["staging", "public"])
def test_unknown_funnel_status_trips_watchdog(
    rig: Rig, monkeypatch: Any, mode: str, output: str
) -> None:
    rig.guarded(mode)
    monkeypatch.setattr(
        funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stderr="", stdout=output))
    )
    rig.mapped.side_effect = lambda: funnel_watchdog.exact_mapping(
        funnel_watchdog.read_routes(), "https://host.example"
    )
    rig.tick(2)
    assert rig.expired == 1 and rig.heartbeat is None


@pytest.mark.parametrize("mode, expired", [("public", 0), ("staging", 1)])
def test_foreground_funnel_belongs_to_a_public_window(
    rig: Rig, monkeypatch: Any, mode: str, expired: int
) -> None:
    rig.guarded(mode)
    output = json.dumps(foreground(funnel()))
    monkeypatch.setattr(
        funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stderr="", stdout=output))
    )
    rig.mapped.side_effect = lambda: funnel_watchdog.exact_mapping(
        funnel_watchdog.read_routes(), "https://host.example"
    )
    rig.tick(2)
    assert rig.expired == expired


def test_fixed_commands(monkeypatch: Any) -> None:
    run = Mock(return_value=Mock(stderr="", stdout=json.dumps(funnel(port=8443))))
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", run)
    assert funnel_watchdog.funnel_mapped() is True
    assert run.call_args.args[0][1:] == ["funnel", "status", "--json"]
    run.return_value.stdout = "{}\n"
    assert funnel_watchdog.funnel_mapped() is False
    funnel_watchdog.expire()
    assert run.call_args.args[0] == [funnel_watchdog.HELPER, "EXPIRE"]
    assert len(run.call_args_list) == 3
    for call in run.call_args_list:
        # Tailscale.app needs SHLVL to act as the CLI. An inherited SUDO_UID would make the
        # helper refuse.
        assert call.kwargs["env"].keys() == {"PATH", "SHLVL"}
        assert call.kwargs["env"]["SHLVL"] == "1"
        assert call.kwargs["check"] is True and call.kwargs["timeout"] > 0


@pytest.mark.parametrize("status, event", [(0, "closed"), (1, "closure_failed")])
def test_process_loop_and_sigterm(tmp_path: Path, status: int, event: str) -> None:
    """The real loop with a stub helper. A control directory that is not root's is unusable."""
    calls = tmp_path / "calls"
    helper = tmp_path / "helper"
    helper.write_text(f'#!/bin/sh\necho "$* ${{SUDO_UID:-none}}" >>"{calls}"\nexit {status}\n')
    helper.chmod(0o755)
    code = (
        "import os, sys; from pathlib import Path; "
        "from dontpanic_orchestrate.muse_broker import funnel_watchdog as w; "
        "os.geteuid = lambda: 0; w.CONTROL = Path(sys.argv[1]); w.HELPER = sys.argv[2]; "
        "w.TAILSCALE = '/usr/bin/false'; w.TICK_SECONDS = 0.05; sys.exit(w.main())"
    )
    scripts = Path(__file__).resolve().parents[2]
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path / "control"), str(helper)],
        cwd=scripts,
        env=os.environ | {"PYTHONPATH": str(scripts), "SUDO_UID": "501"},
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stderr is not None
        lines = [process.stderr.readline().split()[-1] for _ in range(3)]
        assert lines == ["started", "unfinished_window", event]
        before = calls.read_text().count("EXPIRE none\n")
        assert before >= 1
        process.terminate()
        assert process.wait(10) == 0
        # An unconfirmed closure is attempted once more on the way out.
        after = calls.read_text().count("EXPIRE none\n")
        assert after > before if status else after == before == 1
    finally:
        process.kill()
        process.communicate()


def test_process_refuses_to_run_without_root() -> None:
    scripts = Path(__file__).resolve().parents[2]
    command = [sys.executable, "-m", "dontpanic_orchestrate.muse_broker.funnel_watchdog"]
    env = os.environ | {"PYTHONPATH": str(scripts)}
    result = subprocess.run(command, cwd=scripts, env=env, capture_output=True, text=True)
    assert result.returncode == 1 and "must run as root" in result.stderr
    # It stays free of signing code and of the edge and broker services.
    code = (
        "import sys; import dontpanic_orchestrate.muse_broker.funnel_watchdog; "
        "names = set(sys.modules); "
        "sys.exit('cryptography' in names or 'dontpanic_orchestrate.muse_broker.live' in names)"
    )
    assert subprocess.run([sys.executable, "-c", code], cwd=scripts, env=env).returncode == 0


@pytest.mark.parametrize(
    "status, mapped",
    [
        ({}, False),
        (funnel(), True),
        (foreground(funnel()), True),
        # A Funnel left on 8443 by an older installation is still a mapping.
        (funnel(port=8443), True),
        (foreground(funnel(port=8443)), True),
        (funnel(Web=web({"/": {"Proxy": "http://localhost:8443"}})), True),
        (funnel(Web=web({"/": {"Proxy": "http://[::1]:8443"}})), True),
    ],
)
def test_funnel_on_443_or_legacy_8443_counts_as_mapped(
    monkeypatch: Any, status: dict[str, Any], mapped: bool
) -> None:
    run = Mock(return_value=Mock(stderr="", stdout=json.dumps(status, indent=2) + "\n"))
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", run)
    assert funnel_watchdog.funnel_mapped() is mapped


@pytest.mark.parametrize("output", UNRECOGNIZED.values(), ids=UNRECOGNIZED.keys())
def test_other_serve_configs_are_unrecognized(monkeypatch: Any, output: str) -> None:
    monkeypatch.setattr(
        funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stderr="", stdout=output))
    )
    with pytest.raises(OSError, match="unrecognized Funnel status"):
        funnel_watchdog.funnel_mapped()

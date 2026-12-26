"""Decision logic of the root watchdog. No Tailscale, no helper and no privileges here."""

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


@pytest.mark.parametrize("output", ["", "unknown\n", "unknown:8443", "No serve config\nwarning"])
@pytest.mark.parametrize("mode", ["staging", "public"])
def test_unknown_funnel_status_trips_watchdog(
    rig: Rig, monkeypatch: Any, mode: str, output: str
) -> None:
    rig.guarded(mode)
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    rig.mapped.side_effect = funnel_watchdog.funnel_mapped
    rig.tick(2)
    assert rig.expired == 1 and rig.heartbeat is None


def test_fixed_commands(monkeypatch: Any) -> None:
    run = Mock(return_value=Mock(stdout="https://host.example:8443 (Funnel on)\n"))
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", run)
    assert funnel_watchdog.funnel_mapped() is True
    assert run.call_args.args[0][1:] == ["funnel", "status"]
    run.return_value.stdout = "No serve config\n"
    assert funnel_watchdog.funnel_mapped() is False
    funnel_watchdog.expire()
    assert run.call_args.args[0] == [funnel_watchdog.HELPER, "EXPIRE"]
    # An inherited SUDO_UID would make the helper refuse.
    assert run.call_args.kwargs["env"].keys() == {"PATH"}
    for call in run.call_args_list:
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
    "output, mapped",
    [
        # Tailscale 1.104 leaves the default port 443 out of the entry.
        ("https://host.example (Funnel on)\n|-- / proxy http://127.0.0.1:8443\n", True),
        ("https://host.example (Funnel on)", True),
        # A Funnel left on 8443 by an older installation is still a mapping.
        ("https://host.example:8443 (Funnel on)\n|-- / proxy http://127.0.0.1:8443\n", True),
        ("No serve config\n", False),
    ],
)
def test_funnel_on_443_or_legacy_8443_counts_as_mapped(
    monkeypatch: Any, output: str, mapped: bool
) -> None:
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    assert funnel_watchdog.funnel_mapped() is mapped


@pytest.mark.parametrize(
    "output",
    [
        "https://host.example:443 (Funnel on)\n",
        "https://host.example:9443 (Funnel on)\n",
        "https://host.example (tailnet only)\n",
        "https://host.example (Funnel on)\nhttps://host.example:8443 (Funnel on)\n",
        "https://host.example (Funnel on)\nhttps://other.example (Funnel on)\n",
        "http://host.example (Funnel on)\n",
        "tcp://host.example:443\n",
    ],
)
def test_unknown_or_multiple_funnel_entries_are_unrecognized(monkeypatch: Any, output: str) -> None:
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    with pytest.raises(OSError):
        funnel_watchdog.funnel_mapped()


@pytest.mark.parametrize("mode", ["staging", "public"])
@pytest.mark.parametrize(
    "output",
    [
        "https://host.example:443 (Funnel on)\n",
        "https://host.example (Funnel on)\nhttps://host.example:8443 (Funnel on)\n",
    ],
)
def test_unknown_or_multiple_funnel_entries_trip_watchdog(
    rig: Rig, monkeypatch: Any, mode: str, output: str
) -> None:
    rig.guarded(mode)
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    rig.mapped.side_effect = funnel_watchdog.funnel_mapped
    rig.tick(2)
    assert rig.expired == 1 and rig.heartbeat is None

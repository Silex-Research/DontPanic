"""Decision logic of the root watchdog. No Tailscale, no helper and no privileges here."""

import fcntl
import json
import os
import stat
import subprocess
import sys
import time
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
from dontpanic_orchestrate.muse_broker.funnel_watchdog import FunnelWatchdog, NoAnswer
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")

UID = os.geteuid()
DEADLINE = 2800
# The second in which guarded() arms a persistent window.
ARMED = 1000


class Rig:
    def __init__(self, root: Path) -> None:
        self.control = root / "control"
        self.control.mkdir(mode=0o755)
        self.pins = root / "pins.conf"
        self.pins.touch(mode=0o600)
        self.now = 1000.0
        self.uptime = 50.0
        self.mapped = Mock(return_value=False)
        self.closes = True
        self.expired = 0
        self.events: list[str] = []
        self.mark("STATE", VERSION)
        self.mark("CLOSED", b"CLOSED\n")
        self.dog = self.start()

    def start(self, expire: Callable[[], None] | None = None) -> FunnelWatchdog:
        self.dog = FunnelWatchdog(
            self.control,
            self.pins,
            owner_uid=UID,
            clock=lambda: self.now,
            monotonic=lambda: self.uptime,
            mapped=self.mapped,
            background=self.mapped,
            expire=expire or self.expire,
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
        if mode == "persistent":
            self.mark("WINDOW", b"persistent %d\n" % self.now)
        else:
            self.mark("WINDOW", b"%d %s\n" % (deadline, mode.encode()))

    def reopen(self) -> None:
        self.mark("OPENED", b"%d\n" % self.now)
        (self.control / "CLOSED").unlink()

    def tick(self, seconds: float = 0) -> None:
        self.now += seconds
        self.uptime += seconds
        self.dog.tick()

    def guarded(self, mode: str = "public") -> None:
        """Bring an armed and adopted window into being."""
        self.tick()
        self.arm(mode)
        self.tick(2)
        expected = (ARMED, ARMED) if mode == "persistent" else (DEADLINE, int(self.now))
        assert self.heartbeat == expected and not self.expired

    def opened(self) -> ExposureWindow:
        """A guarded persistent window after the owner started Funnel and reopened."""
        self.guarded("persistent")
        self.mapped.return_value = True
        self.reopen()
        self.tick(2)
        window = ExposureWindow(ControlDirectory(self.control, UID), lambda: self.now, 30)
        window.check()
        return window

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


# Persistent windows


def admitted(window: ExposureWindow) -> bool:
    try:
        window.check()
    except Denied:
        return False
    return True


def test_persistent_window_outlives_thirty_minutes(rig: Rig) -> None:
    window = rig.opened()
    while rig.now < 1000 + 2 * 3600:
        rig.tick(5)
        window.check()
    assert not rig.expired and rig.events == ["found_persistent", "armed_persistent"]
    assert rig.heartbeat == (ARMED, int(rig.now))


@pytest.mark.parametrize("orderly", [False, True])
@pytest.mark.parametrize("gap", [1, 86400])
def test_restart_goes_on_with_a_persistent_window(rig: Rig, orderly: bool, gap: int) -> None:
    window = rig.opened()
    if orderly:
        rig.dog.stop()
        assert rig.events[-1] == "left_to_the_next_process"
        assert rig.heartbeat == (ARMED, ARMED) and not admitted(window)
    assert not rig.expired and {"WINDOW", "HEARTBEAT"} < rig.names
    rig.now += gap
    # After a reboot the monotonic clock starts again.
    rig.uptime = 3.0
    assert admitted(window) is (not orderly and gap == 1)
    rig.start()
    rig.tick()
    window.check()
    # And on for longer than any timed window.
    for _ in range(400):
        rig.tick(5)
        window.check()
    assert not rig.expired


def test_crash_leaves_only_the_remaining_heartbeat_lifetime(rig: Rig) -> None:
    window = rig.opened()
    rig.now += 10
    window.check()
    rig.now += 0.01
    assert not admitted(window)


@pytest.mark.parametrize("gap", [1, 60])
def test_nobody_is_admitted_until_tailscale_is_back_after_a_reboot(rig: Rig, gap: int) -> None:
    window = rig.opened()
    rig.dog.stop()
    rig.now += gap
    assert not admitted(window)
    rig.start()

    # Even a quick restart must withdraw the old beat before the first blocking query.
    def unavailable() -> bool:
        assert not admitted(window)
        raise NoAnswer

    # Tailscale is not running yet. Later it answers, but has not loaded the mapping.
    for rig.mapped.side_effect, rig.mapped.return_value in [(unavailable, None), (None, False)]:
        for _ in range(400):
            rig.tick(5)
            assert not admitted(window) and rig.heartbeat == (ARMED, ARMED)
    assert rig.events[-1] == "waiting_for_funnel" and not rig.expired
    # A process that is stopped while it waits leaves the window to the next one, too.
    rig.dog.stop()
    rig.start()
    rig.tick(5)
    assert not admitted(window) and not rig.expired
    rig.mapped.return_value = True
    rig.tick(5)
    window.check()
    assert rig.events[-1] == "armed_persistent" and not rig.expired


@pytest.mark.parametrize(
    "fault",
    [
        lambda rig: rig.mark("WINDOW", b"persistent 1001\n"),
        lambda rig: rig.mark("WINDOW", b"persistent 999\n"),
        lambda rig: rig.mark("WINDOW", b"persistent\n"),
        lambda rig: rig.arm("public"),
        lambda rig: rig.arm("public", ARMED),
        lambda rig: (rig.control / "WINDOW").unlink(),
        lambda rig: (rig.control / "WINDOW").chmod(0o666),
        unreadable,
        broken_clock,
        lambda rig: setattr(rig, "now", rig.now + 10.1),
        lambda rig: setattr(rig, "now", rig.now - 1),
        # Tailscale answers, but not with the one mapping that belongs to this window.
        lambda rig: setattr(rig.mapped, "side_effect", OSError("unrecognized Funnel status")),
    ],
)
@pytest.mark.parametrize("waiting", [False, True])
def test_every_fault_closes_a_persistent_window(
    rig: Rig, fault: Callable[[Rig], Any], waiting: bool, request: pytest.FixtureRequest
) -> None:
    window = rig.opened()
    if waiting:
        # A new process has the same rules, also before its first heartbeat.
        rig.start()
        rig.mapped.return_value = False
        rig.tick(5)
        assert not rig.expired
    slept = rig.now + 10.1
    fault(rig)
    rig.dog.tick()
    if waiting and rig.now == slept:
        # Except that it may take its time, because it vouches for nothing yet.
        assert not rig.expired and not admitted(window)
        return
    assert rig.expired == 1 and "KILL" in rig.names and not admitted(window)
    # Nothing but the owner brings it back.
    rig.mapped.side_effect, rig.mapped.return_value = None, True
    rig.start()
    rig.now = max(rig.now, 2000) if rig.now == rig.now else 2000
    for _ in range(3):
        rig.tick(2)
    assert not admitted(window)


@pytest.mark.parametrize("effect, value", [(NoAnswer, None), (None, False)])
def test_silence_of_tailscale_holds_the_heartbeat_back_and_then_closes(
    rig: Rig, effect: Any, value: object
) -> None:
    window = rig.opened()
    beat = rig.heartbeat
    rig.mapped.side_effect, rig.mapped.return_value = effect, value
    for _ in range(5):
        rig.tick(2)
        assert rig.heartbeat == beat and not rig.expired
    # The services and the watchdog give up at the same moment.
    window.check()
    rig.now += 1
    assert not admitted(window)
    rig.tick()
    assert rig.expired == 1 and rig.events[-2:] == ["waiting_for_funnel", "closed"]


def test_short_silence_of_tailscale_is_tolerated(rig: Rig) -> None:
    window = rig.opened()
    for _ in range(20):
        rig.mapped.side_effect = NoAnswer
        rig.tick(6)
        rig.mapped.side_effect = None
        rig.tick(3)
        window.check()
    assert not rig.expired


@pytest.mark.parametrize("marker", ["CLOSED", "KILL", "LOCKDOWN"])
def test_stopped_persistent_window_stays_armed_without_funnel(rig: Rig, marker: str) -> None:
    window = rig.opened()
    rig.mark(marker, marker.encode() + b"\n")
    rig.mapped.return_value = False
    for restart in (False, True):
        if restart:
            rig.start()
        for _ in range(400):
            rig.tick(5)
            # The services refuse everybody while a stop is pending, whatever the heartbeat says.
            state = ControlDirectory(rig.control, UID).snapshot()
            assert state.pending and state.heartbeat == (ARMED, ARMED)
    # The stop outlives the restart. Only the owner lifts it, and needs no new window.
    assert not rig.expired and marker in rig.names
    (rig.control / marker).unlink()
    rig.mapped.return_value = True
    rig.tick(5)
    window.check()


def test_arming_second_survives_a_closed_restart_but_cannot_admit(rig: Rig) -> None:
    rig.guarded("persistent")
    rig.start()
    rig.tick(1)
    assert not rig.expired and rig.heartbeat == (ARMED, ARMED)
    rig.reopen()
    window = ExposureWindow(ControlDirectory(rig.control, UID), lambda: rig.now, 30)
    assert not admitted(window)
    rig.tick(2)
    assert not admitted(window) and not rig.expired
    rig.mapped.return_value = True
    rig.tick(2)
    window.check()


@pytest.mark.parametrize("pending", [True, False])
def test_mapping_query_straddling_reopen_cannot_admit(rig: Rig, pending: bool) -> None:
    window = rig.opened()
    if pending:
        rig.mark("CLOSED", b"CLOSED\n")

    def reopen_during_query() -> bool:
        rig.mark("CLOSED", b"CLOSED\n")
        rig.reopen()
        rig.now += 1
        return not pending

    rig.mapped.side_effect = reopen_during_query
    rig.tick(2)
    assert not admitted(window)
    rig.mapped.side_effect = None
    rig.tick(2)
    window.check()


@pytest.mark.parametrize("orderly", [False, True])
def test_crash_before_helper_cannot_resume_watchdog_closure(rig: Rig, orderly: bool) -> None:
    window = rig.opened()
    rig.start(expire=Mock(side_effect=SystemExit))
    rig.tick(1)
    window.check()
    rig.mapped.side_effect = OSError
    if orderly:
        # Force stop() down the closure path without changing WINDOW or HEARTBEAT.
        unreadable(rig)
    with pytest.raises(SystemExit):
        if orderly:
            rig.dog.stop()
        else:
            rig.tick(2)
    rig.mark("STATE", VERSION)
    assert not admitted(window) and "KILL" not in rig.names
    rig.mapped.side_effect = None
    rig.start()
    rig.tick(1)
    assert rig.expired == 1 and "WINDOW" not in rig.names and not admitted(window)


def test_failed_restart_withdrawal_closes_before_querying(rig: Rig, tmp_path: Path) -> None:
    window = rig.opened()
    rig.start()
    rig.mapped.reset_mock()
    tmp_path.chmod(0o500)
    try:
        rig.tick(1)
    finally:
        tmp_path.chmod(0o700)
    rig.mapped.assert_not_called()
    assert rig.expired == 1 and not admitted(window)


@pytest.mark.parametrize("orderly", [False, True])
@pytest.mark.parametrize("failure", ["file", "directory"])
def test_failed_heartbeat_sync_relies_on_helper_retirement(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, orderly: bool, failure: str
) -> None:
    window = rig.opened()
    # Even a helper that returns normally cannot confirm closure with both records left.
    helper = Mock()
    monkeypatch.setattr(rig.dog, "_expire", helper)

    def sync(descriptor: int) -> None:
        if stat.S_ISDIR(os.fstat(descriptor).st_mode) is (failure == "directory"):
            raise OSError

    for target, name in ((os, "fsync"), (funnel_watchdog, "_full_sync")):
        monkeypatch.setattr(target, name, sync)
    rig.mapped.side_effect = OSError
    if orderly:
        rig.dog.stop()
    else:
        rig.tick(2)
    helper.assert_called_once()
    assert "heartbeat_failed" in rig.events and rig.events[-1] == "closure_failed"
    assert "left_to_the_next_process" not in rig.events
    # Keep failing the sync. A successful EXPIRE is sufficient on retry.
    monkeypatch.setattr(rig.dog, "_expire", rig.expire)
    if orderly:
        rig.dog.stop()
    else:
        rig.tick(2)
    assert rig.expired == 1 and rig.events[-1] == "closed"
    assert not admitted(window) and not {"WINDOW", "HEARTBEAT"} & rig.names


@pytest.mark.parametrize("beat", [(2, 1), (ARMED, ARMED - 1)], ids=["helper", "watchdog"])
def test_inflight_query_and_orderly_stop_cannot_revive_retired_beat(
    rig: Rig, beat: tuple[int, int]
) -> None:
    window = rig.opened()

    def retire_during_query() -> bool:
        rig.mark("HEARTBEAT", b"%d %d\n" % beat)
        return True

    rig.mapped.side_effect = retire_during_query
    rig.tick(2)
    assert rig.heartbeat == beat and not admitted(window)
    rig.dog.stop()
    assert rig.expired == 1 and rig.events[-1] == "closed"


def test_orderly_stop_cannot_create_a_missing_heartbeat(rig: Rig) -> None:
    window = rig.opened()
    (rig.control / "HEARTBEAT").unlink()
    rig.dog.stop()
    assert rig.expired == 1 and not admitted(window)


def hold(rig: Rig) -> None:
    """Keep the lock until the test process ends, as a stuck helper would."""
    fcntl.flock(os.open(rig.pins, os.O_RDONLY), fcntl.LOCK_EX)


PIN_FAULTS: dict[str, Callable[[Rig], Any]] = {
    "missing": lambda rig: rig.pins.unlink(),
    "symlink": lambda rig: rig.pins.symlink_to(rig.pins.rename(rig.pins.with_name("moved"))),
    "group": lambda rig: rig.pins.chmod(0o640),
    "world": lambda rig: rig.pins.chmod(0o604),
    "directory": lambda rig: (rig.pins.unlink(), rig.pins.mkdir(0o700)),
    "fifo": lambda rig: (rig.pins.unlink(), os.mkfifo(rig.pins, 0o600)),
    "owner": lambda rig: setattr(rig.dog, "_owner", UID + 1),
    "busy": hold,
}


@pytest.mark.parametrize("fault", PIN_FAULTS.values(), ids=PIN_FAULTS.keys())
def test_no_persistent_heartbeat_without_the_private_lock(rig: Rig, fault: Callable) -> None:
    window = rig.opened()
    beat = rig.heartbeat
    fault(rig)
    for _ in range(5):
        rig.tick(2)
        assert rig.heartbeat == beat and not rig.expired
    rig.now += 1
    assert not admitted(window)
    # Ending the window needs no lock. The retirement is there before the helper even starts.
    beats: list[object] = []
    expire = rig.expire
    rig.dog._expire = lambda: (beats.append(rig.heartbeat), expire())
    rig.tick()
    assert beats == [(ARMED, ARMED - 1)] and rig.expired == 1
    assert "heartbeat_failed" in rig.events and rig.events[-1] == "closed"


@pytest.mark.parametrize("fault", PIN_FAULTS.values(), ids=PIN_FAULTS.keys())
def test_restart_without_the_private_lock_ends_the_window(rig: Rig, fault: Callable) -> None:
    window = rig.opened()
    rig.start()
    fault(rig)
    rig.mapped.reset_mock()
    rig.tick(1)
    rig.mapped.assert_not_called()
    assert rig.expired == 1 and rig.events[-1] == "closed" and not admitted(window)


@pytest.mark.parametrize("mode", ["staging", "public"])
def test_timed_window_needs_no_pins(rig: Rig, mode: str) -> None:
    rig.pins.unlink()
    rig.guarded(mode)
    for _ in range(20):
        rig.tick(5)
        assert rig.heartbeat == (DEADLINE, int(rig.now))
    assert not rig.expired


def test_only_a_retirement_has_to_reach_the_drive_itself(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []
    full = funnel_watchdog._full_sync

    def record(descriptor: int) -> None:
        # The record is in place before the directory is stored.
        assert stat.S_ISDIR(os.fstat(descriptor).st_mode)
        calls.append(rig.heartbeat)
        full(descriptor)

    monkeypatch.setattr(funnel_watchdog, "_full_sync", record)
    rig.opened()
    rig.dog.stop()
    rig.start()
    rig.tick(1)
    assert not rig.expired and not calls
    rig.mapped.side_effect = OSError
    rig.tick(2)
    assert rig.expired == 1 and calls == [(ARMED, ARMED - 1)]


def test_full_sync_reports_a_drive_that_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    command, sync = Mock(), Mock()
    monkeypatch.setattr(funnel_watchdog.fcntl, "fcntl", command)
    monkeypatch.setattr(os, "fsync", sync)
    monkeypatch.setattr(funnel_watchdog.fcntl, "F_FULLFSYNC", 51, raising=False)
    funnel_watchdog._full_sync(7)
    command.assert_called_once_with(7, 51)
    sync.assert_not_called()
    command.side_effect = OSError
    with pytest.raises(OSError):
        funnel_watchdog._full_sync(7)
    # Linux has no such command, and its fsync already asks the drive.
    monkeypatch.delattr(funnel_watchdog.fcntl, "F_FULLFSYNC")
    funnel_watchdog._full_sync(7)
    sync.assert_called_once_with(7)


@pytest.mark.parametrize(
    "change",
    [
        # Arming never finished.
        lambda rig: (rig.control / "HEARTBEAT").unlink(),
        lambda rig: rig.mark("HEARTBEAT", b"999 1002\n"),
        lambda rig: rig.mark("HEARTBEAT", b"1000 999\n"),
        lambda rig: rig.mark("HEARTBEAT", b"2 1\n"),
        lambda rig: rig.mark("HEARTBEAT", b"1000\n"),
        # The clock runs behind the last heartbeat.
        lambda rig: rig.mark("HEARTBEAT", b"1000 1005\n"),
        # A closure began, and the helper made the window a timed one.
        lambda rig: rig.mark("WINDOW", b"1003 public\n"),
        lambda rig: rig.mark("WINDOW", b"1000 public\n"),
        lambda rig: rig.mark("WINDOW", b"2800 public\n"),
        lambda rig: (rig.control / "WINDOW").unlink(),
    ],
)
def test_restart_closes_what_was_not_left_behind_intact(
    rig: Rig, change: Callable[[Rig], Any]
) -> None:
    rig.opened()
    change(rig)
    rig.start()
    rig.tick()
    assert rig.expired == 1 and rig.events[-2:] == ["unfinished_window", "closed"]


@pytest.mark.parametrize("age, closed", [(-1, True), (11, True), (0, False)])
def test_persistent_window_is_adopted_only_fresh_and_closed(
    rig: Rig, age: int, closed: bool
) -> None:
    rig.tick()
    if not closed:
        rig.reopen()
    rig.mapped.return_value = True
    rig.mark("WINDOW", b"persistent %d\n" % (rig.now - age))
    rig.tick()
    assert rig.expired == 1 and rig.events == ["invalid_window", "closed"]


def test_orderly_stop_finishes_a_closure_of_a_persistent_window(rig: Rig) -> None:
    rig.opened()
    rig.closes = False
    rig.mapped.side_effect = OSError
    rig.tick(2)
    assert rig.expired == 1 and rig.events[-1] == "closure_failed"
    assert "unexpected_funnel_status" in rig.events
    # The window file is still intact, but this process has given the window up.
    rig.dog.stop()
    assert rig.expired == 2 and "WINDOW" in rig.names
    # Neither is a window left behind that changed since the last tick.
    rig.mapped.side_effect = None
    for count, change in enumerate([lambda: rig.arm("public", ARMED), lambda: unreadable(rig)]):
        rig.mark("WINDOW", b"persistent %d\n" % ARMED)
        rig.mark("HEARTBEAT", b"1000 1000\n")
        rig.start()
        rig.tick()
        assert rig.expired == 2 + count
        change()
        rig.dog.stop()
        assert rig.expired == 3 + count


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
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    rig.mapped.side_effect = funnel_watchdog.funnel_mapped
    rig.tick(2)
    assert rig.expired == 1 and rig.heartbeat is None


@pytest.mark.parametrize("mode, expired", [("public", 0), ("staging", 1)])
def test_foreground_funnel_belongs_to_a_public_window(
    rig: Rig, monkeypatch: Any, mode: str, expired: int
) -> None:
    rig.guarded(mode)
    output = json.dumps(foreground(funnel()))
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    rig.mapped.side_effect = funnel_watchdog.funnel_mapped
    rig.tick(2)
    assert rig.expired == expired


def test_fixed_commands(monkeypatch: Any) -> None:
    run = Mock(return_value=Mock(stdout=json.dumps(funnel(port=8443))))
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


def test_process_leaves_a_persistent_window_to_its_successor(tmp_path: Path) -> None:
    """The real loop and a real SIGTERM, with stubs for Tailscale and the helper."""
    rig = Rig(tmp_path)
    rig.now = int(time.time()) - 3600
    rig.mark("WINDOW", b"persistent %d\n" % rig.now)
    rig.mark("HEARTBEAT", b"%d %d\n" % (rig.now, rig.now + 5))
    rig.reopen()
    for name, action in [
        ("helper", f'echo "$*" >>"{tmp_path}/calls"'),
        ("tailscale", f"cat '{tmp_path}/status'"),
    ]:
        (tmp_path / name).write_text(f"#!/bin/sh\n{action}\n")
        (tmp_path / name).chmod(0o755)
    (tmp_path / "status").write_text("{}")
    code = (
        "import os, sys; from pathlib import Path; "
        "from dontpanic_orchestrate.muse_broker import funnel_watchdog as w; "
        "w.ControlDirectory.__init__.__defaults__ = (os.geteuid(),); uid = os.geteuid(); "
        "root = Path(sys.argv[1]); "
        "start = w.FunnelWatchdog.__init__; "
        "w.FunnelWatchdog.__init__ = lambda s, *a, **k: start(s, *a, owner_uid=uid, **k); "
        "os.geteuid = lambda: 0; w.CONTROL = root / 'control'; w.HELPER = str(root / 'helper'); "
        "w.PINS = root / 'pins.conf'; "
        "w.TAILSCALE = str(root / 'tailscale'); w.TICK_SECONDS = 0.05; sys.exit(w.main())"
    )
    scripts = Path(__file__).resolve().parents[2]
    window = ExposureWindow(ControlDirectory(rig.control, UID), time.time, 30)
    for status, expected in [
        ({}, ["started", "found_persistent", "waiting_for_funnel"]),
        (funnel(), ["started", "found_persistent", "armed_persistent"]),
        (funnel(), ["started", "found_persistent", "armed_persistent"]),
    ]:
        (tmp_path / "status").write_text(json.dumps(status))
        process = subprocess.Popen(
            [sys.executable, "-c", code, str(tmp_path)],
            cwd=scripts,
            env=os.environ | {"PYTHONPATH": str(scripts)},
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert process.stderr is not None
            assert [process.stderr.readline().split()[-1] for _ in range(3)] == expected
            assert admitted(window) is bool(status)
            process.terminate()
            assert process.wait(10) == 0
            assert process.stderr.read().split()[-1] == "left_to_the_next_process"
            assert rig.heartbeat == (rig.now, rig.now) and not admitted(window)
        finally:
            process.kill()
            process.communicate()
    assert not (tmp_path / "calls").exists() and "WINDOW" in rig.names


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
    run = Mock(return_value=Mock(stdout=json.dumps(status, indent=2) + "\n"))
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", run)
    assert funnel_watchdog.funnel_mapped() is mapped


@pytest.mark.parametrize("output", UNRECOGNIZED.values(), ids=UNRECOGNIZED.keys())
def test_other_serve_configs_are_unrecognized(monkeypatch: Any, output: str) -> None:
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    with pytest.raises(OSError, match="unrecognized Funnel status"):
        funnel_watchdog.funnel_mapped()


@pytest.mark.parametrize(
    "status, mapped",
    [
        ({}, False),
        (funnel(), True),
        # A timed window accepts all of these. They would not survive a reboot, or lead elsewhere.
        (foreground(funnel()), None),
        (funnel(port=8443), None),
        (funnel(Web=web({"/": {"Proxy": "http://localhost:8443"}})), None),
        (funnel(Web=web({"/": {"Proxy": "http://127.0.0.1:8080"}})), None),
        (funnel(Web=web({"/": {"Proxy": "http://127.0.0.1:84430"}})), None),
    ],
)
def test_persistent_window_allows_one_background_mapping(
    monkeypatch: Any, status: dict[str, Any], mapped: bool | None
) -> None:
    run = Mock(return_value=Mock(stdout=json.dumps(status)))
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", run)
    if mapped is None:
        assert funnel_watchdog.funnel_mapped() is True
        with pytest.raises(OSError, match="unrecognized Funnel status") as error:
            funnel_watchdog.background_mapped()
        assert error.type is OSError
    else:
        assert funnel_watchdog.background_mapped() is mapped
    assert run.call_args.args[0][1:] == ["funnel", "status", "--json"]


@pytest.mark.parametrize("output", UNRECOGNIZED.values(), ids=UNRECOGNIZED.keys())
def test_unknown_funnel_status_is_an_answer(monkeypatch: Any, output: str) -> None:
    """It ends a persistent window at once, unlike a command that fails."""
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(return_value=Mock(stdout=output)))
    with pytest.raises(OSError, match="unrecognized Funnel status") as error:
        funnel_watchdog.background_mapped()
    assert error.type is OSError


@pytest.mark.parametrize(
    "error",
    [
        subprocess.TimeoutExpired("x", 4),
        subprocess.CalledProcessError(1, "x"),
        FileNotFoundError("x"),
    ],
)
def test_failed_command_is_no_answer(monkeypatch: Any, error: Exception) -> None:
    monkeypatch.setattr(funnel_watchdog.subprocess, "run", Mock(side_effect=error))
    for question in (funnel_watchdog.funnel_mapped, funnel_watchdog.background_mapped):
        with pytest.raises(NoAnswer):
            question()

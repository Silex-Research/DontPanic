"""Root watchdog for one Funnel window, independent of the edge and the broker.

    python -m dontpanic_orchestrate.muse_broker.funnel_watchdog

launchd runs this as root. The owner arms a window with the kill-switch helper. From then
on every tick must prove that the window may stay open. The first tick that cannot closes
it: the helper writes KILL and turns Funnel off, again and again until that is confirmed.

A window closes when
- its deadline passes, on the wall clock or the monotonic clock, whichever is first,
- the window file changes, disappears or becomes unreadable,
- more than HEARTBEAT_LIMIT seconds separate two ticks, or the clock runs backwards,
- a new watchdog process finds a window it did not see being armed,
- Tailscale does not say whether Funnel is on, or Funnel is on during loopback staging.

The services deny every request without a fresh heartbeat, so a dead watchdog also closes.

A persistent window differs in three ways, and in nothing else:
- It has no deadline.
- An orderly stop leaves a resumable heartbeat that admits nobody.
- A heartbeat that admits anybody needs the one background mapping in front of the edge, seen
  while the harness is open. Nothing here turns Funnel on.

A process needs Tailscale's word for a persistent window on every tick: that mapping while the
harness is open, and any answer while it is closed. More than HEARTBEAT_LIMIT seconds without
it close the window, and any other mapping does so at once. Only until the first such word may
a process wait longer: after a reboot Tailscale first gives no answer, and then reports no
mapping until it is logged in. Nobody is admitted meanwhile, because a new process starts by
taking back the heartbeat of the one before it.
"""

import fcntl
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

from .control_directory import HEARTBEAT_LIMIT, ControlDirectory, Snapshot, Window
from .oauth_boundary import Clock, Denied, require
from .protocol import utc_now
from .watchdog import Observation, WatchdogGuard, WatchdogState

CONTROL = Path("/Library/Application Support/KidsHarness/control")
PINS = Path("/opt/kids-harness/config/pins.conf")
HELPER = "/Library/PrivilegedHelperTools/com.silex.kidsharness.control"
TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
# launchd starts the watchdog without a shell environment. Without SHLVL, macOS Tailscale.app
# tries to start its GUI instead of acting as the CLI.
TAILSCALE_ENV = {"PATH": "/usr/bin:/bin", "SHLVL": "1"}
TICK_SECONDS = 2
LOOPBACK = r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}"
EDGE = re.escape("http://127.0.0.1:8443")


class NoAnswer(OSError):
    """The Tailscale command failed, for example while Tailscale starts or stops."""


def _is_funnel(config: Any, ports: str = "443|8443", target: str = LOOPBACK) -> bool:
    """Whether a serve config is exactly one HTTPS Funnel in front of a loopback port."""
    try:
        [(entry, site)] = config["Web"].items()
        proxy = site["Handlers"]["/"]["Proxy"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    match = re.fullmatch(rf"[a-z0-9.-]+:({ports})", entry)
    if match is None or not isinstance(proxy, str) or not re.fullmatch(target, proxy):
        return False
    expected = {
        "TCP": {match[1]: {"HTTPS": True}},
        "Web": {entry: {"Handlers": {"/": {"Proxy": proxy}}}},
        "AllowFunnel": {entry: True},
    }
    # Compared as text, because in Python the number 1 equals True.
    return json.dumps(config, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _serve_config() -> Any:
    """The JSON status. It is an empty object when nothing is served."""
    try:
        result = subprocess.run(  # noqa: S603  # fixed command
            [TAILSCALE, "funnel", "status", "--json"],
            env=TAILSCALE_ENV,
            capture_output=True,
            check=True,
            text=True,
            timeout=4,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise NoAnswer("no Funnel status") from error
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise OSError("unrecognized Funnel status") from None


def funnel_mapped() -> bool:
    """Whether Tailscale maps the public Funnel port 443. Unknown status trips the watchdog.

    A background mapping is the root object of the status itself. A foreground session has the
    same shape, under its ID in "Foreground". A Funnel left on 8443 by an older installation
    counts as mapped too. Anything but exactly one such Funnel is unknown.
    """
    config = _serve_config()
    if config == {}:
        return False
    if isinstance(config, dict) and config.keys() == {"Foreground"}:
        sessions = config["Foreground"]
        if isinstance(sessions, dict) and len(sessions) == 1:
            [config] = sessions.values()
    if _is_funnel(config):
        return True
    raise OSError("unrecognized Funnel status")


def background_mapped() -> bool:
    """Whether the one Funnel that a persistent window allows is on.

    That is the background mapping from port 443 to the edge. A foreground session would end
    with its terminal. Like every other mapping it is unknown here.
    """
    config = _serve_config()
    if config == {}:
        return False
    if _is_funnel(config, "443", EDGE):
        return True
    raise OSError("unrecognized Funnel status")


def expire() -> None:
    """Let the helper write KILL and turn Funnel off. Raises unless it confirms both."""
    # Without SUDO_UID the helper knows that root itself is calling.
    environment = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "SHLVL": "1"}
    subprocess.run([HELPER, "EXPIRE"], env=environment, check=True, timeout=30)  # noqa: S603


def _full_sync(descriptor: int) -> None:
    """Have the drive store everything synced so far. On macOS, fsync may stop at its cache."""
    command = getattr(fcntl, "F_FULLFSYNC", None)
    if command is None:
        os.fsync(descriptor)
    else:
        fcntl.fcntl(descriptor, command)


class _Armed:
    """WatchdogGuard's view of the window file. Only the helper writes it."""

    def __init__(self, store: ControlDirectory, window: Window | None) -> None:
        self._store = store
        self._window = window
        self._state: WatchdogState | None = None
        # Whether the harness was closed at the last look.
        self.pending = True

    @property
    def armed(self) -> bool:
        return self._state is not None

    def arm(self, state: WatchdogState) -> None:
        self._state = state

    def read(self) -> WatchdogState:
        if self._state is None:
            raise OSError
        now = self._store.snapshot()
        if now.window != self._window:
            raise OSError
        self.pending = now.pending
        return self._state

    def close(self) -> None:
        # FunnelWatchdog._close handles the durable writes and EXPIRE together.
        pass


class FunnelWatchdog:
    def __init__(
        self,
        control: Path,
        pins: Path,
        *,
        owner_uid: int = 0,
        clock: Clock = time.time,
        monotonic: Clock = time.monotonic,
        mapped: Callable[[], bool] = funnel_mapped,
        background: Callable[[], bool] = background_mapped,
        expire: Callable[[], None] = expire,
        log: Callable[[str], None] = lambda event: None,
    ) -> None:
        self._control = control
        self._pins = pins
        self._owner = owner_uid
        self._store = ControlDirectory(control, owner_uid)
        self._clock = clock
        self._monotonic = monotonic
        self._mapped = mapped
        self._background = background
        self._expire = expire
        self._log = log
        self._instance = secrets.token_hex(8)
        self._started = False
        self._guard: WatchdogGuard | None = None
        self._window: Window | None = None
        self._file = _Armed(self._store, None)
        self._end = 0.0
        self._beat = 0.0
        # Only a restarting process can wait longer than the heartbeat limit.
        self._confirmed = True
        self._waiting_for_first = False
        self._reason = ""
        self._last = ""

    def _say(self, event: str) -> None:
        if event != self._last:
            self._last = event
            self._log(event)

    def _find(self) -> None:
        """Start guarding a window, if there is one."""
        restarted, self._started = not self._started, True
        window = None
        try:
            state = self._store.snapshot()
        except OSError:
            # Nothing was armed under this process, and the services deny by themselves.
            # A new process cannot know what its predecessor left behind.
            if not restarted:
                self._say("control_state_unreadable")
                return
        else:
            window = state.window
            # A heartbeat without a window means that a closure was never finished.
            if window is None and state.heartbeat is None:
                return
        self._file = _Armed(self._store, window)
        guard = WatchdogGuard(self._file, self._clock, self._observe, self._close)
        self._guard, self._window = guard, window
        if window is None or (restarted and not self._left_behind(state)):
            # An unarmed guard trips on its first check.
            self._say("unfinished_window")
            return
        self._beat = self._clock()
        self._confirmed = True
        self._waiting_for_first = restarted and window.persistent
        if window.persistent:
            # The helper arms a closed harness, and this process looks every few seconds.
            fresh = state.pending and 0 <= self._beat - window.number <= HEARTBEAT_LIMIT
            # What the process before this one saw admits nobody from here on.
            valid = self._write(window, window.number) if restarted else fresh
            event = "found_persistent"
        else:
            self._end = self._monotonic() + window.number - self._beat
            valid, event = True, "armed_public" if window.public else "armed_staging"
        try:
            require(valid, 503)
            guard.arm(
                WatchdogState(
                    window.deadline, self._instance, HEARTBEAT_LIMIT, persistent=window.persistent
                )
            )
            self._say(event)
        except Denied:
            self._say("invalid_window")

    def _left_behind(self, state: Snapshot) -> bool:
        """Whether an earlier process guarded this persistent window until it ended.

        The helper retires WINDOW and the watchdog retires HEARTBEAT. Either write
        rules out resumption. An arming-second heartbeat is enough to resume even
        while closed, but cannot admit requests.
        """
        window, beat, now = state.window, state.heartbeat, self._clock()
        return (
            window is not None
            and window.persistent
            and beat is not None
            and beat[0] == window.number
            and window.number <= beat[1] <= now
            and (state.pending or window.number <= (state.opened or 0) <= now)
        )

    def _observe(self) -> Observation:
        if self._window is not None and self._window.persistent:
            return self._observe_persistent()
        mapped = self._mapped()
        staged = self._window is not None and not self._window.public
        lost = self._monotonic() >= self._end or (staged and mapped is not False)
        return Observation(self._instance, self._beat, lost=lost)

    def _close(self) -> None:
        """End the window for good."""
        retired = True
        try:
            if self._window is not None and self._window.persistent:
                # A pre-arming heartbeat rules out resumption even if EXPIRE never starts.
                retired = self._write(self._window, self._window.number - 1)
                if self._file.armed:
                    self._say(self._reason)
        finally:
            # The helper retires WINDOW independently, even if writing or logging failed.
            self._expire()
        if not retired and not self._disarmed():
            raise OSError("persistent retirement unconfirmed")

    def _observe_persistent(self) -> Observation:
        """An unknown mapping raises. A missing answer or mapping only holds the heartbeat back."""
        self._reason = "unexpected_funnel_status"
        try:
            # The owner starts Funnel before REOPEN, and LOCKDOWN ends it after closing.
            self._confirmed = self._background() or self._file.pending
        except NoAnswer:
            self._confirmed = False
        self._reason = (
            "heartbeat_timeout_or_clock_error" if self._confirmed else "waiting_for_funnel"
        )
        if self._waiting_for_first:
            self._beat = self._clock()
            # A subsequent write failure must not extend the startup allowance.
            self._waiting_for_first = not self._confirmed
        return Observation(self._instance, self._beat)

    def tick(self) -> None:
        if self._guard is None:
            self._find()
        if self._guard is None:
            return
        started = self._clock()
        if not self._guard.tripped:
            self._reason = "window_changed_or_unreadable"
        try:
            self._guard.check()
        except Denied as error:
            if str(error) == "closure_failed":
                self._say("closure_failed")
            else:
                self._guard = self._window = None
                self._say("closed")
            return
        if self._confirmed:
            self._publish(started)
        else:
            self._say("waiting_for_funnel")

    def _publish(self, started: float) -> None:
        # A beat that never reached the disk does not count here either.
        window = self._window
        assert window is not None  # noqa: S101  # narrows the type
        if not window.persistent:
            now = self._clock()
            if self._write(window, int(now)):
                self._beat = now
            return
        # A beat carries the second in which this look began. So it is from after OPENED only if
        # this look found the harness open after that REOPEN, and then the mapping. While a stop
        # is pending, the second of arming keeps the window and admits nobody.
        if self._write(window, window.number if self._file.pending else int(started)):
            self._beat = started
            self._say("armed_persistent")

    @contextmanager
    def _unretired(self, window: Window) -> Iterator[None]:
        """Exclude the helper, and check that it has not retired the window or its heartbeat.

        It can do that while a mapping query is in flight, and nothing may undo it, not even an
        orderly stop or a restart. Both sides lock the pins. Only root can open those, and any
        account that can open a file can also hold its lock. This side never waits.
        """
        pins = os.open(self._pins, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(pins)
            private = info.st_uid == self._owner and not info.st_mode & 0o077
            if not (private and stat.S_ISREG(info.st_mode)):
                raise PermissionError
            fcntl.flock(pins, fcntl.LOCK_EX | fcntl.LOCK_NB)
            state = self._store.snapshot()
            beat = state.heartbeat
            if state.window != window or (beat is not None and beat[1] < beat[0]):
                raise OSError("window retired")
            yield
        finally:
            os.close(pins)

    def _write(self, window: Window, second: int) -> bool:
        """Replace HEARTBEAT, and say whether that worked."""
        temporary = self._control.parent / ".heartbeat"
        # A retirement needs no lock, because it undoes nothing. So neither a busy lock nor
        # unusable pins can hold it up. It is also the only beat that must outlast a power cut.
        # Without any other, the next process finds an older one or ends the window.
        publishing = window.persistent and second >= window.number
        try:
            with temporary.open("w") as file:
                file.write(f"{window.number} {second}\n")
                if window.persistent:
                    file.flush()
                    os.fsync(file.fileno())
            temporary.chmod(0o644)
            with self._unretired(window) if publishing else nullcontext():
                temporary.replace(self._control / "HEARTBEAT")
                if window.persistent:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                    directory = os.open(self._control, flags)
                    try:
                        os.fsync(directory) if publishing else _full_sync(directory)
                    finally:
                        os.close(directory)
        except OSError:
            self._say("heartbeat_failed")
            return False
        return True

    def _disarmed(self) -> bool:
        """Whether the helper has ended the window. It removes both files last."""
        try:
            state = self._store.snapshot()
        except OSError:
            return False
        return state.window is None and state.heartbeat is None

    def _resumable(self) -> bool:
        """Whether the next process may go on with the window, because nothing has ended it."""
        if self._guard is None or self._guard.tripped or self._window is None:
            return False
        if not self._file.armed:
            # This process has refused the window, and was stopped before it could end it.
            return False
        try:
            state = self._store.snapshot()
            return state.window == self._window and self._left_behind(state)
        except OSError:
            return False

    def stop(self) -> None:
        """Leave no window behind when this process is told to end, except a persistent one."""
        if self._guard is None or self._disarmed():
            return
        # Withdraw admission before exiting. If that cannot be made durable, end the window.
        if (
            self._window is not None
            and self._resumable()
            and self._write(self._window, self._window.number)
        ):
            self._say("left_to_the_next_process")
            return
        if not self._guard.tripped:
            self._reason = "window_changed_or_unreadable"
        try:
            self._close()
            self._say("closed")
        except Exception:
            # The next process finds the window and tries again.
            self._say("closure_failed")


def main() -> int:
    if os.geteuid() != 0:
        print("The watchdog must run as root.", file=sys.stderr)
        return 1

    def log(event: str) -> None:
        print(utc_now(), event, file=sys.stderr, flush=True)

    os.umask(0o022)
    watchdog = FunnelWatchdog(CONTROL, PINS, log=log)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log("started")
    try:
        while True:
            watchdog.tick()
            time.sleep(TICK_SECONDS)
    finally:
        watchdog.stop()


if __name__ == "__main__":
    sys.exit(main())

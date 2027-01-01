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
- A new process goes on with it, if the last heartbeat names it. An orderly stop leaves it.
- A heartbeat needs Tailscale's word: an answer while the harness is closed, and the one
  background mapping in front of the edge while it is open. Without that word this process
  stays silent, and more than HEARTBEAT_LIMIT seconds of silence close the window. Only
  before its first heartbeat may a process wait longer, because it has admitted nobody yet:
  after a reboot Tailscale first gives no answer, and then reports no mapping until it is
  logged in. Any other mapping closes the window at once. Nothing here turns Funnel on.
"""

import json
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .control_directory import HEARTBEAT_LIMIT, ControlDirectory, Snapshot, Window
from .oauth_boundary import Clock, Denied, require
from .protocol import utc_now
from .watchdog import Observation, WatchdogGuard, WatchdogState

CONTROL = Path("/Library/Application Support/KidsHarness/control")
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


class _Armed:
    """WatchdogGuard's view of the window file. Only the helper writes it."""

    def __init__(self, store: ControlDirectory, window: Window | None) -> None:
        self._store = store
        self._window = window
        self._state: WatchdogState | None = None
        # Whether the harness was closed at the last look.
        self.pending = True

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
        # The KILL marker written by EXPIRE is the durable latch.
        pass


class FunnelWatchdog:
    def __init__(
        self,
        control: Path,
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
        # For a persistent window: Tailscale's word on this tick, and any heartbeat so far.
        self._confirmed = True
        self._vouched = False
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
        guard = WatchdogGuard(self._file, self._clock, self._observe, self._expire)
        self._guard, self._window = guard, window
        if window is None or (restarted and not self._left_behind(state)):
            # An unarmed guard trips on its first check.
            self._say("unfinished_window")
            return
        self._beat = self._clock()
        self._confirmed, self._vouched = True, False
        if window.persistent:
            # The helper arms a closed harness, and this process looks every few seconds.
            fresh = state.pending and 0 <= self._beat - window.number <= HEARTBEAT_LIMIT
            valid, event = restarted or fresh, "found_persistent"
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

        Its last heartbeat proves that, and shows that the clock has not run backwards since.
        Every closure starts by making the window a timed one, so an interrupted closure is
        finished and never taken back.
        """
        window, beat = state.window, state.heartbeat
        return (
            window is not None
            and window.persistent
            and beat is not None
            and beat[0] == window.number
            and window.number <= beat[1] <= self._clock()
        )

    def _observe(self) -> Observation:
        if self._window is not None and self._window.persistent:
            return self._observe_persistent()
        mapped = self._mapped()
        staged = self._window is not None and not self._window.public
        lost = self._monotonic() >= self._end or (staged and mapped is not False)
        return Observation(self._instance, self._beat, lost=lost)

    def _observe_persistent(self) -> Observation:
        """An unknown mapping raises. A missing answer or mapping only holds the heartbeat back."""
        try:
            # The owner starts Funnel before REOPEN, and LOCKDOWN ends it after closing.
            self._confirmed = self._background() or self._file.pending
        except NoAnswer:
            self._confirmed = False
        if not self._vouched:
            self._beat = self._clock()
        return Observation(self._instance, self._beat)

    def tick(self) -> None:
        if self._guard is None:
            self._find()
        if self._guard is None:
            return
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
            self._publish()
        else:
            self._say("waiting_for_funnel")

    def _publish(self) -> None:
        # A beat that never reached the disk does not count here either.
        assert self._window is not None  # noqa: S101  # narrows the type
        now = self._clock()
        temporary = self._control.parent / ".heartbeat"
        try:
            with temporary.open("w") as file:
                file.write(f"{self._window.number} {int(now)}\n")
                if self._window.persistent:
                    # The next process needs it after a power cut.
                    file.flush()
                    os.fsync(file.fileno())
            temporary.chmod(0o644)
            temporary.replace(self._control / "HEARTBEAT")
        except OSError:
            self._say("heartbeat_failed")
        else:
            self._beat = now
            if self._window.persistent:
                self._vouched = True
                self._say("armed_persistent")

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
        try:
            return self._window.persistent and self._store.snapshot().window == self._window
        except OSError:
            return False

    def stop(self) -> None:
        """Leave no window behind when this process is told to end, except a persistent one."""
        if self._guard is None or self._disarmed():
            return
        if self._resumable():
            self._say("left_to_the_next_process")
            return
        try:
            self._expire()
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
    watchdog = FunnelWatchdog(CONTROL, log=log)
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

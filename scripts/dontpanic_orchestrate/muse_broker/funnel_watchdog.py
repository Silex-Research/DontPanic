"""Root watchdog for one temporary Funnel window, independent of the edge and the broker.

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

from .control_directory import HEARTBEAT_LIMIT, ControlDirectory, Window
from .oauth_boundary import Clock, Denied
from .protocol import utc_now
from .watchdog import Observation, WatchdogGuard, WatchdogState

CONTROL = Path("/Library/Application Support/KidsHarness/control")
HELPER = "/Library/PrivilegedHelperTools/com.silex.kidsharness.control"
TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
# launchd starts the watchdog without a shell environment. Without SHLVL, macOS Tailscale.app
# tries to start its GUI instead of acting as the CLI.
TAILSCALE_ENV = {"PATH": "/usr/bin:/bin", "SHLVL": "1"}
TICK_SECONDS = 2
LOOPBACK = re.compile(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}")


def _is_funnel(config: Any) -> bool:
    """Whether a serve config is exactly one HTTPS Funnel in front of a loopback port."""
    try:
        [(entry, site)] = config["Web"].items()
        proxy = site["Handlers"]["/"]["Proxy"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    match = re.fullmatch(r"[a-z0-9.-]+:(443|8443)", entry)
    if match is None or not isinstance(proxy, str) or not LOOPBACK.fullmatch(proxy):
        return False
    expected = {
        "TCP": {match[1]: {"HTTPS": True}},
        "Web": {entry: {"Handlers": {"/": {"Proxy": proxy}}}},
        "AllowFunnel": {entry: True},
    }
    # Compared as text, because in Python the number 1 equals True.
    return json.dumps(config, sort_keys=True) == json.dumps(expected, sort_keys=True)


def funnel_mapped() -> bool:
    """Whether Tailscale maps the public Funnel port 443. Unknown status trips the watchdog.

    The JSON status is an empty object when nothing is served. A background mapping is the
    root object itself. A foreground session has the same shape, under its ID in "Foreground".
    A Funnel left on 8443 by an older installation counts as mapped too. Anything but exactly
    one such Funnel is unknown.
    """
    result = subprocess.run(  # noqa: S603  # fixed command
        [TAILSCALE, "funnel", "status", "--json"],
        env=TAILSCALE_ENV,
        capture_output=True,
        check=True,
        text=True,
        timeout=4,
    )
    try:
        config = json.loads(result.stdout)
    except ValueError:
        raise OSError("unrecognized Funnel status") from None
    if config == {}:
        return False
    if isinstance(config, dict) and config.keys() == {"Foreground"}:
        sessions = config["Foreground"]
        if isinstance(sessions, dict) and len(sessions) == 1:
            [config] = sessions.values()
    if _is_funnel(config):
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

    def arm(self, state: WatchdogState) -> None:
        self._state = state

    def read(self) -> WatchdogState:
        if self._state is None or self._store.snapshot().window != self._window:
            raise OSError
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
        expire: Callable[[], None] = expire,
        log: Callable[[str], None] = lambda event: None,
    ) -> None:
        self._control = control
        self._store = ControlDirectory(control, owner_uid)
        self._clock = clock
        self._monotonic = monotonic
        self._mapped = mapped
        self._expire = expire
        self._log = log
        self._instance = secrets.token_hex(8)
        self._started = False
        self._guard: WatchdogGuard | None = None
        self._window: Window | None = None
        self._end = 0.0
        self._beat = 0.0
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
        guard = WatchdogGuard(_Armed(self._store, window), self._clock, self._observe, self._expire)
        self._guard, self._window = guard, window
        if restarted or window is None:
            # An unarmed guard trips on its first check.
            self._say("unfinished_window")
            return
        self._beat = self._clock()
        self._end = self._monotonic() + window.deadline - self._beat
        try:
            guard.arm(WatchdogState(window.deadline, self._instance, HEARTBEAT_LIMIT))
            self._say("armed_public" if window.public else "armed_staging")
        except Denied:
            self._say("invalid_window")

    def _observe(self) -> Observation:
        mapped = self._mapped()
        staged = self._window is not None and not self._window.public
        lost = self._monotonic() >= self._end or (staged and mapped is not False)
        return Observation(self._instance, self._beat, lost=lost)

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
        self._publish()

    def _publish(self) -> None:
        # A beat that never reached the disk does not count here either.
        assert self._window is not None  # noqa: S101  # narrows the type
        now = self._clock()
        temporary = self._control.parent / ".heartbeat"
        try:
            temporary.write_text(f"{self._window.deadline} {int(now)}\n")
            temporary.chmod(0o644)
            temporary.replace(self._control / "HEARTBEAT")
        except OSError:
            self._say("heartbeat_failed")
        else:
            self._beat = now

    def _disarmed(self) -> bool:
        """Whether the helper has ended the window. It removes both files last."""
        try:
            state = self._store.snapshot()
        except OSError:
            return False
        return state.window is None and state.heartbeat is None

    def stop(self) -> None:
        """Leave no window behind when this process is told to end."""
        if self._guard is None or self._disarmed():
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

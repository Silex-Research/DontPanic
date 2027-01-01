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
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from .contracts import MAX_BYTES, Rejected, _invalid_number, _unique
from .control_directory import HEARTBEAT_LIMIT, ControlDirectory, Snapshot, Window
from .oauth_boundary import Clock, Denied, Endpoints
from .protocol import utc_now
from .watchdog import Observation, WatchdogGuard, WatchdogState

CONTROL = Path("/Library/Application Support/KidsHarness/control")
HELPER = "/Library/PrivilegedHelperTools/com.silex.kidsharness.control"
TAILSCALE = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
# launchd starts the watchdog without a shell environment. Without SHLVL, macOS Tailscale.app
# tries to start its GUI instead of acting as the CLI.
TAILSCALE_ENV = {"PATH": "/usr/bin:/bin", "SHLVL": "1"}
TICK_SECONDS = 2
EDGE_TARGET = "http://127.0.0.1:8443"
PINS = Path("/opt/kids-harness/config/pins.conf")


def pinned_origin() -> str:
    """Use the installer's origin pin, never a name learned from status."""
    fd = os.open(PINS, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid
            or info.st_mode & 0o077
            or info.st_size > MAX_BYTES
        ):
            raise PermissionError
        [origin] = [line[7:] for line in stream if line.startswith(b"ORIGIN=")]
    return origin.decode("ascii").removesuffix("\n")


def status_json(raw: str) -> dict:
    """Only the literal empty object establishes closure. Preserve duplicate-key errors."""
    try:
        if type(raw) is str and len(raw) <= MAX_BYTES:
            value = json.loads(raw, object_pairs_hook=_unique, parse_constant=_invalid_number)
            if type(value) is dict:
                return value
    except (ValueError, RecursionError, Rejected):
        pass
    raise OSError("unrecognized Funnel status")


def _session(config: dict) -> dict:
    if config.keys() != {"Foreground"}:
        return config
    sessions = config["Foreground"]
    if type(sessions) is dict and len(sessions) == 1:
        [(key, session)] = sessions.items()
        if re.fullmatch(r"[A-Za-z0-9_-]{1,128}", key) and type(session) is dict and session:
            return session
    raise OSError("unrecognized Funnel status")


def _mapping(entry: str, port: str, proxy: str) -> dict:
    return {
        "TCP": {port: {"HTTPS": True}},
        "Web": {entry: {"Handlers": {"/": {"Proxy": proxy}}}},
        "AllowFunnel": {entry: True},
    }


def public_route(origin: str) -> dict:
    Endpoints(origin)
    if not re.fullmatch(r"https://[a-z0-9.-]+[a-z]", origin):
        raise OSError("invalid origin pin")
    return _mapping(origin[8:] + ":443", "443", EDGE_TARGET)


def _exact(config: dict, expected: dict) -> bool:
    # In Python 1 == True. Require identical JSON types too.
    return json.dumps(config, sort_keys=True) == json.dumps(expected, sort_keys=True)


def _is_funnel(config: dict, origin: str) -> bool:
    return _exact(_session(config), public_route(origin))


def _status(command: str, binary: str) -> str:
    result = subprocess.run(  # noqa: S603  # fixed read-only status
        [binary, command, "status", "--json"],
        env=TAILSCALE_ENV,
        capture_output=True,
        check=True,
        text=True,
        timeout=1,
    )
    if result.stderr:
        raise OSError("unrecognized Funnel status")
    return result.stdout


def read_routes(binary: str = TAILSCALE) -> tuple[str, str]:
    return _status("serve", binary), _status("funnel", binary)


def exact_mapping(status: tuple[str, str], origin: str) -> bool:
    serve, funnel = map(status_json, status)
    if not serve and not funnel:
        return False
    if _exact(serve, funnel) and _is_funnel(serve, origin):
        return True
    raise OSError("unrecognized Funnel status")


def allowed_mapping(state: Snapshot, mapped: bool) -> bool:
    # ARM-PUBLIC starts CLOSED. REOPEN ends setup and needs a working route.
    if type(mapped) is not bool:
        return False
    if not state.window or not state.window.public or state.marker:
        return not mapped
    return mapped or state.pending


def funnel_mapped() -> bool:
    """Exposure inventory for shutdown only. Legacy mappings never grant admission."""
    config = _session(status_json(_status("funnel", TAILSCALE)))
    if not config:
        return False
    try:
        [(entry, site)] = config["Web"].items()
        proxy = site["Handlers"]["/"]["Proxy"]
        match = re.fullmatch(r"[a-z0-9.-]+:(443|8443)", entry)
        if (
            match
            and re.fullmatch(r"http://(?:127\.0\.0\.1|localhost|\[::1\]):[0-9]{1,5}", proxy)
            and _exact(config, _mapping(entry, match[1], proxy))
        ):
            return True
    except (AttributeError, KeyError, TypeError, ValueError):
        pass
    raise OSError("unrecognized Funnel status")


def expire() -> None:
    """Let the helper write KILL and turn Funnel off. Raises unless it confirms both."""
    # Without SUDO_UID the helper knows that root itself is calling.
    environment = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "SHLVL": "1"}
    subprocess.run([HELPER, "EXPIRE"], env=environment, check=True, timeout=30)  # noqa: S603


def lockdown() -> None:
    """Fixed root-only path. Never take a command from a status document."""
    subprocess.run(  # noqa: S603
        [HELPER, "CONTAIN"],
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "SHLVL": "1"},
        check=True,
        timeout=10,
    )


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
        mapped: Callable[[], bool] | None = None,
        expire: Callable[[], None] = expire,
        escalate: Callable[[], None] | None = None,
        log: Callable[[str], None] = lambda event: None,
    ) -> None:
        self._control = control
        self._store = ControlDirectory(control, owner_uid)
        self._clock = clock
        self._monotonic = monotonic
        self._mapped = mapped
        self._expire = expire
        self._escalate = escalate
        self._retry = False
        self._log = log
        self._instance = secrets.token_hex(8)
        self._started = False
        self._guard: WatchdogGuard | None = None
        self._window: Window | None = None
        self._end = 0.0
        self._beat = 0.0
        self._published = None
        self._last = ""

    def _say(self, event: str) -> None:
        if event != self._last:
            self._last = event
            self._log(event)

    def _contain(self):
        if self._escalate:
            try:
                self._escalate()
                self._retry = False
            except Exception:
                self._retry = True
                self._say("lockdown_failed")

    def _find(self) -> None:
        """Start guarding a window, if there is one."""
        restarted, self._started = not self._started, True
        window = None
        try:
            state = self._store.snapshot()
        except OSError:
            # Nothing was armed under this process, and the services deny by themselves.
            # A new process cannot know what its predecessor left behind.
            self._retry = True
            if not restarted:
                self._say("control_state_unreadable")
                self._contain()
                return
        else:
            window = state.window
            # A heartbeat without a window means that a closure was never finished.
            if window is None and state.heartbeat is None:
                return
        guard = WatchdogGuard(_Armed(self._store, window), self._clock, self._observe, self._expire)
        self._guard, self._window = guard, window
        self._published = None
        if restarted or window is None:
            # An unarmed guard trips on its first check.
            self._say("unfinished_window")
            return
        try:
            self._beat = self._clock()
            self._end = self._monotonic() + window.deadline - self._beat
            guard.arm(WatchdogState(window.deadline, self._instance, HEARTBEAT_LIMIT))
            self._say("armed_public" if window.public else "armed_staging")
        except Exception:
            self._say("invalid_window")

    def _observe(self) -> Observation:
        try:
            mapped = (
                self._mapped() if self._mapped else exact_mapping(read_routes(), pinned_origin())
            )
            state = self._store.snapshot()
        except Exception:
            self._retry = True
            raise
        if type(mapped) is not bool or (mapped and state.window and not state.window.public):
            self._retry = True
        lost = (
            not 0 <= self._monotonic() < self._end
            or state.window != self._window
            or (self._published is not None and self._published != state.heartbeat)
            or not allowed_mapping(state, mapped)
        )
        return Observation(self._instance, self._beat, lost=lost)

    def tick(self) -> None:
        if self._retry:
            self._contain()
        if self._guard is None:
            self._find()
        if self._guard is None:
            return
        try:
            self._guard.check()
        except Denied as error:
            if str(error) == "closure_failed":
                self._say("closure_failed")
                self._contain()
            else:
                if self._retry:
                    self._contain()
                self._guard = self._window = None
                self._say("closed")
            return
        self._publish()

    def _publish(self) -> None:
        # A beat that never reached the disk does not count here either.
        assert self._window is not None  # noqa: S101  # narrows the type
        temporary = self._control.parent / ".heartbeat"
        try:
            now = self._clock()
            temporary.write_text(f"{self._window.deadline} {int(now)}\n")
            temporary.chmod(0o644)
            temporary.replace(self._control / "HEARTBEAT")
        except Exception:
            self._say("heartbeat_failed")
            self._contain()
        else:
            self._beat = now
            self._published = self._window.deadline, int(now)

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
            self._contain()


def main() -> int:
    if os.geteuid() != 0:
        print("The watchdog must run as root.", file=sys.stderr)
        return 1

    def log(event: str) -> None:
        print(utc_now(), event, file=sys.stderr, flush=True)

    os.umask(0o022)
    watchdog = FunnelWatchdog(CONTROL, log=log, escalate=lockdown)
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

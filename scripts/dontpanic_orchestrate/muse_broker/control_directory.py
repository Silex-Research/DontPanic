"""Read-only view of the root-owned control directory written by the kill-switch helper.

deploy/kids-harness/helper and the watchdog share this layout:

STATE               exactly "kids-harness-control v1". Always present. ARM and rollback lock it.
CLOSED              a stop is pending until the owner reopens.
OPENED              epoch second of the last owner REOPEN. Required once not closed.
KILL, LOCKDOWN      level 2 and level 3 markers.
DISABLE-<user>      level 1 markers.
REVOKE-<scope>      random generation of the latest stop for "all" or one user, renewed before
                    that stop is lifted. It outlives the marker, so a broker that was down
                    still learns about the stop.
WINDOW              "<deadline> staging" or "<deadline> public", armed by the owner.
                    "persistent <epoch second of arming>" is public too, but has no deadline.
HEARTBEAT           "<number> <epoch second>", issued by the root watchdog. The number is
                    the one in WINDOW, so that a heartbeat vouches for a single window.
                    A persistent window admits only on a beat from after OPENED. The second of
                    arming itself therefore keeps the window without admitting anybody, and a
                    beat from before it gives the window up. The helper retires every
                    persistent window with the same "2 1".

A stop marker counts by presence alone. Anything missing, unreadable, writable by others
or unexpected raises, and callers treat that as a stop.
"""

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .contracts import PRINCIPALS
from .emergency_controls import _State
from .oauth_boundary import Clock, Denied, require

VERSION = b"kids-harness-control v1\n"
_DISABLE = {f"DISABLE-{p}": p for p in PRINCIPALS}
_REVOKE = {f"REVOKE-{scope}": scope for scope in ("all", *PRINCIPALS)}
_NAMES = {"STATE", "CLOSED", "OPENED", "KILL", "LOCKDOWN", "WINDOW", "HEARTBEAT"}
_NAMES |= _DISABLE.keys() | _REVOKE.keys()
_EPOCH = r"[1-9][0-9]{0,11}"
# A window dies with its watchdog. Both sides use this limit, in seconds.
HEARTBEAT_LIMIT = 10


def _fields(data: dict[str, bytes], name: str, pattern: str) -> tuple[str, ...] | None:
    """Parse one single-line file. An absent file is fine, a malformed one is not."""
    if name not in data:
        return None
    match = re.fullmatch(pattern + "\n", data[name].decode("latin-1"))
    if match is None:
        raise OSError
    return match.groups()


@dataclass(frozen=True)
class Window:
    """The number is the deadline, or for a persistent window the second it was armed."""

    number: int
    public: bool
    persistent: bool = False

    @property
    def deadline(self) -> int | None:
        return None if self.persistent else self.number


def _window(data: dict[str, bytes]) -> Window | None:
    # An installation from before persistent windows rejects their marker, and so denies.
    pattern = f"(?:({_EPOCH}) (staging|public)|persistent ({_EPOCH}))"
    fields = _fields(data, "WINDOW", pattern)
    if fields is None:
        return None
    deadline, mode, armed = fields
    if armed:
        return Window(int(armed), public=True, persistent=True)
    return Window(int(deadline), mode == "public")


@dataclass(frozen=True)
class Snapshot:
    disabled: tuple[str, ...]
    marker: str
    pending: bool
    opened: int | None
    stops: dict[str, str]
    window: Window | None
    heartbeat: tuple[int, int] | None

    @property
    def label(self) -> str:
        return self.marker or ("CLOSED" if self.pending else "OPEN")


class ControlDirectory:
    """A ControlStateStore for EmergencyControlManager. Services can never write it."""

    def __init__(self, path: Path, owner_uid: int = 0) -> None:
        self._path = path
        self._owner = owner_uid

    def _trusted(self, info: os.stat_result) -> None:
        if info.st_uid != self._owner or info.st_mode & 0o022:
            raise PermissionError

    def _content(self, name: str, directory: int) -> bytes:
        # O_NONBLOCK keeps a planted FIFO from hanging the request.
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(file)
            self._trusted(info)
            if not stat.S_ISREG(info.st_mode):
                raise OSError
            return os.read(file, 64)
        finally:
            os.close(file)

    def snapshot(self) -> Snapshot:
        # CLEAR, REOPEN and CLEAR-user-* may remove a marker between the listing and its
        # reading. That is no damage, so list again. A missing directory stays an error.
        for _ in range(4):
            try:
                return self._snapshot()
            except FileNotFoundError:
                continue
        return self._snapshot()

    def _snapshot(self) -> Snapshot:
        directory = os.open(self._path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self._trusted(os.fstat(directory))
            names = set(os.listdir(directory))
            if not names <= _NAMES:
                raise OSError
            data = {name: self._content(name, directory) for name in names}
        finally:
            os.close(directory)
        if data.get("STATE") != VERSION:
            raise OSError
        marker = next((name for name in ("LOCKDOWN", "KILL") if name in names), "")
        pending = bool(marker) or "CLOSED" in names
        opened = _fields(data, "OPENED", f"({_EPOCH})")
        if opened is None and not pending:
            raise OSError
        window = _window(data)
        beat = _fields(data, "HEARTBEAT", f"({_EPOCH}) ({_EPOCH})")
        stops = {
            scope: fields[0]
            for name, scope in _REVOKE.items()
            if (fields := _fields(data, name, "([0-9a-f]{32})"))
        }
        return Snapshot(
            tuple(sorted(_DISABLE[name] for name in names & _DISABLE.keys())),
            marker,
            pending,
            int(opened[0]) if opened else None,
            stops,
            window,
            (int(beat[0]), int(beat[1])) if beat else None,
        )

    def read(self) -> bytes:
        now = self.snapshot()
        return _State(
            disabled=list(now.disabled),
            marker=now.marker,
            pending=now.pending,
            generation=int(now.pending),
        ).encode()

    def write(self, data: bytes) -> None:
        raise PermissionError


class ExposureWindow:
    """Admit only inside an armed window that the root watchdog is guarding right now.

    Takes the WatchdogGuard position in EdgePolicy. The deadline is the one the owner
    armed, and no reopening or restart can move it. A service-side limit also counts from
    the last REOPEN. Zero minutes drops only that second limit, never the watchdog.
    A persistent window has neither limit. It lives by the heartbeat alone, and the watchdog
    must have looked at it after the last REOPEN.
    """

    def __init__(self, store: ControlDirectory, clock: Clock, minutes: int) -> None:
        require(type(minutes) is int and 0 <= minutes <= 30)
        self._store = store
        self._clock = clock
        self._seconds = minutes * 60

    def _in_time(self, window: Window, opened: int, beat: int, now: float) -> bool:
        if window.deadline is None:
            # Armed, reopened, then seen by the watchdog. Whole seconds cannot tell whether a
            # beat in the second of REOPEN came before it, so that one does not count yet.
            return window.number <= opened < beat <= now
        limit = opened + self._seconds if self._seconds else window.deadline
        return opened <= now < min(window.deadline, limit)

    def check(self, *, on_failure: object = None, state: Snapshot | None = None) -> None:
        """Judge the given snapshot, or a new one."""
        try:
            state = state or self._store.snapshot()
            now = self._clock()
            opened, window, beat = state.opened, state.window, state.heartbeat
            valid = (
                opened is not None
                and window is not None
                and not (window.persistent and state.pending)
                and beat is not None
                and self._in_time(window, opened, beat[1], now)
                and beat[0] == window.number
                and 0 <= now - beat[1] <= HEARTBEAT_LIMIT
            )
        except Exception:
            valid = False
        if not valid:
            raise Denied(503)

"""Read-only view of the root-owned control directory written by the kill-switch helper.

deploy/kids-harness/helper writes everything except HEARTBEAT. All sides share this layout:

STATE               exactly "kids-harness-control v1". Always present. ARM and rollback lock it.
CLOSED              a stop is pending until the owner reopens.
OPENED              epoch second of the last owner REOPEN. Required once not closed.
KILL, LOCKDOWN      level 2 and level 3 markers.
DISABLE-<user>      level 1 markers.
REVOKE-<scope>      random generation of the latest stop for "all" or one user, renewed before
                    that stop is lifted. It outlives the marker, so a broker that was down
                    still learns about the stop.
WINDOW              "<deadline> staging" or "<deadline> public", armed by the owner.
HEARTBEAT           "<deadline> <epoch second>", written by the root watchdog only.

A stop marker counts by presence alone. Anything missing, unreadable, writable by others
or unexpected raises, and callers treat that as a stop.
"""

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .contracts import PRINCIPALS
from .emergency_controls import _State
from .oauth_boundary import Clock, Denied, require

if TYPE_CHECKING:
    from .model_policy import ModelPolicy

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
    deadline: int
    public: bool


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

    def _content(self, name: str, directory: int, *, limit: int = 64) -> bytes:
        # O_NONBLOCK keeps a planted FIFO from hanging the request.
        file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            info = os.fstat(file)
            self._trusted(info)
            if not stat.S_ISREG(info.st_mode):
                raise OSError
            if info.st_size > limit or info.st_nlink != 1:
                raise OSError
            return os.read(file, limit)
        finally:
            os.close(file)

    @contextmanager
    def fence(self):
        """Linearize short commits with helper mutations. Never span a worker wait."""
        try:
            fd = os.open(self._path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                self._trusted(info)
                require(stat.S_ISDIR(info.st_mode), 503)
                # A peer's marker update must not cancel an unrelated running turn.
                until = time.monotonic() + 0.5
                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= until:
                            raise
                        time.sleep(0.01)
                state = self.snapshot()
                require(os.path.samestat(info, self._path.lstat()), 503)
                yield state
            finally:
                os.close(fd)
        except OSError:
            raise Denied(503) from None

    def snapshot(self) -> Snapshot:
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
        window = _fields(data, "WINDOW", f"({_EPOCH}) (staging|public)")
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
            Window(int(window[0]), window[1] == "public") if window else None,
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
    """

    def __init__(self, store: ControlDirectory, clock: Clock, minutes: int) -> None:
        require(type(minutes) is int and 0 <= minutes <= 30)
        self._store = store
        self._clock = clock
        self._seconds = minutes * 60

    def check(self, *, on_failure: object = None, state: Snapshot | None = None) -> None:
        """Judge the given snapshot, or a new one."""
        try:
            state = state or self._store.snapshot()
            now = self._clock()
            opened, window, beat = state.opened, state.window, state.heartbeat
            valid = (
                opened is not None
                and window is not None
                and beat is not None
                and opened <= now < window.deadline
                and (not self._seconds or now < opened + self._seconds)
                and beat[0] == window.deadline
                and 0 <= now - beat[1] <= HEARTBEAT_LIMIT
            )
        except Exception:
            valid = False
        if not valid:
            raise Denied(503)


class ExposureVerdicts:
    """Root observer publishes beside control/, outside the helper's closed file set.

    A verdict is evidence only. The broker still checks its own grant, stop generation
    and installation permissions. No raw process, lease, route or user data on disk.
    """

    def __init__(
        self, store: ControlDirectory, policy: "ModelPolicy", clock: Clock, monotonic: Clock
    ) -> None:
        self.store = store
        self.policy = policy
        self.clock = clock
        self.monotonic = monotonic
        self._base = store._path.parent

    def _directory(self) -> int:
        fd = os.open(self._base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self.store._trusted(os.fstat(fd))
        except Exception:
            os.close(fd)
            raise
        return fd

    def _write(self, data: bytes) -> None:
        directory = self._directory()
        try:
            name = ".exposure-" + secrets.token_hex(12)
            fd = os.open(name, os.O_EXCL | os.O_CREAT | os.O_WRONLY, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fchmod(fd, 0o644)
            os.replace(name, "EXPOSURE", src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            os.close(directory)

    def invalidate(self) -> None:
        self._write(b"closed\n")

    def _binding(self, state: Snapshot, lease: str | None, principal: str | None) -> str:
        window = state.window
        identity = (
            self.policy.digest,
            state.stops.get("all"),
            state.opened,
            window.deadline if window else None,
            window.public if window else None,
            state.label,
            lease,
            principal if lease else None,
            state.stops.get(principal) if lease and principal else None,
        )
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def fresh(self, wall: float, uptime: float) -> bool:
        age = self.policy.limits["exposure"]["max_age_seconds"]
        return all(
            type(start) in (int, float)
            and type(now) in (int, float)
            and math.isfinite(start)
            and math.isfinite(now)
            and 0 <= start <= now <= start + age
            for start, now in ((wall, self.clock()), (uptime, self.monotonic()))
        )

    def publish(
        self,
        state: Snapshot,
        lease: str | None,
        wall: float,
        uptime: float,
        *,
        principal: str | None = None,
    ) -> None:
        require(self.fresh(wall, uptime), 503)
        require(lease is None or principal in PRINCIPALS, 503)
        key = self._binding(state, lease, principal)
        self._write(f"{key} {wall} {uptime}\n".encode())

    def check_closed(self) -> None:
        """Read-only preflight requires a freshly inspected, empty, disarmed installation."""
        self._check(None, None)

    def check(self, principal: str, *, lease: str | None = None) -> None:
        """Require at dispatch (specific guest) and result commit (verified empty)."""
        require(principal in PRINCIPALS, 503)
        self._check(principal, lease)

    def _check(self, principal: str | None, lease: str | None) -> None:
        try:
            require(self.policy.enabled and self.policy.local["enabled"], 503)
            require(lease is None or type(lease) is str and bool(lease), 503)
            directory = self._directory()
            try:
                raw = self.store._content("EXPOSURE", directory, limit=160)
            finally:
                os.close(directory)
            match = re.fullmatch(rb"([a-f0-9]{64}) ([0-9.]+) ([0-9.]+)\n", raw)
            require(match is not None, 503)
            state = self.store.snapshot()
            if principal is None:
                require(state.pending and not state.window and not state.heartbeat, 503)
            else:
                ExposureWindow(self.store, self.clock, 30).check(state=state)
                require(
                    not state.pending and principal not in state.disabled and "all" in state.stops,
                    503,
                )
            require(
                match[1].decode() == self._binding(state, lease, principal)
                and self.fresh(float(match[2]), float(match[3])),
                503,
            )
        except Exception:
            raise Denied(503) from None

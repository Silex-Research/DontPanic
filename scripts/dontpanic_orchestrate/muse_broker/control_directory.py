"""Read-only view of the root-owned control directory written by the kill-switch helper.

deploy/kids-harness/helper is the only writer. Both sides share this layout:

STATE               exactly "kids-harness-control v1". Always present.
CLOSED              a stop is pending until the owner reopens.
OPENED              epoch second of the last owner REOPEN. Required once not closed.
KILL, LOCKDOWN      level 2 and level 3 markers.
DISABLE-<user>      level 1 markers.

A marker counts by presence alone. Anything missing, unreadable, writable by others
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
_NAMES = {"STATE", "CLOSED", "OPENED", "KILL", "LOCKDOWN", *_DISABLE}


@dataclass(frozen=True)
class Snapshot:
    disabled: tuple[str, ...]
    marker: str
    pending: bool
    opened: int | None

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
        opened = data.get("OPENED")
        if opened is None and not pending:
            raise OSError
        if opened is not None and re.fullmatch(rb"[1-9][0-9]{0,11}\n", opened) is None:
            raise OSError
        return Snapshot(
            tuple(sorted(_DISABLE[name] for name in names & _DISABLE.keys())),
            marker,
            pending,
            None if opened is None else int(opened),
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
    """Admission deadline counted from the owner's REOPEN.

    Takes the WatchdogGuard position in EdgePolicy. The start time lives in root-owned
    state, so restarting a service can never extend a window. Zero minutes means no
    deadline, which is reserved for separately approved persistent exposure.
    """

    def __init__(self, store: ControlDirectory, clock: Clock, minutes: int) -> None:
        require(type(minutes) is int and 0 <= minutes <= 30)
        self._store = store
        self._clock = clock
        self._seconds = minutes * 60

    def check(self, *, on_failure: object = None) -> None:
        try:
            opened = self._store.snapshot().opened
            now = self._clock()
            valid = opened is not None and opened <= now
            valid = valid and (not self._seconds or now < opened + self._seconds)
        except Exception:
            valid = False
        if not valid:
            raise Denied(503)

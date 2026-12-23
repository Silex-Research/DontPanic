"""One independent watchdog guard per temporary window. No timer or IO here."""

import math
from collections.abc import Callable
from dataclasses import dataclass
from threading import RLock
from typing import Protocol

from .oauth_boundary import Clock, Denied, require


@dataclass(frozen=True)
class WatchdogState:
    deadline_epoch: float
    instance_id: str
    heartbeat_timeout_seconds: float
    restart_count: int = 0


@dataclass(frozen=True)
class Observation:
    instance_id: str
    heartbeat_epoch: float
    restart_count: int = 0
    lost: bool = False


class WatchdogStateStore(Protocol):
    """Write once, authenticate reads and permanently latch closure per window."""

    def arm(self, state: WatchdogState) -> None: ...
    def read(self) -> WatchdogState: ...
    def close(self) -> None: ...


class MemoryWatchdogStore:
    def __init__(self) -> None:
        self.data: WatchdogState | None = None
        self._pin: WatchdogState | None = None
        self._closed = False
        self._lock = RLock()

    def arm(self, state: WatchdogState) -> None:
        with self._lock:
            require(not self._closed and self._pin is None and self.data is None, 503)
            self.data = self._pin = state

    def read(self) -> WatchdogState:
        with self._lock:
            if self._closed or self.data is None or self.data != self._pin:
                raise OSError
            return self.data

    def close(self) -> None:
        with self._lock:
            self._closed = True


def _number(value: float) -> bool:
    return type(value) in (float, int) and math.isfinite(value)


class WatchdogGuard:
    def __init__(
        self,
        store: WatchdogStateStore,
        clock: Clock,
        observe: Callable[[], Observation],
        close: Callable[[], None],
    ) -> None:
        self._store = store
        self._clock = clock
        self._observe = observe
        self._close = close
        self._lock = RLock()
        self._armed: WatchdogState | None = None
        self._closed = False

    def arm(self, state: WatchdogState) -> None:
        with self._lock:
            now = self._clock()
            require(
                not self._closed
                and self._armed is None
                and type(state) is WatchdogState
                and _number(now)
                and _number(state.deadline_epoch)
                and 0 < state.deadline_epoch - now <= 1800
                and _number(state.heartbeat_timeout_seconds)
                and state.heartbeat_timeout_seconds > 0
                and type(state.instance_id) is str
                and bool(state.instance_id.strip())
                and type(state.restart_count) is int
                and state.restart_count >= 0,
                503,
            )
            self._store.arm(state)
            self._armed = state

    def check(self) -> None:
        with self._lock:
            require(not self._closed, 503)
            try:
                state = self._store.read()
                sample = self._observe()
                now = self._clock()
                require(
                    type(state) is WatchdogState
                    and state == self._armed
                    and type(sample) is Observation
                    and sample.lost is False
                    and sample.instance_id == state.instance_id
                    and type(sample.restart_count) is int
                    and sample.restart_count == state.restart_count
                    and _number(now)
                    and now < state.deadline_epoch
                    and _number(sample.heartbeat_epoch)
                    and 0 <= now - sample.heartbeat_epoch <= state.heartbeat_timeout_seconds,
                    503,
                )
            except Exception:
                self._closed = True
                try:
                    try:
                        self._store.close()
                    finally:
                        self._close()
                except Exception:
                    raise Denied(503, "closure_failed") from None
                raise Denied(503) from None

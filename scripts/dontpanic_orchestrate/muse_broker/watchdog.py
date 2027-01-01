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
        *,
        on_failure: Callable[[], None] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._observe = observe
        self._close = close
        self._on_failure = on_failure
        self._alerted = False
        self._tripped = False
        self._store_closed = False
        self._last_observed_now = 0.0
        self._lock = RLock()
        self._armed: WatchdogState | None = None
        self._closed = False

    def arm(self, state: WatchdogState) -> None:
        with self._lock:
            now = self._clock()
            require(
                not self._tripped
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
            self._last_observed_now = now

    def check(self, *, on_failure: Callable[[], None] | None = None) -> None:
        with self._lock:
            if self._tripped:
                self._finish_closure(on_failure)
                raise Denied(503)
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
                    and self._last_observed_now <= now < state.deadline_epoch
                    and _number(sample.heartbeat_epoch)
                    and 0 <= now - sample.heartbeat_epoch <= state.heartbeat_timeout_seconds,
                    503,
                )
                self._last_observed_now = now
            except Exception:
                self._tripped = True
                self._finish_closure(on_failure)
                raise Denied(503) from None

    def _finish_closure(self, on_failure: Callable[[], None] | None) -> None:
        # Admission stays latched off. Retry only the steps that have not succeeded.
        try:
            try:
                if not self._store_closed:
                    self._store.close()
                    self._store_closed = True
            finally:
                if not self._closed:
                    self._close()
                    self._closed = True
        except Exception:
            alert = on_failure or self._on_failure
            if alert is not None and not self._alerted:
                try:
                    alert()
                    self._alerted = True
                except Exception:
                    self._alerted = False  # Retry notification if closure fails again.
            raise Denied(503, "closure_failed") from None


class LeaseWatchdog:
    """Independent root check. The broker and worker cannot renew each other's pulses."""

    def __init__(self, store, *, clock, monotonic, pulses, expire, lockdown, lost, max_age):
        from .control_directory import ExposureWindow

        self._store = store
        self._clock, self._ticks = clock, monotonic
        self._window = ExposureWindow(store, clock, 30)
        self._expire, self._lockdown = expire, lockdown
        require(_number(max_age) and 0 < max_age <= 1)
        self._on_loss = lost
        self._pulses, self._age = pulses, max_age
        self._last = (0, 0)
        self._binding = None
        self._lost = False

    def __call__(self, key):
        if self._lost:
            return False
        try:
            state = self._store.snapshot()
        except Exception:
            self._lost = True
            self._lockdown()
            return False
        p = key.principal
        if state.pending or p in state.disabled:
            self._lost = True
            return False
        try:
            self._window.check(state=state)
            now, tick = self._clock(), self._ticks()
            require(
                _number(now) and _number(tick) and now >= self._last[0] and tick >= self._last[1]
            )
            self._last = (now, tick)
            if self._binding:
                require((state.opened, state.window) == self._binding[:2])
        except Exception:
            self._lost = True
            try:
                self._expire()
            except Exception:
                self._lockdown()
            return False
        try:
            binding = (state.opened, state.window, state.stops["all"], state.stops.get(p), key)
            if self._binding is None:
                self._binding = binding
            require(binding == self._binding)
            broker, worker = self._pulses(key)
            require(all(_number(t) and 0 <= tick - t <= self._age for t in (broker, worker)))
            return True
        except Exception:
            self._lost = True
            try:
                self._on_loss(key)
            except Exception:
                self._lockdown()
            return False

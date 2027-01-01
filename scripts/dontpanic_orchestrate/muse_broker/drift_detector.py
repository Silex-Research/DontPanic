"""Externally scheduled checks of all four pinned configuration surfaces."""

import math
import re
from collections import deque
from collections.abc import Callable, Mapping
from typing import Literal

from .emergency_controls import EmergencyControlManager, Event, PeerCredentials
from .oauth_boundary import Clock, require

Schedule = Literal["startup", "minute", "nightly", "lease", "poll"]
SURFACES = ("listener", "target", "route_manifest", "policy")


def _matches(expected: object, observed: object) -> bool:
    return (
        isinstance(expected, str)
        and isinstance(observed, str)
        and re.fullmatch("[a-fA-F0-9]{64}", expected) is not None
        and expected.lower() == observed.lower()
    )


class DriftDetector:
    def __init__(
        self,
        expected: Mapping[str, str],
        provider: Callable[[], Mapping[str, str]],
        clock: Clock,
        controls: EmergencyControlManager,
        peer: PeerCredentials,
        alert: Callable[[Event], None],
        *,
        before_lockdown: Callable[[], None] | None = None,
    ) -> None:
        controls.require_service_peer(peer)
        self._expected = dict(expected)
        self._provider = provider
        self._clock = clock
        self._controls = controls
        self._peer = peer
        self._alert = alert
        self._before_lockdown = before_lockdown
        self.log: deque[Event] = deque(maxlen=512)

    def check(self, schedule: Schedule) -> tuple[str, ...]:
        require(schedule in ("startup", "minute", "nightly", "lease", "poll"))
        now = None
        try:
            now = self._clock()
            if type(now) not in (int, float) or not math.isfinite(now) or now < 0:
                now = None
                raise OSError
            observed = self._provider()
            drift = tuple(
                k for k in SURFACES if not _matches(self._expected.get(k), observed.get(k))
            )
        except Exception:
            drift = SURFACES
        return self._record(schedule, now, drift)

    def unknown(self, schedule: Schedule) -> tuple[str, ...]:
        """Failed control read, observation clock or protected verdict publication."""
        return self._record(schedule, None, SURFACES)

    def _record(
        self, schedule: Schedule, now: float | None, drift: tuple[str, ...]
    ) -> tuple[str, ...]:
        entry: Event = dict(schedule=schedule, at=now, surfaces=drift)
        self.log.append(entry)
        if drift:
            try:
                try:
                    if self._before_lockdown:
                        self._before_lockdown()
                finally:
                    self._controls.lockdown(self._peer)
            finally:
                self._alert(entry.copy())
        return drift

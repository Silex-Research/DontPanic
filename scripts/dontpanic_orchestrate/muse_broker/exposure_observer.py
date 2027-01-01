"""Independent root observation loop for an installed, enabled local lane.

F supplies the privileged containment hooks and I registers run(). D supplies fresh,
authenticated runtime evidence, including an explicit empty inventory between turns.
Only the protected verdict crosses to the broker. No worker runs a probe.
"""

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import Event as Shutdown
from threading import Lock

from .control_directory import ExposureVerdicts, ExposureWindow, Snapshot
from .drift_detector import DriftDetector, Schedule
from .emergency_controls import EmergencyControlManager, Event, PeerCredentials
from .funnel_watchdog import (
    EDGE_TARGET,
    allowed_mapping,
    exact_mapping,
    pinned_origin,
    public_route,
    read_routes,
)
from .model_listeners import Guest, HostPins, Runtime, inspect_host, runtime_safe
from .model_policy import ModelPolicy
from .oauth_boundary import Denied, require


@dataclass(frozen=True)
class ExposurePins:
    """Independent release pins. Never populate from the probes below."""

    origin: str
    host: HostPins
    daemon_digest: str
    runner_digest: str


@dataclass(frozen=True)
class Evidence:
    """Read anew from trusted installation and supervisor inspections on every call."""

    wall: float
    uptime: float
    artifacts: Mapping[str, str]
    host_authority: str
    guest_authority: str
    vsock_port: int
    edge_target: str
    runtime: Runtime


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def artifact_pins(policy: ModelPolicy, pins: ExposurePins) -> dict[str, str]:
    expected = {
        "config": policy.digest,
        "launcher": policy.transport["launcher_digest"],
        "image": policy.transport["guest_image_digest"],
        "daemon": pins.daemon_digest,
        "runner": pins.runner_digest,
        "host": pins.host.executable_digest,
        "service": pins.host.service_digest,
    }
    for principal, binding in policy.bindings.items():
        for key in ("worker_profile_digest", "test_profile_digest"):
            expected[f"{principal}.{key}"] = binding[key]
    require(
        all(
            type(v) is str and re.fullmatch(r"(?:sha256:)?[a-f0-9]{64}", v)
            for v in expected.values()
        ),
        503,
    )
    return expected


def _same_generation(a: Snapshot, b: Snapshot) -> bool:
    # A normal heartbeat can advance during inspection.
    return (a.window, a.opened, a.label, a.stops) == (b.window, b.opened, b.label, b.stops)


class ExposureObserver:
    def __init__(
        self,
        verdicts: ExposureVerdicts,
        pins: ExposurePins,
        *,
        guest: Callable[[], Guest | None],
        inspect: Callable[[], Evidence],
        controls: EmergencyControlManager,
        peer: PeerCredentials,
        alert: Callable[[Event], None],
        host: Callable[[ModelPolicy, HostPins], bool] = inspect_host,
        routes: Callable[[], tuple[str, str]] = read_routes,
        origin: Callable[[], str] = pinned_origin,
    ) -> None:
        self._verdicts = verdicts
        policy = verdicts.policy
        require(policy.enabled and policy.local["enabled"], 503)
        self._pins = pins
        self._guest = guest
        self._inspect = inspect
        self._host = host
        self._routes = routes
        self._origin = origin
        self._lock = Lock()
        self._needs_closure = True
        self._limits = policy.limits["exposure"]
        self._last: tuple[float, float] | None = None
        transport = policy.transport
        require(transport["vsock_port"] == 5200, 503)
        self.detector = DriftDetector(
            {
                "listener": _digest(
                    (transport["host_monitor_authority"], transport["guest_authority"])
                ),
                "target": _digest((transport["vsock_port"], EDGE_TARGET)),
                "route_manifest": _digest(public_route(pins.origin)),
                "policy": _digest(artifact_pins(policy, pins)),
            },
            self._observe,
            verdicts.clock,
            controls,
            peer,
            alert,
            before_lockdown=self._block,
        )

    def _block(self) -> None:
        self._needs_closure = True
        self._verdicts.invalidate()

    def _observe(self) -> dict[str, str]:
        v = self._verdicts
        self._wall, self._uptime = v.clock(), v.monotonic()
        if self._last and (self._wall < self._last[0] or self._uptime < self._last[1]):
            raise OSError
        self._last = self._wall, self._uptime
        state = self._state = v.store.snapshot()
        guest = self._expected = self._guest()
        observed = {}
        sample = self._inspect()
        if type(sample) is not Evidence or not v.fresh(sample.wall, sample.uptime):
            return observed
        # Polling a cached supervisor sample must never extend its lifetime.
        self._wall = min(self._wall, sample.wall)
        self._uptime = min(self._uptime, sample.uptime)
        observed["policy"] = _digest(dict(sample.artifacts))
        observed["target"] = _digest((sample.vsock_port, sample.edge_target))
        if (
            self._host(v.policy, self._pins.host) is True
            and runtime_safe(
                v.policy, guest, sample.runtime, self._pins.daemon_digest, self._pins.runner_digest
            )
            and (guest is None or not state.pending and state.window is not None)
        ):
            observed["listener"] = _digest((sample.host_authority, sample.guest_authority))
        try:
            origin = self._origin()
            mapped = exact_mapping(self._routes(), origin)
            if allowed_mapping(state, mapped):
                observed["route_manifest"] = _digest(public_route(origin))
            if self._needs_closure and (
                mapped or state.window or state.heartbeat or not state.pending
            ):
                observed.pop("route_manifest", None)
        except Exception:
            # An unknown mapping must not look like verified closure.
            observed.pop("route_manifest", None)
        if not v.fresh(self._wall, self._uptime):
            return {}
        return observed

    def check(self, schedule: Schedule) -> bool:
        """Also call synchronously with 'lease' before granting any new lease."""
        with self._lock:
            v = self._verdicts
            if self.detector.check(schedule):
                return False
            try:
                state = v.store.snapshot()
                if not _same_generation(self._state, state) or self._guest() != self._expected:
                    v.invalidate()
                    return False
                self._needs_closure = False
                if state.pending:
                    if not state.window and not state.heartbeat:
                        v.publish(state, None, self._wall, self._uptime)
                    else:
                        v.invalidate()
                    return False
                try:
                    ExposureWindow(v.store, v.clock, 30).check(state=state)
                except Denied:
                    # The window watchdog owns EXPIRE/KILL and its closure retries.
                    v.invalidate()
                    return False
                require("all" in state.stops, 503)
                lease = self._expected.lease if self._expected else None
                subject = self._expected.principal if self._expected else None
                if subject in state.disabled:
                    v.invalidate()
                    return False
                v.publish(state, lease, self._wall, self._uptime, principal=subject)
                return schedule != "lease" or lease is None
            except Exception:
                self.detector.unknown(schedule)
                return False

    def run(self, wait: Callable[[float], bool] | None = None) -> None:
        """Poll even when disarmed. The wait callback returns true to stop the loop."""
        v = self._verdicts
        wait = wait or Shutdown().wait
        schedule: Schedule = "startup"
        minute = day = None
        while True:
            try:
                start = v.monotonic()
                require(math.isfinite(start), 503)
                today = int(v.clock() // 86400)
                if day is not None:
                    if today != day:
                        schedule = "nightly"
                    elif start >= minute:
                        schedule = "minute"
                    else:
                        schedule = "poll"
                day = today
                if schedule != "poll":
                    minute = start + self._limits["check_seconds"]
                self.check(schedule)
                delay = max(0, start + self._limits["poll_seconds"] - v.monotonic())
            except Exception:
                # Keep attempting containment if a hook, alert, clock or write failed.
                delay = self._limits["poll_seconds"]
                try:
                    self.detector.unknown(schedule)
                except Exception:
                    self._needs_closure = True
            if wait(delay):
                return

"""Offline model of a single privileged control writer and its authenticated store."""

import hashlib
import json
import math
import re
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from threading import RLock
from typing import Literal, Never, Protocol

from .contracts import PRINCIPALS
from .oauth_boundary import Clock, Denied, require

Stage = Literal["request", "turn", "dispatch"]
Event = dict[str, object]


@dataclass(frozen=True)
class PeerCredentials:
    uid: int


@dataclass(frozen=True)
class _State:
    version: int = 1
    disabled: list[str] = field(default_factory=list)
    marker: str = ""
    pending: bool = False
    generation: int = 0
    used: list[str] = field(default_factory=list)
    failures: int = 0
    # Set before invoking any hooks. A crash cannot turn incomplete cleanup into a pass.
    clean: bool = True
    disabling: list[str] = field(default_factory=list)
    epochs: dict[str, int] = field(default_factory=lambda: dict.fromkeys(PRINCIPALS, 0))

    def encode(self) -> bytes:
        return json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()

    @classmethod
    def decode(cls, raw: bytes) -> "_State":
        state = cls(**json.loads(raw))
        require(
            state.encode() == raw
            and type(state.version) is int
            and state.version == 1
            and type(state.disabled) is list
            and state.disabled == sorted(set(state.disabled))
            and all(p in PRINCIPALS for p in state.disabled)
            and state.marker in ("", "KILL", "LOCKDOWN")
            and type(state.pending) is bool
            and (not state.marker or state.pending)
            and type(state.generation) is int
            and state.generation >= 0
            and type(state.used) is list
            and len(state.used) == len(set(state.used))
            and all(re.fullmatch("[a-f0-9]{64}", v) for v in state.used)
            and state.generation >= len(state.used) + int(state.pending)
            and type(state.clean) is bool
            and (state.pending or state.clean)
            and type(state.disabling) is list
            and state.disabling == sorted(set(state.disabling))
            and set(state.disabling) <= set(state.disabled)
            and type(state.epochs) is dict
            and set(state.epochs) == set(PRINCIPALS)
            and all(type(n) is int and n >= 0 for n in state.epochs.values())
            and type(state.failures) is int
            and 0 <= state.failures <= 3
            and (state.failures < 3 or state.pending),
            503,
        )
        return state


class ControlStateStore(Protocol):
    """Read authenticated current bytes or raise. Writes must be atomic and durable."""

    def read(self) -> bytes: ...
    def write(self, data: bytes) -> None: ...


class MemoryControlStore:
    """Simulate trusted storage with a separate protected copy to detect edits/replay."""

    def __init__(self) -> None:
        self.data: bytes | None = _State().encode()
        self._trusted = self.data

    def read(self) -> bytes:
        if self.data is None or self.data != self._trusted:
            raise OSError
        return self.data

    def write(self, data: bytes) -> None:
        self._trusted = self.data = data


class EmergencyControlManager:
    """Only fixed event names and validated principals enter the audit trail.

    Hooks run in order and should be idempotent. The trusted checkpoint verifier
    must bind an owner reference to the current kill generation.
    """

    def __init__(
        self,
        store: ControlStateStore,
        clock: Clock,
        *,
        owner_uid: int,
        bot_uid: int,
        broker_uid: int,
        worker_uids: frozenset[int],
        action: Callable[[str, str | None], None],
        verify_closed: Callable[[], bool],
        verify_checkpoint: Callable[[int, str], bool],
        alert: Callable[[Event], None],
        contain: Callable[[str | None, str | None], None] | None = None,
    ) -> None:
        pins = {owner_uid, bot_uid, broker_uid}
        require(
            len(pins) == 3
            and len(worker_uids) == 2
            and pins.isdisjoint(worker_uids)
            and all(type(u) is int and u > 0 for u in pins | worker_uids)
        )
        self._store = store
        self._clock = clock
        self._owner = owner_uid
        self._pins = pins
        self._action = action
        self._verify_closed = verify_closed
        self._verify_checkpoint = verify_checkpoint
        self._alert = alert
        self._contain = contain
        self._lock = RLock()
        self._fault = False
        self._unreadable = False
        self.execution_denials = 0
        self.log: deque[Event] = deque(maxlen=512)

    def _event(self, event: str, **fields: object) -> None:
        entry: Event = dict(event=event, **fields)
        self.log.append(entry)
        try:
            self._alert(entry.copy())
        except Exception:
            self.log.append({"event": "alert_failed"})

    def _deny(self, status: int, reason: str) -> Never:
        self._event("denied", reason=reason, status=status)
        raise Denied(status)

    def _authorize(self, peer: PeerCredentials, *, owner: bool = False) -> None:
        if (
            type(peer) is not PeerCredentials
            or type(peer.uid) is not int
            or peer.uid not in self._pins
            or (owner and peer.uid != self._owner)
        ):
            self._deny(403, "peer")

    def _read(self) -> _State:
        try:
            require(not self._fault, 503)
            state = _State.decode(self._store.read())
        except Exception:
            if not self._unreadable and not self._fault:
                self._unreadable = True
                self._event("denied", reason="state", status=503)
            raise Denied(503) from None
        self._unreadable = False
        return state

    def _write(self, state: _State) -> None:
        try:
            self._store.write(state.encode())
            require(self._read() == state, 503)
        except Exception:
            self._fault = True
            self._event("denied", reason="write", status=503)
            raise Denied(503) from None

    def check_execution(self, stage: Stage, subject: str | None = None) -> None:
        with self._lock:
            try:
                state = self._read()
                require(not state.pending, 503)
                require(stage in ("request", "turn", "dispatch"))
                require(
                    subject is None or (subject in PRINCIPALS and subject not in state.disabled)
                )
            except Denied:
                self.execution_denials += 1
                raise

    def watchdog_closure_failed(self) -> None:
        with self._lock:
            self._event("watchdog_closure_failed")

    def emergency_check(self, subject: str | None = None) -> None:
        self.check_execution("dispatch", subject)

    def _actions(self, names: tuple[str, ...], subject: str | None = None) -> bool:
        ok = True
        for name in names:
            try:
                self._action(name, subject)
            except Exception:
                ok = False
                self._event("action_failed", action=name)
        return ok

    def _drain(self, subject: str | None) -> bool:
        try:
            if self._contain:
                self._contain(subject, None)
            return True
        except Exception:
            self._event("action_failed", action="contain")
            return False

    def disable(self, peer: PeerCredentials, subject: str) -> None:
        with self._lock:
            self._authorize(peer)
            if subject not in PRINCIPALS:
                self._deny(403, "scope")
            persisted = False
            try:
                state = self._read()
                self._write(
                    replace(
                        state,
                        disabled=sorted(set(state.disabled) | {subject}),
                        disabling=sorted(set(state.disabling) | {subject}),
                        epochs=state.epochs | {subject: state.epochs[subject] + 1},
                    )
                )
                persisted = True
            except Denied:
                self._fault = True
            self._event(f"DISABLE-{subject}", persisted=persisted)
            ok = self._actions(("disable", "revoke_sessions", "cancel_grants"), subject)
            if not self._drain(subject) or not persisted:
                self._stop(True)
                self._deny(503, "disable")
            if not ok:
                self._deny(503, "disable")
            state = self._read()
            self._write(replace(state, disabling=[p for p in state.disabling if p != subject]))

    def _stop(self, lockdown: bool, *, accounting: bool = False) -> None:
        try:
            start = self._clock()
        except Exception:
            start = None
        persisted = True
        try:
            state = self._read()
            lockdown = lockdown or state.marker == "LOCKDOWN"
            marker = "LOCKDOWN" if lockdown else "KILL"
            self._write(
                replace(
                    state,
                    marker=marker,
                    pending=True,
                    generation=state.generation + 1,
                    epochs={p: n + 1 for p, n in state.epochs.items()},
                    clean=False,
                    failures=3 if accounting else state.failures,
                )
            )
        except Denied:
            # A failed marker write must never suppress containment.
            persisted = False
            self._fault = True
        self._event("LOCKDOWN" if lockdown else "KILL", persisted=persisted)
        ok = self._actions(("invalidate_grants", "checkpoint", "stop_lanes"))
        if not self._drain(None):
            ok = False
            if persisted and not lockdown:
                self._stop(True)
                self._deny(503, "containment")
        if not persisted and not lockdown:
            self._event("LOCKDOWN", persisted=False)
        if lockdown or not persisted:
            ok = self._actions(("disable_funnel", "unload_services", "terminate_guests")) and ok
            try:
                closed = self._verify_closed() is True
            except Exception:
                closed = False
            try:
                elapsed = self._clock() - start if start is not None else None
            except Exception:
                elapsed = None
            verified = (
                closed and elapsed is not None and math.isfinite(elapsed) and 0 <= elapsed <= 10
            )
            self._event("closure", elapsed=elapsed, verified=verified)
            ok = ok and verified
        if not ok or not persisted:
            self._deny(503, "containment")
        try:
            self._write(replace(self._read(), clean=True, disabling=[]))
        except Denied:
            if not lockdown:
                self._stop(True)
            raise

    def kill(self, peer: PeerCredentials) -> None:
        with self._lock:
            self._authorize(peer)
            self._stop(False)

    def lockdown(self, peer: PeerCredentials) -> None:
        with self._lock:
            self._authorize(peer)
            self._stop(True)

    def clear(self, peer: PeerCredentials, subject: str | None = None) -> None:
        with self._lock:
            self._authorize(peer, owner=True)
            state = self._read()
            if subject is None:
                if not state.marker:
                    self._deny(403, "marker")
                state = replace(state, marker="")
            else:
                require(subject not in state.disabling, 503)
                if subject not in state.disabled:
                    self._deny(403, "scope")
                state = replace(
                    state,
                    disabled=[p for p in state.disabled if p != subject],
                    epochs=state.epochs | {subject: state.epochs[subject] + 1},
                )
            self._write(state)
            self._event("clear", subject=subject)

    def reopen(self, peer: PeerCredentials, reference: str) -> None:
        with self._lock:
            self._authorize(peer, owner=True)
            state = self._read()
            require(state.clean and state.failures < 3, 503)
            if (
                state.marker
                or not state.pending
                or type(reference) is not str
                or not reference.strip()
                or reference != reference.strip()
            ):
                self._deny(403, "authorization")
            try:
                digest = hashlib.sha256(reference.encode()).hexdigest()
                valid = (
                    digest not in state.used
                    and self._verify_checkpoint(state.generation, reference) is True
                )
            except Exception:
                valid = False
            if not valid:
                self._deny(403, "checkpoint")
            self._write(replace(state, pending=False, used=[*state.used, digest]))
            self._event("reopen")

    def record_secret_detection(self, peer: PeerCredentials) -> None:
        with self._lock:
            self._authorize(peer)
            self._event("secret_detection")
            self._stop(False)

    def record_billing_signal(self, peer: PeerCredentials) -> None:
        with self._lock:
            self._authorize(peer)
            self._event("billing_signal")
            self._stop(False)

    def record_accounting_failure(self, peer: PeerCredentials) -> None:
        with self._lock:
            self._authorize(peer)
            try:
                state = self._read()
            except Denied:
                self._stop(True)
                raise
            count = min(3, state.failures + 1)
            self._event("accounting_failure", count=count)
            if count == 3:
                self._stop(False, accounting=True)
            else:
                try:
                    self._write(replace(state, failures=count))
                except Denied:
                    self._stop(True)
                    raise

    def record_accounting_success(self, peer: PeerCredentials) -> None:
        with self._lock:
            self._authorize(peer)
            self._write(replace(self._read(), failures=0))
            self._event("accounting_success")

    def require_service_peer(self, peer: PeerCredentials) -> None:
        self._authorize(peer)
        if peer.uid == self._owner:
            self._deny(403, "service")


class EmergencySignals:
    """Only trusted detectors call this boundary. Never persist their input text.

    The scheduler's observe callback is the only accounting event source. Do
    not also supply on_accounting_failure. Its abort callback fences the failed
    attempt before this observer is called.
    """

    def __init__(self, stop, *, limit=3):
        require(type(limit) is int and 1 <= limit <= 3)
        self._stop = stop
        self._limit = limit
        self._lock = RLock()
        self._failures = 0

    def signal(self, name):
        if type(name) is str and name in (
            "secret",
            "billing",
            "usage_stop",
            "pause_all",
            "global_stop",
        ):
            self._stop("KILL")
        else:
            self._stop("LOCKDOWN")

    def accounted(self, code):
        with self._lock:
            if code == "accounting_unavailable":
                self._failures = min(self._limit, self._failures + 1)
                if self._failures == self._limit:
                    self._stop("KILL")
            elif code is None:
                self._failures = 0
            elif code in ("global_stop", "pause_all"):
                self.signal(code)

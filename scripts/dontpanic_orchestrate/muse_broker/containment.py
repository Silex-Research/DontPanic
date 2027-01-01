"""Broker side of containment. All callbacks are trusted, bounded control operations.

The supervisor gets an attempt-bound control channel, never a ledger, user records,
credentials or a directory from a worker. Its exit report is advisory until the
independent inventory agrees. No authorization or accounting lock spans execution.
"""

import math
from collections.abc import Callable
from contextlib import suppress
from threading import Lock

from .contracts import PRINCIPALS
from .control_directory import ExposureWindow
from .lane_idempotency import payload_digest
from .local_usage import Attempt
from .oauth_boundary import Denied, require


class StopFence:
    """Directory generation + B's per-user epoch and live job, including replay."""

    def __init__(self, verdicts, *, pins: Callable[[], bool]):
        self.verdicts = verdicts
        self.lock = verdicts.store.fence
        self._pins = pins
        self._window = ExposureWindow(verdicts.store, verdicts.clock, 30)

    def window_digest(self):
        state = self.verdicts.store.snapshot()
        self._window.check(state=state)
        return payload_digest(
            dict(opened=state.opened, deadline=state.window.deadline, public=state.window.public)
        )

    def check(self, job, *, lease=None):
        p = job.principal
        state = self.verdicts.store.snapshot()
        self._window.check(state=state)
        require(not state.pending and p not in state.disabled and "all" in state.stops, 503)
        stops = {k: v for k, v in state.stops.items() if k in ("all", p)}
        require(
            job.window_digest == self.window_digest()
            and job.plan
            and job.plan.generation == payload_digest(stops)
            and job.plan.policy_digest == self.verdicts.policy.digest
            and self._pins() is True,
            503,
        )
        self.verdicts.check(p, lease=lease)


class Containment:
    """Idempotent sink for manager, follower, grant retirement and scheduler abort.

    interrupt atomically removes queued work and fences active attempts. Abort
    signals the independent owner of an exact attempt, including tests/cloud.
    discard invalidates pending reviews, staged trees and volatile delivery.
    """

    def __init__(self, scheduler, *, discard, stop, alert):
        self.scheduler = scheduler
        self.discard = discard
        self.stop = stop
        self.alert = alert

    def __call__(self, principal=None, job=None):
        require(principal in PRINCIPALS or principal is None and job is None)
        failed = False
        for action in (self.discard, self.scheduler.interrupt):
            try:
                action(principal, job)
            except Exception:
                failed = True
        if failed:
            with suppress(Exception):
                self.alert({"event": "cleanup_failed"})
            self.stop("LOCKDOWN")
            raise Denied(503)

    def reconcile(self, key: Attempt, *, empty):
        """Only after a fresh, independent inventory of this abandoned attempt."""
        verified = False
        try:
            verified = empty(key) is True
        finally:
            try:
                result = self.scheduler.finish(key, verified_exit=verified, success=False)
            finally:
                if not verified:
                    self.stop("LOCKDOWN")
        require(result.actual_ms is not None, 503)
        return result.actual_ms


class TurnControls:
    """D's Controls for one already reserved attempt, or one offline test.

    In the root service, scheduler and authority are restricted RPCs to the
    broker. Liveness, inventory, health and lockdown are independent local hooks.
    A missing broker can never prevent forced exit. It can delay settlement.
    """

    def __init__(self, key, lease, scheduler, *, authority, health, empty, alive, lockdown):
        require(type(key) is Attempt)
        if lease is not None:
            require(key.key[:3] == (lease.principal, lease.job_id, lease.turn))
        self.key, self.lease = key, lease
        self._scheduler = scheduler
        self._authority = authority
        self.health, self._inventory, self._alive = health, empty, alive
        self._lockdown = lockdown
        self._claim = Lock()
        self._finished = self._failed = self._ready = False

    def claim(self, lease):
        if lease != self.lease or not self._claim.acquire(False):
            return False
        try:
            require(self._alive(self.key) is True)
            require(self._authority(self.key, lease, None) is True)
            step = "boot" if lease else "test"
            if self._scheduler.advance(
                self.key,
                step,
                slot=lease.slot if lease else "test",
                deadline_ms=math.ceil(lease.deadline * 1000) if lease else None,
            ).allowed:
                return True
        except Exception:
            self._failed = True
        # No child started here. Never infer that another claimant has exited.
        self._failed = True
        try:
            result = self._scheduler.release_unused(self.key)
            require(result.code != "accounting_unavailable")
        except Exception:
            self._lockdown()
        return False

    def ready(self, lease):
        """Readiness includes D's vsock connection. Verify E before sending context."""
        require(lease == self.lease and lease is not None and self._claim.locked())
        require(self._scheduler.advance(self.key, "connect").allowed)
        self._ready = True
        require(self.current(lease))
        require(self._scheduler.advance(self.key, "infer").allowed)

    def current(self, lease):
        try:
            require(lease == self.lease and self._claim.locked() and not self._failed)
            require(self._alive(self.key) is True)
            guest = self.key.attempt_id if self._ready and not self._finished else None
            require(self._authority(self.key, lease, guest) is True)
            if not self._finished:
                require(self._scheduler.advance(self.key, "tick").allowed)
            return True
        except Exception:
            self._failed = True
            return False

    def empty(self, lease):
        return lease == self.lease and self._inventory(self.key) is True

    def quarantine(self, lease):
        self._failed = True
        try:
            self._scheduler.finish(self.key, verified_exit=False, success=False)
        finally:
            self._lockdown()

    def settle(self, lease, evidence):
        require(lease == self.lease and self._claim.locked())
        verified = evidence.reaped is True and evidence.empty is True and self.empty(lease)
        success = (
            verified and evidence.stopped is True and evidence.forced is False and not self._failed
        )
        result = self._scheduler.finish(self.key, verified_exit=verified, success=success)
        self._finished = True
        self._failed |= not success or not result.allowed
        # A cancelled attempt can settle successfully but can never deliver.
        return verified and result.actual_ms is not None

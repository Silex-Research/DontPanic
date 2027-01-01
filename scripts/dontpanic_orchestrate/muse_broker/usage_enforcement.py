"""Offline rolling plan accounting. Only trusted execution code may settle turns."""

import math
import re
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from enum import Enum
from threading import Lock
from typing import Literal, Protocol
from uuid import uuid4

from .contracts import PRINCIPALS
from .lane_protocol import Admission, Check
from .model_policy import ModelPolicy
from .oauth_boundary import Clock, require

WEEK = 604_800
USER_CAP = 3_000
CLOUD_STOP = 8_500
PAUSE_ALL = 9_000
PLAN_WARNING = 7_000
Status = Literal["completed", "partial", "failed"]
Denial = Literal[
    "accounting_unavailable",
    "invalid_request",
    "paid_fallback_forbidden",
    "adapter_unsupported",
    "weekly_cap",
    "subscription_cutoff",
    "cloud_denied",
    "usage_unknown",
    "disabled",
    "denied",
    "queue_full",
    "expired",
    "busy",
    "local_cap",
    "unhealthy",
    "quarantined",
    "cancelled",
    "timeout",
    "interrupted",
    "failed",
    "global_stop",
    "pause_all",
    "silex_preempted",
    "unknown_reservation",
    "already_settled",
]


@dataclass(frozen=True)
class Window:
    """A trusted adapter's complete reading for one applicable plan/window.

    Times are wall seconds. The adapter must bound freshness and identify only
    pending reservations already included in the reading. Unknown bounds deny.
    """

    bps: int
    sampled: float
    valid_until: float
    reflected: frozenset[str] = frozenset()


@dataclass(frozen=True)
class CloudAttempt:
    """The broker's reference into the grant and adapter registry."""

    principal: str
    job_id: str
    turn: int
    attempt_id: str
    provider: str
    purpose: Literal["plan", "build", "advise", "audit", "repair", "fallback"]


class PolicyMode(Enum):
    PRE_POLICY_PR = "pre"
    POST_POLICY_PR = "post"


@dataclass(frozen=True)
class UsageWarning:
    scope: Literal["user", "plan"]
    principal: str
    usage_bps: int
    threshold_bps: int


@dataclass(frozen=True)
class UsageDecision:
    code: Denial | None = None
    reservation_id: str | None = None
    warnings: tuple[UsageWarning, ...] = ()

    @property
    def allowed(self) -> bool:
        return self.code is None


def _positive(value: int) -> bool:
    return type(value) is int and value > 0


def _time(value: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _job(value: str) -> bool:
    return type(value) is str and bool(value.strip())


@dataclass(frozen=True)
class _Entry:
    principal: str
    job_id: str
    turn: int
    estimated_bps: int
    reserved_at: float
    actual_bps: int | None = None
    settled_at: float | None = None
    status: Status | None = None
    attempt: CloudAttempt | None = None
    stop_bps: int | None = None

    def validate(self, now: float) -> None:
        require(
            type(self.principal) is str
            and self.principal in (*PRINCIPALS, "silex")
            and _job(self.job_id)
            and _positive(self.turn)
            and _positive(self.estimated_bps)
            and _time(self.reserved_at)
            and self.reserved_at <= now
        )
        if self.attempt is not None:
            require(
                type(self.attempt) is CloudAttempt
                and _positive(self.stop_bps)
                and self.stop_bps <= CLOUD_STOP
                and (self.principal, self.job_id, self.turn)
                == (self.attempt.principal, self.attempt.job_id, self.attempt.turn)
            )
        if self.status is None:
            require(self.settled_at is None and self.actual_bps is None)
        else:
            require(
                type(self.status) is str
                and self.status in ("completed", "partial", "failed")
                and type(self.actual_bps) is int
                and self.actual_bps >= 0
                and self.settled_at is not None
                and _time(self.settled_at)
                and self.reserved_at <= self.settled_at <= now
            )


@dataclass
class Ledger:
    entries: dict[str, _Entry] = field(default_factory=dict)
    preempt: bool = False
    timestamp: float = 0
    # Neither a runner heartbeat nor cloud exhaustion can clear a manual stop.
    feed_preempt: bool = False
    cloud_exhausted: frozenset[str] = frozenset()

    def copy(self) -> "Ledger":
        return replace(self, entries=self.entries.copy())

    def validate(self) -> None:
        require(type(self.entries) is dict and type(self.preempt) is bool and _time(self.timestamp))
        require(
            type(self.feed_preempt) is bool
            and type(self.cloud_exhausted) is frozenset
            and self.cloud_exhausted.issubset(PRINCIPALS)
        )
        latest: dict[str, _Entry] = {}
        for key, entry in self.entries.items():
            require(type(key) is str and re.fullmatch("[0-9a-f]{32}", key) is not None)
            require(type(entry) is _Entry)
            entry.validate(self.timestamp)
            if entry.principal == "silex":
                previous = latest.get(entry.job_id)
                if previous is not None:
                    require(
                        previous.settled_at is not None
                        and previous.settled_at <= entry.reserved_at
                        and (previous.status != "partial" or entry.turn == previous.turn + 1)
                    )
                latest[entry.job_id] = entry

    def advance(self, now: float) -> None:
        require(_time(now) and now >= self.timestamp)
        self.timestamp = now
        # Retain pending estimates indefinitely and the last partial turn of
        # each open job even after its charge leaves the rolling window.
        latest = {e.job_id: e for e in self.entries.values() if e.principal == "silex"}
        self.entries = {
            key: e
            for key, e in self.entries.items()
            if e.settled_at is None
            or now - e.settled_at < WEEK
            or (e.status == "partial" and latest.get(e.job_id) is e)
        }

    def priority_pending(self) -> bool:
        latest = {e.job_id: e for e in self.entries.values() if e.principal == "silex"}
        return (
            self.preempt
            or self.feed_preempt
            or any(e.status in (None, "partial") for e in latest.values())
        )

    def bound(self, readings: tuple[Window, ...]) -> int | None:
        if type(readings) is not tuple or not readings:
            return None
        pending = {k: e for k, e in self.entries.items() if e.status is None}
        _, plan = self.totals("")
        for w in readings:
            if (
                type(w) is not Window
                or type(w.bps) is not int
                or w.bps < 0
                or not _time(w.sampled)
                or not _time(w.valid_until)
                or not w.sampled <= self.timestamp < w.valid_until
                or type(w.reflected) is not frozenset
                or not w.reflected <= pending.keys()
                or any(pending[k].reserved_at > w.sampled for k in w.reflected)
            ):
                return None
            extra = sum(e.estimated_bps for k, e in pending.items() if k not in w.reflected)
            plan = max(plan, w.bps + extra)
        return plan

    def totals(self, principal: str) -> tuple[int, int]:
        user = plan = 0
        for entry in self.entries.values():
            if entry.settled_at is not None and self.timestamp - entry.settled_at >= WEEK:
                continue
            amount = entry.actual_bps if entry.actual_bps is not None else entry.estimated_bps
            plan += amount
            if entry.principal == principal:
                user += amount
        return user, plan


class UsageLedgerStore(Protocol):
    """Serialize across all lanes. Yield trusted current state and commit atomically
    on normal exit. Raise on missing, stale or unavailable data or failed commit.
    """

    def transaction(self) -> AbstractContextManager[Ledger]: ...


class InMemoryUsageLedgerStore:
    """Snapshots are detached, trusted restart checkpoints."""

    def __init__(self, snapshot: Ledger | None = None):
        self._lock = Lock()
        if snapshot is None:
            snapshot = Ledger()
        require(type(snapshot) is Ledger)
        snapshot.validate()
        self._state = snapshot.copy()

    def snapshot(self) -> Ledger:
        with self._lock:
            return self._state.copy()

    @contextmanager
    def transaction(self) -> Iterator[Ledger]:
        with self._lock:
            state = self._state.copy()
            yield state
            self._state = state.copy()


class UsageEnforcement:
    """Use one failure monitor per broker. The expected digest is a trusted policy
    pin supplied independently of the verified approval, never from lane input.
    """

    def __init__(
        self,
        store: UsageLedgerStore,
        clock: Clock,
        *,
        mode: PolicyMode = PolicyMode.PRE_POLICY_PR,
        expected_policy_digest: str | None = None,
        approved_policy_digest: str | None = None,
        user_warning_bps: int = 2_400,
        notifier: Callable[[UsageWarning], None] | None = None,
        on_accounting_failure: Callable[[], None] | None = None,
        policy: ModelPolicy | None = None,
        readings: Callable[[str | None], tuple[Window, ...]] | None = None,
        observe: Callable[[Denial | None], None] | None = None,
    ):
        require(type(mode) is PolicyMode and callable(clock))
        require(_positive(user_warning_bps) and user_warning_bps <= USER_CAP)
        self._post = mode is PolicyMode.POST_POLICY_PR
        if self._post:
            require(
                type(expected_policy_digest) is type(approved_policy_digest) is str
                and re.fullmatch("[a-f0-9]{64}", expected_policy_digest) is not None
                and approved_policy_digest == expected_policy_digest
            )
        self._store = store
        self._clock = clock
        self._policy = policy
        self._readings = readings
        self._observe = observe
        limits = policy.limits["usage"] if policy else {}
        self.user_cap = limits.get("cloud_user_week_bps", USER_CAP)
        self.cloud_stop = limits.get("cloud_stop_bps", CLOUD_STOP)
        self._pause = limits.get("pause_all_bps", PAUSE_ALL)
        self._failure_limit = policy.limits["stop"]["accounting_failures"] if policy else 3
        self._warning = min(user_warning_bps, self.user_cap)
        self._notify = notifier
        self._trigger = on_accounting_failure
        self._lock = Lock()
        self._failures = 0

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._failures

    def _account(
        self,
        operation: Callable[[Ledger], UsageDecision],
        *,
        write: Literal["subscription", "priority"] | None = None,
    ) -> UsageDecision:
        trigger = False
        with self._lock:
            try:
                with self._store.transaction() as state:
                    require(type(state) is Ledger)
                    state.validate()
                    current = state if write == "subscription" else state.copy()
                    current.advance(self._clock())
                    decision = operation(current)
                    if write == "priority":
                        # Heartbeats cannot age out or otherwise change charges.
                        state.feed_preempt = current.feed_preempt
            except Exception:
                self._failures += 1
                trigger = self._failures == self._failure_limit
                decision = UsageDecision("accounting_unavailable")
            else:
                self._failures = 0
        # Callbacks must never hold the store lock or undo a committed charge.
        if self._observe is not None:
            self._observe(decision.code)
        if trigger and self._trigger is not None:
            self._trigger()
        if self._notify is not None:
            for warning in decision.warnings:
                with suppress(Exception):
                    self._notify(warning)
        return decision

    def exhaust_cloud(self, principal: str) -> UsageDecision:
        require(principal in PRINCIPALS)

        def update(state):
            state.cloud_exhausted |= {principal}
            return UsageDecision()

        return self._account(update, write="subscription")

    def request_silex_preemption(self, *, feed: Ledger | None = None) -> UsageDecision:
        if feed is not None:  # Inside the host arbiter transaction.
            feed.feed_preempt = True
            return UsageDecision()
        return self._preempt(True)

    def clear_silex_preemption(self, *, feed: Ledger | None = None) -> UsageDecision:
        if feed is not None:
            feed.feed_preempt = False
            return UsageDecision()
        return self._preempt(False)

    def _preempt(self, value: bool) -> UsageDecision:
        def update(state: Ledger) -> UsageDecision:
            state.preempt = value
            return UsageDecision()

        return self._account(update, write="subscription")

    def _warnings(self, principal: str, user: int, plan: int) -> tuple[UsageWarning, ...]:
        warnings = []
        if principal in PRINCIPALS and user >= self._warning:
            warnings.append(UsageWarning("user", principal, user, self._warning))
        if plan >= PLAN_WARNING:
            warnings.append(UsageWarning("plan", principal, plan, PLAN_WARNING))
        return tuple(warnings)

    def reserve(
        self,
        principal: str,
        job_id: str,
        turn: int,
        estimated_bps: int,
        *,
        workload: Literal["user_cloud", "silex"] = "user_cloud",
        allow_paid_fallback: bool = False,
        adapter_subscription_compatible: bool = True,
        metered: bool = False,
        purchase_credits: bool = False,
        stop_bps: int | None = None,
        attempt: CloudAttempt | None = None,
    ) -> UsageDecision:
        if any(flag is not False for flag in (allow_paid_fallback, metered, purchase_credits)):
            return UsageDecision("paid_fallback_forbidden")
        if adapter_subscription_compatible is not True:
            return UsageDecision("adapter_unsupported")
        if (
            type(principal) is not str
            or type(workload) is not str
            or not (
                (principal in PRINCIPALS and workload == "user_cloud")
                or (principal == workload == "silex")
            )
        ):
            return UsageDecision("invalid_request")
        if workload == "user_cloud" and stop_bps is None:
            stop_bps = self.cloud_stop
        return self._admit(
            principal, job_id, turn, estimated_bps, stop_bps, commit=True, attempt=attempt
        )

    def _bound(self, state: Ledger, provider: str | None = None) -> int | None:
        if self._policy is None:  # WO-6 offline fixtures have only the ledger.
            return state.totals("")[1]
        if self._readings is None:
            return None
        return state.bound(self._readings(provider))

    def shared_stop(self, state: Ledger, plan: int | None, estimate: int = 0) -> Denial | None:
        if plan is None:
            return "usage_unknown"
        if not self._post and plan + estimate >= self._pause:
            return "pause_all"
        if state.priority_pending():
            return "silex_preempted"
        return None

    def _cloud_limit(
        self, state: Ledger, principal: str, user: int, plan: int, stop: int
    ) -> Denial | None:
        if not self._post and plan >= self._pause:
            return "pause_all"
        if user > self.user_cap or principal in state.cloud_exhausted:
            return "weekly_cap"
        if plan >= stop:
            return "subscription_cutoff"
        return None

    def _cloud_gate(self, attempt: CloudAttempt | None, now: float, active: bool) -> Denial | None:
        # Only the host arbiter supplies the live grant, priority and slot checks.
        return "cloud_denied" if self._policy is not None or attempt is not None else None

    def _cloud_slot(self, attempt: CloudAttempt, *, finished: bool) -> None:
        raise NotImplementedError

    def _stop_cloud(self, attempt: CloudAttempt, reason: Denial) -> None:
        raise NotImplementedError

    def check_cloud(self, reservation_id: str, attempt: CloudAttempt) -> UsageDecision:
        """Recheck an active attempt without projecting its reservation twice.

        The caller stops on denial and settles the actual charge even then.
        """
        if type(attempt) is not CloudAttempt or not _job(reservation_id):
            return UsageDecision("invalid_request")
        return self._admit(
            attempt.principal,
            attempt.job_id,
            attempt.turn,
            0,
            self.cloud_stop,
            commit=False,
            attempt=attempt,
            active=reservation_id,
        )

    def _admit(
        self,
        principal: str,
        job_id: str,
        turn: int,
        estimate: int,
        stop_bps: int | None,
        *,
        commit: bool,
        attempt: CloudAttempt | None = None,
        active: str | None = None,
    ) -> UsageDecision:
        silex = principal == "silex"
        stop = (9_500 if self._post else CLOUD_STOP) if silex else self.cloud_stop
        if attempt is not None and (
            silex
            or type(attempt) is not CloudAttempt
            or (attempt.principal, attempt.job_id, attempt.turn) != (principal, job_id, turn)
        ):
            return UsageDecision("invalid_request")
        if not (_job(job_id) and _positive(turn) and (active or _positive(estimate))):
            return UsageDecision("invalid_request")
        if stop_bps is not None and not (_positive(stop_bps) and stop_bps <= stop):
            return UsageDecision("invalid_request")

        def check(state: Ledger) -> UsageDecision:
            # Entries retain insertion order. A partial Silex turn alone keeps
            # its job open for the immediately following turn.
            latest = {e.job_id: e for e in state.entries.values() if e.principal == "silex"}
            previous = latest.get(job_id)
            running = silex and previous is not None and previous.status == "partial"
            if (
                silex
                and previous is not None
                and (previous.status is None or (running and turn != previous.turn + 1))
            ):
                return UsageDecision("invalid_request")
            ceiling = stop if stop_bps is None else stop_bps
            if active:
                entry = state.entries.get(active)
                if entry is None or entry.status is not None or entry.attempt != attempt:
                    return UsageDecision("unknown_reservation")
                ceiling = min(ceiling, entry.stop_bps)
            user, plan = state.totals(principal)
            if not silex:
                shared = self._bound(state)
                denial = self.shared_stop(state, shared, estimate)
                if denial:
                    return UsageDecision(denial)
                gate = self._cloud_gate(attempt, state.timestamp, active is not None)
                if gate:
                    return UsageDecision(gate)
                plan = shared
                if attempt is not None:
                    reading = self._bound(state, attempt.provider)
                    if reading is None:
                        return UsageDecision("usage_unknown")
                    plan = max(plan, reading)
            user += estimate
            plan += estimate
            warnings = self._warnings(principal, user, plan) if commit else ()
            if not silex:
                denial = self._cloud_limit(state, principal, user, plan, ceiling)
                if denial:
                    return UsageDecision(denial, warnings=warnings)
            elif not self._post and plan >= self._pause:
                return UsageDecision("pause_all", warnings=warnings)
            elif (not running and plan >= stop) or (stop_bps is not None and plan >= stop_bps):
                return UsageDecision("global_stop", warnings=warnings)
            if not commit:
                return UsageDecision()
            if attempt is not None and any(
                e.attempt is not None
                and (e.principal, e.job_id, e.turn, e.attempt.attempt_id)
                == (principal, job_id, turn, attempt.attempt_id)
                for e in state.entries.values()
            ):
                return UsageDecision("invalid_request")
            if attempt is not None:
                self._cloud_slot(attempt, finished=False)
            key = uuid4().hex
            require(key not in state.entries)
            state.entries[key] = _Entry(
                principal,
                job_id,
                turn,
                estimate,
                state.timestamp,
                attempt=attempt,
                stop_bps=ceiling if attempt else None,
            )
            return UsageDecision(reservation_id=key, warnings=warnings)

        def guarded(state):
            result = check(state)
            if active and not result.allowed and result.code != "unknown_reservation":
                self._stop_cloud(attempt, result.code)
            return result

        return self._account(guarded, write="subscription" if commit else None)

    def settle(
        self, reservation_id: str, actual_bps: int, *, status: Status = "completed"
    ) -> UsageDecision:
        if not (
            type(reservation_id) is str
            and type(actual_bps) is int
            and actual_bps >= 0
            and type(status) is str
            and status in ("completed", "partial", "failed")
        ):
            return UsageDecision("invalid_request")

        def finalize(state: Ledger) -> UsageDecision:
            entry = state.entries.get(reservation_id)
            if entry is None:
                return UsageDecision("unknown_reservation")
            if entry.status is not None:
                return UsageDecision("already_settled")
            if entry.attempt is not None:
                self._cloud_slot(entry.attempt, finished=True)
            state.entries[reservation_id] = replace(
                entry, actual_bps=actual_bps, settled_at=state.timestamp, status=status
            )
            warnings = self._warnings(entry.principal, *state.totals(entry.principal))
            return UsageDecision(reservation_id=reservation_id, warnings=warnings)

        return self._account(finalize, write="subscription")

    def as_usage_hook(
        self,
        estimate: Callable[[Admission], int] | None = None,
        *,
        resolve: Callable[[Admission], CloudAttempt] | None = None,
    ) -> Check:
        """Replay-safe preflight for a trusted estimate or one basis point.

        Reserve atomically on cache misses before spending, then settle the ID.
        """

        def check(admission: Admission) -> bool:
            principal = admission.lane.principal
            request = admission.request
            return (
                principal in PRINCIPALS
                and self._admit(
                    principal,
                    request["job_id"],
                    request.get("turn", 1),
                    1 if estimate is None else estimate(admission),
                    self.cloud_stop,
                    commit=False,
                    attempt=resolve(admission) if resolve else None,
                ).allowed
            )

        return check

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
from .oauth_boundary import Clock, require

WEEK = 604_800
USER_CAP = 3_000
PLAN_WARNING = 7_000
Status = Literal["completed", "partial", "failed"]
Denial = Literal[
    "accounting_unavailable",
    "invalid_request",
    "paid_fallback_forbidden",
    "adapter_unsupported",
    "weekly_cap",
    "global_stop",
    "pause_all",
    "silex_preempted",
    "unknown_reservation",
    "already_settled",
]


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

    def copy(self) -> "Ledger":
        return replace(self, entries=self.entries.copy())

    def validate(self) -> None:
        require(type(self.entries) is dict and type(self.preempt) is bool and _time(self.timestamp))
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
        self._warning = user_warning_bps
        self._notify = notifier
        self._trigger = on_accounting_failure
        self._lock = Lock()
        self._failures = 0

    @property
    def consecutive_failures(self) -> int:
        with self._lock:
            return self._failures

    def _account(self, operation: Callable[[Ledger], UsageDecision]) -> UsageDecision:
        trigger = False
        with self._lock:
            try:
                with self._store.transaction() as state:
                    require(type(state) is Ledger)
                    state.validate()
                    state.advance(self._clock())
                    decision = operation(state)
            except Exception:
                self._failures += 1
                trigger = self._failures == 3
                decision = UsageDecision("accounting_unavailable")
            else:
                self._failures = 0
        # Callbacks must never hold the store lock or undo a committed charge.
        if trigger and self._trigger is not None:
            self._trigger()
        if self._notify is not None:
            for warning in decision.warnings:
                with suppress(Exception):
                    self._notify(warning)
        return decision

    def request_silex_preemption(self) -> UsageDecision:
        return self._preempt(True)

    def clear_silex_preemption(self) -> UsageDecision:
        return self._preempt(False)

    def _preempt(self, value: bool) -> UsageDecision:
        def update(state: Ledger) -> UsageDecision:
            state.preempt = value
            return UsageDecision()

        return self._account(update)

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
        return self._admit(principal, job_id, turn, estimated_bps, stop_bps, commit=True)

    def _admit(
        self,
        principal: str,
        job_id: str,
        turn: int,
        estimate: int,
        stop_bps: int | None,
        *,
        commit: bool,
    ) -> UsageDecision:
        silex = principal == "silex"
        stop = (9_500 if silex else 9_000) if self._post else 8_500
        if not (_job(job_id) and _positive(turn) and _positive(estimate)):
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
            user, plan = state.totals(principal)
            user += estimate
            plan += estimate
            warnings = self._warnings(principal, user, plan)
            if not self._post and plan >= 9_000:
                return UsageDecision("pause_all", warnings=warnings)
            if not silex and (
                state.preempt or any(e.status in (None, "partial") for e in latest.values())
            ):
                return UsageDecision("silex_preempted", warnings=warnings)
            if not silex and user > USER_CAP:
                return UsageDecision("weekly_cap", warnings=warnings)
            if (not running and plan >= stop) or (stop_bps is not None and plan >= stop_bps):
                return UsageDecision("global_stop", warnings=warnings)
            if not commit:
                return UsageDecision()
            key = uuid4().hex
            require(key not in state.entries)
            state.entries[key] = _Entry(principal, job_id, turn, estimate, state.timestamp)
            return UsageDecision(reservation_id=key, warnings=warnings)

        return self._account(check)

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
            state.entries[reservation_id] = replace(
                entry, actual_bps=actual_bps, settled_at=state.timestamp, status=status
            )
            warnings = self._warnings(entry.principal, *state.totals(entry.principal))
            return UsageDecision(reservation_id=reservation_id, warnings=warnings)

        return self._account(finalize)

    def as_usage_hook(self, estimate: Callable[[Admission], int] | None = None) -> Check:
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
                    None,
                    commit=False,
                ).allowed
            )

        return check

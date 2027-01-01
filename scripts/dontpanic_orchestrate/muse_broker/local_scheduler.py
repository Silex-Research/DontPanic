"""The trusted host arbiter. Never waits for a guest inside a transaction.

B supplies the current authorization (including general exhaustion, epoch,
window and stop fences) and enqueues *all* providers here. D/F call advance
before each effect, tick every sample interval and finish on verified exit.
Abort is an idempotent nonblocking request to the independent supervisor.
A lost arbiter can only reconcile an old lease, never run or deliver it.
"""

import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from .contracts import PRINCIPALS
from .lane_protocol import Admission, Check
from .local_usage import Allowance, Attempt, LocalUsage
from .model_policy import CLOUD, ModelPolicy
from .oauth_boundary import require
from .priority_ipc import Priority, PriorityIPC
from .usage_enforcement import WEEK, CloudAttempt, Denial, UsageDecision, UsageEnforcement, Window

GIB = 2**30


@dataclass(frozen=True)
class Metrics:
    sampled_ms: int
    load_average: tuple[float, float, float]
    pressure: str
    available_bytes: int
    footprint_bytes: int
    free_bytes: int
    reserved_bytes: int  # all outstanding incremental disk reservations, including this turn
    oom: bool
    supervisor_ms: int


@dataclass(frozen=True)
class Decision(UsageDecision):
    key: Attempt | None = None
    deadline_ms: int | None = None
    actual_ms: int | None = None
    allowance: Allowance | None = None
    usage: dict | None = None
    phase: str | None = None


def _key(row) -> Attempt:
    return Attempt(row["principal"], row["job"], row["turn"], row["attempt"])


def _cloud_key(attempt):
    return Attempt(attempt.principal, attempt.job_id, attempt.turn, attempt.attempt_id)


def _ms(value):
    return type(value) is int and 0 <= value < 2**63


class LocalScheduler(UsageEnforcement):
    """One broker per host. All injected lookups read trusted, bounded snapshots.

    authorize returns literal True for this exact attempt and slot. For cloud
    grants it must also match the recorded purpose, effective permission and
    subscription-only adapter. readings(None) establishes shared pause health
    independently of a missing provider reading. No callbacks receive content.
    """

    def __init__(
        self,
        store: LocalUsage,
        policy: ModelPolicy,
        *,
        wall_ms: Callable[[], int],
        monotonic_ms: Callable[[], int],
        metrics: Callable[[], Metrics],
        authorize: Callable[[Attempt | CloudAttempt, str], bool],
        readings: Callable[[str | None], tuple[Window, ...]],
        abort: Callable[[Attempt | None, str, int], None],
        observe: Callable[[Denial | None], None],
        runner_uid: int,
        **options,
    ):
        require(
            all(
                callable(hook)
                for hook in (wall_ms, monotonic_ms, metrics, authorize, readings, abort, observe)
            )
        )

        def seconds():
            now = wall_ms()
            require(_ms(now))
            return now / 1000

        def accounted(code):
            if code == "accounting_unavailable":
                # Even if the failed transaction could not persist revocation,
                # this broker can no longer use or deliver the old lease.
                self._owner = uuid4().hex
                try:
                    abort(None, code, 0)
                finally:
                    observe(code)
            else:
                observe(code)

        super().__init__(
            store, seconds, policy=policy, readings=readings, observe=accounted, **options
        )
        self._ticks = monotonic_ms
        self._metrics = metrics
        self._authorize = authorize
        self._abort = abort
        self._owner = uuid4().hex
        self._limits = policy.limits
        self._db = store.db
        self.priority = PriorityIPC(runner_uid, self._publish)

    def _now(self, state):
        now = round(state.timestamp * 1000)
        ticks = self._ticks()
        require(_ms(ticks) and now >= self._store.host()["wall"])
        self._db.execute("UPDATE host SET wall=?", (now,))
        return now, ticks

    def _healthy(self, now):
        m = self._metrics()
        host, disk, load = (self._limits[k] for k in ("host", "disk", "load"))
        age = host["sample_seconds"] * 1000
        if not (
            type(m) is Metrics
            and _ms(m.sampled_ms)
            and 0 <= now - m.sampled_ms <= age
            and type(m.load_average) is tuple
            and len(m.load_average) == 3
            and all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in m.load_average)
        ):
            self._db.execute("UPDATE host SET samples=0,healthy_at=NULL")
            return False
        five = m.load_average[1]
        if five >= load["block_at"]:
            self._db.execute("UPDATE host SET recovering=1,samples=0,healthy_at=NULL")
            return False
        resources = (
            m.available_bytes,
            m.footprint_bytes,
            m.free_bytes,
            m.reserved_bytes,
            m.supervisor_ms,
        )
        ok = (
            all(_ms(v) for v in resources)
            and m.oom is False
            and 0 <= now - m.supervisor_ms <= age
            and m.pressure == host["memory_pressure"]
            and m.available_bytes
            >= (host["reserved_memory_gib"] + host["available_memory_gib"]) * GIB
            and m.footprint_bytes <= host["reserved_memory_gib"] * GIB
            and m.free_bytes - m.reserved_bytes >= disk["free_gib"] * GIB
        )
        row = self._store.host()
        if not row["recovering"]:
            return ok
        if not ok or five >= load["resume_below"]:
            self._db.execute("UPDATE host SET samples=0,healthy_at=NULL")
            return False
        if (
            row["healthy_at"] is not None
            and m.sampled_ms - row["healthy_at"] < load["sample_gap_seconds"] * 1000
        ):
            return False
        samples = row["samples"] + 1
        recovering = samples < load["healthy_samples"]
        self._db.execute(
            "UPDATE host SET samples=?,healthy_at=?,recovering=?",
            (samples, m.sampled_ms, recovering),
        )
        return not recovering

    def _priority_clear(self, now):
        host = self._store.host()
        return (
            not host["busy"]
            and host["heartbeat"] is not None
            and 0
            <= now - host["heartbeat"]
            <= self._limits["priority"]["feed_max_age_seconds"] * 1000
        )

    def _publish(self, message: Priority) -> bool:
        def publish(state):
            now, ticks = self._now(state)
            h = self._store.host()
            same = message.generation == h["generation"]
            counts = (message.demand, message.active, message.stop)
            if (
                message.generation < h["generation"]
                or (same and counts != (h["demand"], h["active"], h["stopped"]))
                or (h["heartbeat"] is not None and message.heartbeat < h["heartbeat"])
                or not 0
                <= now - message.heartbeat
                <= self._limits["priority"]["feed_max_age_seconds"] * 1000
            ):
                return Decision("invalid_request")
            self._db.execute(
                "UPDATE host SET generation=?,heartbeat=?,busy=?,demand=?,active=?,stopped=?",
                (message.generation, message.heartbeat, message.busy, *counts),
            )
            if message.busy:
                self.request_silex_preemption(feed=state)
                self._revoke_running("silex_preempted", ticks)
            elif state.feed_preempt and self._healthy(now):
                self.clear_silex_preemption(feed=state)
            return Decision()

        return self._account(publish, write="priority").allowed

    def _running(self):
        return self._db.execute(
            "SELECT * FROM turns WHERE slot!='cloud' AND phase NOT IN ('queued','done')"
        ).fetchone()

    def _revoke_running(self, reason, ticks):
        row = self._running()
        if row is not None and row["phase"] != "revoked":
            stop_by = min(
                row["deadline"], ticks + self._limits["priority"]["teardown_seconds"] * 1000
            )
            self._db.execute(
                "UPDATE turns SET phase='revoked',reason=?,stop_by=? WHERE seq=?",
                (reason, stop_by, row["seq"]),
            )

    def _account(self, operation, *, write=None):
        # Capture the abort under the same fence, deliver it after commit. Even
        # on a failed commit or observer exception, request containment.
        aborts = []

        def run(state):
            answer = operation(state)
            row = self._running()
            if row is not None and row["phase"] != "revoked":
                if state.priority_pending():
                    self._revoke_running("silex_preempted", self._ticks())
                elif answer.code in ("pause_all", "unhealthy", "silex_preempted"):
                    self._revoke_running(answer.code, self._ticks())
            if state.priority_pending() or answer.code == "pause_all":
                reason = "pause_all" if answer.code == "pause_all" else "silex_preempted"
                self._db.execute(
                    "UPDATE turns SET phase='revoked',reason=?,stop_by=? "
                    "WHERE slot='cloud' AND phase='active'",
                    (reason, self._ticks()),
                )
            for revoked in self._db.execute("SELECT * FROM turns WHERE phase='revoked'"):
                aborts.append((_key(revoked), revoked["reason"], revoked["stop_by"]))
            return answer

        try:
            return super()._account(run, write=write)
        finally:
            failed = False
            for abort in aborts:
                try:
                    self._abort(*abort)
                except Exception:
                    failed = True
            require(not failed, 503)

    def _gate(self, state, now):
        stop = self.shared_stop(state, self._bound(state))
        if stop:
            return stop
        if not self._priority_clear(now):
            return "silex_preempted"
        if self._store.host()["quarantine"]:
            return "quarantined"
        if not self._healthy(now):
            return "unhealthy"
        return None

    def _expire(self, ticks):
        self._db.execute(
            "UPDATE turns SET phase='done',reason='expired' WHERE phase='queued' "
            "AND (expires<=? OR queued>? OR policy!=?)",
            (ticks, ticks, self._policy.digest),
        )

    def enqueue(self, key: Attempt, slot: str, *, job_end: int, grant_end: int, window_end: int):
        """Bounds are absolute monotonic ms. Queue expiry is retryable with a fresh attempt."""
        if (
            type(key) is not Attempt
            or slot not in ("fast", "code", "test", "cloud")
            or not all(_ms(v) for v in (job_end, grant_end, window_end))
        ):
            return Decision("invalid_request")

        def queue(state):
            now, ticks = self._now(state)
            self._expire(ticks)
            if not self._policy.enabled or (slot != "cloud" and not self._policy.local["enabled"]):
                return Decision("disabled")
            if (
                not self._policy.bindings[key.principal]["features"]
                or self._authorize(key, slot) is not True
            ):
                return Decision("denied")
            if slot != "cloud":
                stop = self._gate(state, now)
                if stop:
                    return Decision(stop)
            bound = min(job_end, grant_end, window_end)
            if bound <= ticks:
                return Decision("expired")
            if (
                self._store.lookup(key)
                or self._db.execute(
                    "SELECT 1 FROM turns WHERE principal=? AND job=? AND phase!='done'", key.key[:2]
                ).fetchone()
            ):
                return Decision("invalid_request")
            count = self._db.execute(
                "SELECT count(*) FROM turns WHERE principal=? AND phase='queued'", (key.principal,)
            ).fetchone()[0]
            if count >= self._limits["fairness"]["queued_per_principal"]:
                return Decision("queue_full")
            expires = min(bound, ticks + self._limits["deadlines"]["queue_seconds"] * 1000)
            self._db.execute(
                "INSERT INTO turns(principal,job,turn,attempt,slot,policy,queued,expires,bound) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (*key.key, slot, self._policy.digest, ticks, expires, bound),
            )
            return Decision(key=key)

        return self._account(queue)

    def _heads(self):
        return self._db.execute(
            "SELECT * FROM turns t WHERE phase='queued' AND seq=(SELECT min(seq) FROM turns "
            "WHERE principal=t.principal AND phase='queued') AND NOT EXISTS (SELECT 1 FROM turns "
            "WHERE principal=t.principal AND phase NOT IN ('queued','done')) "
            "ORDER BY principal IS (SELECT last FROM host),seq"
        ).fetchall()

    def _provider_open(self, principal, provider):
        feature = "independent_review" if provider == "codex" else "substantial_work"
        return (
            self._policy.enabled
            and feature in self._policy.bindings[principal]["features"]
            and any(
                model.provider == provider and model.key in self._policy.verified
                for model in self._policy.catalog.values()
            )
        )

    def _cloud_gate(self, attempt, now, active):
        if (
            not self._policy.enabled
            or type(attempt) is not CloudAttempt
            or attempt.provider not in CLOUD
            or attempt.purpose not in ("plan", "build", "advise", "audit", "repair", "fallback")
            or (attempt.purpose == "audit") != (attempt.provider == "codex")
        ):
            return "cloud_denied"
        key = _cloud_key(attempt)
        wall, ticks = round(now * 1000), self._ticks()
        if not _ms(ticks) or wall < self._store.host()["wall"] or not self._priority_clear(wall):
            return "silex_preempted"
        row = self._store.lookup(key)
        if (
            not row
            or row["slot"] != "cloud"
            or row["policy"] != self._policy.digest
            or row["phase"] != ("active" if active else "queued")
            or (active and row["owner"] != self._owner)
            or not row["queued"] <= ticks < row["bound" if active else "expires"]
            or (not active and row not in self._heads())
            or not self._provider_open(key.principal, attempt.provider)
            or self._authorize(attempt, "cloud") is not True
        ):
            return "cloud_denied"
        return None

    def _cloud_slot(self, attempt, *, finished):
        row = self._store.lookup(_cloud_key(attempt))
        self._db.execute(
            "UPDATE turns SET phase=?,owner=? WHERE seq=?",
            ("done" if finished else "active", self._owner, row["seq"]),
        )

    def _stop_cloud(self, attempt, reason):
        row = self._store.lookup(_cloud_key(attempt))
        self._db.execute(
            "UPDATE turns SET phase='revoked',reason=?,stop_by=? WHERE seq=? AND phase='active'",
            (reason, self._ticks(), row["seq"]),
        )

    def claim(self):
        """Dequeue and reserve in one write. Job data never enters the queue."""

        def reserve(state):
            now, ticks = self._now(state)
            self._expire(ticks)
            stop = self._gate(state, now)
            if stop:
                return Decision(stop)
            if self._running():
                return Decision("busy")
            for row in self._heads():
                slot = row["slot"]
                if slot == "cloud":
                    continue
                key = _key(row)
                deadlines = self._limits["deadlines"]
                seconds = (
                    deadlines["test_seconds"]
                    if slot == "test"
                    else self._limits["profiles"][slot]["active_seconds"]
                )
                duration = min(seconds * 1000, row["bound"] - ticks)
                view = self._store.allowance(self._policy, key.principal, now)
                denial = None
                if (
                    not self._policy.enabled
                    or not self._policy.local["enabled"]
                    or not self._policy.bindings[key.principal]["features"]
                    or self._authorize(key, slot) is not True
                ):
                    denial = "denied"
                elif duration <= deadlines["teardown_seconds"] * 1000:
                    denial = "expired"
                elif duration > min(view.daily_remaining_ms, view.weekly_remaining_ms):
                    denial = "local_cap"
                if denial:
                    self._db.execute(
                        "UPDATE turns SET phase='done',reason=? WHERE seq=?", (denial, row["seq"])
                    )
                    return Decision(denial, key=key)
                self._db.execute(
                    "UPDATE turns SET phase='reserved',reserved=?,owner=?,deadline=? WHERE seq=?",
                    (duration, self._owner, ticks + duration, row["seq"]),
                )
                self._db.execute("UPDATE host SET last=?", (key.principal,))
                return Decision(key=key, deadline_ms=ticks + duration)
            return Decision("busy")

        return self._account(reserve)

    def advance(self, key: Attempt, step: str, *, slot=None, deadline_ms=None):
        """One-shot boot, connect, infer or test. 'tick' only checks liveness."""

        def transition(state):
            now, ticks = self._now(state)
            self._expire(ticks)
            row = self._running()
            if not row or _key(row) != key or row["owner"] != self._owner:
                return Decision("denied")
            if row["phase"] == "revoked":
                return Decision(row["reason"])
            if (slot is not None and row["slot"] != slot) or (
                deadline_ms is not None and not ticks < deadline_ms <= row["deadline"]
            ):
                return Decision("denied")
            deadlines = self._limits["deadlines"]
            end = row["deadline"] - deadlines["teardown_seconds"] * 1000
            stop = self._gate(state, now)
            if not stop and (
                ticks < row["queued"]
                or ticks >= end
                or (row["stage_end"] is not None and ticks >= row["stage_end"])
            ):
                stop = "timeout"
            if not stop and self._authorize(key, row["slot"]) is not True:
                stop = "denied"
            if stop:
                self._revoke_running(stop, ticks)
                return Decision(stop)
            if step == "tick":
                return Decision(key=key, deadline_ms=row["stage_end"] or end)
            expected = {
                "reserved": "test" if row["slot"] == "test" else "boot",
                "boot": "connect",
                "connect": "infer",
            }
            if step != expected.get(row["phase"]) or step is None:
                return Decision("invalid_request")
            phase = "active" if step in ("infer", "test") else step
            stage = (
                end if phase == "active" else min(end, ticks + deadlines[step + "_seconds"] * 1000)
            )
            self._db.execute(
                "UPDATE turns SET phase=?,started=coalesce(started,?),stage_end=? WHERE seq=?",
                (phase, ticks, stage, row["seq"]),
            )
            return Decision(key=key, deadline_ms=stage)

        return self._account(transition)

    def as_local_usage_hook(self, resolve: Callable[[Admission], Attempt]) -> Check:
        """Dispatch fence for a claimed lease. Never estimate subscription usage."""

        def check(admission):
            key = resolve(admission)
            request = admission.request
            return (
                type(key) is Attempt
                and key.principal == admission.lane.principal
                and key.job_id == request["job_id"]
                and key.turn == request.get("turn", 1)
                and self.advance(key, "tick").allowed
            )

        return check

    def status(self, key: Attempt):
        """Internal queue outcome for B. Expiry never authorizes automatic replay."""

        def read(state):
            _, ticks = self._now(state)
            self._expire(ticks)
            row = self._store.lookup(key)
            if not row:
                return Decision("denied")
            return Decision(row["reason"], key=key, phase=row["phase"], actual_ms=row["actual"])

        return self._account(read)

    def release_unused(self, key: Attempt):
        """A failed claim may refund only its own still-unstarted reservation."""

        def release(state):
            row = self._store.lookup(key)
            if (
                not row
                or row["slot"] == "cloud"
                or row["owner"] != self._owner
                or row["started"] is not None
                or row["phase"] not in ("reserved", "revoked")
            ):
                return Decision("denied")
            now, ticks = self._now(state)
            actual = self._store.settle_local(row, now, ticks, recovered=False, reason="cancelled")
            return Decision(key=key, actual_ms=actual)

        return self._account(release)

    def interrupt(self, principal=None, job_id=None):
        """Revoke every matching slot atomically. _account sends aborts after commit.

        A revoked slot remains reserved until the independent supervisor confirms
        exit. Repeating the call retries failed aborts, including after a restart.
        """
        require(principal in PRINCIPALS or principal is None and job_id is None)

        def stop(state):
            ticks = self._ticks()
            require(_ms(ticks), 503)
            for row in self._db.execute(
                "SELECT * FROM turns WHERE phase NOT IN ('done','revoked') "
                "AND (? IS NULL OR principal=?) AND (? IS NULL OR job=?)",
                (principal, principal, job_id, job_id),
            ).fetchall():
                if row["phase"] == "queued":
                    self._db.execute(
                        "UPDATE turns SET phase='done',reason='cancelled' WHERE seq=?",
                        (row["seq"],),
                    )
                elif row["slot"] == "cloud":
                    self._stop_cloud_key(row["seq"], ticks)
                else:
                    self._revoke_running("cancelled", ticks)
            return Decision()

        require(self._account(stop).allowed, 503)

    def _stop_cloud_key(self, seq, ticks):
        self._db.execute(
            "UPDATE turns SET phase='revoked',reason='cancelled',stop_by=? "
            "WHERE seq=? AND phase='active'",
            (ticks, seq),
        )

    def cancel(self, key: Attempt):
        def stop(state):
            row = self._store.lookup(key)
            if not row:
                return Decision("denied")
            if row["phase"] == "queued":
                self._db.execute(
                    "UPDATE turns SET phase='done',reason='cancelled' WHERE seq=?", (row["seq"],)
                )
            elif row["slot"] == "cloud":
                self._stop_cloud_key(row["seq"], self._ticks())
            elif row["phase"] != "done":
                self._revoke_running("cancelled", self._ticks())
            return Decision()

        return self._account(stop)

    def finish(self, key: Attempt, *, verified_exit: bool, success: bool):
        """Terminal supervisor event. Never release on timeout or a stale heartbeat."""

        def settle(state):
            now, ticks = self._now(state)
            row = self._store.lookup(key)
            if not row or row["slot"] == "cloud" or row["reserved"] is None:
                return Decision("unknown_reservation")
            if row["phase"] == "done":
                return Decision("already_settled", actual_ms=row["actual"])
            if verified_exit is not True:
                self._revoke_running("quarantined", ticks)
                return Decision("quarantined")
            recovered = row["owner"] != self._owner
            reason = row["reason"]
            if recovered:
                reason = "interrupted"
            elif not reason:
                if ticks > row["deadline"] or (
                    row["started"] is not None and ticks < row["started"]
                ):
                    reason = "timeout"
                elif success is not True or row["phase"] != "active":
                    reason = "failed"
                elif self._authorize(key, row["slot"]) is not True:
                    reason = "denied"
                else:
                    reason = self._gate(state, now)
            actual = self._store.settle_local(row, now, ticks, recovered=recovered, reason=reason)
            return Decision(reason, key=key, actual_ms=actual)

        return self._account(settle)

    def my_usage(self, principal, provider):
        """WO-8 wire shape and the versioned local view, from one snapshot.

        The authenticated caller chooses the applicable subscription adapter.
        This is a one-unit availability probe, never a dispatch authorization.
        """
        require(principal in PRINCIPALS and provider in CLOUD)

        def read(state):
            now = round(state.timestamp * 1000)
            local = self._store.allowance(self._policy, principal, now)
            used, _ = state.totals(principal)
            end = min(
                (
                    e.settled_at + WEEK
                    for e in state.entries.values()
                    if e.principal == principal and e.settled_at is not None
                ),
                default=state.timestamp + WEEK,
            )
            shared = self._bound(state)
            denial = self.shared_stop(state, shared, 1)
            if not denial and not self._priority_clear(now):
                denial = "silex_preempted"
            if not denial and not self._provider_open(principal, provider):
                denial = "cloud_denied"
            if not denial:
                reading = self._bound(state, provider)
                denial = (
                    "usage_unknown"
                    if reading is None
                    else self._cloud_limit(
                        state, principal, used + 1, max(shared, reading) + 1, self.cloud_stop
                    )
                )
            if denial == "pause_all":
                return Decision(denial)
            view = dict(
                cloud_tokens_used=used,
                cloud_cap=self.user_cap,
                remaining=max(0, self.user_cap - used),
                cloud_available=denial is None,
                local_gpu_minutes_used=local.local_gpu_minutes_used,
                period_end=datetime.fromtimestamp(end, timezone.utc).isoformat(),
            )
            if used >= self._warning:
                view["reason"] = (
                    "Weekly allowance reached."
                    if used >= self.user_cap
                    else "Near weekly allowance."
                )
            return Decision(allowance=local, usage=view)

        return self._account(read)

    def local_allowance(self, principal):
        require(principal in PRINCIPALS)

        def read(state):
            now = round(state.timestamp * 1000)
            return Decision(allowance=self._store.allowance(self._policy, principal, now))

        return self._account(read)

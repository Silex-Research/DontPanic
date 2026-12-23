"""Single in-memory entry point for authenticated callers and fake worker turns."""

from dataclasses import dataclass
from math import isfinite
from threading import RLock
from time import time

from .contracts import PRINCIPALS
from .emergency_controls import EmergencyControlManager, MemoryControlStore, PeerCredentials
from .fake_backend import FakeBackend
from .oauth_boundary import Clock, Denied, require
from .private_records import PrivateRecords
from .threads_dashboard import ThreadsDashboard
from .usage_enforcement import InMemoryUsageLedgerStore, UsageEnforcement


@dataclass(frozen=True)
class ReleaseEvent:
    level: int
    trigger: str
    at: float
    subject: str | None
    jobs: int


class _Usage(UsageEnforcement):
    """Forward decisions after WO-6 releases its transaction lock."""

    def __init__(self, store, clock, observe):
        super().__init__(store, clock)
        self._observe = observe

    def _account(self, operation):
        decision = super()._account(operation)
        self._observe(decision.code)
        return decision


class ReleaseControls:
    """The caller supplies trusted peer credentials or an authenticated principal.

    Serialize admission through completion, including idempotency hits. Keep the
    same WO-9 contexts, job objects and reservations across stop and reopen.
    """

    def __init__(
        self,
        backend: FakeBackend,
        records: PrivateRecords,
        store: InMemoryUsageLedgerStore,
        clock: Clock,
        *,
        owner_uid: int,
    ):
        require(type(owner_uid) is int and owner_uid > 0)
        self._lock = RLock()
        self._backend = backend
        self._records = records
        self._clock = clock
        self._owner = PeerCredentials(owner_uid)
        self._ledger: list[ReleaseEvent] = []
        self._cancel: set[tuple[str, str]] = set()
        self._paused: dict[tuple[str, str], str] = {}
        self._public_open = True
        self._verified = False
        self._generation = 0
        # Distinct synthetic peer slots. No host identities are consulted.
        self._controls = EmergencyControlManager(
            MemoryControlStore(),
            clock,
            owner_uid=owner_uid,
            bot_uid=owner_uid + 1,
            broker_uid=owner_uid + 2,
            worker_uids=frozenset((owner_uid + 3, owner_uid + 4)),
            action=self._action,
            verify_closed=lambda: not self._public_open,
            verify_checkpoint=lambda generation, ref: (
                generation == self._generation and ref == f"checkpoint-{generation}"
            ),
            alert=self._event,
        )
        usage = _Usage(store, clock, self._accounted)
        self._tools = ThreadsDashboard(backend, records, usage, self._controls.emergency_check)

    def _authorize(self, peer):
        require(type(peer) is PeerCredentials and type(peer.uid) is int and peer == self._owner)

    def ledger(self, peer):
        self._authorize(peer)
        with self._lock:
            return tuple(self._ledger)

    @property
    def public_open(self):
        with self._lock:
            return self._public_open

    @property
    def closure_verified(self):
        with self._lock:
            return self._verified

    def _event(self, event):
        if event["event"] == "closure":
            self._verified = event["verified"]

    def _action(self, name, subject):
        if name == "disable_funnel":
            self._public_open = False
        elif name == "disable":
            lane = self._backend._registries[subject]
            self._cancel.update(
                (subject, jid)
                for jid, job in lane.jobs.items()
                if job.status in ("queued", "running") or (subject, jid) in self._paused
            )
        elif name == "checkpoint":
            for actor, lane in self._backend._registries.items():
                for jid, job in lane.jobs.items():
                    if job.status in ("queued", "running"):
                        self._paused[actor, jid] = job.status
                        job.status = "paused"
            self._generation += 1

    def _accounted(self, code):
        if code == "accounting_unavailable":
            self.trigger(self._owner, "accounting_failure")
        else:
            if self._controls._read().failures:
                self.accounting_success(self._owner)
            if code in ("global_stop", "pause_all"):
                self.trigger(self._owner, "usage_stop")
                # A read-only allowance probe can otherwise return a result.
                raise Denied(503, "paused")

    def accounting_success(self, peer):
        self._authorize(peer)
        with self._lock:
            self._controls.record_accounting_success(peer)

    def trigger(self, peer, trigger, *, level=None, subject=None):
        """Return the effective level. Only transitions generate ledger rows.

        A pending stop remains active even after its marker is cleared. Unknown
        signals use lockdown without retaining any caller-supplied label.
        """
        self._authorize(peer)
        with self._lock:
            try:
                state = self._controls._read()
            except Denied:
                # Let the manager run containment even if it cannot persist the stop.
                state = None
            active = 0
            if state is not None:
                active = int(bool(state.disabled))
                if state.pending:
                    # A later per-user disable does not replace the global stop.
                    active = next(row.level for row in reversed(self._ledger) if row.level > 1)
            if type(trigger) is not str or trigger not in (
                "owner",
                "drift",
                "secret",
                "usage_stop",
                "accounting_failure",
            ):
                trigger = "unknown"
            if trigger == "owner":
                require(type(level) is int and level in (1, 2, 3))
                if level == 1:
                    require(type(subject) is str and subject in PRINCIPALS)
            else:
                level = 3 if trigger == "unknown" else 2
            if level == 1:
                if state is not None and subject in state.disabled:
                    return active
            else:
                subject = None
                if active >= level:
                    return active
            if trigger == "accounting_failure" and state is not None and state.failures < 2:
                self._controls.record_accounting_failure(peer)
                return active

            jobs = sum(
                job.status in ("queued", "running")
                or (subject is not None and (actor, jid) in self._paused)
                for actor, lane in self._backend._registries.items()
                if subject is None or subject == actor
                for jid, job in lane.jobs.items()
            )
            # A broken test clock must neither prevent containment nor put
            # arbitrary data in a ledger field.
            try:
                at = self._clock()
                require(type(at) in (int, float) and isfinite(at) and at >= 0)
            except Exception:
                at = time()
            self._ledger.append(ReleaseEvent(level, trigger, at, subject, jobs))
            if level == 1:
                self._controls.disable(peer, subject)
            elif level == 3:
                self._controls.lockdown(peer)
            elif trigger == "accounting_failure" and state is not None:
                self._controls.record_accounting_failure(peer)
            elif trigger == "secret":
                self._controls.record_secret_detection(peer)
            else:
                self._controls.kill(peer)
            return max(active, level)

    def clear(self, peer, subject=None):
        self._authorize(peer)
        with self._lock:
            require(subject is None or type(subject) is str and subject in PRINCIPALS)
            self._controls.clear(peer, subject)

    def reopen(self, peer):
        self._authorize(peer)
        with self._lock:
            self._controls.reopen(peer, f"checkpoint-{self._generation}")
            for (actor, jid), status in self._paused.items():
                self._backend._registries[actor].jobs[jid].status = status
            self._paused.clear()
            # Reopening local execution never exposes a public listener.

    def _check(self, actor, stage):
        require(type(actor) is str and actor in PRINCIPALS)
        try:
            self._controls.check_execution(stage, actor)
            return
        except Denied as error:
            if error.status != 503:
                raise
        raise Denied(503, "paused")

    def _request(self, actor, method, *args, **kwargs):
        with self._lock:
            self._check(actor, "request")
            try:
                return method(actor, *args, **kwargs)
            except Denied:
                # A transaction can itself trip a stop inside WO-9's guard.
                if not self._controls._read().pending:
                    raise
            raise Denied(503, "paused")

    def call(self, actor, tool_name, args):
        return self._request(actor, self._tools.call, tool_name, args)

    def dashboard(self, actor, filters):
        return self._request(actor, self._tools.dashboard, filters)

    def detail(self, actor, thread_id, *, grant=None):
        return self._request(actor, self._tools.detail, thread_id, grant=grant)

    def board(self, actor, project_id):
        return self._request(actor, self._tools.board, project_id)

    def update(self, actor, thread_id, fields):
        return self._request(actor, self._tools.update, thread_id, fields)

    def start_child(self, actor, thread_id, args):
        return self._request(actor, self._tools.start_child, thread_id, args)

    def read(self, actor, record_id):
        return self._request(actor, self._records.read, record_id)

    def list_records(self, actor, user_id):
        return self._request(actor, self._records.list_records, user_id)

    def replay(self, actor, record_id, grant):
        return self._request(actor, self._records.replay, record_id, "review", grant)

    def owner_view(self, peer):
        self._authorize(peer)
        with self._lock:
            return dict(threads=self._tools.owner_view(), records=self._records.owner_report())

    def _turn(self, actor, job_id):
        require(type(actor) is str and actor in PRINCIPALS)
        if type(job_id) is not str:
            self._check(actor, "turn")
            raise Denied()
        key = (actor, job_id)
        if key in self._cancel and not self._controls._read().pending:
            job = self._backend._registries[actor].jobs[job_id]
            if job.status in ("queued", "running"):
                self._backend.advance_job(actor, job_id, "cancelled")
            self._cancel.remove(key)
            raise Denied()
        self._check(actor, "turn")
        job = self._backend._registries[actor].jobs.get(job_id)
        require(job is not None and job.status in ("queued", "running"))

    def advance_job(self, actor, job_id, status):
        with self._lock:
            self._turn(actor, job_id)
            self._backend.advance_job(actor, job_id, status)

    def child_turn(self, actor, job_id, summary):
        with self._lock:
            self._turn(actor, job_id)
            return self._tools.child_turn(actor, job_id, summary)

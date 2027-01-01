"""Single broker, serialized authorization decisions and durable job transitions."""

import json
import re
import secrets
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass
from threading import RLock
from typing import Any

from .capability_tokens import Capabilities, derive_scope
from .contracts import (
    ID,
    PRINCIPALS,
    Rejected,
    _valid,
    parse,
    validate_arguments,
    validate_envelope,
)
from .dispatcher import Dispatcher
from .job_store import JobStore, Plan, binding_digest, freeze
from .lane_idempotency import PrivateReplies
from .lane_idempotency import payload_digest as digest_of
from .lane_protocol import _COMMANDS, Admission, encode_frame, validate_request, validate_response
from .lane_registry import LaneRegistry
from .model_policy import ModelPolicy, WorkRequest
from .oauth_boundary import Denied, require
from .oidc_verifier import MAX_LIFETIME, Claims, Identity, OIDCVerifier


@dataclass
class JobGrant:
    job_id: str
    principal: str
    issuer: str
    subject: str
    origin: str
    sid: str
    epoch: int
    project_id: str
    thread_id: str
    sequence: list[str]
    cloud: bool
    deadline: int
    worker: str = ""
    dispatched: int = 0
    pending: str = ""
    # Expiry of the pending step capability, or an upper bound for a migrated job.
    pending_exp: int = 0
    digest: str = ""
    started: int | None = None
    result: str | None = None
    revoked: bool = False
    plan: Plan | None = None
    command: str = ""
    command_digest: str = ""
    command_turn: int = 0
    command_exp: int = 0
    start_exp: int = 0
    last_seen: float = 0
    last_tick: float = 0
    deadline_tick: float = 0
    session_digest: str = ""
    window_digest: str = ""

    @classmethod
    def decode(cls, data):
        values = json.loads(data)
        if values.get("plan") is not None:
            values["plan"] = Plan(**values["plan"])
        return cls(**values)


class AuthorizationService:
    def __init__(
        self,
        capabilities: Capabilities,
        verifier: OIDCVerifier,
        *,
        database: str,
        worker_uids: Mapping[str, int],
        enabled: frozenset[str],
        policy: Mapping[str, frozenset[str]],
        operations: Mapping[str, frozenset[str]],
        registry: LaneRegistry | None = None,
        model_policy: Callable[[], ModelPolicy] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        require(
            set(worker_uids) == set(PRINCIPALS)
            and len(set(worker_uids.values())) == 2
            and all(type(v) is int and v > 0 for v in worker_uids.values())
        )
        self.registry = registry
        self._rules = model_policy
        self._tick = monotonic
        self._fence = None
        self._contain = None
        self._replies = PrivateReplies(monotonic)
        if registry is not None:
            require(
                registry.scoped
                and callable(model_policy)
                and all(registry.binding(p).uid == worker_uids[p] for p in PRINCIPALS)
            )
        self._uids = dict(worker_uids)
        self._enabled = frozenset(enabled)
        self._policy = {p: frozenset(policy[p]) for p in PRINCIPALS}
        self._operations = {p: frozenset(operations[p]) for p in PRINCIPALS}
        require(verifier.endpoints.resource == capabilities.resource)
        self._verifier = verifier
        self._caps = capabilities
        self._clock = capabilities.keys.clock
        self._sessions: dict[str, tuple[Identity, str, Claims]] = {}
        self._lock = RLock()
        self._db = sqlite3.connect(database, check_same_thread=False, isolation_level=None)
        with self._transaction():
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS controls(p TEXT PRIMARY KEY, epoch INTEGER, denial TEXT, exhausted INTEGER)"
            )
            self._db.executemany(
                "INSERT OR IGNORE INTO controls VALUES (?,0,'',0)", [(p,) for p in PRINCIPALS]
            )
            self._db.execute("CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY, data TEXT)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS revocations("
                "p TEXT, epoch INTEGER, reason TEXT, revoked_at REAL, PRIMARY KEY(p, epoch))"
            )
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS external_sessions("
                "p TEXT, sid TEXT, epoch INTEGER, PRIMARY KEY(p, sid))"
            )
            self._db.execute("CREATE TABLE IF NOT EXISTS global_denial(reason TEXT PRIMARY KEY)")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS applied_stops("
                "scope TEXT PRIMARY KEY, generation TEXT NOT NULL)"
            )
            # Legacy controls lack timestamps. Use migration time as a conservative cutoff.
            self._db.execute(
                "INSERT OR IGNORE INTO revocations SELECT p,epoch,denial,? FROM controls "
                "WHERE epoch>0 AND denial<>''",
                (self._clock(),),
            )
            # Preserve an existing kill independently of per-principal disablement.
            self._db.execute(
                "INSERT OR IGNORE INTO global_denial SELECT denial FROM controls WHERE denial='kill'"
            )
            self._db.execute(
                "UPDATE controls SET denial='' WHERE denial IN ('kill','logout','refresh_replay')"
            )
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS ended_sessions("
                "p TEXT, digest TEXT, PRIMARY KEY(p,digest))"
            )
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS pending_cleanup(p TEXT, job TEXT, PRIMARY KEY(p,job))"
            )
            self._jobs = JobStore(self._db)
            self._migrate_pending()
        self._available = True

    def _migrate_pending(self) -> None:
        """Bound the pending steps that were saved before their expiry was recorded.

        Such a capability was minted before now, so it has certainly expired one maximum
        lifetime from now. The bound is stored once, and later restarts never move it.
        Until then the step stays reserved, and the capability can still be redeemed once.
        """
        for (data,) in self._db.execute("SELECT data FROM jobs").fetchall():
            job = JobGrant.decode(data)
            if job.pending and not job.pending_exp:
                job.pending_exp = int(self._clock()) + MAX_LIFETIME
                self._save(job)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        with self._lock:
            try:
                with self._db:
                    self._db.execute("BEGIN IMMEDIATE")
                    yield
            except sqlite3.Error:
                raise Denied(503) from None

    def close(self) -> None:
        """Release the database. Repeated calls are harmless and later use is denied."""
        with self._lock:
            self._available = False
            self._sessions.clear()
            for p in PRINCIPALS:
                self._replies.discard(p)
            self._db.close()

    def set_available(self, value: bool) -> None:
        with self._lock:
            self._available = value is True

    def _verify_external(self, token: str) -> Identity:
        return self._verifier.verify(token, session_guard=self._guard_session)

    def _guard_session(self, principal: str, sid: str, epoch: int, issued: int) -> None:
        # Autocommit on login, or participate in the caller's existing job transaction.
        with self._lock:
            try:
                row = self._db.execute(
                    "SELECT s.epoch, c.epoch, r.revoked_at FROM controls c "
                    "LEFT JOIN external_sessions s ON c.p=s.p AND s.sid=? "
                    "LEFT JOIN revocations r ON r.p=c.p AND r.epoch=c.epoch WHERE c.p=?",
                    (sid, principal),
                ).fetchone()
                require(row is not None and row[1] == epoch, 401)
                require(
                    not self._db.execute(
                        "SELECT 1 FROM ended_sessions WHERE p=? AND digest=?",
                        (principal, digest_of({"sid": sid})),
                    ).fetchone(),
                    401,
                )
                # Integer timestamps in the revocation second are ambiguous. Fail closed.
                require(epoch == 0 or (row[2] is not None and issued > row[2]), 401)
                if row[0] is None:
                    self._db.execute(
                        "INSERT OR IGNORE INTO external_sessions VALUES (?,?,?)",
                        (principal, sid, epoch),
                    )
                    row = self._db.execute(
                        "SELECT epoch FROM external_sessions WHERE p=? AND sid=?", (principal, sid)
                    ).fetchone()
                require(row is not None and row[0] == epoch, 401)
            except sqlite3.Error:
                raise Denied(503) from None

    def exhaust(self, principal: str) -> None:
        require(principal in PRINCIPALS)
        with self._transaction():
            self._db.execute("UPDATE controls SET exhausted=1 WHERE p=?", (principal,))

    def clearance(self, principal: str, *, continuation: bool = False) -> int:
        require(principal in PRINCIPALS)
        with self._lock:
            require(self._available, 503)
            try:
                row = self._db.execute(
                    "SELECT epoch,denial,exhausted FROM controls WHERE p=? "
                    "AND NOT EXISTS (SELECT 1 FROM global_denial)",
                    (principal,),
                ).fetchone()
            except sqlite3.Error:
                raise Denied(503) from None
            require(row is not None and row[1] == "" and (not continuation or row[2] == 0))
            return int(row[0])

    def revoke(self, reason: str, principal: str | None = None) -> None:
        require(reason in ("logout", "disabled", "refresh_replay", "kill"))
        if reason == "kill":
            require(principal is None)
            affected = PRINCIPALS
        else:
            require(principal in PRINCIPALS)
            affected = (principal,)
        with self._transaction():
            if reason == "kill":
                self._db.execute("INSERT OR IGNORE INTO global_denial VALUES ('kill')")
            elif reason == "disabled":
                self._db.execute("UPDATE controls SET denial='disabled' WHERE p=?", affected)
            self._revoke(reason, affected)
        self.drain_cleanup()

    def _revoke(self, reason: str, affected: tuple[str, ...]) -> None:
        """End every session and unfinished job. The caller holds the transaction."""
        now = self._clock()
        for p in affected:
            self._db.execute("UPDATE controls SET epoch=epoch+1 WHERE p=?", (p,))
            self._db.execute(
                "INSERT INTO revocations SELECT p,epoch,?,? FROM controls WHERE p=?",
                (reason, now, p),
            )
        for (data,) in self._db.execute("SELECT data FROM jobs").fetchall():
            job = JobGrant.decode(data)
            if (
                job.principal in affected
                and job.result is None
                and (not job.revoked or reason == "disabled")
            ):
                self._retire(job, "paused" if reason == "kill" else "cancelled")
        self._sessions = {k: v for k, v in self._sessions.items() if v[0].principal not in affected}

    def bind_controls(self, fence, contain):
        """Install before admitting scoped work. Cleanup runs outside the grant transaction."""
        require(callable(contain) and self.registry is not None and self._fence is None)
        self._fence, self._contain = fence, contain
        self.drain_cleanup()

    def _retire(self, job, status):
        job.revoked = True
        job.pending = job.worker = job.command = ""
        job.pending_exp = job.command_exp = 0
        self._jobs.close_job(job.principal, job.job_id, status)
        self._replies.discard(job.principal, job.job_id)
        if job.plan:
            self._db.execute(
                "INSERT OR IGNORE INTO pending_cleanup VALUES(?,?)", (job.principal, job.job_id)
            )
        self._save(job)

    def drain_cleanup(self):
        if self._contain is None:
            return
        with self._transaction():
            work = self._db.execute("SELECT p,job FROM pending_cleanup").fetchall()
        failed = False
        for principal, job in work:
            try:
                self._contain(principal, job)
                with self._transaction():
                    self._db.execute(
                        "DELETE FROM pending_cleanup WHERE p=? AND job=?", (principal, job)
                    )
            except Exception:
                failed = True
        require(not failed, 503)

    def end_session(self, principal, sid, reason):
        """Authenticated issuer logout/replay event, scoped to the external session."""
        require(
            principal in PRINCIPALS
            and type(sid) is str
            and sid.strip()
            and reason in ("logout", "refresh_replay")
        )
        digest = digest_of({"sid": sid})
        with self._transaction():
            self._db.execute(
                "INSERT OR IGNORE INTO ended_sessions VALUES(?,?)", (principal, digest)
            )
            self._sessions = {
                k: v
                for k, v in self._sessions.items()
                if (v[0].principal, v[0].sid) != (principal, sid)
            }
            for (data,) in self._db.execute("SELECT data FROM jobs").fetchall():
                job = JobGrant.decode(data)
                if job.principal == principal and job.session_digest == digest:
                    self._retire(job, "cancelled")
        self.drain_cleanup()

    def sweep(self):
        """Follower tick. Retire expired grants even without a poll from the caller."""
        if self._contain is None:
            return
        with self._transaction():
            wall, tick = self._clock(), self._tick()
            for (data,) in self._db.execute("SELECT data FROM jobs").fetchall():
                job = JobGrant.decode(data)
                if (
                    job.plan
                    and not job.revoked
                    and (
                        not job.last_seen <= wall < job.deadline
                        or not job.last_tick <= tick < job.deadline_tick
                        or job.started is not None
                        and wall >= job.started + 1800
                        or job.start_exp
                        and job.dispatched < len(job.sequence)
                        and wall >= job.start_exp
                    )
                ):
                    self._retire(job, "cancelled")
        self.drain_cleanup()

    def turn_current(self, key, lease, guest):
        """Broker-side lookup for D. Match the exact authorized turn or test."""
        require(self._fence is not None)
        with self._fence.lock(), self._transaction():
            job = self._load(key.job_id)
            require(
                job.principal == key.principal
                and job.plan
                and self.queue_state(job.principal, job.job_id) == "running"
            )
            self._active(job, lease=guest)
            if lease is None:
                return job.plan.role == "build" and guest is None
            return (
                lease.principal == key.principal
                and lease.job_id == key.job_id
                and key.turn == lease.turn == job.dispatched == len(job.sequence)
                and lease.project_id == job.project_id
                and lease.slot == job.plan.slot
                and lease.policy_digest == job.plan.policy_digest
                and lease.operation == job.plan.operation
                and lease.digest == job.plan.payload_digest
                and guest in (None, key.attempt_id)
                and self._tick() < lease.deadline <= job.deadline_tick
            )

    def effect(self, principal, job_id, commit):
        """Serialize a short final selection/delivery with job and directory revocation."""
        require(self._fence is not None)
        with self._fence.lock(), self._transaction():
            job = self._load(job_id)
            require(job.principal == principal)
            self._active(job)
            return commit()

    def emergency_revoke(self, subject: str | None) -> None:
        """Containment hook. Revoke jobs and sessions for one principal, or for everyone.

        One call covers both grants and sessions, so the same hook may serve both. While
        its denial stands, nothing new can start and a repeated call changes nothing.
        """
        require(subject is None or subject in PRINCIPALS)
        with self._lock:
            try:
                if subject is None:
                    query = "SELECT 1 FROM global_denial WHERE reason='kill'"
                    standing = self._db.execute(query).fetchone()
                else:
                    query = "SELECT 1 FROM controls WHERE p=? AND denial='disabled'"
                    standing = self._db.execute(query, (subject,)).fetchone()
            except sqlite3.Error:
                raise Denied(503) from None
            if standing is None:
                self.revoke("kill" if subject is None else "disabled", subject)

    def apply_stops(
        self, generations: Mapping[str, str], principal: str | None = None
    ) -> tuple[tuple[str, ...], int | None]:
        """Revoke once for each stop generation this database has not seen yet.

        Keys are "all" and the principals. The revocation commits together with the record
        of its generation, so a restart neither skips nor repeats one. Any difference is
        new, even a generation that disappeared. The root-owned marker is the standing
        denial, so none is stored here. Returns the scopes that were just revoked, and the
        resulting epoch of the principal. The caller compares it after the commit, so that a
        denial never undoes the revocation.
        """
        scopes = ("all", *PRINCIPALS)
        require(generations.keys() <= set(scopes), 503)
        with self._lock:
            require(self._available, 503)
            with self._transaction():
                # Compared under the write lock, so another broker cannot apply it as well.
                applied = dict(self._db.execute("SELECT scope,generation FROM applied_stops"))
                new = tuple(s for s in scopes if generations.get(s, "") != applied.get(s, ""))
                if new:
                    everyone = "all" in new
                    self._revoke(
                        "kill" if everyone else "disabled", PRINCIPALS if everyone else new
                    )
                    self._db.executemany(
                        "INSERT OR REPLACE INTO applied_stops VALUES (?,?)",
                        [(s, generations.get(s, "")) for s in new],
                    )
                row = self._db.execute(
                    "SELECT epoch FROM controls WHERE p=?", (principal,)
                ).fetchone()
        self.drain_cleanup()
        return new, row[0] if row else None

    def clear_denial(self, principal: str, *, owner: bool = False) -> None:
        require(owner is True and principal in PRINCIPALS)
        with self._transaction():
            self._db.execute(
                "UPDATE controls SET denial='' WHERE p=? AND denial='disabled'", (principal,)
            )

    def clear_kill(self, *, owner: bool = False) -> None:
        require(owner is True)
        with self._transaction():
            self._db.execute("DELETE FROM global_denial WHERE reason='kill'")

    def _scope(
        self, user: Identity, tools: tuple[str, ...], *, continuation: bool = False
    ) -> tuple[str, ...]:
        require(self.clearance(user.principal, continuation=continuation) == user.epoch)
        return derive_scope(self._enabled, self._policy[user.principal], user.tools, tools)

    def authenticate(self, external: str) -> Identity:
        """Verify an external token for one request without opening a broker session."""
        with self._lock:
            user = self._verify_external(external)
            require(self.clearance(user.principal) == user.epoch)
            return user

    def login(self, external: str, tools: tuple[str, ...]) -> str:
        require(isinstance(tools, (tuple, list)))
        with self._lock:
            user = self._verify_external(external)
            self._sessions = {k: v for k, v in self._sessions.items() if v[0].exp > self._clock()}
            token = self._caps.issue(
                user.principal,
                self._caps.resource,
                self._scope(user, tools),
                user.epoch,
                user.exp,
                external_sid=user.sid,
                client_id=user.client_id,
            )
            claims = self._caps.verify(token)
            self._sessions[claims["sid"]] = (user, external, claims)
            return token

    def _session_identity(self, c: Claims) -> Identity:
        require(c["aud"] == self._caps.resource)
        session = self._sessions.get(c["sid"])
        if session is None:
            raise Denied()
        user, external, issued = session
        require(c == issued and self._verify_external(external) == user)
        return user

    def _authorize(self, user: Identity, operation: str) -> None:
        self._scope(user, (operation,), continuation=operation == "start_task")

    def _interactive(self, c: Claims, operation: str) -> Identity:
        user = self._session_identity(c)
        require(operation in c["scope"])
        self._authorize(user, operation)
        return user

    def _save(self, job: JobGrant) -> None:
        self._db.execute(
            "INSERT INTO jobs VALUES (?,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data",
            (job.job_id, json.dumps(asdict(job))),
        )

    def _load(self, job_id: str) -> JobGrant:
        require(isinstance(job_id, str) and bool(job_id.strip()))
        row = self._db.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise Denied()
        return JobGrant.decode(row[0])

    def submit(
        self,
        interactive: str,
        project_id: str,
        thread_id: str,
        sequence: tuple[str, ...] = (),
        *,
        cloud: bool = False,
        work: WorkRequest | None = None,
        arguments: dict | None = None,
        payload: dict | None = None,
        deadline: int | None = None,
        parent_id: str | None = None,
        read_repo: bool = False,
    ) -> str:
        """Broker-owned plan after project and thread resolution. Only the ID leaves the broker."""
        with self._commit_guard(), self._transaction():
            c = self._caps.verify(interactive)
            if self.registry is not None:
                require(
                    not sequence
                    and cloud is False
                    and type(work) is WorkRequest
                    and type(payload) is dict
                    and type(arguments) is dict
                )
                return self._enqueue(
                    c,
                    project_id,
                    thread_id,
                    work,
                    arguments,
                    payload,
                    deadline,
                    parent_id,
                    read_repo,
                )
            require(
                work is arguments is payload is deadline is parent_id is None and read_repo is False
            )
            user = self._interactive(c, "start_task")
            require(
                all(isinstance(v, str) and v.strip() for v in (project_id, thread_id))
                and isinstance(sequence, (tuple, list))
                and type(cloud) is bool
                and 0 < len(sequence) <= 40
            )
            allowed = self._operations[user.principal]
            derive_scope(allowed, allowed, allowed, sequence)
            require(not any(op.startswith(("model_", "repo_")) for op in sequence))
            job = JobGrant(
                secrets.token_hex(16),
                user.principal,
                user.issuer,
                user.subject,
                c["sid"],
                secrets.token_urlsafe(32),
                user.epoch,
                project_id,
                thread_id,
                list(sequence),
                cloud,
                int(self._clock()) + 86400,
            )
            self._save(job)
            return job.job_id

    def _commit_guard(self):
        return self._fence.lock() if self._fence else nullcontext()

    def _generation(self, principal):
        return digest_of(
            dict(
                self._db.execute(
                    "SELECT scope,generation FROM applied_stops WHERE scope IN ('all',?)",
                    (principal,),
                )
            )
        )

    def _current(self, job):
        """Re-evaluate mutable restrictions even when the file digest is unchanged."""
        require(self.registry is not None and callable(self._rules))
        policy = self._rules()
        p, plan = job.principal, job.plan
        require(
            plan
            and policy.enabled
            and policy.local["enabled"]
            and policy.digest == plan.policy_digest == self.registry.binding(p).policy_digest
            and plan.generation == self._generation(p)
            and binding_digest(self.registry, p, job.project_id) == plan.binding_digest
            and plan.effective_cloud is job.cloud
            and plan.feature in policy.bindings[p]["features"]
        )
        if plan.slot is None:
            key = policy.routes[plan.feature]["model"]
            require(job.cloud and key in policy.verified)
            if plan.role in ("plan", "advise"):
                require(
                    ("plan" if plan.role == "plan" else "advisory_review")
                    in policy.bindings[p]["features"]
                )
        return policy

    def _enqueue(
        self, c, project, thread, work, arguments, payload, deadline, parent_id, read_repo
    ):
        require(
            work.tool in ("ask", "start_task")
            and _valid(thread, ID)
            and type(deadline) is int
            and self._clock() < deadline <= self._clock() + 86400
        )
        validate_arguments(work.tool, arguments)
        require(arguments.get("thread_id", thread) == thread)
        user = self._interactive(c, work.tool)
        p = user.principal
        require(self.clearance(p, continuation=True) == user.epoch)
        parent = None
        if parent_id is not None:
            parent = self._load(parent_id)
            require(
                parent.plan
                and (parent.principal, parent.project_id, parent.thread_id) == (p, project, thread)
            )
            self._active(parent)
            deadline = min(deadline, parent.deadline)
        policy = self._rules()
        plan = freeze(
            policy,
            self.registry,
            p,
            project,
            work.tool,
            arguments,
            work,
            payload,
            self._generation(p),
            parent,
            read_repo,
        )
        sequence = (["repo_read"] if read_repo else []) + [plan.operation]
        require(set(sequence) <= self._operations[p])
        fingerprint = digest_of(
            dict(
                plan=asdict(plan),
                project=project,
                thread=thread,
                arguments=arguments,
                sequence=sequence,
            )
        )
        previous = self._jobs.previous(p, plan, fingerprint)
        if previous:
            self._active(self._load(previous))
            return previous
        job = JobGrant(
            secrets.token_hex(16),
            p,
            user.issuer,
            user.subject,
            c["sid"],
            secrets.token_urlsafe(32),
            user.epoch,
            project,
            thread,
            sequence,
            plan.effective_cloud,
            deadline,
            plan=plan,
            session_digest=digest_of({"sid": user.sid}),
            last_seen=self._clock(),
            last_tick=self._tick(),
            deadline_tick=self._tick() + (deadline - self._clock()),
        )
        if self._fence:
            job.window_digest = self._fence.window_digest()
            self._fence.check(job)
        self._jobs.enqueue(
            p, job.job_id, plan, fingerprint, policy, self._clock(), self._tick(), deadline
        )
        self._save(job)
        return job.job_id

    def next_queued(self, principal):
        """Read a FIFO head for scheduling. Dispatch claims it under the write lock."""
        with self._transaction():
            self.clearance(principal, continuation=True)
            self._jobs.expire(self._clock(), self._tick())
            job_id = self._jobs.pending(principal)
            if job_id:
                self._active(self._load(job_id))
            return job_id

    def queue_state(self, principal, job_id):
        """Trusted scheduler lookup. No user-facing metadata or automatic resumption."""
        with self._lock:
            if not self._db.in_transaction:
                with self._transaction():
                    return self.queue_state(principal, job_id)
            self._jobs.expire(self._clock(), self._tick())
            return self._jobs.state(principal, job_id)

    def cancel(self, principal, job_id):
        """For the broker after authorizing cancellation or receiving a stop."""
        with self._transaction():
            job = self._load(job_id)
            require(job.plan and job.principal == principal)
            pending = [job]
            children = {}
            for (data,) in self._db.execute("SELECT data FROM jobs"):
                child = JobGrant.decode(data)
                if child.principal == principal and child.plan and child.plan.parent:
                    children.setdefault(child.plan.parent, []).append(child)
            while pending:
                current = pending.pop()
                self._retire(current, "cancelled")
                pending.extend(children.pop(current.job_id, ()))
        self.drain_cleanup()

    def _expected(self, job, operation):
        if operation == "repo_read":
            return digest_of({"commit_sha": self.registry.binding(job.principal).pinned_commit})
        require(operation == job.plan.operation)
        return job.plan.payload_digest

    def issue_dispatch(self, principal, job_id, operation, arguments):
        """Broker only. Later staging IDs are resolved by trusted adapters, never the worker."""
        with self._transaction():
            job = self._load(job_id)
            self._active(job)
            require(
                job.principal == principal
                and job.plan
                and operation in _COMMANDS
                and _valid(arguments, _COMMANDS[operation])
            )
            digest = digest_of(arguments)
            key = (principal, job_id, "broker_to_worker")
            if operation in ("start_task", "start_infer"):
                require(
                    operation == ("start_infer" if job.plan.tool == "ask" else "start_task")
                    and digest == job.plan.start_digest
                )
                turn = 1
            elif operation == "stage_manifest":
                prior = self._jobs.claim((principal, job_id, "worker_to_bot", 1))
                require(
                    job.sequence[0] == "repo_read"
                    and prior is not None
                    and prior[1:] == ("ok", digest)
                )
                turn = 2
            else:
                prior = self._jobs.claim((*key, 1))
                require(
                    prior is not None
                    and prior[1] == "ok"
                    and job.plan.role == "build"
                    and arguments["base_digest"] == job.plan.base_digest
                )
                turn = 3 if job.sequence[0] == "repo_read" else 2
            require(self._jobs.claim((*key, turn)) is None)
            if job.command_turn == turn:
                require(job.command_digest == digest and self._clock() >= job.command_exp)
            else:
                require(turn == job.command_turn + 1)
            token = self._caps.issue(
                principal,
                "kids-dispatch-" + principal,
                (operation,),
                job.epoch,
                job.deadline,
                sid=job.sid,
                job_id=job_id,
                project_id=job.project_id,
                thread_id=job.thread_id,
                turn=turn,
                payload_digest=digest,
            )
            claims = self._caps.verify(token)
            job.command, job.command_exp = claims["jti"], claims["exp"]
            job.command_turn, job.command_digest = turn, digest
            if turn == 1:
                job.start_exp = job.command_exp
            self._save(job)
            return token

    def _frame(self, admission):
        """Resolve every authority-bearing value from the broker, including on replay."""
        r = admission.request
        validate_request(r, admission.direction)
        require(r["v"] == 2)
        job = self._load(r["job_id"])
        self._active(job)
        p = job.principal
        require(
            job.plan
            and r["principal"] == p
            and r["project_id"] == job.project_id
            and admission.lane == self.registry.binding(p)
            and admission.repo == self.registry.project(p, job.project_id)[0]
        )
        broker = admission.direction == "broker_to_worker"
        if broker:
            require(digest_of({"key": r["idempotency_key"]}) == job.plan.request_key)
        require(admission.plan is None or admission.plan == job.plan)
        c = self._caps.verify(r["capability"])
        require(
            c["aud"] == ("kids-dispatch-" if broker else "kids-bot-") + p
            and (c["sub"], c["epoch"], c["job_id"], c["sid"], c["project_id"], c["thread_id"])
            == (p, job.epoch, job.job_id, job.sid, job.project_id, job.thread_id)
            and c["turn"] == r["turn"]
            and c["scope"] == [r["operation"]]
            and c["payload_digest"]
            == admission.digest
            == digest_of(r["arguments" if broker else "payload"])
        )
        key = p, job.job_id, admission.direction, r["turn"]
        fingerprint = digest_of(
            {k: v for k, v in r.items() if k != "capability"} | {"jti": c["jti"]}
        )
        return job, key, fingerprint

    def route_frame(self, admission, size):
        """Only trusted job metadata can select the destination exposed to hooks."""
        with self._transaction():
            job, _, _ = self._frame(admission)
            require(size <= self._rules().limits["frame_bytes"])
            return job.plan

    def check_frame(self, admission):
        with self._commit_guard(), self._transaction():
            job, key, fingerprint = self._frame(admission)
            claim = self._jobs.claim(key)
            if claim:
                require(claim[0] == fingerprint and claim[1] == "ok")
                return self._replies.get(key, claim[2])
            return None

    def _spend(self, admission, reserve):
        job, key, fingerprint = self._frame(admission)
        require(self._jobs.claim(key) is None)
        r = admission.request
        c = self._caps.verify(r["capability"])
        if admission.direction == "broker_to_worker":
            require(
                job.command == c["jti"]
                and job.command_turn == r["turn"]
                and job.command_digest == admission.digest
            )
            if r["turn"] == 1:
                self._jobs.start(job.principal, job.job_id, self._rules())
            else:
                require(self.queue_state(job.principal, job.job_id) == "running")
        else:
            self._validate_job(c, job.job_id, bot=True)
            job.pending, job.pending_exp = "", 0
            job.dispatched += 1
            self._save(job)
        self._jobs.spend(key, fingerprint)
        if r["operation"] == job.plan.operation:
            # Slice C writes a reservation through this same transaction.
            # A refusal or exception rolls back the claim and pending step too.
            require(callable(reserve) and reserve(self._db, key, job.plan) is True)
        self._active(job)
        self._caps.verify(r["capability"])

    def commit_frame(self, admission, response):
        validate_response(response, admission.request)
        with self._commit_guard(), self._transaction():
            job, key, fingerprint = self._frame(admission)
            policy = self._rules()
            require(len(encode_frame(response)) - 4 <= policy.limits["frame_bytes"])
            result = response["result"]
            op = admission.request["operation"]
            if response["status"] == "ok":
                if op in ("start_infer", "start_task"):
                    # A worker may forward only the result the proxy actually committed.
                    prior = self._jobs.claim(
                        (job.principal, job.job_id, "worker_to_bot", len(job.sequence))
                    )
                    require(
                        prior is not None and prior[1] == "ok" and prior[2] == digest_of(result)
                    )
                    if job.plan.role != "build":
                        self._jobs.close_job(job.principal, job.job_id, "done")
                elif op == "apply_patch":
                    self._jobs.close_job(job.principal, job.job_id, "done")
                elif op == job.plan.operation:
                    if job.plan.slot is not None:
                        profile = policy.limits["profiles"][job.plan.slot]
                        require(result["tokens"] <= profile["output_tokens"])
                    if op == "model_patch":
                        edits = result["replacements"]
                        limits = policy.limits["edit"]
                        require(
                            len(edits) <= limits["files"]
                            and sum(len(e["text"].encode()) for e in edits)
                            <= limits["replacement_bytes"]
                        )
            elif op in ("start_infer", "start_task", "apply_patch"):
                # Nested steps (including stage_manifest) still have an outstanding start.
                self._jobs.close_job(job.principal, job.job_id, "failed")
            self._jobs.complete(key, fingerprint, response["status"], digest_of(result))
            if response["status"] == "ok":
                self._replies.put(key, response)

    def read_result(self, interactive: str, job_id: str) -> str:
        with self._transaction():
            user = self._interactive(self._caps.verify(interactive), "task_result")
            job = self._load(job_id)
            require(
                (user.issuer, user.subject, user.principal)
                == (job.issuer, job.subject, job.principal)
            )
            if job.result is None:
                raise Denied()
            return job.result

    def _active(self, job: JobGrant, *, lease=None) -> None:
        require(
            self.clearance(job.principal, continuation=True)
            == job.epoch
            == self._verifier.current_epoch(job.issuer, job.subject, job.principal)
            and not job.revoked
            and job.result is None
        )
        require(
            self._clock() < job.deadline
            and (job.started is None or self._clock() < job.started + 1800)
        )
        require(
            (job.plan.tool if job.plan else "start_task")
            in self._enabled & self._policy[job.principal]
            and set(job.sequence) <= self._operations[job.principal]
        )

        require((job.plan is not None) == (self.registry is not None))
        if job.plan:
            wall, tick = self._clock(), self._tick()
            require(
                job.last_seen <= wall < job.deadline and job.last_tick <= tick < job.deadline_tick
            )
            job.last_seen, job.last_tick = wall, tick
            if job.start_exp and job.dispatched < len(job.sequence):
                require(wall < job.start_exp)
            self._save(job)
            self._current(job)
            if self._fence:
                self._fence.check(job, lease=lease)
            require(self.queue_state(job.principal, job.job_id) in ("queued", "running", "done"))

    def _mint(self, job: JobGrant, *, bot: bool = False) -> str:
        require(job.started is not None)
        deadline = min(job.deadline, (job.started or 0) + 1800)
        extra: Claims = {}
        if bot:
            extra = dict(turn=job.dispatched + 1, payload_digest=job.digest)
        token = self._caps.issue(
            job.principal,
            ("kids-bot-" if bot else "kids-") + job.principal,
            (job.sequence[job.dispatched],) if bot else tuple(sorted(set(job.sequence))),
            job.epoch,
            deadline,
            sid=job.sid,
            job_id=job.job_id,
            project_id=job.project_id,
            thread_id=job.thread_id,
            **extra,
        )
        claims = self._caps.verify(token)
        if bot:
            job.pending, job.pending_exp = claims["jti"], claims["exp"]
        else:
            job.worker = claims["jti"]
        self._save(job)
        return token

    def start_worker(self, job_id: str, *, caller_uid: int, dispatch: str | None = None) -> str:
        with self._transaction():
            job = self._load(job_id)
            self._active(job)
            require(
                not job.worker
                and type(caller_uid) is int
                and caller_uid == self._uids[job.principal]
            )
            if job.plan:
                require(type(dispatch) is str)
                c = self._caps.verify(dispatch)
                require(
                    c["aud"] == "kids-dispatch-" + job.principal
                    and c["sub"] == job.principal
                    and c["jti"] == job.command
                    and c["job_id"] == job_id
                    and c["turn"] == 1
                    and c["payload_digest"] == job.plan.start_digest
                    and c["sid"] == job.sid
                    and c["epoch"] == job.epoch
                    and c["project_id"] == job.project_id
                    and c["thread_id"] == job.thread_id
                    and c["scope"] == ["start_infer" if job.plan.tool == "ask" else "start_task"]
                )
                claim = self._jobs.claim((job.principal, job_id, "broker_to_worker", 1))
                require(
                    claim is not None and claim[1] == "spent" and job.command_exp > self._clock()
                )
            job.started = int(self._clock())
            if job.plan:
                job.deadline_tick = min(job.deadline_tick, self._tick() + 1800)
            return self._mint(job)

    def _validate_job(
        self, c: Claims, job_id: str, *, bot: bool, uid: int | None = None
    ) -> JobGrant:
        job = self._load(job_id)
        self._active(job)
        require(
            c["aud"] == ("kids-bot-" if bot else "kids-") + job.principal
            and c["sub"] == job.principal
        )
        require(
            (c["job_id"], c["sid"], c["epoch"], c["project_id"], c["thread_id"])
            == (job_id, job.sid, job.epoch, job.project_id, job.thread_id)
        )
        if bot:
            if c["jti"] != job.pending:
                raise Denied(403, "replay")
            require(
                c["turn"] == job.dispatched + 1
                and c["payload_digest"] == job.digest
                and c["scope"] == [job.sequence[job.dispatched]]
            )
        else:
            require(
                type(uid) is int
                and uid == self._uids[job.principal]
                and c["jti"] == job.worker
                and c["scope"] == sorted(set(job.sequence))
            )
        return job

    def check(
        self,
        capability_token: str,
        operation: str,
        request_digest: str,
        *,
        caller_uid: int | None = None,
        **bindings: str | int,
    ) -> Claims:
        with self._transaction():
            c = self._caps.verify(capability_token)
            require(
                isinstance(request_digest, str)
                and re.fullmatch("[0-9a-f]{64}", request_digest) is not None
            )
            require(
                operation in c["scope"]
                and all(type(v) in (str, int) and k in c and c[k] == v for k, v in bindings.items())
            )
            if c["aud"] == self._caps.resource:
                self._interactive(c, operation)
            else:
                bot = "turn" in c
                job = self._validate_job(c, c["job_id"], bot=bot, uid=caller_uid)
                if job.plan and not bot:
                    require(
                        job.dispatched < len(job.sequence)
                        and job.sequence[job.dispatched] == operation
                        and request_digest == self._expected(job, operation)
                    )
                require(not bot or request_digest == c["payload_digest"])
            return c

    def issue_step(
        self,
        worker_capability: str,
        job_id: str,
        turn: int,
        operation: str,
        payload_digest: str,
        *,
        caller_uid: int,
    ) -> str:
        with self._transaction():
            job = self._validate_job(
                self._caps.verify(worker_capability), job_id, bot=False, uid=caller_uid
            )
            # An expired capability can no longer be redeemed, so its step never dispatched.
            # Minting replaces the stored jti, and the old one stays denied as a replay.
            require(
                (not job.pending or 0 < job.pending_exp <= self._clock())
                and type(turn) is int
                and turn == job.dispatched + 1
                and turn <= len(job.sequence)
                and operation == job.sequence[turn - 1]
            )
            require(isinstance(payload_digest, str))
            if job.plan:
                require(
                    self.queue_state(job.principal, job_id) == "running"
                    and payload_digest == self._expected(job, operation)
                )
                if turn > 1:
                    prior = self._jobs.claim((job.principal, job_id, "worker_to_bot", turn - 1))
                    require(prior is not None and prior[1] == "ok")
                    if job.sequence[turn - 2] == "repo_read":
                        stage = self._jobs.claim((job.principal, job_id, "broker_to_worker", 2))
                        require(stage is not None and stage[1] == "ok")
            job.digest = payload_digest
            return self._mint(job, bot=True)

    def renew(self, worker_capability: str, job_id: str, *, caller_uid: int) -> str:
        with self._transaction():
            job = self._validate_job(
                self._caps.verify(worker_capability), job_id, bot=False, uid=caller_uid
            )
            return self._mint(job)

    def redeem(
        self,
        bot_capability: str,
        payload_digest: str,
        *,
        frame: Admission | None = None,
        reserve: Callable | None = None,
    ) -> None:
        with self._commit_guard(), self._transaction():
            c = self._caps.verify(bot_capability)
            require("turn" in c and c["payload_digest"] == payload_digest)
            if frame is not None:
                require(
                    bot_capability == frame.request["capability"] and frame.digest == payload_digest
                )
                self._spend(frame, reserve)
                return
            job = self._validate_job(c, c["job_id"], bot=True)
            require(job.plan is None)
            job.pending, job.pending_exp = "", 0
            job.dispatched += 1
            self._save(job)

    def finish(self, worker_capability: str, job_id: str, result: str, *, caller_uid: int) -> None:
        with self._transaction():
            job = self._validate_job(
                self._caps.verify(worker_capability), job_id, bot=False, uid=caller_uid
            )
            require(
                job.plan is None and job.dispatched == len(job.sequence) and isinstance(result, str)
            )
            job.result = result
            self._save(job)


class AuthenticatedDispatcher:
    def __init__(self, dispatcher: Dispatcher, service: AuthorizationService) -> None:
        self._dispatcher = dispatcher
        self._service = service

    def dispatch(
        self,
        raw: bytes | str,
        *,
        external: str | None = None,
        interactive: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        require((external is None) != (interactive is None), 401)
        service = self._service
        with service._lock:
            scope = None
            if external is not None:
                user = service._verify_external(external)
                if session_id is not None:
                    require(isinstance(session_id, str))
                    session = service._sessions.get(session_id)
                    if session is None:
                        raise Denied()
                    bound = session[0]
                    require(
                        (bound.issuer, bound.subject, bound.sid, bound.client_id, bound.epoch)
                        == (user.issuer, user.subject, user.sid, user.client_id, user.epoch)
                        and bound.exp > service._clock()
                    )
                    scope = session[2]["scope"]
            else:
                c = service._caps.verify(interactive or "")
                require(c["sid"] == session_id)
                user = service._session_identity(c)
                scope = c["scope"]
            try:
                data = parse(raw)
                tool = validate_envelope(data)
                validate_arguments(tool, data["arguments"])
            except Rejected:
                raise Denied(400) from None
            require(scope is None or tool in scope)
            service._authorize(user, tool)
            return self._dispatcher.dispatch(raw, principal=user.principal)

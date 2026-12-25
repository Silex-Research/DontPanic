"""Single broker, serialized authorization decisions and durable job transitions."""

import json
import re
import secrets
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from threading import RLock
from typing import Any

from .capability_tokens import Capabilities, derive_scope
from .contracts import PRINCIPALS, Rejected, parse, validate_arguments, validate_envelope
from .dispatcher import Dispatcher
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
    ) -> None:
        require(
            set(worker_uids) == set(PRINCIPALS)
            and len(set(worker_uids.values())) == 2
            and all(type(v) is int and v > 0 for v in worker_uids.values())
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
            self._migrate_pending()
        self._available = True

    def _migrate_pending(self) -> None:
        """Bound the pending steps that were saved before their expiry was recorded.

        Such a capability was minted before now, so it has certainly expired one maximum
        lifetime from now. The bound is stored once, and later restarts never move it.
        Until then the step stays reserved, and the capability can still be redeemed once.
        """
        for (data,) in self._db.execute("SELECT data FROM jobs").fetchall():
            job = JobGrant(**json.loads(data))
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
            job = JobGrant(**json.loads(data))
            if job.principal in affected and job.result is None:
                job.revoked = True
                self._save(job)
        self._sessions = {k: v for k, v in self._sessions.items() if v[0].principal not in affected}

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
        return JobGrant(**json.loads(row[0]))

    def submit(
        self,
        interactive: str,
        project_id: str,
        thread_id: str,
        sequence: tuple[str, ...],
        *,
        cloud: bool = False,
    ) -> str:
        """Broker-owned plan after project and thread resolution. Only the ID leaves the broker."""
        with self._transaction():
            c = self._caps.verify(interactive)
            user = self._interactive(c, "start_task")
            require(
                all(isinstance(v, str) and v.strip() for v in (project_id, thread_id))
                and isinstance(sequence, (tuple, list))
                and type(cloud) is bool
                and 0 < len(sequence) <= 40
            )
            allowed = self._operations[user.principal]
            derive_scope(allowed, allowed, allowed, sequence)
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

    def _active(self, job: JobGrant) -> None:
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
            "start_task" in self._enabled & self._policy[job.principal]
            and set(job.sequence) <= self._operations[job.principal]
        )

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

    def start_worker(self, job_id: str, *, caller_uid: int) -> str:
        with self._transaction():
            job = self._load(job_id)
            self._active(job)
            require(
                not job.worker
                and type(caller_uid) is int
                and caller_uid == self._uids[job.principal]
            )
            job.started = int(self._clock())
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
                self._validate_job(c, c["job_id"], bot=bot, uid=caller_uid)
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
            job.digest = payload_digest
            return self._mint(job, bot=True)

    def renew(self, worker_capability: str, job_id: str, *, caller_uid: int) -> str:
        with self._transaction():
            job = self._validate_job(
                self._caps.verify(worker_capability), job_id, bot=False, uid=caller_uid
            )
            return self._mint(job)

    def redeem(self, bot_capability: str, payload_digest: str) -> None:
        with self._transaction():
            c = self._caps.verify(bot_capability)
            require("turn" in c and c["payload_digest"] == payload_digest)
            job = self._validate_job(c, c["job_id"], bot=True)
            job.pending, job.pending_exp = "", 0
            job.dispatched += 1
            self._save(job)

    def finish(self, worker_capability: str, job_id: str, result: str, *, caller_uid: int) -> None:
        with self._transaction():
            job = self._validate_job(
                self._caps.verify(worker_capability), job_id, bot=False, uid=caller_uid
            )
            require(job.dispatched == len(job.sequence) and isinstance(result, str))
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

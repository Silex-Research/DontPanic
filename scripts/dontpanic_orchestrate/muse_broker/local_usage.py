"""Durable host accounting. Only the broker opens this private database.

One BEGIN IMMEDIATE covers WO-6, the priority fence, both principals' queue
slots and the local meter. Local transactions never write a subscription row.
All times outside WO-6 are integer milliseconds. Wall time ages settled charges,
monotonic time measures use. An open reservation never ages out.
"""

import json
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock

from .contracts import ID, PRINCIPALS, _valid
from .model_policy import ModelPolicy
from .oauth_boundary import require
from .usage_enforcement import WEEK, CloudAttempt, Ledger, _Entry

MINUTE = 60_000
DAY = WEEK * 1000 // 7


@dataclass(frozen=True)
class Attempt:
    principal: str
    job_id: str
    turn: int
    attempt_id: str

    def __post_init__(self):
        require(
            self.principal in PRINCIPALS
            and _valid(self.job_id, ID)
            and _valid(self.attempt_id, ID)
            and type(self.turn) is int
            and 0 < self.turn < 2**63
        )

    @property
    def key(self):
        return self.principal, self.job_id, self.turn, self.attempt_id


@dataclass(frozen=True)
class Allowance:
    local_gpu_minutes_used: int
    daily_remaining_ms: int
    weekly_remaining_ms: int
    daily_reset_ms: int | None
    weekly_reset_ms: int | None
    version: int = 1


_SCHEMA = """
CREATE TABLE subscription (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL);
CREATE TABLE host (
    id INTEGER PRIMARY KEY CHECK(id=1), wall INTEGER NOT NULL DEFAULT 0,
    last TEXT, quarantine INTEGER NOT NULL DEFAULT 0,
    recovering INTEGER NOT NULL DEFAULT 0, samples INTEGER DEFAULT 0, healthy_at INTEGER,
    generation INTEGER DEFAULT -1, heartbeat INTEGER, busy INTEGER DEFAULT 1, demand INTEGER, active INTEGER, stopped INTEGER
);
INSERT INTO host(id) VALUES(1);
CREATE TABLE turns (
    seq INTEGER PRIMARY KEY, principal TEXT NOT NULL, job TEXT NOT NULL,
    turn INTEGER NOT NULL, attempt TEXT NOT NULL, slot TEXT NOT NULL, policy TEXT NOT NULL,
    queued INTEGER NOT NULL, expires INTEGER NOT NULL, bound INTEGER NOT NULL,
    phase TEXT NOT NULL DEFAULT 'queued', reason TEXT, stop_by INTEGER,
    reserved INTEGER, owner TEXT, started INTEGER, deadline INTEGER, stage_end INTEGER,
    actual INTEGER, settled INTEGER,
    UNIQUE(principal,job,turn,attempt),
    CHECK(phase IN ('queued','reserved','boot','connect','active','revoked','done')),
    CHECK(actual IS NULL OR actual >= 0)
);
CREATE UNIQUE INDEX one_job ON turns(principal,job) WHERE phase != 'done';
CREATE UNIQUE INDEX one_running ON turns(principal) WHERE phase NOT IN ('queued','done');
CREATE UNIQUE INDEX one_local ON turns((1)) WHERE slot != 'cloud' AND phase NOT IN ('queued','done');
CREATE INDEX charges ON turns(principal,settled);
"""


def _serialize(state: Ledger) -> str:
    # Preserve insertion order, including partial turns at identical wall times.
    return json.dumps(
        dict(
            timestamp=state.timestamp,
            preempt=state.preempt,
            feed_preempt=state.feed_preempt,
            cloud_exhausted=sorted(state.cloud_exhausted),
            entries={key: asdict(entry) for key, entry in state.entries.items()},
        ),
        allow_nan=False,
    )


def _deserialize(data: str) -> Ledger:
    raw = json.loads(data)
    entries = raw.pop("entries")
    raw["cloud_exhausted"] = frozenset(raw["cloud_exhausted"])
    for key, item in entries.items():
        if item["attempt"] is not None:
            item["attempt"] = CloudAttempt(**item["attempt"])
        entries[key] = _Entry(**item)
    state = Ledger(entries=entries, **raw)
    state.validate()
    return state


class LocalUsage:
    """Open an existing broker-owned store. Creation is a separate provisioning step.

    The installer pins the parent directory. Never replace a lost store with
    an empty one on restart. Methods using db run inside transaction().
    """

    def __init__(self, path: Path, *, create: bool = False):
        parent = path.parent.lstat()
        require(
            path.is_absolute()
            and path.parent.resolve() == path.parent
            and stat.S_ISDIR(parent.st_mode)
            and parent.st_uid == os.geteuid()
            and not parent.st_mode & 0o077
        )
        if create:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        info = path.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077
            and info.st_nlink == 1
        )
        self._lock = Lock()
        self.db = sqlite3.connect(
            path.as_uri() + "?mode=rw",
            uri=True,
            isolation_level=None,
            check_same_thread=False,
            timeout=1,
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous=FULL")
        if create:
            self.db.executescript("BEGIN IMMEDIATE;" + _SCHEMA)
            self.db.execute("INSERT INTO subscription VALUES (1,?)", (_serialize(Ledger()),))
            self.db.commit()

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self) -> Iterator[Ledger]:
        with self._lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            state = _deserialize(
                self.db.execute("SELECT data FROM subscription WHERE id=1").fetchone()[0]
            )
            original = state.copy()
            yield state
            if state != original:
                state.validate()
                self.db.execute("UPDATE subscription SET data=? WHERE id=1", (_serialize(state),))

    def host(self):
        row = self.db.execute("SELECT * FROM host WHERE id=1").fetchone()
        require(row is not None)
        return row

    def lookup(self, key: Attempt):
        return self.db.execute(
            "SELECT * FROM turns WHERE principal=? AND job=? AND turn=? AND attempt=?", key.key
        ).fetchone()

    def allowance(self, policy: ModelPolicy, principal: str, now: int) -> Allowance:
        require(principal in PRINCIPALS and now >= self.host()["wall"])
        limits = policy.limits["usage"]

        def window(duration):
            used, first = self.db.execute(
                "SELECT coalesce(sum(coalesce(actual,reserved)),0),min(settled) "
                "FROM turns WHERE principal=? AND reserved IS NOT NULL "
                "AND (settled IS NULL OR settled>?) AND coalesce(actual,reserved)>0",
                (principal, now - duration),
            ).fetchone()
            return used, None if first is None else first + duration

        daily, day_reset = window(DAY)
        weekly, week_reset = window(7 * DAY)
        return Allowance(
            (weekly + MINUTE - 1) // MINUTE,
            max(0, limits["local_minutes_per_day"] * MINUTE - daily),
            max(0, limits["local_minutes_per_week"] * MINUTE - weekly),
            day_reset,
            week_reset,
        )

    def settle_local(
        self, row, now: int, ticks: int, *, recovered: bool, reason: str | None
    ) -> int:
        """Only after verified exit. A lost time origin costs the full reservation."""
        actual = row["reserved"]
        if row["started"] is None:
            actual = 0
        elif not recovered and ticks >= row["started"]:
            actual = ticks - row["started"]
        if (
            actual > row["reserved"]
            or (not recovered and ticks > row["deadline"])
            or (row["stop_by"] is not None and ticks > row["stop_by"])
        ):
            self.db.execute("UPDATE host SET quarantine=1")
        self.db.execute(
            "UPDATE turns SET phase='done',actual=?,settled=?,reason=? WHERE seq=?",
            (actual, now, reason, row["seq"]),
        )
        return actual

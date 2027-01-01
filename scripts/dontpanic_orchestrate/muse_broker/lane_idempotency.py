"""Atomic per-principal replay transactions. Use a restart-stable clock."""

import json
import math
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from copy import deepcopy
from hashlib import sha256
from threading import Lock
from typing import NamedTuple, Protocol

from .contracts import PRINCIPALS, Rejected, _invalid_number, _unique
from .idempotency import TTL_SECONDS
from .oauth_boundary import require


class Entry(NamedTuple):
    expires: float
    digest: str
    response: dict


Bucket = dict[tuple[str, str], Entry]


class IdempotencyBackend(Protocol):
    """Serialize all access to a principal's entries through commit."""

    def transaction(self, principal: str) -> AbstractContextManager[Bucket]: ...


class InMemoryIdempotencyBackend:
    def __init__(self, snapshot: str | None = None):
        self._locks = {p: Lock() for p in PRINCIPALS}
        self._entries: dict[str, Bucket] = {p: {} for p in PRINCIPALS}
        if snapshot is not None:
            data = json.loads(snapshot, object_pairs_hook=_unique, parse_constant=_invalid_number)
            require(type(data) is dict and set(data) == set(PRINCIPALS))
            for p, rows in data.items():
                for op, key, expires, digest, response in rows:
                    require(
                        all(type(s) is str and s for s in (op, key, digest))
                        and (op, key) not in self._entries[p]
                        and type(expires) in (int, float)
                        and math.isfinite(expires)
                        and type(response) is dict
                    )
                    self._entries[p][op, key] = Entry(expires, digest, response)

    @contextmanager
    def transaction(self, principal: str) -> Iterator[Bucket]:
        with self._locks[principal]:
            yield self._entries[principal]

    def snapshot(self) -> str:
        """Export trusted restart data, consistent per lane."""
        data = {}
        for p in PRINCIPALS:
            with self.transaction(p) as entries:
                data[p] = [[*key, *entry] for key, entry in entries.items()]
        return json.dumps(data, allow_nan=False)


def payload_digest(payload: dict) -> str:
    raw = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return sha256(raw.encode()).hexdigest()


class LaneIdempotency:
    def __init__(
        self, backend: IdempotencyBackend, clock: Callable[[], float], max_entries: int = 1024
    ):
        require(type(max_entries) is int and max_entries > 0)
        require(callable(clock) and callable(getattr(backend, "transaction", None)))
        self._backend = backend
        self._clock = clock
        self._limit = max_entries

    def _now(self) -> float:
        now = self._clock()
        require(type(now) in (float, int) and math.isfinite(now))
        return now

    def run(
        self,
        principal: str,
        operation: str,
        idempotency_key: str,
        payload: dict,
        execute: Callable[[], dict],
        *,
        guard: Callable[[], None] | None = None,
    ) -> dict:
        key = operation, idempotency_key
        require(principal in PRINCIPALS and all(type(s) is str and s for s in key))
        digest = payload_digest(payload)
        with self._backend.transaction(principal) as entries:
            if guard is not None:
                guard()
            now = self._now()
            for expired in [k for k, v in entries.items() if v.expires <= now]:
                del entries[expired]
            if key in entries:
                entry = entries[key]
                if entry.digest != digest:
                    raise Rejected("idempotency_conflict")
                return deepcopy(entry.response)
            if len(entries) >= self._limit:
                raise Rejected("idempotency_capacity")
            response = execute()
            require(type(response) is dict)
            entries[key] = Entry(self._now() + TTL_SECONDS, digest, deepcopy(response))
            return response


class PrivateReplies:
    """Short-lived replay bodies. Only their digests survive process loss.

    The durable turn claim remains final on eviction. A miss cannot trigger
    execution, even when the caller changes transport or idempotency IDs.
    """

    def __init__(self, clock: Callable[[], float]):
        self._clock = clock
        self._buckets = {p: {} for p in PRINCIPALS}

    def _live(self, principal):
        now = self._clock()
        bucket = self._buckets[principal]
        for key, (created, _) in list(bucket.items()):
            if not created <= now < created + 120:
                del bucket[key]
        return bucket

    def put(self, key, reply):
        bucket = self._live(key[0])
        if len(bucket) >= 32:
            del bucket[next(iter(bucket))]
        bucket[key] = self._clock(), deepcopy(reply)

    def get(self, key, expected):
        hit = self._live(key[0]).get(key)
        require(hit is not None and payload_digest(hit[1]["result"]) == expected)
        return deepcopy(hit[1])

    def discard(self, principal, job_id=None):
        bucket = self._buckets[principal]
        for key in list(bucket):
            if job_id is None or key[1] == job_id:
                del bucket[key]

"""In-memory replay store. Each principal has a separate quota across all tools."""

import json
import time
from collections import OrderedDict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from threading import Lock

from .contracts import PRINCIPALS, Rejected

TTL_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class Entry:
    expires: float
    digest: bytes
    outcome: dict


class IdempotencyStore:
    def __init__(self, max_entries: int = 1024, clock: Callable[[], float] = time.monotonic):
        if type(max_entries) is not int or max_entries < 1:
            raise ValueError("Invalid capacity.")
        self._limit = max_entries
        self._clock = clock
        self._lock = Lock()
        self._entries: dict[str, OrderedDict[tuple[str, str], Entry]] = {
            principal: OrderedDict() for principal in PRINCIPALS
        }

    def run(self, principal: str, tool: str, args: dict, execute: Callable[[], dict]) -> dict:
        """Pin returned outcomes for 24 hours. Exceptions leave the key unused."""
        key = tool, args["idempotency_key"]
        payload = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        digest = sha256(payload.encode()).digest()
        with self._lock:
            entries = self._entries[principal]
            now = self._clock()
            while entries and next(iter(entries.values())).expires <= now:
                entries.popitem(last=False)
            entry = entries.get(key)
            if entry:
                if digest != entry.digest:
                    raise Rejected("idempotency_conflict")
                return deepcopy(entry.outcome)
            if len(entries) >= self._limit:
                raise Rejected("idempotency_capacity")

            outcome = execute()
            entries[key] = Entry(self._clock() + TTL_SECONDS, digest, deepcopy(outcome))
            return outcome

"""Atomic sliding windows and in-flight leases for one edge process."""

from collections import deque
from dataclasses import dataclass, field
from ipaddress import IPv6Address, IPv6Network
from math import ceil
from threading import Lock
from types import TracebackType

from .oauth_boundary import Clock


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    status: int = 200
    retry_after_seconds: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    guidance: dict[str, int | str] = field(default_factory=dict)


class Lease:
    def __init__(self, limiter: "EdgeRateLimiter", decision: RateDecision) -> None:
        self._limiter = limiter
        self.decision = decision
        self._active = decision.allowed

    def release(self) -> None:
        with self._limiter._lock:
            if self._active:
                self._active = False
                self._limiter._active -= 1

    def __enter__(self) -> RateDecision:
        return self.decision

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()


class EdgeRateLimiter:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = Lock()
        self._active = 0
        self._global: deque[float] = deque()
        self._ips: dict[str, deque[float]] = {}
        self._login: dict[str, deque[float]] = {}

    @property
    def tracked_ips(self) -> int:
        with self._lock:
            return len(self._ips)

    def _deny(self, scope: str, limit: int, delay: float) -> Lease:
        retry = max(1, ceil(delay))
        guidance: dict[str, str | int] = dict(
            limit_scope=scope,
            limit=limit,
            window_seconds=1 if scope == "concurrent" else 60,
            retry_after_seconds=retry,
            message=f"Retry after {retry} seconds.",
        )
        return Lease(self, RateDecision(False, 429, retry, {"Retry-After": str(retry)}, guidance))

    def acquire(self, ip: str, *, login: bool = False) -> Lease:
        if ":" in ip:
            address = IPv6Address(ip)
            ip = str(address.ipv4_mapped or IPv6Network((address, 64), strict=False))
        with self._lock:
            now = self._clock()
            # Each IP bucket owns at least one of the 120 global timestamps.
            while self._global and self._global[0] <= now - 60:
                self._global.popleft()
            for buckets in (self._ips, self._login):
                for key, times in list(buckets.items()):
                    while times and times[0] <= now - 60:
                        times.popleft()
                    if not times:
                        del buckets[key]
            if len(self._global) >= 120:
                return self._deny("global", 120, self._global[0] + 60 - now)
            if len(self._ips.get(ip, ())) >= 30:
                return self._deny("ip", 30, self._ips[ip][0] + 60 - now)
            if login and len(self._login.get(ip, ())) >= 5:
                return self._deny("login", 5, self._login[ip][0] + 60 - now)
            if self._active >= 4:
                return self._deny("concurrent", 4, 1)
            self._global.append(now)
            self._ips.setdefault(ip, deque()).append(now)
            if login:
                self._login.setdefault(ip, deque()).append(now)
            self._active += 1
            return Lease(self, RateDecision(True))

"""Offline connector policy. Destinations are reviewed out of band, never fetched here."""

import base64
import hashlib
import ipaddress
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from threading import Lock
from urllib.parse import urlsplit

Clock = Callable[[], float]


class Denied(Exception):
    def __init__(self, status: int = 403, reason: str = "denied") -> None:
        self.status = status
        super().__init__(reason)


def require(condition: bool, status: int = 403) -> None:
    if not condition:
        raise Denied(status)


def encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def decode(value: str) -> bytes:
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value) is not None, 401)
    try:
        data = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except ValueError:
        raise Denied(401) from None
    require(encode(data) == value, 401)
    return data


def _public(address: str) -> None:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        raise Denied() from None
    require(
        ip.is_global
        and not (
            ip.is_multicast
            or ip.is_reserved
            or ip.is_private
            or ip.is_link_local
            or ip.is_loopback
            or ip.is_unspecified
        )
    )
    if isinstance(ip, ipaddress.IPv6Address):
        require(ip.ipv4_mapped is None and ip.sixtofour is None and ip.teredo is None)


def _https(url: str) -> str:
    require(
        isinstance(url, str)
        and url.startswith("https://")
        and re.search(r"[^!-~]|[#*\\]", url) is None
    )
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        require(
            bool(host)
            and parts.username is None
            and "%" not in parts.netloc
            and parts.port != 0
            and not parts.netloc.endswith(":")
        )
    except ValueError:
        raise Denied() from None
    if ":" in host:
        require(re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parts.netloc) is not None)
    else:
        require(
            len(host) <= 253
            and all(
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                for label in host.split(".")
            )
        )
    return host


def _destination(host: str) -> None:
    if ":" in host or re.fullmatch(r"[0-9.]+", host):
        _public(host)
    else:
        require(
            "." in host
            and host.split(".")[-1].isalpha()
            and not host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
        )


@dataclass(frozen=True)
class Endpoints:
    origin: str
    prefix: str = field(default_factory=lambda: secrets.token_urlsafe(32))

    def __post_init__(self) -> None:
        _destination(_https(self.origin))
        require(
            self.origin == "https://" + urlsplit(self.origin).netloc
            and urlsplit(self.origin).port is None
            and len(decode(self.prefix)) == 32
        )

    @property
    def resource(self) -> str:
        return f"{self.origin}/{self.prefix}/mcp"

    @property
    def issuer(self) -> str:
        return f"{self.origin}/{self.prefix}/realms/silex-kids"

    def challenge(self) -> str:
        return f'Bearer resource_metadata="{self.origin}/.well-known/oauth-protected-resource/{self.prefix}/mcp", scope="kids.tools"'

    def metadata(self) -> dict[str, object]:
        return dict(
            resource=self.resource,
            authorization_servers=[self.issuer],
            scopes_supported=["kids.tools"],
            bearer_methods_supported=["header"],
        )

    def validate_resource(self, resources: tuple[str, ...]) -> None:
        require(resources in ((), (self.resource,)))


def challenge_s256(verifier: str) -> str:
    require(
        isinstance(verifier, str) and re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier) is not None
    )
    return encode(hashlib.sha256(verifier.encode()).digest())


def _callbacks(values: object, allowed: frozenset[str]) -> None:
    if not isinstance(values, list) or not values:
        raise Denied()
    for url in values:
        _https(url)
        require(url in allowed)


class Authorization:
    """One server-held transaction per request. Exchange consumes state once."""

    def __init__(
        self,
        endpoints: Endpoints,
        callback: str,
        allowed: frozenset[str],
        challenge: str,
        *,
        method: str,
        response_type: str = "code",
        scope: str = "kids.tools",
        resources: tuple[str, ...] = (),
    ) -> None:
        _callbacks([callback], allowed)
        endpoints.validate_resource(resources)
        require(
            response_type == "code"
            and scope == "kids.tools"
            and method == "S256"
            and len(decode(challenge)) == 32
        )
        self.state = secrets.token_urlsafe(32)
        self._callback = callback
        self._challenge = challenge
        self._endpoints = endpoints
        self._used = False
        self._lock = Lock()

    @staticmethod
    def pkce() -> tuple[str, str]:
        verifier = secrets.token_urlsafe(48)
        return verifier, challenge_s256(verifier)

    def exchange(
        self,
        state: str,
        callback: str,
        verifier: str,
        *,
        grant_type: str = "authorization_code",
        resources: tuple[str, ...] = (),
    ) -> None:
        self._endpoints.validate_resource(resources)
        require(
            grant_type == "authorization_code"
            and callback == self._callback
            and isinstance(state, str)
            and state.isascii()
            and secrets.compare_digest(state, self.state)
            and secrets.compare_digest(challenge_s256(verifier), self._challenge)
        )
        with self._lock:
            require(not self._used)
            self._used = True


def _client_metadata(metadata: Mapping[str, object], callbacks: frozenset[str]) -> None:
    _callbacks(metadata.get("redirect_uris"), callbacks)
    require(
        dict(metadata)
        == {
            "redirect_uris": metadata["redirect_uris"],
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "scope": "kids.tools",
        }
    )


class DCRPolicy:
    def __init__(
        self,
        callbacks: frozenset[str],
        alert: Callable[[], None],
        *,
        hourly_cap: int,
        clock: Clock = time.monotonic,
    ) -> None:
        self._callbacks = frozenset(callbacks)
        self._alert = alert
        self._cap = hourly_cap
        self._clock = clock
        self._until = float("-inf")
        self._times: list[float] = []
        self._lock = Lock()

    def open_window(self, seconds: int, *, owner: bool) -> None:
        require(owner is True and type(seconds) is int and 0 < seconds <= 600)
        with self._lock:
            self._until = self._clock() + seconds

    def register(self, metadata: Mapping[str, object]) -> None:
        _client_metadata(metadata, self._callbacks)
        with self._lock:
            now = self._clock()
            self._times = [t for t in self._times if t > now - 3600]
            require(now < self._until and len(self._times) < self._cap)
            self._times.append(now)
        self._alert()


@dataclass(frozen=True)
class CIMDPolicy:
    callbacks: frozenset[str]
    reviewed: frozenset[str]
    enabled: bool = False

    def validate(
        self,
        client_id: str,
        metadata: Mapping[str, object],
        *,
        redirected: bool,
        addresses: tuple[str, ...],
    ) -> None:
        """Require every address from trusted offline resolution, including for DNS names."""
        require(
            self.enabled
            and redirected is False
            and client_id in self.reviewed
            and metadata.get("client_id") == client_id
            and bool(addresses)
        )
        host = _https(client_id)
        _destination(host)
        for address in addresses:
            _public(address)
        _client_metadata({k: v for k, v in metadata.items() if k != "client_id"}, self.callbacks)

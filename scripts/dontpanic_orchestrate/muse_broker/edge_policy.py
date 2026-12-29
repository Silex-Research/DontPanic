"""Offline edge admission. Hold the request context through upstream completion."""

import hashlib
import ipaddress
import json
import re
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from urllib.parse import urlsplit

from .contracts import MAX_BYTES
from .emergency_controls import EmergencyControlManager, Event
from .oauth_boundary import Denied, require
from .oauth_boundary import Endpoints as OAuthEndpointContract
from .rate_limiter import EdgeRateLimiter, RateDecision
from .redaction import redact_body, redact_url
from .watchdog import WatchdogGuard

GET = frozenset({"GET"})
POST = frozenset({"POST"})
Manifest = Mapping[str, frozenset[str]]
_PATH = re.compile(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*")
_NAME = re.compile(r"[!#$%&'*+.^`|~0-9A-Za-z-]+")
_UPSTREAM = {
    "host",
    "origin",
    "accept",
    "accept-language",
    "authorization",
    "cookie",
    "content-length",
    "content-type",
    "user-agent",
    "mcp-protocol-version",
    "mcp-session-id",
    "last-event-id",
}
_OIDC = "/.well-known/openid-configuration"
_PROTOCOL = "/protocol/openid-connect/"


def route_manifest_digest(routes: Manifest) -> str:
    data = json.dumps(
        {path: sorted(methods) for path, methods in routes.items()},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _canonical(path: str) -> bool:
    return _PATH.fullmatch(path) is not None and not {".", ".."}.intersection(path.split("/"))


def _ip(value: str) -> str:
    try:
        require(len(value) <= 45 and "%" not in value, 400)
        ip = ipaddress.ip_address(value)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        return str(ip)
    except ValueError:
        raise Denied(400) from None


@dataclass(frozen=True, repr=False)
class EdgeRequest:
    method: str
    target: str
    headers: tuple[tuple[str, str], ...]
    peer: str
    body: bytes = b""


@dataclass(frozen=True)
class EdgeDecision:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    guidance: dict[str, str | int] = field(default_factory=dict)
    client_ip: str = ""
    upstream_target: str = field(default="", repr=False)
    forwarded: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    @property
    def allowed(self) -> bool:
        return self.status == 200


def _object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    require(len(result) == len(pairs), 400)
    return result


def _invalid(_: str) -> None:
    raise Denied(400)


class EdgePolicy:
    def __init__(
        self,
        endpoints: OAuthEndpointContract,
        limiter: EdgeRateLimiter,
        controls: EmergencyControlManager,
        watchdog: WatchdogGuard,
        *,
        reviewed: Manifest | None = None,
        dcr_open: Callable[[], bool] = lambda: False,
        funnel_overwrites_verified: bool = False,
        max_bytes: int = MAX_BYTES,
    ) -> None:
        self._endpoints = endpoints
        self._authority = urlsplit(endpoints.origin).netloc
        self._limiter = limiter
        self._controls = controls
        self._watchdog = watchdog
        self._verified = funnel_overwrites_verified is True
        self._dcr_open = dcr_open
        require(type(max_bytes) is int and max_bytes > 0)
        self._max = max_bytes
        root = "/" + endpoints.prefix
        issuer = urlsplit(endpoints.issuer).path
        protocol = issuer + _PROTOCOL
        self._mcp = urlsplit(endpoints.resource).path
        self._rfc = "/.well-known/oauth-authorization-server" + issuer
        self._oidc = issuer + _OIDC
        self._dcr = issuer + "/clients-registrations/openid-connect"
        self._login = issuer + "/login-actions/"
        self._auth = protocol + "auth"
        routes = {
            self._mcp: POST,
            root + "/.well-known/oauth-protected-resource": GET,
            "/.well-known/oauth-protected-resource" + self._mcp: GET,
            self._rfc: GET,
            self._oidc: GET,
            self._auth: GET,
            protocol + "certs": GET,
            protocol + "token": POST,
            protocol + "revoke": POST,
            self._dcr: POST,
        }
        if reviewed is None:
            reviewed = {self._login + "authenticate": POST, root + "/resources/login.css": GET}
        for path, methods in reviewed.items():
            require(
                _canonical(path)
                and type(methods) is frozenset
                and bool(methods)
                and (
                    (path.startswith(self._login) and methods <= GET | POST)
                    or (path.startswith(root + "/resources/") and methods == GET)
                )
            )
            routes[path] = methods
        self.routes: Manifest = MappingProxyType(routes)
        self.log: deque[Event] = deque(maxlen=512)

    def discovery(self, document: Mapping[str, object]) -> dict[str, object]:
        """Project only supported metadata. Never relay arbitrary upstream URLs."""
        issuer = self._endpoints.issuer
        base = issuer + _PROTOCOL
        result: dict[str, object] = dict(
            issuer=issuer,
            authorization_endpoint=base + "auth",
            token_endpoint=base + "token",
            jwks_uri=base + "certs",
            revocation_endpoint=base + "revoke",
        )
        if "registration_endpoint" in document:
            result["registration_endpoint"] = self._endpoints.origin + self._dcr
        for name in (
            "response_types_supported",
            "grant_types_supported",
            "code_challenge_methods_supported",
            "scopes_supported",
            "token_endpoint_auth_methods_supported",
            "subject_types_supported",
            "id_token_signing_alg_values_supported",
        ):
            values = document.get(name)
            if isinstance(values, list) and all(
                isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9._ :~-]+", v) for v in values
            ):
                result[name] = list(values)
        return result

    def _validate(self, r: EdgeRequest, path: str, ip: str) -> EdgeDecision:
        require(
            len(r.target) <= 8192
            and _canonical(path)
            and "#" not in r.target
            and "\\" not in r.target
            and all(32 < ord(ch) < 127 for ch in r.target),
            400,
        )
        require(len(r.headers) <= 100, 400)
        headers: dict[str, list[str]] = {}
        forwarded = []
        for name, value in r.headers:
            if name.lower() == "origin" and value != self._endpoints.origin:
                raise Denied(403)
            require(
                len(name) <= 256
                and _NAME.fullmatch(name) is not None
                and "_" not in name
                and len(value) <= 8192
                and all(32 <= ord(ch) < 127 for ch in value),
                400,
            )
            key = name.lower()
            headers.setdefault(key, []).append(value)
            if key in _UPSTREAM:
                forwarded.append((name, value))
        require(headers.get("host") == [self._authority], 400)
        require("origin" not in headers or headers["origin"] == [self._endpoints.origin], 403)
        require(
            "transfer-encoding" not in headers
            and "content-encoding" not in headers
            and len(headers.get("authorization", [])) <= 1,
            400,
        )
        if "connection" in headers:
            require(headers["connection"] in (["close"], ["keep-alive"]), 400)
        size = len(r.body)
        if r.method == "GET" and GET <= self.routes.get(path, frozenset()):
            require(not size and headers.get("content-length", ["0"]) == ["0"], 400)
        require(size <= self._max, 413)
        if "content-length" in headers:
            lengths = headers["content-length"]
            require(
                len(lengths) == 1 and re.fullmatch(r"0|[1-9][0-9]*", lengths[0]) is not None, 400
            )
            require(len(lengths[0]) <= 20 and int(lengths[0]) <= self._max, 413)
            require(lengths[0] == str(size), 400)
        elif size:
            forwarded.append(("Content-Length", str(size)))
        methods = self.routes.get(path)
        if methods is None:
            raise Denied(404)
        if r.method not in methods:
            return EdgeDecision(405, {"Allow": ", ".join(sorted(methods))})
        if path == self._dcr:
            try:
                opened = self._dcr_open() is True
            except Exception:
                opened = False
            require(opened)
        if path == self._mcp:
            types = headers.get("content-type", [])
            require(
                len(types) == 1
                and re.fullmatch(r"application/json(?: *; *charset=utf-8)?", types[0], re.I)
                is not None,
                415,
            )
            try:
                require(
                    type(
                        json.loads(
                            r.body.decode(), object_pairs_hook=_object, parse_constant=_invalid
                        )
                    )
                    is dict,
                    400,
                )
            except (ValueError, RecursionError):
                raise Denied(400) from None
        target = self._oidc + r.target[len(path) :] if path == self._rfc else r.target
        return EdgeDecision(200, client_ip=ip, upstream_target=target, forwarded=tuple(forwarded))

    def _decide(
        self, r: EdgeRequest, path: str, ip: str, rate: RateDecision, invalid: bool
    ) -> EdgeDecision:
        try:
            self._watchdog.check(on_failure=self._controls.watchdog_closure_failed)
            self._controls.check_execution("request")
            if not rate.allowed:
                return EdgeDecision(rate.status, rate.headers, rate.guidance)
            require(not invalid, 400)
            return self._validate(r, path, ip)
        except Denied as error:
            return EdgeDecision(error.status)

    @contextmanager
    def request(self, r: EdgeRequest) -> Iterator[EdgeDecision]:
        path = r.target[:8193].partition("?")[0]
        ip = ""
        invalid = False
        try:
            ip = _ip(r.peer)
            if self._verified and len(r.headers) <= 100:
                values = [
                    v for k, v in r.headers if len(k) == 15 and k.lower() == "x-forwarded-for"
                ]
                require(len(values) == 1, 400)
                ip = _ip(values[0])
        except Denied:
            invalid = True
        with self._limiter.acquire(
            ip, login=path == self._auth or path.startswith(self._login)
        ) as rate:
            decision = self._decide(r, path, ip, rate, invalid)
            route = (
                redact_url(path, self._endpoints.prefix) if path in self.routes else "[unlisted]"
            )
            self.log.append(dict(status=decision.status, route=route, body=redact_body(r.body)))
            yield decision

"""Live loopback services: the MCP broker and the public edge in front of it.

    python -m dontpanic_orchestrate.muse_broker.live broker --config PATH
    python -m dontpanic_orchestrate.muse_broker.live edge --config PATH

Funnel terminates TLS and forwards to the edge. The edge applies EdgePolicy and sends
allowed routes to Keycloak or the broker, all on 127.0.0.1. Both services consult the
root-owned control directory before serving and before every request. The broker also
turns every new stop marker into a durable revocation before it does anything else.

The live tool surface is an authenticated ping. Real tools arrive with isolated
workers, and the offline fake backend is deliberately unreachable from here.
"""

import argparse
import base64
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from . import protocol
from .contracts import MAX_BYTES, PRINCIPALS
from .control_directory import ControlDirectory, ExposureWindow, Snapshot
from .edge_policy import EdgeDecision, EdgePolicy, EdgeRequest, Manifest, _invalid, _object
from .emergency_controls import EmergencyControlManager
from .live_http import HOST, Headers, LoopbackServer, Reply, forward
from .oauth_boundary import DCRPolicy, Denied, Endpoints, require
from .rate_limiter import EdgeRateLimiter
from .redaction import redact_url, sanitize

BROKER_PORT = 8791
EDGE_PORT = 8443
KEYCLOAK_PORT = 8080
CONTROL_UNUSABLE = 3
FILES_UNCHECKED = 4
STOP_POLL_SECONDS = 1
LOG_LINES_PER_MINUTE = 300

Forward = Callable[[int, str, str, Headers, bytes], Reply]
Log = Callable[[dict[str, object]], None]

_RESPONSE_HEADERS = {
    "allow",
    "cache-control",
    "content-language",
    "content-security-policy",
    "content-type",
    "expires",
    "location",
    "pragma",
    "referrer-policy",
    "retry-after",
    "set-cookie",
    "strict-transport-security",
    "www-authenticate",
    "x-content-type-options",
    "x-frame-options",
    "x-robots-tag",
}
_PING = [tool for tool in protocol.TOOLS if tool["name"] == "ping"]


class ConfigError(Exception):
    """The message names a field and never repeats a configured value."""


@dataclass(frozen=True, repr=False)
class BrokerConfig:
    jwks_file: Path
    introspection_client: str
    introspection_secret_file: Path
    database: Path
    clients: tuple[str, ...]
    subjects: Mapping[str, str]
    approved_acr: tuple[str, ...]
    token_type: str


@dataclass(frozen=True, repr=False)
class Config:
    endpoints: Endpoints
    control_dir: Path
    window_minutes: int
    funnel_overwrites_verified: bool
    reviewed: Manifest
    dcr_callbacks: tuple[str, ...]
    uids: Mapping[str, int]
    broker: BrokerConfig


def _check(ok: bool, message: str) -> None:
    if not ok:
        raise ConfigError(message)


def _section(value: object, name: str, **types: type) -> dict[str, Any]:
    if type(value) is not dict or value.keys() != types.keys():
        raise ConfigError(f"{name} needs exactly these fields: {', '.join(sorted(types))}")
    for field, kind in types.items():
        _check(type(value[field]) is kind, f"{name}.{field} must be a JSON {kind.__name__}")
    return value


def _strings(values: list[object], name: str) -> tuple[str, ...]:
    _check(
        all(type(v) is str and v.strip() for v in values) and len(set(values)) == len(values),
        f"{name} must hold distinct nonempty strings",
    )
    return tuple(str(v) for v in values)


def _path(value: str, name: str) -> Path:
    path = Path(value)
    _check(path.is_absolute() and ".." not in path.parts, f"{name} must be an absolute path")
    return path


def _read(path: Path, name: str, *, private: bool = False) -> bytes:
    """Read a bounded regular file that no other account could have changed."""
    try:
        file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise ConfigError(f"{name} is missing or unreadable") from None
    try:
        info = os.fstat(file)
        _check(stat.S_ISREG(info.st_mode), f"{name} must be a regular file")
        _check(info.st_uid in (0, os.geteuid()), f"{name} has an untrusted owner")
        _check(not info.st_mode & (0o077 if private else 0o022), f"{name} has unsafe permissions")
        with os.fdopen(os.dup(file), "rb") as stream:
            data = stream.read(MAX_BYTES + 1)
    finally:
        os.close(file)
    _check(len(data) <= MAX_BYTES, f"{name} is too large")
    return data


def _json(raw: bytes, name: str) -> object:
    try:
        return json.loads(raw.decode(), object_pairs_hook=_object, parse_constant=_invalid)
    except (Denied, ValueError, RecursionError):
        raise ConfigError(f"{name} is not strict JSON") from None


def load_config(path: Path) -> Config:
    top = _section(
        _json(_read(path, "config"), "config"),
        "config",
        version=int,
        origin=str,
        prefix=str,
        control_dir=str,
        window_minutes=int,
        funnel_overwrites_verified=bool,
        reviewed_routes=dict,
        dcr_callbacks=list,
        uids=dict,
        broker=dict,
    )
    _check(top["version"] == 1, "config.version must be 1")
    try:
        endpoints = Endpoints(top["origin"], top["prefix"])
    except Denied:
        raise ConfigError("config.origin or config.prefix is invalid") from None
    _check(0 <= top["window_minutes"] <= 30, "config.window_minutes must be 0 to 30")
    reviewed = {}
    for route, methods in top["reviewed_routes"].items():
        name = "config.reviewed_routes"
        _check(type(methods) is list and bool(methods), f"{name} needs a list of methods")
        reviewed[f"/{endpoints.prefix}{route}"] = frozenset(_strings(methods, name))
    names = ("owner", "bot", "broker", *PRINCIPALS)
    uids = _section(top["uids"], "config.uids", **dict.fromkeys(names, int))
    _check(
        all(uid > 0 for uid in uids.values()) and len(set(uids.values())) == len(names),
        "config.uids must be distinct and positive",
    )
    part = _section(
        top["broker"],
        "config.broker",
        jwks_file=str,
        introspection_client=str,
        introspection_secret_file=str,
        database=str,
        clients=list,
        subjects=dict,
        approved_acr=list,
        token_type=str,
    )
    subjects = part["subjects"]
    _check(
        sorted(subjects.values(), key=str) == sorted(PRINCIPALS) and all(map(str.strip, subjects)),
        "config.broker.subjects must map one subject to each user",
    )
    _check(part["token_type"] in ("at+jwt", "JWT"), "config.broker.token_type is unsupported")
    clients = _strings(part["clients"], "config.broker.clients")
    acr = _strings(part["approved_acr"], "config.broker.approved_acr")
    _check(bool(clients and acr), "config.broker.clients and approved_acr cannot be empty")
    _check(
        bool(part["introspection_client"].strip()) and part["introspection_client"] not in clients,
        "config.broker.introspection_client must be a separate client",
    )
    config = Config(
        endpoints,
        _path(top["control_dir"], "config.control_dir"),
        top["window_minutes"],
        top["funnel_overwrites_verified"],
        reviewed,
        _strings(top["dcr_callbacks"], "config.dcr_callbacks"),
        uids,
        BrokerConfig(
            _path(part["jwks_file"], "config.broker.jwks_file"),
            part["introspection_client"],
            _path(part["introspection_secret_file"], "config.broker.introspection_secret_file"),
            _path(part["database"], "config.broker.database"),
            clients,
            dict(subjects),
            acr,
            part["token_type"],
        ),
    )
    try:
        # EdgePolicy owns the rules for reviewed routes. Nothing is served here.
        Edge(config, ControlDirectory(config.control_dir), log=lambda event: None)
    except Denied:
        raise ConfigError("config.reviewed_routes contains a route outside the policy") from None
    return config


def _refuse(*_: object) -> None:
    raise Denied(503)


def _controls(config: Config, store: ControlDirectory, log: Log) -> EmergencyControlManager:
    """Admission checks only. The root helper is the single writer of control state."""
    uids = config.uids
    return EmergencyControlManager(
        store,
        time.monotonic,
        owner_uid=uids["owner"],
        bot_uid=uids["bot"],
        broker_uid=uids["broker"],
        worker_uids=frozenset(uids[p] for p in PRINCIPALS),
        action=_refuse,
        verify_closed=lambda: False,
        verify_checkpoint=lambda generation, reference: False,
        alert=log,
    )


def _reply(status: int, payload: object, headers: Headers = ()) -> Reply:
    return Reply(
        status,
        (("Content-Type", "application/json"), ("Cache-Control", "no-store"), *headers),
        json.dumps(payload).encode("ascii"),
    )


class Edge:
    def __init__(
        self,
        config: Config,
        store: ControlDirectory,
        *,
        log: Log,
        forward: Forward = forward,
        clock: Callable[[], float] = time.time,
        dcr_seconds: int = 0,
    ) -> None:
        self._endpoints = endpoints = config.endpoints
        self._forward = forward
        dcr_end = time.monotonic() + dcr_seconds
        self._dcr = DCRPolicy(
            frozenset(config.dcr_callbacks),
            lambda: log(dict(event="client_registration_forwarded")),
            hourly_cap=1,
        )
        if dcr_seconds:
            self._dcr.open_window(dcr_seconds, owner=True)
        self._dcr_open = lambda: time.monotonic() < dcr_end
        self.policy = EdgePolicy(
            endpoints,
            EdgeRateLimiter(time.monotonic),
            _controls(config, store, log),
            ExposureWindow(store, clock, config.window_minutes),  # type: ignore[arg-type]
            reviewed=config.reviewed,
            dcr_open=self._dcr_open,
            funnel_overwrites_verified=config.funnel_overwrites_verified,
        )
        root = "/" + endpoints.prefix
        self._issuer_path = urlsplit(endpoints.issuer).path
        self._broker_routes = _metadata_routes(endpoints) | {urlsplit(endpoints.resource).path}
        self._keycloak_roots = (self._issuer_path + "/", root + "/resources/")

    def label(self, target: str) -> str:
        path = target.partition("?")[0]
        known = path in self.policy.routes
        return redact_url(path, self._endpoints.prefix) if known else "[unlisted]"

    def upstream(self, target: str) -> int:
        path = target.partition("?")[0]
        if path in self._broker_routes:
            return BROKER_PORT
        require(path.startswith(self._keycloak_roots), 404)
        return KEYCLOAK_PORT

    def respond(self, request: EdgeRequest) -> Reply:
        # Hold the lease until the upstream reply is complete.
        with self.policy.request(request) as decision:
            if not decision.allowed:
                headers = tuple(decision.headers.items())
                if decision.guidance:
                    return _reply(decision.status, decision.guidance, headers)
                return Reply(decision.status, headers)
            try:
                return self._proxy(request, decision)
            except Denied as error:
                return Reply(error.status)
            except (OSError, HTTPException, ValueError):
                return Reply(502)

    def _proxy(self, request: EdgeRequest, decision: EdgeDecision) -> Reply:
        target = decision.upstream_target
        port = self.upstream(target)
        path = target.partition("?")[0]
        headers = decision.forwarded
        if port == BROKER_PORT:
            # Keycloak's browser cookies are none of the broker's business.
            headers = tuple(pair for pair in headers if pair[0].lower() != "cookie")
        elif path == self._issuer_path + "/clients-registrations/openid-connect":
            try:
                metadata = json.loads(
                    request.body.decode(), object_pairs_hook=_object, parse_constant=_invalid
                )
            except (ValueError, RecursionError):
                raise Denied(400) from None
            require(type(metadata) is dict, 400)
            self._dcr.register(metadata)
        reply = self._forward(port, request.method, target, headers, request.body)
        require(200 <= reply.status <= 599, 502)
        kept = []
        for name, value in reply.headers:
            if name.lower() not in _RESPONSE_HEADERS:
                continue
            if name.lower() == "location":
                # Never reveal or follow a loopback or plaintext destination.
                local = value.startswith("/") and not value.startswith("//")
                require(local or value.startswith("https://"), 502)
            kept.append((name, value))
        if path == self._issuer_path + "/.well-known/openid-configuration":
            require(reply.status == 200, 502)
            return self._discovery(reply.body)
        return Reply(reply.status, tuple(kept), reply.body)

    def _discovery(self, body: bytes) -> Reply:
        document = json.loads(body.decode())
        require(
            type(document) is dict and document.get("issuer") == self._endpoints.issuer,
            502,
        )
        if not self._dcr_open():
            document.pop("registration_endpoint", None)
        return _reply(200, self.policy.discovery(document))


def _metadata_routes(endpoints: Endpoints) -> set[str]:
    well_known = "/.well-known/oauth-protected-resource"
    return {f"/{endpoints.prefix}{well_known}", well_known + urlsplit(endpoints.resource).path}


def _mcp(message: object, versions: list[str]) -> tuple[int, object]:
    """The probe's JSON-RPC core, narrowed to one tool."""
    status, payload = protocol.dispatch(message, versions)
    if type(message) is dict and payload is not None and "result" in payload:
        method = message["method"]
        if method == "initialize":
            payload["result"]["serverInfo"] = {"name": "kids-harness", "version": "1"}
        elif method == "tools/list":
            payload["result"] = {"tools": _PING}
        elif method == "tools/call" and message["params"]["name"] != "ping":
            return protocol.error(-32602, payload["id"])
    return status, payload


def emergency(command: str) -> None:
    """Service-side stop only. The helper independently verifies the kernel caller."""
    from .funnel_watchdog import HELPER

    require(command in ("KILL", "LOCKDOWN"))
    subprocess.run(  # noqa: S603
        ["/usr/bin/sudo", "-n", HELPER, command],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin"},
        timeout=10,
        check=True,
    )


class Broker:
    """Authenticates every request itself, because any local process can reach it."""

    def __init__(
        self,
        config: Config,
        store: ControlDirectory,
        authenticate: Callable[[str], Any],
        apply_stops: Callable[[Mapping[str, str], str | None], tuple[tuple[str, ...], int | None]],
        *,
        log: Log,
        contain: Callable | None = None,
        sweep: Callable | None = None,
        stop: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._contain = contain
        self._sweep = sweep
        self._emergency = stop
        self._store = store
        self._apply_stops = apply_stops
        self._log = log
        self._sync = threading.Lock()
        self._endpoints = config.endpoints
        self._authority = urlsplit(config.endpoints.origin).netloc
        self._window = ExposureWindow(store, clock, config.window_minutes)
        self._authenticate = authenticate
        self._metadata = _metadata_routes(config.endpoints)
        self._mcp = urlsplit(config.endpoints.resource).path

    def label(self, target: str) -> str:
        if target in self._metadata or target == self._mcp:
            return redact_url(target, self._endpoints.prefix)
        return "[unlisted]"

    def sync(self, principal: str | None = None) -> tuple[Snapshot, int | None]:
        """Revoke for every stop that is new since the last one on record.

        The generations outlive their markers. A stop that came and went while this
        process was down is therefore still applied, before the first request. Returns the
        snapshot that was applied, and the epoch of the principal after that.
        """
        # Reading inside the lock keeps an older snapshot from following a newer one.
        with self._sync:
            try:
                state = self._store.snapshot()
                scopes, epoch = self._apply_stops(state.stops, principal)
                if self._contain:
                    # Also honor a marker that preceded a failed generation write.
                    if state.pending:
                        self._contain(None, None)
                    else:
                        for subject in state.disabled:
                            self._contain(subject, None)
                if self._sweep:
                    self._sweep()
            except Exception:
                if self._contain:
                    with suppress(Exception):
                        self._contain(None, None)
                if self._emergency:
                    with suppress(Exception):
                        self._emergency("LOCKDOWN")
                raise Denied(503) from None
        if scopes:
            self._log(dict(event="revoked", scopes=list(scopes)))
        return state, epoch

    def _admit(self, principal: str | None = None, epoch: int | None = None) -> None:
        """One admission decision from one snapshot, which is never read again.

        The helper renews a generation before it lifts the stop. A snapshot without the stop
        therefore holds that generation, and the epoch shows the revocation that came with it.
        """
        state, current = self.sync(principal)
        self._window.check(state=state)
        require(not state.pending, 503)
        if principal is not None:
            require(principal not in state.disabled)
            require(epoch == current, 401)

    def follow(self, done: threading.Event) -> None:
        """Apply stops promptly, also while no request arrives."""
        failing = False
        while not done.is_set():
            try:
                self.sync()
                failing = False
            except Denied:
                if not failing:
                    self._log(dict(event="revocation_failed"))
                failing = True
            done.wait(STOP_POLL_SECONDS)

    def respond(self, request: EdgeRequest) -> Reply:
        try:
            self._admit()
            return self._route(request)
        except Denied as error:
            if error.status != 401:
                return Reply(error.status)
            challenge = self._endpoints.challenge()
            if any(name.lower() == "authorization" for name, _ in request.headers):
                challenge += ', error="invalid_token"'
            return Reply(401, (("WWW-Authenticate", challenge), ("Cache-Control", "no-store")))

    def _route(self, request: EdgeRequest) -> Reply:
        headers: dict[str, list[str]] = {}
        for name, value in request.headers:
            headers.setdefault(name.lower(), []).append(value)
        require(headers.get("host") == [self._authority], 400)
        require("transfer-encoding" not in headers, 400)
        lengths = headers.get("content-length", ["0"])
        require(len(lengths) == 1 and re.fullmatch("0|[1-9][0-9]*", lengths[0]) is not None, 400)
        require(len(lengths[0]) <= 20 and int(lengths[0]) <= MAX_BYTES, 413)
        if request.target in self._metadata:
            if request.method != "GET":
                return Reply(405, (("Allow", "GET"),))
            return _reply(200, self._endpoints.metadata())
        require(request.target == self._mcp, 404)
        if request.method != "POST":
            return Reply(405, (("Allow", "POST"),))
        credentials = headers.get("authorization", [])
        require(len(credentials) == 1, 401)
        match = re.fullmatch(r"(?i:bearer) ([A-Za-z0-9._~+/-]+=*)", credentials[0])
        if match is None:
            raise Denied(401)
        identity = self._authenticate(match[1])
        # The controls may have changed during the introspection, so decide again.
        self._admit(identity.principal, identity.epoch)
        types = headers.get("content-type", [])
        require(
            len(types) == 1 and types[0].partition(";")[0].strip().lower() == "application/json",
            415,
        )
        try:
            message = protocol.parse(request.body)
        except (ValueError, RecursionError):
            return _reply(*protocol.error(-32700))
        status, payload = _mcp(message, headers.get("mcp-protocol-version", []))
        reply = Reply(status) if payload is None else _reply(status, payload)
        # A stop during dispatch or serialization fences even a cached reply.
        self._admit(identity.principal, identity.epoch)
        return reply


def introspector(
    config: Config, secret: str, forward: Forward = forward
) -> Callable[[str], Mapping[str, object]]:
    """Ask the loopback Keycloak whether a session is still live. Failures deny."""
    pair = f"{quote(config.broker.introspection_client, safe='')}:{quote(secret, safe='')}"
    credentials = "Basic " + base64.b64encode(pair.encode()).decode()
    path = urlsplit(config.endpoints.issuer).path + "/protocol/openid-connect/token/introspect"

    def introspect(token: str) -> Mapping[str, object]:
        body = urlencode([("token", token), ("token_type_hint", "access_token")]).encode()
        headers = (
            ("Host", urlsplit(config.endpoints.origin).netloc),
            ("Authorization", credentials),
            ("Accept", "application/json"),
            ("Content-Type", "application/x-www-form-urlencoded"),
            ("Content-Length", str(len(body))),
        )
        reply = forward(KEYCLOAK_PORT, "POST", path, headers, body)
        require(reply.status == 200, 503)
        result = json.loads(reply.body.decode(), object_pairs_hook=_object, parse_constant=_invalid)
        require(type(result) is dict, 503)
        return result

    return introspect


def build_service(
    config: Config,
    forward: Forward = forward,
    *,
    dry: bool = False,
    clock: Callable[[], float] = time.time,
) -> Any:
    """Assemble the audited verifier and durable authorization state.

    A dry build validates every input against a throwaway database in memory.
    """
    # Imported here so that the edge process never loads signing code.
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from .authz_service import AuthorizationService
    from .capability_tokens import Capabilities, KeyRing
    from .oidc_verifier import OIDCVerifier

    part = config.broker
    endpoints = config.endpoints
    try:
        secret = _read(part.introspection_secret_file, "introspection secret", private=True)
        text = secret.decode("ascii").strip()
    except ValueError:
        text = ""
    _check(bool(text) and text.isprintable(), "introspection secret is empty or malformed")
    jwks = _json(_read(part.jwks_file, "JWKS"), "JWKS")
    keys = jwks.get("keys") if type(jwks) is dict else None
    # Keycloak also publishes an encryption key, which the verifier would refuse.
    signing = [k for k in keys if type(k) is dict and k.get("use") == "sig"] if keys else []
    _check(bool(signing), "JWKS has no signing key")
    try:
        parent = os.stat(part.database.parent)
    except OSError:
        raise ConfigError("database directory is missing") from None
    _check(
        parent.st_uid == os.geteuid() and not parent.st_mode & 0o077,
        "database directory must be private to the broker account",
    )
    nobody = {p: frozenset[str]() for p in PRINCIPALS}
    service: AuthorizationService
    try:
        verifier = OIDCVerifier(
            endpoints,
            {"keys": signing},
            {(endpoints.issuer, subject): user for subject, user in part.subjects.items()},
            {client: frozenset() for client in part.clients},
            introspect=introspector(config, text, forward),
            clearance=lambda principal: service.clearance(principal),
            approved_acr=frozenset(part.approved_acr),
            typ=part.token_type,
            require_auth_time=True,
            clock=clock,
        )
        # Ping issues no capabilities, so the signing key lives and dies in memory.
        ring = KeyRing("live", Ed25519PrivateKey.generate(), clock)
        service = AuthorizationService(
            Capabilities(ring, endpoints.resource),
            verifier,
            database=":memory:" if dry else str(part.database),
            worker_uids={p: config.uids[p] for p in PRINCIPALS},
            enabled=frozenset(),
            policy=nobody,
            operations=nobody,
        )
    except (Denied, KeyError, TypeError, ValueError, sqlite3.Error):
        raise ConfigError("JWKS, subjects or database cannot be used") from None
    return service


def logger(service: str, prefix: str) -> Log:
    """Write redacted JSON lines. The cap keeps a public flood from filling the disk."""
    lock = threading.Lock()
    start, count = time.monotonic(), 0

    def log(event: dict[str, object]) -> None:
        nonlocal start, count
        with lock:
            if time.monotonic() - start >= 60:
                start, count = time.monotonic(), 0
            count += 1
            if count > LOG_LINES_PER_MINUTE:
                return
            if count == LOG_LINES_PER_MINUTE:
                event = dict(event="log_capped")
            base = dict(time=protocol.utc_now(), service=service)
            sys.stderr.write(json.dumps(sanitize(base | event, prefix)) + "\n")
            sys.stderr.flush()

    return log


def _serve(server: LoopbackServer) -> None:
    def stop(*_: object) -> None:
        # shutdown() waits for serve_forever, so it cannot run in this thread.
        threading.Thread(target=server.shutdown).start()

    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, stop)
    with server:
        server.serve_forever()


def main(argv: list[str] | None = None, *, control_uid: int = 0) -> int:
    parser = argparse.ArgumentParser(prog="muse_broker.live", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, port in (("broker", BROKER_PORT), ("edge", EDGE_PORT)):
        command = commands.add_parser(
            name, allow_abbrev=False, help=f"serve the {name} on {HOST}:{port}"
        )
        command.add_argument("--config", required=True, type=Path)
        command.add_argument("--host", default=HOST, help="only 127.0.0.1 is accepted")
        command.add_argument(
            "--check-config", action="store_true", help="validate, then exit without binding"
        )
        if name == "edge":
            command.add_argument(
                "--dcr-window-seconds",
                type=int,
                default=0,
                help="owner only: admit one reviewed client registration for up to 600 s",
            )
    args = parser.parse_args(argv)
    dcr = getattr(args, "dcr_window_seconds", 0)
    service = None
    done = threading.Event()
    try:
        _check(args.host == HOST, "Refusing a bind other than 127.0.0.1")
        config = load_config(args.config)
        _check(0 <= dcr <= 600, "--dcr-window-seconds must be 0 to 600")
        _check(not dcr or bool(config.dcr_callbacks), "config.dcr_callbacks is empty")
        store = ControlDirectory(config.control_dir, control_uid)
        try:
            state = store.snapshot().label
        except (OSError, Denied):
            state = ""
        pinned = os.geteuid() == config.uids["broker"]
        log = logger(args.command, config.endpoints.prefix)
        if args.check_config:
            unchecked = args.command == "broker" and not pinned
            if args.command == "broker" and pinned:
                build_service(config, dry=True).close()
            print(f"{args.command} config: valid")
            print(f"control state: {state or 'missing or malformed, execution denied'}")
            if unchecked:
                print("broker files: NOT CHECKED, run as the broker account")
                return FILES_UNCHECKED
            return 0 if state else CONTROL_UNUSABLE
        _check(pinned, "Run this service as the pinned broker account")
        if not state:
            print("Control state is missing or malformed. Refusing to serve.", file=sys.stderr)
            return CONTROL_UNUSABLE
        os.umask(0o077)
        if args.command == "broker":
            service = build_service(config)
            broker = Broker(
                config,
                store,
                service.authenticate,
                service.apply_stops,
                log=log,
                sweep=service.sweep,
                stop=emergency,
            )
            app: Edge | Broker = broker
        else:
            app = Edge(config, store, log=log, dcr_seconds=dcr)
        port = BROKER_PORT if args.command == "broker" else EDGE_PORT
        server = LoopbackServer(app, log, port=port, host=args.host)
        if args.command == "broker":
            threading.Thread(target=broker.follow, args=(done,), daemon=True).start()
        log(dict(event="serving", port=port, control=state))
        _serve(server)
    except ConfigError as error:
        print(f"Invalid configuration: {error}", file=sys.stderr)
        return 1
    except OSError:
        print("Service failed. Check that the loopback port is free.", file=sys.stderr)
        return 1
    finally:
        done.set()
        if service is not None:
            service.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

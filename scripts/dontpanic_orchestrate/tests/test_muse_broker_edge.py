"""Offline admission, persistence, containment and broker integration."""

import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from time import perf_counter
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.authz_service import AuthenticatedDispatcher
from dontpanic_orchestrate.muse_broker.dispatcher import Dispatcher
from dontpanic_orchestrate.muse_broker.drift_detector import SURFACES, DriftDetector
from dontpanic_orchestrate.muse_broker.edge_policy import (
    GET,
    POST,
    EdgeDecision,
    EdgePolicy,
    EdgeRequest,
    route_manifest_digest,
)
from dontpanic_orchestrate.muse_broker.emergency_controls import (
    EmergencyControlManager,
    MemoryControlStore,
    PeerCredentials,
)
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.rate_limiter import EdgeRateLimiter
from dontpanic_orchestrate.muse_broker.redaction import (
    MASK,
    redact_body,
    redact_headers,
    redact_text,
    redact_url,
    sanitize,
)
from dontpanic_orchestrate.muse_broker.watchdog import (
    MemoryWatchdogStore,
    Observation,
    WatchdogGuard,
    WatchdogState,
)
from dontpanic_orchestrate.tests.test_muse_broker_oauth import A, B, E, Harness, denied

OWNER, BOT, BROKER = map(PeerCredentials, (10, 11, 12))
ROOT = "/" + E.prefix
ISSUER = ROOT + "/realms/silex-kids"
PROTOCOL = ISSUER + "/protocol/openid-connect/"
RFC = "/.well-known/oauth-authorization-server" + ISSUER
OIDC = ISSUER + "/.well-known/openid-configuration"
DCR = ISSUER + "/clients-registrations/openid-connect"
LOGIN = ISSUER + "/login-actions/authenticate"
HOST = ("Host", E.origin.removeprefix("https://"))
JSON = ("Content-Type", "application/json")
ORIGIN = ("Origin", E.origin)
CL = ("Content-Length", "2")
REQ = EdgeRequest("POST", ROOT + "/mcp", (HOST, JSON), "192.0.2.1", b"{}")
WINDOW = WatchdogState(500, "first", 15)


class Rig:
    def __init__(self) -> None:
        self.now = 100.0
        self.alert = Mock()
        self.action = Mock()
        self.closed = Mock(return_value=True)
        self.store = MemoryControlStore()
        self.controls = self.manager()
        self.watch_store = MemoryWatchdogStore()
        self.close = Mock()
        self.observe = Mock(side_effect=lambda: Observation("first", self.now))
        self.guard = self.watchdog()
        self.guard.arm(WINDOW)
        self.limiter = EdgeRateLimiter(self.clock)
        self.edge = EdgePolicy(E, self.limiter, self.controls, self.guard)

    def clock(self) -> float:
        return self.now

    def manager(self) -> EmergencyControlManager:
        return EmergencyControlManager(
            self.store,
            self.clock,
            owner_uid=10,
            bot_uid=11,
            broker_uid=12,
            worker_uids=frozenset({101, 102}),
            action=self.action,
            verify_closed=self.closed,
            verify_checkpoint=lambda gen, ref: ref in (f"resume-{gen}", "once"),
            alert=self.alert,
        )

    def watchdog(self) -> WatchdogGuard:
        return WatchdogGuard(self.watch_store, self.clock, self.observe, self.close)

    def send(self, r: EdgeRequest = REQ) -> EdgeDecision:
        with self.edge.request(r) as decision:
            return decision


@pytest.fixture
def rig() -> Rig:
    return Rig()


@pytest.mark.parametrize(
    ("path", "method"),
    [
        (ROOT + "/mcp", "POST"),
        (ROOT + "/.well-known/oauth-protected-resource", "GET"),
        ("/.well-known/oauth-protected-resource" + ROOT + "/mcp", "GET"),
        (RFC, "GET"),
        (OIDC, "GET"),
        (PROTOCOL + "auth", "GET"),
        (PROTOCOL + "certs", "GET"),
        (PROTOCOL + "token", "POST"),
        (PROTOCOL + "revoke", "POST"),
        (LOGIN, "POST"),
        (ROOT + "/resources/login.css", "GET"),
        (DCR, "POST"),
    ],
)
def test_surface(rig: Rig, path: str, method: str) -> None:
    r = replace(REQ, target=path, method=method, body=b"" if method == "GET" else REQ.body)
    if path == DCR:
        assert rig.send(r).status == 403
        rig.edge = EdgePolicy(
            E, rig.limiter, rig.controls, rig.guard, dcr_open=lambda: rig.now < 101
        )
    assert rig.send(r).allowed
    for wrong in {"GET", "POST", "HEAD", "DELETE", "PATCH"} - {method}:
        d = rig.send(replace(r, method=wrong))
        assert d.status == 405 and d.headers == {"Allow": method}
    if path == DCR:
        rig.now += 1
        assert rig.send(r).status == 403


def test_discovery(rig: Rig) -> None:
    d = rig.send(replace(REQ, target=RFC + "?state=hidden", method="GET", body=b""))
    assert d.upstream_target == OIDC + "?state=hidden"
    internal = "http://127.0.0.1:8080"
    doc = rig.edge.discovery(
        dict(
            issuer=internal,
            token_endpoint=internal,
            other=[internal],
            registration_endpoint=internal,
            scopes_supported=["kids.tools"],
        )
    )
    assert doc["issuer"] == E.issuer
    assert doc["token_endpoint"] == E.origin + PROTOCOL + "token"
    assert doc["registration_endpoint"] == E.origin + DCR
    assert doc["scopes_supported"] == ["kids.tools"]
    assert internal not in json.dumps(doc)
    assert E.prefix not in str(rig.edge.log) and "hidden" not in str(rig.edge.log)


def test_manifest(rig: Rig) -> None:
    routes = rig.edge.routes
    digest = route_manifest_digest(routes)
    assert len(digest) == 64 and digest == route_manifest_digest(
        dict(reversed(list(routes.items())))
    )
    assert digest != route_manifest_digest(dict(routes) | {LOGIN: GET})
    for path in ("/admin", LOGIN + "/*", ROOT + "/resources/../admin", PROTOCOL + "token"):
        with denied(403):
            EdgePolicy(E, rig.limiter, rig.controls, rig.guard, reviewed={path: POST})
    rig.edge = EdgePolicy(E, rig.limiter, rig.controls, rig.guard, reviewed={LOGIN: GET | POST})
    assert rig.send(replace(REQ, target=LOGIN, method="GET", body=b"")).allowed
    for target in (
        "/admin",
        ROOT + "/admin",
        ROOT + "/realms/master",
        "/metrics",
        PROTOCOL + "token/introspect",
        LOGIN + "/extra",
        ROOT + "/resources/login.css",
        "/other",
    ):
        d = rig.send(replace(REQ, target=target))
        assert d.status == 404 and not d.upstream_target


@pytest.mark.parametrize(
    "bad", ["..", ".", "", "%2e", "%2F", "%5c", "%00", "%252e", "\\", "\r", "\x00", "#", ";", " "]
)
def test_path(rig: Rig, bad: str) -> None:
    assert rig.send(replace(REQ, target=f"{ROOT}/{bad}/mcp")).status == 400


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ((), 400),
        ((("host", "other.invalid"),), 400),
        ((HOST, ("HOST", HOST[1])), 400),
        ((HOST, ORIGIN, ORIGIN), 403),
        ((HOST, ("Origin", "null")), 403),
        ((HOST, ("origin", E.origin + "/")), 403),
        ((HOST, ("origin", "https://other.invalid")), 403),
        ((HOST, CL, CL), 400),
        ((HOST, CL, ("content-length", "3")), 400),
        ((HOST, ("Content-Length", "-2")), 400),
        ((HOST, ("Content-Length", "3")), 400),
        ((HOST, ("Content-Length", "2,2")), 400),
        ((HOST, CL, ("transfer-encoding", "chunked")), 400),
        ((HOST, ("Transfer-Encoding", " gzip")), 400),
        ((HOST, ("Transfer-Encoding ", "chunked")), 400),
        ((HOST, ("X", "a\r\nb")), 400),
        ((HOST, ORIGIN, CL), 200),
    ],
)
def test_headers(rig: Rig, headers: tuple[tuple[str, str], ...], status: int) -> None:
    assert rig.send(replace(REQ, headers=(*headers, JSON))).status == status


def test_payload(rig: Rig) -> None:
    for body in (b"[]", b" [ {} ]", b"null", b"1", b"{", b"\xff", b'{"a":1,"a":2}', b'{"a":NaN}'):
        assert rig.send(replace(REQ, body=body)).status == 400
    for headers in ((HOST,), (HOST, JSON, JSON), (HOST, ("Content-Type", "text/plain"))):
        assert rig.send(replace(REQ, headers=headers)).status == 415
    assert rig.send(replace(REQ, body=b"x" * 131073)).status == 413


def test_attribution(rig: Rig) -> None:
    names = "X-Forwarded-For x-forwarded-Host X-Forwarded-Proto X-Forwarded-Port X-Forwarded-Prefix Forwarded X-Real-IP True-Client-IP CF-Connecting-IP Via".split()
    r = replace(REQ, headers=REQ.headers + tuple((k, "192.0.2.2") for k in names))
    d = rig.send(r)
    assert d.client_ip == REQ.peer and d.forwarded == (*REQ.headers, CL)
    rig.edge = EdgePolicy(E, rig.limiter, rig.controls, rig.guard, funnel_overwrites_verified=True)
    assert rig.send(r).client_ip == "192.0.2.2"
    for value in ("192.0.2.1,192.0.2.2", "bad", "::1%1"):
        pair = ("X-Forwarded-For", value)
        for req in (r, REQ):
            assert rig.send(replace(req, headers=(*req.headers, pair))).status == 400


@pytest.mark.parametrize(
    ("path", "count", "scope"),
    [(REQ.target, 30, "ip"), (LOGIN, 5, "login"), (PROTOCOL + "auth", 5, "login")],
)
def test_sliding(rig: Rig, path: str, count: int, scope: str) -> None:
    r = replace(REQ, target=path)
    if path.endswith("/auth"):
        r = replace(r, method="GET", body=b"")
    for _ in range(count):
        assert rig.send(r).allowed
        rig.now += 0.5
    d = rig.send(r)
    delay = 60 - count // 2
    assert d.status == 429 and d.headers == {"Retry-After": str(delay)}
    assert d.guidance == dict(
        limit_scope=scope,
        limit=count,
        window_seconds=60,
        retry_after_seconds=delay,
        message=f"Retry after {delay} seconds.",
    )
    rig.now = 159.99
    assert rig.send(r).headers == {"Retry-After": "1"}
    rig.now = 160
    assert rig.send(r).allowed
    assert rig.send(r).status == 429


def test_flood(rig: Rig) -> None:
    dispatcher = Mock(wraps=Dispatcher())
    for i in range(10000):
        r = replace(REQ, peer=f"192.0.{i // 256}.{i % 256}", body=b"[]")
        with rig.edge.request(r) as d:
            if d.allowed:
                dispatcher.dispatch(r.body, principal=A)
            assert d.status == (400 if i < 120 else 429)
            if i >= 120:
                assert d.guidance["limit_scope"] == "global"
    dispatcher.dispatch.assert_not_called()
    assert rig.limiter.tracked_ips == 120 and len(rig.edge.log) <= 512
    rig.now += 60
    assert rig.send().allowed and rig.limiter.tracked_ips == 1


def test_leases(rig: Rig) -> None:
    leases = [rig.limiter.acquire(REQ.peer) for _ in range(3)]
    with pytest.raises(RuntimeError), rig.edge.request(REQ) as d:
        assert d.allowed
        blocked = rig.send()
        assert blocked.status == 429 and blocked.guidance["limit_scope"] == "concurrent"
        raise RuntimeError
    assert rig.send().allowed
    for lease in leases:
        lease.release()
        lease.release()


def test_redaction(rig: Rig) -> None:
    headers = dict.fromkeys(
        "AuThorization Proxy-Authorization COOKIE set-cookie X-Api-Key X-Auth-Token".split(),
        "hidden",
    )
    assert set(redact_headers(headers).values()) == {MASK}
    url = f"https://user-a:hidden@example.invalid/{E.prefix}/mcp?code=hidden&other=hidden#hidden"
    for text in (
        url,
        "eyJhidden.eyJhidden.hidden",
        "Bearer hidden",
        "sk-hidden",
        "password=hidden",
        '{"client_secret": "hidden value"}',
        "api_key: hidden",
    ):
        assert "hidden" not in redact_text(text, E.prefix)
    assert E.prefix not in redact_url(url, E.prefix)
    assert redact_body("é") == "[REDACTED_BODY bytes=2]"
    data = {
        "nested": [
            headers,
            url,
            {"request_body": "hidden", "response_body": b"hidden", "secret": "hidden"},
        ]
    }
    original = deepcopy(data)
    clean = str(sanitize(data, E.prefix))
    assert data == original and "hidden" not in clean and E.prefix not in clean
    rig.send(
        replace(
            REQ, headers=(*REQ.headers, ("Authorization", "Bearer hidden")), body=b'{"a":"hidden"}'
        )
    )
    assert "hidden" not in str(rig.edge.log)


@pytest.mark.parametrize(
    "raw", [None, b"{", b"{}", b'{"version":2}', b'{"version":1,"marker":"other"}']
)
def test_bad_store(rig: Rig, raw: bytes | None) -> None:
    rig.store.data = raw
    assert rig.send().status == 503
    assert rig.alert.called


def test_schema_and_io(rig: Rig) -> None:
    state = json.loads(rig.store.read())
    for edit in (
        dict(version=True),
        dict(version=2),
        dict(extra=True),
        dict(disabled=["sub-unknown"]),
        dict(failures=False),
        dict(marker="other"),
        dict(marker="KILL"),
        dict(pending=1),
    ):
        rig.store.write(json.dumps(state | edit, sort_keys=True, separators=(",", ":")).encode())
        assert rig.send().status == 503
    rig.store.read = Mock(side_effect=PermissionError)
    assert rig.send().status == 503
    with denied(503):
        rig.controls.lockdown(BOT)
    rig.closed.assert_called_once()


def test_failed_write(rig: Rig) -> None:
    rig.store.write = Mock(side_effect=OSError)
    with denied(503):
        rig.controls.kill(BROKER)
    rig.action.assert_any_call("stop_lanes", None)
    assert rig.send().status == 503


@pytest.mark.parametrize("peer", [OWNER, BOT, BROKER])
@pytest.mark.parametrize(("subject", "other"), [(A, B), (B, A)])
def test_isolation(rig: Rig, peer: PeerCredentials, subject: str, other: str) -> None:
    rig.controls.disable(peer, subject)
    assert rig.controls.log[-1]["event"] == f"DISABLE-{subject}"
    for name in ("disable", "revoke_sessions", "cancel_grants"):
        rig.action.assert_any_call(name, subject)
    c = rig.manager()
    for stage in ("request", "turn", "dispatch"):
        with denied(403):
            c.check_execution(stage, subject)
        c.check_execution(stage, other)
    for p in (BROKER, BOT, PeerCredentials(101)):
        with denied(403):
            c.clear(p, subject)
    c.clear(OWNER, subject)
    c.emergency_check(subject)


@pytest.mark.parametrize("uid", [101, 102, 999, True])
def test_peer(rig: Rig, uid: int) -> None:
    peer = PeerCredentials(uid)
    c = rig.controls
    with denied(403):
        c.disable(peer, A)
    for method in (
        c.kill,
        c.lockdown,
        c.record_secret_detection,
        c.record_billing_signal,
        c.record_accounting_failure,
        c.record_accounting_success,
        c.clear,
    ):
        with denied(403):
            method(peer)
    assert rig.send().allowed and not rig.action.called


@pytest.mark.parametrize(
    "command", ["kill", "lockdown", "record_billing_signal", "record_secret_detection"]
)
def test_stop_reboot_resume(rig: Rig, command: str) -> None:
    old = rig.store.read()
    getattr(rig.controls, command)(BOT)
    assert rig.send().status == 503
    for action in ("invalidate_grants", "checkpoint", "stop_lanes"):
        rig.action.assert_any_call(action, None)
    c = rig.manager()
    for stage in ("request", "turn", "dispatch"):
        with denied(503):
            c.check_execution(stage, A)
    with denied(403):
        c.reopen(OWNER, "once")
    for peer in (BOT, BROKER, PeerCredentials(102)):
        with denied(403):
            c.clear(peer)
    c.clear(OWNER)
    with denied(503):
        c.emergency_check()
    for peer in (BOT, BROKER, PeerCredentials(101)):
        with denied(403):
            c.reopen(peer, "once")
    for ref in ("", " ", "resume-0"):
        with denied(403):
            c.reopen(OWNER, ref)
    c.reopen(OWNER, "once")
    assert rig.send().allowed
    c.kill(BROKER)
    c.clear(OWNER)
    with denied(403):
        rig.manager().reopen(OWNER, "once")
    c.reopen(OWNER, "resume-2")
    assert "resume-2" not in str(rig.alert.call_args_list)
    rig.store.data = old
    assert rig.send().status == 503


def test_accounting(rig: Rig) -> None:
    for _ in range(2):
        rig.controls.record_accounting_failure(BOT)
    rig.controls.record_accounting_success(BOT)
    for _ in range(2):
        rig.manager().record_accounting_failure(BOT)
        assert rig.send().allowed
    rig.manager().record_accounting_failure(BOT)
    assert rig.send().status == 503


@pytest.mark.parametrize(("delay", "closed"), [(9, True), (10, True), (10.01, True), (1, False)])
def test_lockdown(rig: Rig, delay: float, closed: bool) -> None:
    def verify() -> bool:
        rig.now += delay
        return closed

    rig.closed.side_effect = verify
    if closed and delay <= 10:
        rig.controls.lockdown(BROKER)
    else:
        with denied(503):
            rig.controls.lockdown(BROKER)
    for name in ("disable_funnel", "unload_services", "terminate_guests"):
        rig.action.assert_any_call(name, None)
    entry = next(row for row in rig.controls.log if row["event"] == "closure")
    assert entry["elapsed"] == pytest.approx(delay)
    assert entry["verified"] == (closed and delay <= 10)
    rig.alert.assert_any_call(entry)
    assert rig.send().status == 503


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_deadline(rig: Rig, delta: int) -> None:
    for state in (replace(WINDOW, deadline_epoch=501), replace(WINDOW, instance_id="other")):
        with denied(503):
            rig.guard.arm(state)
        with denied(503):
            rig.watchdog().arm(state)
    rig.now = 500 + delta
    assert rig.send().status == (200 if delta < 0 else 503)
    if delta >= 0:
        rig.now = 110
        assert rig.send().status == 503
        rig.close.assert_called_once()


@pytest.mark.parametrize(
    "sample",
    [
        Observation("other", 100),
        Observation("first", 100, 1),
        Observation("first", 100, lost=True),
        Observation("first", 84.99),
        Observation("first", 101),
    ],
)
def test_lost(rig: Rig, sample: Observation) -> None:
    rig.observe.side_effect = None
    rig.observe.return_value = Observation("first", 85)
    rig.guard.check()
    rig.observe.return_value = sample
    assert rig.send().status == 503
    rig.close.assert_called_once()


@pytest.mark.parametrize("fault", ["unarmed", "missing", "corrupt", "unreadable", "restart"])
def test_watch_store(rig: Rig, fault: str) -> None:
    if fault == "unarmed":
        rig.watch_store = MemoryWatchdogStore()
        rig.guard = rig.watchdog()
    elif fault == "missing":
        rig.watch_store.data = None
    elif fault == "corrupt":
        rig.watch_store.data = replace(WINDOW, deadline_epoch=510)
    elif fault == "unreadable":
        rig.watch_store.read = Mock(side_effect=OSError)
    else:
        rig.guard = rig.watchdog()
    for _ in range(2):
        with denied(503):
            rig.guard.check()
    rig.close.assert_called_once()


@pytest.mark.parametrize("surface", SURFACES)
@pytest.mark.parametrize("bad", [None, "", "a" * 63, "g" * 64, "b" * 64])
def test_drift(rig: Rig, surface: str, bad: str | None) -> None:
    expected = dict.fromkeys(SURFACES, "a" * 64)
    observed = expected.copy()
    detector = DriftDetector(expected, lambda: observed, rig.clock, rig.controls, BOT, rig.alert)
    for schedule in ("startup", "minute", "nightly"):
        assert detector.check(schedule) == ()
        rig.now += 60
    assert not rig.alert.called
    if bad is None:
        del observed[surface]
    else:
        observed[surface] = bad
    assert detector.check("minute") == (surface,)
    rig.alert.assert_any_call(dict(schedule="minute", at=rig.now, surfaces=(surface,)))
    assert detector.log[-1]["surfaces"] == (surface,)
    assert json.loads(rig.store.read())["marker"] == "LOCKDOWN"
    rig.closed.assert_called_once()


def test_integration(rig: Rig) -> None:
    h = Harness(Path(":memory:"))
    dispatcher = Mock(wraps=Dispatcher())
    gate = AuthenticatedDispatcher(dispatcher, h.service)

    def action(name: str, subject: str | None) -> None:
        if name == "invalidate_grants":
            h.service.revoke("kill")
        elif name == "revoke_sessions":
            h.service.revoke("disabled", subject)

    rig.action.side_effect = action

    def invoke(external: str) -> int:
        body = json.dumps(dict(tool="list_projects", request_id="1" * 32, arguments={})).encode()
        req = replace(
            REQ, body=body, headers=(*REQ.headers, ("Authorization", "Bearer " + external))
        )
        with rig.edge.request(req) as d:
            if d.allowed:
                rig.controls.emergency_check()
                token = dict(d.forwarded)["Authorization"].removeprefix("Bearer ")
                assert gate.dispatch(req.body, external=token)["ok"]
            return d.status

    ext = h.external()
    assert invoke(ext) == 200
    rig.controls.disable(BOT, A)
    with pytest.raises(Denied):
        invoke(ext)
    assert invoke(h.external(sub="sub-b", sid="two")) == 200
    rig.controls.kill(BROKER)
    assert invoke(ext) == 503
    with denied(403):
        h.service.clearance(B)
    assert dispatcher.dispatch.call_count == 2
    assert ext not in str(rig.edge.log)


def test_trigger_failures_still_contain(rig: Rig) -> None:
    def action(name: str, subject: str | None) -> None:
        if name == "checkpoint":
            raise OSError("hidden")

    rig.action.side_effect = action
    with denied(503):
        rig.controls.lockdown(BOT)
    rig.closed.assert_called_once()
    rig.action.assert_any_call("stop_lanes", None)
    assert "hidden" not in str(rig.controls.log)
    assert rig.send().status == 503


def test_bad_attribution_cannot_skip_expiry(rig: Rig) -> None:
    rig.now = 500
    assert rig.send(replace(REQ, peer="bad")).status == 503
    rig.close.assert_called_once()


def test_drift_provider_failure_and_service_pin(rig: Rig) -> None:
    provider = Mock(side_effect=OSError)
    for peer in (OWNER, PeerCredentials(101)):
        with denied(403):
            DriftDetector({}, provider, rig.clock, rig.controls, peer, rig.alert)
    detector = DriftDetector({}, provider, rig.clock, rig.controls, BROKER, rig.alert)
    assert detector.check("startup") == SURFACES
    rig.closed.assert_called_once()


def test_bad_baseline(rig: Rig) -> None:
    observed = dict.fromkeys(SURFACES, "0" * 64)
    detector = DriftDetector(
        observed | {"listener": ""}, lambda: observed, rig.clock, rig.controls, BROKER, rig.alert
    )
    assert detector.check("nightly") == ("listener",)
    assert rig.send().status == 503


def test_limit_window_and_closure_error(rig: Rig) -> None:
    rig.watch_store = MemoryWatchdogStore()
    guard = rig.watchdog()
    with denied(503):
        guard.arm(replace(WINDOW, deadline_epoch=rig.now + 1801))
    guard.arm(replace(WINDOW, deadline_epoch=rig.now + 1800))
    rig.close.side_effect = [OSError, OSError, None]
    rig.now += 1800
    alert = Mock()
    for count in (1, 2, 3, 3):
        with denied(503):
            guard.check(on_failure=alert)
        assert rig.close.call_count == count
    alert.assert_called_once()


def test_only_a_persistent_window_may_have_no_deadline(rig: Rig) -> None:
    rig.watch_store = MemoryWatchdogStore()
    guard = rig.watchdog()
    for changes in (
        dict(deadline_epoch=None),
        dict(persistent=True),
        dict(deadline_epoch=None, persistent=1),
        dict(deadline_epoch=float("inf"), persistent=True),
        dict(deadline_epoch=float("inf")),
    ):
        with denied(503):
            guard.arm(replace(WINDOW, **changes))
    guard.arm(replace(WINDOW, deadline_epoch=None, persistent=True))
    for _ in range(3):
        rig.now += 86400
        guard.check()
        assert not guard.tripped
    # Everything else still trips it.
    rig.observe.side_effect = [Observation("first", rig.now)]
    rig.now += 16
    with denied(503):
        guard.check()
    assert guard.tripped
    rig.close.assert_called_once()


def test_control_markers_remain_independent(rig: Rig) -> None:
    c = rig.controls
    c.disable(BROKER, A)
    c.disable(OWNER, B)
    c.lockdown(BOT)
    c.kill(BROKER)
    assert json.loads(rig.store.read())["marker"] == "LOCKDOWN"
    c.clear(OWNER, B)
    with denied(503):
        c.emergency_check(B)
    c.clear(OWNER)
    c.reopen(OWNER, "resume-2")
    c.emergency_check(B)
    with denied(403):
        c.emergency_check(A)


@pytest.mark.parametrize(
    "line",
    [
        "password: p@ss,word;123",
        "Cookie: a=1; theme=hunter2; KC=zzz",
        "Set-Cookie: sid=abc; Path=/, other=hunter3",
        'Authorization: Digest username="x", response="hunter2"',
        "Proxy-Authorization: Basic abc, other=x",
        "otp=123456",
        "pin=9999",
        "pwd=hunter2",
        "passphrase=secret phrase",
        "token=a&b,c;d",
        "secret=one&two",
        "username=bob&password-new=hunter2&password-confirm=hunter2",
        "password-new=hunter2",
        "password-confirm=hunter2",
        "password_confirmation=hunter2",
        "password1=hunter2",
        "passwords=hunter2",
        "credential=hunter2",
        "credentials: admin:hunter2",
        "secrets: zzz",
        "tokens: abc",
        "cookies: a=b",
        "session=abc",
        "session_id=abc",
        "session_id=abc123",
        "AUTH_SESSION_ID=abc",
        "JSESSIONID=abc",
        "Mcp-Session-Id: abc123",
        "secret_key_base=abc",
        "refresh_token_2=abc",
        "privateKey=abc",
        "privatekey=abc",
        '"privateKey": "abc"',
        '"clientKey": "abc"',
        "accessKey=abc",
        "signingkey=abc",
        "sshkey=abc",
        "masterkey: abc",
        "encryptionKey=abc",
        "smscode=123456",
        "verificationCode=123456",
        "private_key_pem=abc",
        "signing_key_id=abc",
        "keys=abc",
        "ssh-keys: abc",
        "backup_codes: abc",
        "recovery_codes=abc",
        "requestState=abc",
        "clientSigs-v2=abc",
        "privateKeyPem=abc",
        "privatekeypem=abc",
        "signingKeyId=abc",
        "keyId=abc",
        "keyid=abc",
        "codeVerifier=abc",
        "codeverifier=abc",
        "keyMaterial=abc",
        "keyfile=abc",
        "sigValue=abc",
        "stateParam=abc",
        "key2=abc",
        "keys2=abc",
        "code1=abc",
    ],
)
def test_whole_line_redaction(line: str) -> None:
    assert redact_text(f"before\n{line}\r\nafter") == f"before\n{MASK}\r\nafter"
    assert sanitize({"note": line}) == {"note": MASK}


def test_sensitive_dict_keys_and_headers() -> None:
    fields = {
        "privateKey": "abc",
        "keys": "abc",
        "backup_codes": "abc",
        "smscode": "123456",
        "privateKeyPem": "abc",
        "codeVerifier": "abc",
        "keyId": "abc",
    }
    assert sanitize(fields) == dict.fromkeys(fields, MASK)
    assert redact_headers(fields) == dict.fromkeys(fields, MASK)


@pytest.mark.parametrize(
    "name",
    """status_code statusCode STATUS_CODE status-code http_status_code HTTPStatusCode statuscode
    error_code errorCode error_codes exit_code exitCode exitcode return_code returncode
    keyboard keyboards keyboard_layout keyboardLayout statement statements statement_id""".split(),
)
def test_benign_names_stay_readable(name: str) -> None:
    assert redact_text(f"{name}=value") == f"{name}=value"
    assert sanitize({name: 503}) == {name: 503}
    assert redact_headers({name: "value"}) == {name: "value"}


@pytest.mark.parametrize("name", ["status_code", "statement", "keyboard"])
def test_benign_names_never_excuse_their_neighbours(name: str) -> None:
    for value in ("Bearer hidden", "eyJhidden.eyJhidden.hidden", "sk-hidden", "ghp_hidden"):
        assert "hidden" not in redact_text(f"{name}={value}")
        assert "hidden" not in str(sanitize({name: value}))
    assert redact_text(f"{name}=1&apiKey=hidden") == MASK
    assert sanitize({name: {"auth_code": "hidden"}}) == {name: {"auth_code": MASK}}


@pytest.mark.parametrize(
    "name",
    """privateKeyPem privatekeypem signingKeyId keyId keyid codeVerifier codeverifier keyMaterial
    keyfile sigValue sigvalue stateParam stateparam oauth_state oauthState auth_code authCode apiKey
    apikey key code state sig myKey my_code my_state clientSig zip_code smscode
    status_code_verifier statusCodeVerifier status_code_key error_code_state key_status_code
    exit_codeword keyboard_key keyboardKey statementKey statement_code softwareStatement
    software_statement client_secret_status_code sshKEYs KEYs sTate myCODEs
    sshKEYs_status_code statementKEYs""".split(),
)
def test_secret_bearing_names_stay_masked(name: str) -> None:
    assert redact_text(f"{name}=hidden") == MASK
    assert sanitize({name: "hidden"}) == {name: MASK}
    assert redact_headers({name: "hidden"}) == {name: MASK}


def test_preserve_non_sensitive_assignments() -> None:
    assert redact_text("username=bob&theme=blue") == "username=bob&theme=blue"


@pytest.mark.parametrize(
    "url",
    [
        "postgres://admin:hunter2@db.invalid/x",
        "wss://u:p@ws.invalid/x",
        "//u:p@h.invalid/x",
        "redis+tls://u:p@cache.invalid/x",
        "redis://u:secret=123@cache.invalid/x",
        "postgres://u:p'ass@db.invalid/x",
    ],
)
def test_url_credentials(url: str) -> None:
    assert redact_text(url) == url.split("//")[0] + "//" + url.split("@")[1]


def test_credential_fields() -> None:
    fields = {"otp": "123456", "pwd": "x", "pass": "x", "auth": "x", "jwt": "x"}
    assert sanitize(fields) == dict.fromkeys(fields, MASK)
    fields.update(
        dict.fromkeys("totp mfa_code pin passphrase cookie set-cookie authorization".split(), "x")
    )
    assert sanitize(fields) == dict.fromkeys(fields, MASK)
    for name in fields:
        assert redact_text(f"{name}=x") == MASK


@pytest.mark.parametrize("count", [4000, 10000])
def test_redaction_time(count: int) -> None:
    value = "a-" * count
    start = perf_counter()
    assert redact_text(value) == value
    assert perf_counter() - start < 0.5


@pytest.mark.parametrize("mode", ["kill", "lockdown", "corrupt"])
def test_denials_preserve_control_history(rig: Rig, mode: str) -> None:
    c = rig.controls
    c.kill(BOT)
    if mode != "kill":
        c.lockdown(BOT)
        assert {"LOCKDOWN", "closure"} <= {e["event"] for e in c.log}
    assert any(e["event"] == "KILL" for e in c.log)
    if mode == "corrupt":
        rig.store.data = None
        rig.alert.reset_mock()
        assert rig.send().status == 503
        rig.alert.assert_called_once_with(dict(event="denied", reason="state", status=503))
    history = list(c.log)
    rig.alert.reset_mock()
    for _ in range(600):
        assert rig.send().status == 503
    rig.alert.assert_not_called()
    assert list(c.log) == history
    assert c.execution_denials == 600 + int(mode == "corrupt")


@pytest.mark.parametrize("operation", ["read", "write"])
def test_disable_storage_failure(rig: Rig, operation: str) -> None:
    setattr(rig.store, operation, Mock(side_effect=OSError))
    with denied(503):
        rig.controls.disable(BOT, A)
    for hook in ("disable", "revoke_sessions", "cancel_grants"):
        rig.action.assert_any_call(hook, A)
    rig.alert.assert_any_call(dict(event=f"DISABLE-{A}", persisted=False))
    assert rig.send().status == 503


def test_failed_kill_escalates(rig: Rig) -> None:
    rig.store.write = Mock(side_effect=OSError)
    with denied(503):
        rig.controls.kill(BOT)
    rig.alert.assert_any_call(dict(event="KILL", persisted=False))
    rig.action.assert_any_call("disable_funnel", None)
    rig.closed.assert_called_once()


def test_edge_closure_retry_alert(rig: Rig) -> None:
    rig.close.side_effect = [OSError, OSError, None]
    rig.now = 500
    for count in (1, 2, 3, 3):
        assert rig.send().status == 503
        assert rig.close.call_count == count
        rig.alert.assert_called_once_with(dict(event="watchdog_closure_failed"))
        rig.now = 100


@pytest.mark.parametrize("previous", [100, 200])
def test_watchdog_rollback(rig: Rig, previous: int) -> None:
    if previous > 100:
        rig.now = previous
        assert rig.send().allowed
    rig.now = previous - 1
    assert rig.send().status == 503
    rig.now = 300
    assert rig.send().status == 503
    rig.close.assert_called_once()


@pytest.mark.parametrize(("path", "limit"), [(LOGIN, 5), (REQ.target, 30)])
def test_ipv6_prefix(rig: Rig, path: str, limit: int) -> None:
    rig.edge = EdgePolicy(E, rig.limiter, rig.controls, rig.guard, funnel_overwrites_verified=True)
    for i in range(limit + 1):
        headers = (*REQ.headers, ("X-Forwarded-For", f"2001:db8:1:2::{i}"))
        assert rig.send(replace(REQ, target=path, headers=headers)).status == (
            200 if i < limit else 429
        )
    headers = (*REQ.headers, ("X-Forwarded-For", "2001:db8:1:3::1"))
    assert rig.send(replace(REQ, target=path, headers=headers)).allowed


def test_verified_requires_forwarded_for(rig: Rig) -> None:
    rig.edge = EdgePolicy(E, rig.limiter, rig.controls, rig.guard, funnel_overwrites_verified=True)
    assert rig.send().status == 400


def test_upstream_headers(rig: Rig) -> None:
    names = (
        "X-Original-URL X-Rewrite-URL X-HTTP-Method-Override X-Client-IP "
        "X-Cluster-Client-IP X-Original-Forwarded-For X-Forwarded Fastly-Client-IP "
        "X-Envoy-External-Address Tailscale-User-Login X-Original-Host X-Host Expect "
        "X-Forwarded-Custom"
    ).split()
    headers = REQ.headers + tuple((name, "hidden") for name in names)
    assert rig.send(replace(REQ, headers=headers)).forwarded == (*REQ.headers, CL)


def test_get_body(rig: Rig) -> None:
    r = replace(REQ, target=RFC, method="GET")
    assert rig.send(r).status == 400
    assert rig.send(replace(r, headers=(HOST, CL))).status == 400
    assert rig.send(replace(r, headers=(HOST, CL), body=b"")).status == 400
    assert rig.send(replace(r, headers=(HOST, ("Content-Length", "0")), body=b"")).allowed


def test_grant_urn(rig: Rig) -> None:
    grants = ["authorization_code", "urn:ietf:params:oauth:grant-type:token-exchange"]
    assert rig.edge.discovery({"grant_types_supported": grants})["grant_types_supported"] == grants


def test_drift_clock_error(rig: Rig) -> None:
    expected = dict.fromkeys(SURFACES, "a" * 64)
    detector = DriftDetector(
        expected, lambda: expected, Mock(side_effect=OSError), rig.controls, BOT, rig.alert
    )
    assert detector.check("minute") == SURFACES
    assert json.loads(rig.store.read())["marker"] == "LOCKDOWN"
    rig.closed.assert_called_once()
    rig.alert.assert_any_call(dict(schedule="minute", at=None, surfaces=SURFACES))


def test_shared_clock_failure_still_contains(rig: Rig) -> None:
    rig.clock = Mock(side_effect=OSError)
    controls = rig.manager()
    expected = dict.fromkeys(SURFACES, "a" * 64)
    detector = DriftDetector(expected, lambda: expected, rig.clock, controls, BOT, rig.alert)
    with denied(503):
        detector.check("minute")
    assert json.loads(rig.store.read())["marker"] == "LOCKDOWN"
    rig.action.assert_any_call("disable_funnel", None)
    rig.alert.assert_any_call(dict(event="closure", elapsed=None, verified=False))

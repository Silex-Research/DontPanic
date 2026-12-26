"""Entirely offline signed acceptance fixtures for the two broker principals."""

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa, utils

from dontpanic_orchestrate.muse_broker.authz_service import (
    AuthenticatedDispatcher,
    AuthorizationService,
)
from dontpanic_orchestrate.muse_broker.capability_tokens import Capabilities, KeyRing, derive_scope
from dontpanic_orchestrate.muse_broker.dispatcher import Dispatcher
from dontpanic_orchestrate.muse_broker.fake_backend import FakeBackend
from dontpanic_orchestrate.muse_broker.oauth_boundary import (
    Authorization,
    CIMDPolicy,
    DCRPolicy,
    Denied,
    Endpoints,
    encode,
)
from dontpanic_orchestrate.muse_broker.oidc_verifier import Claims, OIDCVerifier, lifetime

A, B = "user-a", "user-b"
E = Endpoints("https://resource.invalid", encode(bytes(32)))
CB = "https://callback.invalid/code"
ALLOWED = frozenset({CB})
TOOLS = frozenset({"start_task", "task_result", "list_projects", "my_usage"})
D = "a" * 64
UID = 101
generate = ed25519.Ed25519PrivateKey.generate


@contextmanager
def denied(status: int) -> Iterator[None]:
    with pytest.raises(Denied) as exc:
        yield
    assert exc.value.status == status


def compact(header: Claims | bytes, claims: Claims | bytes, key: Any) -> str:
    body = ".".join(
        encode(v if isinstance(v, bytes) else json.dumps(v).encode()) for v in (header, claims)
    )
    if isinstance(key, rsa.RSAPrivateKey):
        sig = key.sign(body.encode(), padding.PKCS1v15(), hashes.SHA256())
    elif isinstance(key, ec.EllipticCurvePrivateKey):
        pair = utils.decode_dss_signature(key.sign(body.encode(), ec.ECDSA(hashes.SHA256())))
        sig = b"".join(n.to_bytes(32, "big") for n in pair)
    else:
        sig = key.sign(body.encode())
    return body + "." + encode(sig)


class Harness:
    def __init__(self, path: Path) -> None:
        self.now = 10000
        self.path = path
        self.key = generate()
        self.internal = generate()
        self.ring = KeyRing("first", self.internal, self.clock)
        self.caps = Capabilities(self.ring, E.resource)
        self.intro = Mock(return_value={"active": True})
        self.subjects = {(E.issuer, "sub-a"): A, (E.issuer, "sub-b"): B}
        self.verifier = self.make_verifier(
            dict(kty="OKP", crv="Ed25519", x=encode(self.key.public_key().public_bytes_raw()))
        )
        self.service = self.restart()

    def clock(self) -> int:
        return self.now

    def make_verifier(self, key: Claims, typ: str = "at+jwt") -> OIDCVerifier:
        return OIDCVerifier(
            E,
            {"keys": [key | {"kid": "external"}]},
            self.subjects,
            {"client": TOOLS, "other": TOOLS},
            introspect=self.intro,
            clearance=lambda p: self.service.clearance(p),
            session_guard=lambda *args: self.service._guard_session(*args),
            approved_acr=frozenset({"two"}),
            clock=self.clock,
            typ=typ,
        )

    def restart(self) -> AuthorizationService:
        return AuthorizationService(
            self.caps,
            self.verifier,
            database=str(self.path),
            worker_uids={A: UID, B: 102},
            enabled=TOOLS,
            policy={A: TOOLS, B: TOOLS - {"my_usage"}},
            operations={A: frozenset({"model", "git"}), B: frozenset({"model"})},
        )

    def claims(self, **extra: Any) -> Claims:
        return (
            dict(
                iss=E.issuer,
                aud=E.resource,
                sub="sub-a",
                sid="one",
                client_id="client",
                scope="kids.tools",
                iat=self.now,
                nbf=self.now,
                exp=self.now + 300,
                acr="two",
                amr=["pwd", "otp"],
            )
            | extra
        )

    def external(self, **extra: Any) -> str:
        return compact(
            dict(alg="EdDSA", kid="external", typ="at+jwt"), self.claims(**extra), self.key
        )

    def login(self, **extra: Any) -> str:
        return self.service.login(
            self.external(**extra), ("start_task", "task_result", "list_projects")
        )

    def queued(self, sequence: tuple[str, ...] = ("model",)) -> str:
        return self.service.submit(self.login(), "project", "thread", sequence)

    def running(self) -> tuple[str, str, str]:
        job = self.queued()
        worker = self.service.start_worker(job, caller_uid=UID)
        return job, worker, self.service.issue_step(worker, job, 1, "model", D, caller_uid=UID)

    def forged(self, token: str, **extra: Any) -> str:
        return compact(
            dict(kid="first", alg="EdDSA", typ="JWT"),
            self.caps.verify(token) | extra,
            self.internal,
        )


@pytest.fixture
def h(tmp_path: Path) -> Harness:
    return Harness(tmp_path / "state.db")


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_boundary(h: Harness, delta: int) -> None:
    ext = h.external()
    internal = h.login()
    h.now += 300 + delta
    for verify, token in ((h.verifier.verify, ext), (h.caps.verify, internal)):
        if delta < 0:
            verify(token)
        else:
            with pytest.raises(Denied) as exc:
                verify(token)
            assert exc.value.status == 401


@pytest.mark.parametrize("duration", [0, 301, 600, 601])
def test_lifetime(h: Harness, duration: int) -> None:
    exp = h.now + duration
    with pytest.raises(Denied):
        lifetime(h.now, h.now, exp, h.now)
    with pytest.raises(Denied):
        h.service.login(h.external(exp=exp), ("start_task",))
    with pytest.raises(Denied):
        h.verifier.verify(h.external(exp=exp))
    with pytest.raises(Denied):
        h.caps.issue(
            A,
            E.resource,
            ("start_task",),
            0,
            exp,
            ttl=duration,
            external_sid="one",
            client_id="client",
        )
    with pytest.raises(Denied):
        h.caps.verify(h.forged(h.login(), exp=exp))


def test_clamp(h: Harness) -> None:
    assert h.caps.verify(h.login(exp=h.now + 4))["exp"] == h.now + 4
    worker = h.caps.issue(
        A, "kids-user-a", ("model",), 0, h.now + 9, project_id="p", thread_id="t", job_id="j"
    )
    assert h.caps.verify(worker)["exp"] == h.now + 9


@pytest.mark.parametrize(
    "change",
    [
        dict(sub="sub-unknown"),
        dict(sub=""),
        dict(iss="other"),
        dict(aud="other"),
        dict(aud=[E.resource, "other"]),
        dict(aud=[E.resource]),
        dict(client_id="bad"),
        dict(azp="other"),
        dict(scope="*"),
        dict(scope="other"),
        dict(sid=""),
        dict(nbf=10001),
        dict(iat=True),
        dict(exp=None),
        dict(amr=["pwd"]),
        dict(acr="one"),
        dict(amr=None),
    ],
)
def test_external_denied(h: Harness, change: Claims) -> None:
    h.subjects[E.issuer, "sub-unknown"] = A
    with pytest.raises(Denied) as exc:
        h.verifier.verify(h.external(**change))
    if change.get("sub") == "sub-unknown":
        assert exc.value.status == 403


@pytest.mark.parametrize(
    "header",
    [
        {},
        {"alg": "none"},
        {"alg": "HS256"},
        {"alg": "ES256"},
        {"kid": "other"},
        {"kid": None},
        {"typ": None},
        {"typ": "JWT"},
        b'{"alg":"EdDSA","alg":"EdDSA","kid":"external","typ":"at+jwt"}',
    ],
)
def test_header(h: Harness, header: Claims | bytes) -> None:
    base = dict(kid="external", typ="at+jwt", alg="EdDSA")
    bad = header if isinstance(header, bytes) or not header else base | header
    with pytest.raises(Denied) as exc:
        h.verifier.verify(compact(bad, h.claims(), h.key))
    assert exc.value.status == 401


def test_invalid_credentials(h: Harness) -> None:
    head = dict(kid="external", typ="at+jwt", alg="EdDSA")
    for token in (
        "x.y.z",
        "",
        compact(head, h.claims(), generate()),
        compact(head, b"{", h.key),
        compact(head, json.dumps(h.claims()).encode()[:-1] + b',"sub":"sub-a"}', h.key),
    ):
        with pytest.raises(Denied) as exc:
            h.verifier.verify(token)
        assert exc.value.status == 401


def test_other_pins(h: Harness) -> None:
    def b(n: int) -> str:
        return encode(n.to_bytes((n.bit_length() + 7) // 8, "big"))

    r = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    p = r.public_key().public_numbers()
    e = ec.generate_private_key(ec.SECP256R1())
    q = e.public_key().public_numbers()
    for alg, key, jwk in [
        ("RS256", r, dict(kty="RSA", e=b(p.e), n=b(p.n))),
        ("ES256", e, dict(kty="EC", crv="P-256", x=b(q.x), y=b(q.y))),
    ]:
        verifier = h.make_verifier(jwk, "JWT")
        assert (
            verifier.verify(
                compact(dict(alg=alg, typ="JWT", kid="external"), h.claims(), key)
            ).principal
            == A
        )


def test_refresh(h: Harness) -> None:
    def refresh(**change: Any) -> str:
        c = h.claims()
        del c["amr"], c["acr"]
        return compact(dict(kid="external", typ="at+jwt", alg="EdDSA"), c | change, h.key)

    with pytest.raises(Denied):
        h.verifier.verify(refresh())
    h.login()
    h.now += 301
    assert h.verifier.verify(refresh()).principal == A
    for change in [
        dict(sid="two"),
        dict(sub="sub-b"),
        dict(client_id="other"),
        dict(acr="one"),
        dict(amr=["pwd"]),
    ]:
        with pytest.raises(Denied):
            h.verifier.verify(refresh(**change))
    h.now += 600
    with denied(401):
        h.verifier.verify(refresh())


def test_absolute_expiry(h: Harness) -> None:
    h.login()
    for _ in range(5):
        h.now += 300
        h.login()
    h.now += 300
    with denied(401):
        h.login()
    with denied(401):
        h.login(sid="new", auth_time=h.now - 1800)
    h.login(sid="fresh")


@pytest.mark.parametrize(
    "info", [{"active": False}, {"active": True, "sub": "sub-b"}, None, OSError()]
)
def test_introspection(h: Harness, info: Any) -> None:
    cap = h.login()
    if isinstance(info, Exception):
        h.intro.side_effect = info
    else:
        h.intro.return_value = info
    with denied(503 if isinstance(info, Exception) else 401):
        h.service.submit(cap, "p", "t", ("model",))


def test_two_sessions(h: Harness) -> None:
    ids = set()
    for sub in ("sub-a", "sub-b"):
        for sid in ("one", "two"):
            token = h.login(sub=sub, sid=sid)
            c = h.service.check(token, "start_task", D, external_sid=sid)
            ids.add(c["sid"])
            for changes in [
                dict(client_id="other"),
                dict(external_sid="other"),
                dict(sub=B if sub == "sub-a" else A),
                dict(sid="other"),
                dict(epoch=1),
                dict(nbf=h.now + 1),
                dict(scope=["*"]),
            ]:
                with pytest.raises(Denied):
                    h.service.check(h.forged(token, **changes), "start_task", D)
    assert len(ids) == 4
    for scope in [("*",), ("user-b:ask",), ("my_usage",)]:
        with pytest.raises(Denied):
            h.service.login(h.external(sub="sub-b"), scope)
    for source in range(4):
        groups = [("ask",)] * 4
        groups[source] = ("other",)
        with pytest.raises(Denied):
            derive_scope(*groups)


@pytest.mark.parametrize("queued", [True, False])
def test_idle_and_long_call(h: Harness, queued: bool) -> None:
    s = h.service
    original = h.login()
    job = s.submit(original, "p", "t", ("model",))
    if queued:
        h.now += 601
    worker = s.start_worker(job, caller_uid=UID)
    bot = s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    s.redeem(bot, D)
    for _ in range(3):
        h.now += 240
        previous = worker
        worker = s.renew(worker, job, caller_uid=UID)
        with pytest.raises(Denied):
            s.renew(previous, job, caller_uid=UID)
        with pytest.raises(Denied):
            s.redeem(bot, D)
    s.finish(worker, job, "done", caller_uid=UID)
    with pytest.raises(Denied):
        s.read_result(original, job)
    with pytest.raises(Denied):
        s.read_result(h.login(sub="sub-b", sid="two"), job)
    assert s.read_result(h.login(sid="two"), job) == "done"


@pytest.mark.parametrize(
    "reason", ["logout", "disabled", "refresh_replay", "kill", "outage", "budget"]
)
def test_stop(h: Harness, reason: str) -> None:
    s = h.service
    job, w, b = h.running()
    other = h.queued()
    active = h.login()
    if reason == "outage":
        s.set_available(False)
    elif reason == "budget":
        s.exhaust(A)
    else:
        s.revoke(reason, None if reason == "kill" else A)
    status = 503 if reason == "outage" else 403
    for service in [s] if reason == "outage" else [s, h.restart()]:
        with denied(status):
            service.check(active, "start_task", D)
        with denied(status):
            service.start_worker(other, caller_uid=UID)
        with denied(status):
            service.renew(w, job, caller_uid=UID)
        with denied(status):
            service.issue_step(w, job, 1, "model", D, caller_uid=UID)
        with denied(status):
            service.check(b, "model", D)
        with denied(status):
            service.redeem(b, D)
    if reason == "budget":
        with denied(403):
            s.submit(h.login(), "p", "t", ("model",))
    elif reason in ("logout", "disabled", "refresh_replay"):
        h.login(sub="sub-b")
    else:
        with denied(status):
            h.login()


def test_atomic_redeem(h: Harness) -> None:
    job, w, b = h.running()
    s = h.service
    for _ in range(2):
        s.check(b, "model", D)
        s.check(w, "model", D, caller_uid=UID)
    for bad in (w, h.login()):
        with pytest.raises(Denied):
            s.redeem(bad, D)
    with pytest.raises(Denied):
        s.redeem(b, "b" * 64)
    with pytest.raises(Denied):
        s.check(b, "model", "b" * 64)

    downstream = Mock()
    services = (s, h.restart())

    def dispatch(index: int) -> None:
        try:
            services[index % 2].redeem(b, D)
        except Denied as exc:
            assert str(exc) == "replay"
            assert exc.status == 403
        else:
            downstream(job, D)

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(dispatch, range(8)))
    downstream.assert_called_once_with(job, D)
    with pytest.raises(Denied, match="replay"):
        h.restart().redeem(b, D)
    with pytest.raises(Denied):
        s.check(b, "model", D)
    s.finish(w, job, "ok", caller_uid=UID)


def test_order_and_binding(h: Harness) -> None:
    s = h.service
    job = h.queued(("model", "git"))
    w = s.start_worker(job, caller_uid=UID)
    for change in [
        dict(project_id="wrong"),
        dict(thread_id="wrong"),
        dict(sid="wrong"),
        dict(job_id="wrong"),
        dict(aud="kids-user-b"),
        dict(scope=["git"]),
        dict(epoch=1),
        dict(jti="other"),
    ]:
        with pytest.raises(Denied):
            s.renew(h.forged(w, **change), job, caller_uid=UID)
    for turn, op, uid in [(2, "git", UID), (1, "git", UID), (1, "model", 102)]:
        with pytest.raises(Denied):
            s.issue_step(w, job, turn, op, D, caller_uid=uid)
    with pytest.raises(Denied):
        s.renew(w, job, caller_uid=102)
    b = s.issue_step(w, job, 1, "model", D, caller_uid=UID)
    for turn in (1, 2):
        with pytest.raises(Denied):
            s.issue_step(w, job, turn, "model" if turn == 1 else "git", D, caller_uid=UID)
    s.redeem(b, D)
    with pytest.raises(Denied):
        s.issue_step(w, job, 1, "model", D, caller_uid=UID)
    s.redeem(s.issue_step(w, job, 2, "git", D, caller_uid=UID), D)


def test_rotation(h: Harness) -> None:
    old = h.login()
    with pytest.raises(Denied):
        h.ring.rotate("new", generate(), 301)
    h.ring.rotate("new", generate(), 10)
    new = h.login()
    h.now += 9
    h.caps.verify(old)
    h.now += 1
    with pytest.raises(Denied):
        h.caps.verify(old)
    h.caps.verify(new)
    h.ring.remove("new")
    with pytest.raises(Denied):
        h.caps.verify(new)


def test_discovery_and_exchange() -> None:
    assert (
        E.challenge()
        == f'Bearer resource_metadata="{E.origin}/.well-known/oauth-protected-resource/{E.prefix}/mcp", scope="kids.tools"'
    )
    assert E.metadata() == dict(
        resource=f"{E.origin}/{E.prefix}/mcp",
        authorization_servers=[f"{E.origin}/{E.prefix}/realms/silex-kids"],
        scopes_supported=["kids.tools"],
        bearer_methods_supported=["header"],
    )
    for origin in (
        "http://resource.invalid",
        "https://resource.invalid:8443",
        "https://resource.invalid:443",
        "https://resource.invalid/path",
        "https://resource.invalid/",
    ):
        with pytest.raises(Denied):
            Endpoints(origin)
    verifier, challenge = Authorization.pkce()
    tx = Authorization(E, CB, ALLOWED, challenge, method="S256", resources=(E.resource,))
    for bad in ("http" + CB[5:], CB + "#", CB + "/*", CB + "/", CB.replace("callback", "other")):
        with pytest.raises(Denied):
            Authorization(E, bad, ALLOWED, challenge, method="S256")
        with pytest.raises(Denied):
            tx.exchange(tx.state, bad, verifier)
    for resources in [("other",), (E.resource, E.resource), (E.resource, "other")]:
        with pytest.raises(Denied):
            Authorization(E, CB, ALLOWED, challenge, method="S256", resources=resources)
        with pytest.raises(Denied):
            tx.exchange(tx.state, CB, verifier, resources=resources)
    for options in [
        dict(method="plain"),
        dict(response_type="token"),
        dict(scope="kids.tools offline_access"),
    ]:
        with pytest.raises(Denied):
            Authorization(E, CB, ALLOWED, challenge, **({"method": "S256"} | options))
    for grant in (
        "implicit",
        "client_credentials",
        "password",
        "offline_access",
        "service_account",
    ):
        with pytest.raises(Denied):
            tx.exchange(tx.state, CB, verifier, grant_type=grant)
    with pytest.raises(Denied):
        tx.exchange(tx.state, CB, Authorization.pkce()[0])
    with pytest.raises(Denied):
        tx.exchange(Authorization(E, CB, ALLOWED, challenge, method="S256").state, CB, verifier)
    tx.exchange(tx.state, CB, verifier)
    with pytest.raises(Denied):
        tx.exchange(tx.state, CB, verifier)


def client_metadata() -> Claims:
    return {
        "redirect_uris": [CB],
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code"],
        "scope": "kids.tools",
        "response_types": ["code"],
    }


def test_registration(h: Harness) -> None:
    alert = Mock()
    policy = DCRPolicy(ALLOWED, alert, hourly_cap=2, clock=h.clock)
    data = client_metadata()
    with pytest.raises(Denied):
        policy.register(data)
    for owner, duration in [(False, 1), (True, 601), (True, 0)]:
        with pytest.raises(Denied):
            policy.open_window(duration, owner=owner)
    policy.open_window(600, owner=True)
    for change in [
        dict(redirect_uris=[CB + "/"]),
        dict(scope="offline_access"),
        dict(grant_types=["password"]),
        {"token_endpoint_auth_method": "private_key_jwt"},
    ]:
        with pytest.raises(Denied):
            policy.register(data | change)
    policy.register(data)
    h.now += 600
    with pytest.raises(Denied):
        policy.register(data)
    policy.open_window(60, owner=True)
    policy.register(data)
    with pytest.raises(Denied):
        policy.register(data)
    assert alert.call_count == 2


def test_cimd() -> None:
    client = "https://client.invalid/id"
    data = client_metadata() | dict(client_id=client)
    reviewed = frozenset({client})
    public = ("2001:4860:4860::8888",)
    with pytest.raises(Denied):
        CIMDPolicy(ALLOWED, reviewed).validate(client, data, addresses=public, redirected=False)
    policy = CIMDPolicy(ALLOWED, reviewed, True)
    policy.validate(client, data, addresses=public, redirected=False)
    for change in [
        dict(client_id=CB),
        dict(redirect_uris=[CB + "/"]),
        dict(grant_types=["password"]),
        dict(grant_types=["client_credentials"]),
        dict(grant_types=["authorization_code", "implicit"]),
        dict(response_types=["token"]),
        dict(scope="kids.tools offline_access"),
        {"token_endpoint_auth_method": "client_secret_post"},
        dict(extra=True),
    ]:
        with pytest.raises(Denied):
            policy.validate(client, data | change, addresses=public, redirected=False)
    with pytest.raises(Denied):
        policy.validate(client, data, addresses=public, redirected=True)
    for address in (
        "127.0.0.1",
        "10.0.0.1",
        "::",
        "::1",
        "169.254.1.1",
        "224.0.0.1",
        "240.0.0.1",
        "fe80::1",
    ):
        with pytest.raises(Denied):
            policy.validate(client, data, addresses=public + (address,), redirected=False)
    for host in ("127.0.0.1", "[::1]", "service.local", "service.internal", "local" + "host"):
        url = f"https://{host}/id"
        with pytest.raises(Denied):
            CIMDPolicy(ALLOWED, frozenset({url}), True).validate(
                url, data | dict(client_id=url), addresses=public, redirected=False
            )


def test_dispatch(h: Harness) -> None:
    backend = Mock(wraps=FakeBackend())
    dispatcher = Mock(wraps=Dispatcher(backend))
    gate = AuthenticatedDispatcher(dispatcher, h.service)

    def raw(tool: str, **extra: Any) -> str:
        return json.dumps(dict(tool=tool, arguments={}, request_id="1" * 32) | extra)

    ext = h.external()
    cap = h.login()
    sid = h.caps.verify(cap)["sid"]
    assert gate.dispatch(raw("list_projects"), external=ext)["ok"]
    assert gate.dispatch(raw("list_projects"), interactive=cap, session_id=sid)["ok"]
    assert backend.call.call_args.args[0] == A
    backend.reset_mock()
    dispatcher.reset_mock()
    for body in ("{", raw("unknown"), raw("list_projects")):
        with denied(401):
            gate.dispatch(body, external="garbage")
        with denied(401):
            gate.dispatch(body, interactive="garbage", session_id=sid)
        with denied(403):
            gate.dispatch(body, external=h.external(sub="sub-unknown"))
    with denied(400):
        gate.dispatch("{", external=ext)
    for auth, status in [
        ({}, 401),
        (dict(external=h.external(sub="sub-b")), 403),
        (dict(interactive=cap, session_id=sid), 403),
        (dict(external=ext, interactive=cap), 401),
    ]:
        with denied(status):
            gate.dispatch(raw("my_usage"), **auth)
    with pytest.raises(Denied):
        gate.dispatch(raw("list_projects", principal=B), external=ext)
    with pytest.raises(Denied):
        gate.dispatch(raw("list_projects"), interactive=h.login(sub="sub-b"), session_id=sid)
    h.now += 300
    for auth in [dict(external=ext), dict(interactive=cap, session_id=sid)]:
        with denied(401):
            gate.dispatch(raw("list_projects"), **auth)
    new = h.login(sid="two")
    h.service.revoke("logout", A)
    for auth in [
        dict(external=h.external()),
        dict(interactive=new, session_id=h.caps.verify(new)["sid"]),
    ]:
        with pytest.raises(Denied):
            gate.dispatch(raw("list_projects"), **auth)
    dispatcher.dispatch.assert_not_called()
    backend.call.assert_not_called()


@pytest.mark.parametrize("reason", ["disabled", "logout", "kill", "refresh_replay"])
def test_stop_before_next_turn_and_discard_late_results(h: Harness, reason: str) -> None:
    service = h.service
    job, worker, bot = h.running()
    service.redeem(bot, D)
    second = h.queued(("model", "git"))
    another = service.start_worker(second, caller_uid=UID)
    service.redeem(service.issue_step(another, second, 1, "model", D, caller_uid=UID), D)
    service.revoke(reason, None if reason == "kill" else A)
    with pytest.raises(Denied):
        service.finish(worker, job, "late", caller_uid=UID)
    with pytest.raises(Denied):
        service.issue_step(another, second, 2, "git", D, caller_uid=UID)
    if reason == "kill":
        with pytest.raises(Denied):
            h.login(sub="sub-b")


def test_durable_limits(h: Harness) -> None:
    with pytest.raises(Denied):
        h.queued(("model",) * 41)
    with pytest.raises(Denied):
        h.service.submit(h.login(sub="sub-b"), "p", "t", ("git",))
    job = h.queued()
    h.now += 86400
    with pytest.raises(Denied):
        h.restart().start_worker(job, caller_uid=UID)
    active = h.service.submit(h.login(sid="new"), "p", "t", ("model",))
    worker = h.service.start_worker(active, caller_uid=UID)
    for _ in range(7):
        h.now += 250
        worker = h.service.renew(worker, active, caller_uid=UID)
    assert h.caps.verify(worker)["exp"] == h.now + 50
    h.now += 50
    with pytest.raises(Denied):
        h.service.renew(worker, active, caller_uid=UID)


def test_external_clearance_fails_closed(h: Harness) -> None:
    job, worker, bot = h.running()
    hook = Mock(side_effect=OSError())
    h.verifier._clearance = hook
    for attempt in [
        lambda: h.verifier.verify(h.external()),
        lambda: h.service.redeem(bot, D),
        lambda: h.service.renew(worker, job, caller_uid=UID),
    ]:
        with pytest.raises(Denied) as exc:
            attempt()
        assert exc.value.status == 503
    hook.side_effect = None
    hook.return_value = 1
    with pytest.raises(Denied):
        h.service.redeem(bot, D)


def test_transport_session_binding(h: Harness) -> None:
    sid = h.caps.verify(h.login())["sid"]
    dispatcher = Mock(wraps=Dispatcher(FakeBackend()))
    gate = AuthenticatedDispatcher(dispatcher, h.service)
    raw = json.dumps(dict(tool="list_projects", request_id="2" * 32, arguments={}))
    for token in (h.external(sub="sub-b"), h.external(sid="other"), h.external(client_id="other")):
        with pytest.raises(Denied):
            gate.dispatch(raw, external=token, session_id=sid)
    dispatcher.dispatch.assert_not_called()
    assert gate.dispatch(raw, external=h.external(), session_id=sid)["ok"]


def finished(h: Harness) -> str:
    job, worker, bot = h.running()
    h.service.redeem(bot, D)
    h.service.finish(worker, job, "done", caller_uid=UID)
    return job


@pytest.mark.parametrize("reason", ["logout", "refresh_replay"])
def test_reauthenticate_after_revocation(h: Harness, reason: str) -> None:
    done = finished(h)
    active = h.login()
    old = h.external()
    unseen = h.external(sid="unseen")
    job, worker, bot = h.running()
    h.now += 1
    revoked = h.now
    h.service.revoke(reason, A)
    h.now += 1
    for token in (old, unseen, h.external(), h.external(sid="other", auth_time=revoked - 1)):
        with denied(401):
            h.service.login(token, ("task_result",))
    # Drop all in-memory session evidence while retaining the database and keys.
    h.verifier = h.make_verifier(
        dict(kty="OKP", crv="Ed25519", x=encode(h.key.public_key().public_bytes_raw()))
    )
    h.service = s = h.restart()
    assert s.clearance(A) == 1
    assert s.clearance(B) == 0
    for token in (old, unseen, h.external(), h.external(client_id="other")):
        with denied(401):
            h.verifier.verify(token)
        with denied(401):
            s.login(token, ("task_result",))
    with denied(403):
        h.login(sid="fresh", amr=["pwd"])
    fresh = h.login(sid="fresh")
    assert s.check(fresh, "task_result", D)["epoch"] == 1
    assert s.read_result(fresh, done) == "done"
    with denied(403):
        s.read_result(active, done)
    with denied(403):
        s.renew(worker, job, caller_uid=UID)
    with denied(403):
        s.redeem(bot, D)
    new_job = s.submit(fresh, "p", "t", ("model",))
    new_worker = s.start_worker(new_job, caller_uid=UID)
    new_bot = s.issue_step(new_worker, new_job, 1, "model", D, caller_uid=UID)
    assert s.check(new_worker, "model", D, caller_uid=UID)["epoch"] == 1
    assert s.check(new_bot, "model", D)["epoch"] == 1
    with denied(403):
        s.renew(h.forged(new_worker, epoch=0), new_job, caller_uid=UID)
    with denied(403):
        s.redeem(h.forged(new_bot, epoch=0), D)
    s.revoke(reason, A)
    with denied(403):
        s.redeem(new_bot, D)
    h.now += 1
    again = h.login(sid="again")
    assert s.check(again, "task_result", D)["epoch"] == 2
    assert s.read_result(again, done) == "done"
    assert s._db.execute(
        "SELECT epoch,reason FROM revocations WHERE p=? ORDER BY epoch", (A,)
    ).fetchall() == [(1, reason), (2, reason)]


def test_standing_denials_are_independent(h: Harness) -> None:
    done = finished(h)
    h.service.revoke("disabled", A)
    h.service.revoke("logout", A)
    h.now += 1
    h.login(sub="sub-b")
    with denied(403):
        h.login(sid="new")
    h.service.revoke("kill")
    h.service = s = h.restart()
    h.now += 1
    with denied(403):
        s.clear_denial(A, owner=False)
    with denied(403):
        s.clear_kill(owner=False)
    for subject in ("sub-a", "sub-b"):
        with denied(403):
            h.login(sub=subject, sid="new")
    s.clear_kill(owner=True)
    assert s.clearance(B) == 1
    h.login(sub="sub-b", sid="new")
    with denied(403):
        h.login(sid="new")
    s.clear_denial(A, owner=True)
    h.service = h.restart()
    assert h.service.clearance(A) == 3
    with denied(401):
        h.login()
    assert h.service.read_result(h.login(sid="new"), done) == "done"


def test_exhaustion_allows_results_only(h: Harness) -> None:
    done = finished(h)
    job = h.queued()
    worker = h.service.start_worker(job, caller_uid=UID)
    with denied(403):
        h.service.exhaust("unknown")
    h.service.exhaust(A)
    h.service = s = h.restart()
    fresh = h.login(sid="fresh")
    assert s.read_result(fresh, done) == "done"
    with denied(403):
        s.submit(fresh, "p", "t", ("model",))
    with denied(403):
        s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    s.submit(h.login(sub="sub-b"), "p", "t", ("model",))


def test_bot_bindings_and_expiry(h: Harness) -> None:
    _, _, bot = h.running()
    for change, status in [
        (dict(sub=B), 401),
        (dict(aud="kids-bot-user-b"), 401),
        (dict(sub=B, aud="kids-bot-user-b"), 403),
        (dict(project_id="wrong"), 403),
        (dict(job_id="wrong"), 403),
        (dict(thread_id="wrong"), 403),
        (dict(sid="wrong"), 403),
        (dict(turn=2), 403),
        (dict(epoch=1), 403),
    ]:
        forged = h.forged(bot, **change)
        with denied(status):
            h.service.check(forged, "model", D)
        with denied(status):
            h.service.redeem(forged, D)
    h.service.check(bot, "model", D)
    h.now = h.caps.verify(bot)["exp"]
    with denied(401):
        h.service.redeem(bot, D)


@pytest.mark.parametrize("bad", [None, 4, []])
def test_invalid_types(h: Harness, bad: Any) -> None:
    cap = h.login()
    s = h.service
    with denied(403):
        s.check(cap, "start_task", bad)
    with denied(403):
        s.submit(cap, bad, "t", ("model",))
    with denied(403):
        s.submit(cap, "p", bad, ("model",))
    with denied(403):
        s.submit(cap, "p", "t", bad)
    with denied(403):
        s.login(h.external(), bad)
    with denied(403):
        s.start_worker(bad, caller_uid=UID)


def test_expired_step_recovers_without_reviving_the_old_capability(h: Harness) -> None:
    s = h.service
    job, worker, old = h.running()
    exp = h.caps.verify(old)["exp"]
    h.now += 200
    worker = s.renew(worker, job, caller_uid=UID)
    # An unexpired capability still reserves the step, up to its last second.
    for now in (h.now, exp - 1):
        h.now = now
        with denied(403):
            s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    s.check(old, "model", D)
    h.now = exp
    for turn, op, digest, uid in [
        (2, "model", D, UID),
        (1, "git", D, UID),
        (1, "model", "short", UID),
        (1, "model", None, UID),
        (1, "model", D, 102),
    ]:
        with pytest.raises(Denied):
            s.issue_step(worker, job, turn, op, digest, caller_uid=uid)
    with denied(401):
        s.redeem(old, D)
    new = s.issue_step(worker, job, 1, "model", "b" * 64, caller_uid=UID)
    with denied(403):
        s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    # Neither a rolled back clock nor a restart revives the replaced capability.
    for service in (s, h.restart()):
        for now in (exp, exp - 1):
            h.now = now
            with pytest.raises(Denied) as exc:
                service.redeem(old, D)
            assert exc.value.status == (401 if now == exp else 403)
    h.now = exp
    h.restart().redeem(new, "b" * 64)
    with pytest.raises(Denied, match="replay"):
        s.redeem(new, "b" * 64)
    s.finish(worker, job, "ok", caller_uid=UID)


def test_expired_step_recovery_persists_and_respects_revocation(h: Harness) -> None:
    job, worker, old = h.running()
    h.now += 299
    worker = h.service.renew(worker, job, caller_uid=UID)
    h.now += 1
    restarted = h.restart()
    new = restarted.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    with denied(403):
        h.service.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    h.now += 290
    worker = restarted.renew(worker, job, caller_uid=UID)
    h.now += 10
    restarted.revoke("logout", A)
    with denied(403):
        restarted.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    for token in (old, new):
        with denied(401):
            restarted.redeem(token, D)


def legacy(h: Harness) -> tuple[str, str, str]:
    """A running job as saved before the expiry of its pending step was recorded."""
    job, worker, bot = h.running()
    (data,) = h.service._db.execute("SELECT data FROM jobs WHERE id=?", (job,)).fetchone()
    old = json.loads(data)
    del old["pending_exp"]
    h.service._db.execute("UPDATE jobs SET data=? WHERE id=?", (json.dumps(old), job))
    h.service.close()
    return job, worker, bot


def test_legacy_pending_step_recovers_after_one_full_lifetime(h: Harness) -> None:
    job, worker, old = legacy(h)
    h.now += 200
    migrated = h.now
    s = h.service = h.restart()
    worker = s.renew(worker, job, caller_uid=UID)
    # The capability itself died 200 seconds ago by then, but nothing on record proves it.
    h.now += 150
    with denied(401):
        s.redeem(old, D)
    with denied(403):
        s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    # Another restart does not move the bound.
    s.close()
    s = h.service = h.restart()
    h.now = migrated + 299
    worker = s.renew(worker, job, caller_uid=UID)
    with denied(403):
        s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    h.now += 1
    new = s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    # Even a clock that is set back cannot revive the replaced capability.
    issued, h.now = h.now, migrated
    with denied(403):
        s.redeem(old, D)
    h.now = issued
    s.redeem(new, D)
    with pytest.raises(Denied, match="replay"):
        s.redeem(new, D)
    s.finish(worker, job, "ok", caller_uid=UID)


def test_unexpired_legacy_step_is_redeemed_once_at_most(h: Harness) -> None:
    job, worker, old = legacy(h)
    h.now += 100
    s = h.service = h.restart()
    with denied(403):
        s.issue_step(worker, job, 1, "model", D, caller_uid=UID)
    s.redeem(old, D)
    for service in (s, h.restart()):
        with pytest.raises(Denied, match="replay"):
            service.redeem(old, D)
    s.finish(worker, job, "ok", caller_uid=UID)


def test_migration_leaves_recorded_and_idle_jobs_alone(h: Harness) -> None:
    h.running()
    h.queued()
    rows = "SELECT id,data FROM jobs ORDER BY id"
    before = h.service._db.execute(rows).fetchall()
    h.now += 50
    assert h.restart()._db.execute(rows).fetchall() == before


GENERATIONS = [n * 32 for n in "abc"]


def epochs(h: Harness) -> list[int]:
    return [e for (e,) in h.service._db.execute("SELECT epoch FROM controls ORDER BY p")]


def test_stops_are_applied_once_per_generation(h: Harness) -> None:
    one, two, three = GENERATIONS
    job, worker, bot = h.running()
    cap = h.login()
    other = h.service.submit(h.login(sub="sub-b", sid="two"), "project", "thread", ("model",))
    assert h.service.apply_stops({}) == ((), None) and epochs(h) == [0, 0]
    assert h.service.apply_stops({A: one}, A) == ((A,), 1)
    for call in (
        lambda: h.service.renew(worker, job, caller_uid=UID),
        lambda: h.service.redeem(bot, D),
        lambda: h.service.check(cap, "list_projects", D),
    ):
        with denied(403):
            call()
    for _ in range(2):
        assert h.service.apply_stops({A: one}, A) == ((), 1) and epochs(h) == [1, 0]
        h.service.close()
        h.service = h.restart()
    # The other user's job is untouched until the stop for everyone.
    h.service.start_worker(other, caller_uid=102)
    assert h.service.apply_stops({A: two, "all": one}, B) == (("all", A), 1)
    assert epochs(h) == [2, 1]
    # A generation that disappears or returns is a difference too, and revokes again.
    assert h.service.apply_stops({A: two}, A) == (("all",), 3)
    assert h.service.apply_stops({A: two, "all": three}, A) == (("all",), 4)
    assert epochs(h) == [4, 3]
    # The marker is the standing denial. Once it is gone, a fresh sign-in is enough.
    h.now += 1
    with denied(401):
        h.login()
    assert h.login(sid="fresh")


def test_failed_stop_is_not_recorded(h: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    job, worker, _ = h.running()
    with monkeypatch.context() as patch:
        # Fail after the epochs were raised, so that the rollback matters.
        patch.setattr(h.service, "_save", Mock(side_effect=sqlite3.OperationalError))
        with denied(503):
            h.service.apply_stops({"all": GENERATIONS[0]})
    assert epochs(h) == [0, 0]
    assert h.service.apply_stops({"all": GENERATIONS[0]}) == (("all",), None)
    assert epochs(h) == [1, 1]
    with denied(403):
        h.service.renew(worker, job, caller_uid=UID)
    with denied(503):
        h.service.apply_stops({"unknown-user": GENERATIONS[0]})
    h.service.close()
    with denied(503):
        h.service.apply_stops({"all": GENERATIONS[0]})


def test_two_brokers_apply_one_generation_once(h: Harness, monkeypatch: Any) -> None:
    services = (h.service, h.restart())
    # Both are past anything they do before the write lock when the first one takes it.
    barrier = Barrier(2)
    for service in services:

        def late(begin: Any = service._transaction) -> Any:
            barrier.wait(10)
            return begin()

        monkeypatch.setattr(service, "_transaction", late)
    for count, generation in enumerate(GENERATIONS, 1):
        stops = {"all": generation}
        with ThreadPoolExecutor(2) as pool:
            applied = list(pool.map(lambda s, stops=stops: s.apply_stops(stops, A), services))
        # The one that comes second still learns the epoch that the first one raised.
        assert sorted(applied) == [((), count), (("all",), count)]
        assert epochs(h) == [count, count]
    services[1].close()


def test_missing_nbf_means_iat(h: Harness) -> None:
    def token(**change: Any) -> str:
        claims = h.claims(**change)
        del claims["nbf"]
        return compact(dict(kid="external", typ="at+jwt", alg="EdDSA"), claims, h.key)

    assert h.verifier.verify(token()).principal == A
    h.intro.return_value = {"active": True, "nbf": h.now}
    with denied(401):
        h.verifier.verify(token())
    h.intro.return_value = {"active": True}
    for change in [
        dict(iat=h.now + 1),
        dict(iat=None),
        dict(iat="10000"),
        dict(iat=float(h.now)),
        dict(exp=h.now),
        dict(exp=h.now + 301),
    ]:
        with denied(401):
            h.verifier.verify(token(**change))
    # A claim that is present is still enforced, and capabilities always need theirs.
    for bad in (h.now + 1, None, True):
        with denied(401):
            h.verifier.verify(h.external(nbf=bad))
    claims = h.caps.verify(h.login())
    del claims["nbf"]
    with denied(401):
        h.caps.verify(compact(dict(kid="first", alg="EdDSA", typ="JWT"), claims, h.internal))


def test_close_is_repeatable_and_denies_later_use(h: Harness) -> None:
    s = h.service
    job, worker, bot = h.running()
    s.close()
    s.close()
    for call in (
        lambda: s.clearance(A),
        lambda: s.redeem(bot, D),
        lambda: s.renew(worker, job, caller_uid=UID),
        lambda: s.revoke("kill"),
        lambda: s.authenticate(h.external()),
    ):
        with denied(503):
            call()
    # The file itself is intact.
    h.service = h.restart()
    h.service.redeem(bot, D)


def test_authenticate_opens_no_session_and_honours_revocation(h: Harness) -> None:
    s = h.service
    assert s.authenticate(h.external()).principal == A
    assert not s._sessions
    with denied(403):
        s.authenticate(h.external(sub="sub-unknown"))
    s.emergency_revoke(A)
    with denied(403):
        s.authenticate(h.external(sid="later"))
    assert s.authenticate(h.external(sub="sub-b", sid="two")).principal == B
    with denied(403):
        s.emergency_revoke("unknown-user")
    s.emergency_revoke(None)
    with denied(403):
        s.authenticate(h.external(sub="sub-b", sid="two"))


def test_origin_is_the_portless_public_address_on_443() -> None:
    """Muse's MCP client refuses any port but 443, so the public origin names no port."""
    prefix = encode(bytes(32))
    endpoints = Endpoints("https://resource.invalid", prefix)
    assert endpoints.origin == "https://resource.invalid"
    assert endpoints.resource == f"https://resource.invalid/{prefix}/mcp"
    for origin in (
        "https://resource.invalid:8443",
        "https://resource.invalid:443",
        "https://resource.invalid:8443/",
    ):
        with pytest.raises(Denied):
            Endpoints(origin, prefix)

"""Broker-only signing and shared compact capability validation."""

import json
import re
import secrets
import time
from collections.abc import Iterable
from threading import RLock

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .contracts import PRINCIPALS, list_tools
from .oauth_boundary import Clock, Denied, encode, require
from .oidc_verifier import MAX_LIFETIME, Claims, PublicKey, lifetime, string, verify_jws

_TOOLS = frozenset(item["name"] for item in list_tools())


def derive_scope(
    enabled: Iterable[str], policy: Iterable[str], grant: Iterable[str], requested: Iterable[str]
) -> tuple[str, ...]:
    groups = []
    for values in (enabled, policy, grant, requested):
        require(not isinstance(values, str))
        items = tuple(values)
        require(
            all(
                isinstance(v, str)
                and re.fullmatch("[a-z][a-z0-9_]{0,63}", v)
                and v not in ("user_a", "user_b")
                for v in items
            )
        )
        groups.append(set(items))
    result = set.intersection(*groups)
    require(bool(result) and result == groups[-1])
    return tuple(sorted(result))


class KeyRing:
    def __init__(self, kid: str, key: Ed25519PrivateKey, clock: Clock = time.time) -> None:
        self.clock = clock
        self._lock = RLock()
        self._public: dict[str, tuple[Ed25519PublicKey, float]] = {}
        self._seen: set[str] = set()
        self._signer: tuple[str, Ed25519PrivateKey] | None = None
        self.rotate(kid, key)

    def rotate(self, kid: str, key: Ed25519PrivateKey, overlap: int = 300) -> None:
        with self._lock:
            require(
                type(overlap) is int
                and 0 <= overlap <= 300
                and bool(kid.strip())
                and kid not in self._seen
            )
            if self._signer:
                old, private = self._signer
                self._public[old] = (private.public_key(), self.clock() + overlap)
            self._signer = kid, key
            self._seen.add(kid)
            self._public[kid] = (key.public_key(), float("inf"))

    def remove(self, kid: str) -> None:
        with self._lock:
            self._public.pop(kid, None)
            if self._signer and self._signer[0] == kid:
                self._signer = None

    def _lookup(self, kid: str) -> tuple[str, PublicKey]:
        public, end = self._public[kid]
        require(self.clock() < end, 401)
        return "EdDSA", public

    def _sign(self, claims: Claims) -> str:
        with self._lock:
            if self._signer is None:
                raise Denied(503)
            kid, key = self._signer
            header = dict(alg="EdDSA", typ="JWT", kid=kid)
            body = ".".join(
                encode(json.dumps(obj, separators=(",", ":")).encode()) for obj in (header, claims)
            )
            return body + "." + encode(key.sign(body.encode()))

    def verify(self, token: str) -> Claims:
        with self._lock:
            return verify_jws(token, self._lookup, "JWT")


class Capabilities:
    def __init__(self, keys: KeyRing, resource: str) -> None:
        self.keys = keys
        self.resource = resource
        self.issuer = resource + "/broker"

    def _validate(self, c: Claims) -> None:
        lifetime(c.get("iat"), c.get("nbf"), c.get("exp"), self.keys.clock())
        require(c.get("iss") == self.issuer and c.get("sub") in PRINCIPALS, 401)
        require(type(c.get("epoch")) is int and c["epoch"] >= 0, 401)
        for name in ("sid", "jti"):
            string(c, name)
        scope = c.get("scope")
        if not isinstance(scope, list):
            raise Denied(401)
        require(len(derive_scope(scope, scope, scope, scope)) == len(scope))
        worker = f"kids-{c['sub']}"
        bot = f"kids-bot-{c['sub']}"
        dispatch = f"kids-dispatch-{c['sub']}"
        require(c.get("aud") in (self.resource, worker, bot, dispatch), 401)
        common = {"iss", "sub", "aud", "scope", "epoch", "iat", "nbf", "exp", "sid", "jti"}
        extra = (
            {"external_sid", "client_id"}
            if c["aud"] == self.resource
            else {"job_id", "project_id", "thread_id"}
        )
        if c["aud"] in (bot, dispatch):
            extra |= {"turn", "payload_digest"}
        require(c.keys() == common | extra, 401)
        if c["aud"] == dispatch:
            require(scope[0] in ("start_infer", "start_task", "stage_manifest", "apply_patch"))
        if c["aud"] == self.resource:
            require(set(scope) <= _TOOLS)
            for name in ("external_sid", "client_id"):
                string(c, name)
            require(not c.keys() & {"job_id", "turn", "payload_digest"})
        else:
            for name in ("job_id", "project_id", "thread_id"):
                string(c, name)
            require(not c.keys() & {"external_sid", "client_id"})
            if c["aud"] in (bot, dispatch):
                require(
                    type(c.get("turn")) is int
                    and c["turn"] > 0
                    and len(scope) == 1
                    and re.fullmatch("[0-9a-f]{64}", string(c, "payload_digest")) is not None
                )
            else:
                require(not c.keys() & {"turn", "payload_digest"})

    def issue(
        self,
        principal: str,
        audience: str,
        scope: tuple[str, ...],
        epoch: int,
        deadline: int,
        *,
        sid: str | None = None,
        ttl: int = MAX_LIFETIME,
        **bindings: str | int,
    ) -> str:
        require(isinstance(scope, (tuple, list)))
        require(type(ttl) is int and 0 < ttl <= MAX_LIFETIME and type(deadline) is int)
        require(
            bindings.keys()
            <= {
                "project_id",
                "thread_id",
                "job_id",
                "turn",
                "payload_digest",
                "external_sid",
                "client_id",
            }
        )
        now = int(self.keys.clock())
        c: Claims = dict(
            iss=self.issuer,
            sub=principal,
            aud=audience,
            scope=list(scope),
            epoch=epoch,
            iat=now,
            nbf=now,
            exp=min(now + ttl, deadline),
            sid=sid if sid is not None else secrets.token_urlsafe(32),
            jti=secrets.token_urlsafe(32),
            **bindings,
        )
        self._validate(c)
        return self.keys._sign(c)

    def verify(self, token: str) -> Claims:
        c = self.keys.verify(token)
        self._validate(c)
        return c

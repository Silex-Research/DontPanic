"""Pinned offline JWS verification and live-session assurance."""

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from threading import RLock
from types import MappingProxyType
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa, utils

from .contracts import PRINCIPALS
from .oauth_boundary import Clock, Denied, Endpoints, decode, require

Claims = dict[str, Any]
SessionGuard = Callable[[str, str, int, int], None]
PublicKey = ed25519.Ed25519PublicKey | rsa.RSAPublicKey | ec.EllipticCurvePublicKey
Lookup = Callable[[str], tuple[str, PublicKey]]
# Seconds. No external token or internal capability may live longer.
MAX_LIFETIME = 300


def _unique(pairs: list[tuple[str, Any]]) -> Claims:
    result: Claims = {}
    for k, v in pairs:
        require(k not in result, 401)
        result[k] = v
    return result


def _invalid(_: str) -> None:
    raise Denied(401)


def _object(part: str) -> Claims:
    obj = json.loads(
        decode(part).decode("utf8"), object_pairs_hook=_unique, parse_constant=_invalid
    )
    if not isinstance(obj, dict):
        raise Denied(401)
    return obj


def string(data: Claims, name: str) -> str:
    value = data.get(name)
    if not isinstance(value, str) or not value.strip():
        raise Denied(401)
    try:
        value.encode("utf8")
    except UnicodeError:
        raise Denied(401) from None
    return value


def lifetime(iat: object, nbf: object, exp: object, now: float) -> None:
    require(
        type(iat) is int
        and type(nbf) is int
        and type(exp) is int
        and 0 < exp - iat <= MAX_LIFETIME
        and iat <= now < exp
        and nbf <= now,
        401,
    )


def verify_jws(token: str, lookup: Lookup, typ: str) -> Claims:
    try:
        require(isinstance(token, str) and len(token) <= 32768, 401)
        h, p, s = token.split(".")
        header = _object(h)
        require(
            header.get("typ") == typ
            and not header.keys() & {"crit", "b64", "jku", "jwk", "x5u", "x5c"},
            401,
        )
        alg, key = lookup(string(header, "kid"))
        require(header.get("alg") == alg, 401)
        data = f"{h}.{p}".encode("ascii")
        sig = decode(s)
        if alg == "EdDSA" and isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(sig, data)
        elif alg == "RS256" and isinstance(key, rsa.RSAPublicKey):
            key.verify(sig, data, padding.PKCS1v15(), hashes.SHA256())
        elif alg == "ES256" and isinstance(key, ec.EllipticCurvePublicKey):
            require(len(sig) == 64, 401)
            key.verify(
                utils.encode_dss_signature(
                    int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
                ),
                data,
                ec.ECDSA(hashes.SHA256()),
            )
        else:
            raise Denied(401)
        return _object(p)
    except (KeyError, ValueError, TypeError, InvalidSignature, RecursionError, OverflowError):
        raise Denied(401) from None


def _pin(jwk: Claims) -> tuple[str, PublicKey]:
    def number(name: str) -> int:
        return int.from_bytes(decode(string(jwk, name)), "big")

    require(
        jwk.get("use", "sig") == "sig"
        and "d" not in jwk
        and jwk.get("key_ops", ["verify"]) == ["verify"]
    )
    kind = jwk.get("kty")
    if kind == "OKP" and jwk.get("crv") == "Ed25519":
        return "EdDSA", ed25519.Ed25519PublicKey.from_public_bytes(decode(string(jwk, "x")))
    if kind == "RSA":
        key = rsa.RSAPublicNumbers(number("e"), number("n")).public_key()
        require(key.key_size >= 2048)
        return "RS256", key
    if kind == "EC" and jwk.get("crv") == "P-256":
        return "ES256", ec.EllipticCurvePublicNumbers(
            number("x"), number("y"), ec.SECP256R1()
        ).public_key()
    raise Denied(401)


@dataclass(frozen=True)
class Identity:
    issuer: str
    subject: str
    sid: str
    client_id: str
    principal: str
    epoch: int
    exp: int
    tools: frozenset[str]


class OIDCVerifier:
    def __init__(
        self,
        endpoints: Endpoints,
        jwks: Claims,
        subjects: Mapping[tuple[str, str], str],
        clients: Mapping[str, frozenset[str]],
        *,
        introspect: Callable[[str], Mapping[str, object]],
        clearance: Callable[[str], int],
        approved_acr: frozenset[str],
        session_guard: SessionGuard | None = None,
        typ: str = "at+jwt",
        require_auth_time: bool = False,
        clock: Clock = time.time,
    ) -> None:
        require(
            typ in ("at+jwt", "JWT")
            and len(subjects) == 2
            and set(subjects.values()) == set(PRINCIPALS)
            and all(i == endpoints.issuer and s.strip() for i, s in subjects)
        )
        self.endpoints = endpoints
        self._subjects = MappingProxyType(dict(subjects))
        self._clients = {k: frozenset(v) for k, v in clients.items()}
        self._keys: dict[str, tuple[str, PublicKey]] = {}
        for jwk in jwks["keys"]:
            kid = string(jwk, "kid")
            alg, key = _pin(jwk)
            require(kid not in self._keys and jwk.get("alg", alg) == alg)
            self._keys[kid] = alg, key
        self._typ = typ
        self._require_auth_time = require_auth_time
        self._introspect = introspect
        self._clearance = clearance
        self._session_guard = session_guard
        self._acr = frozenset(approved_acr)
        self._clock = clock
        self._lock = RLock()
        self._sessions: dict[tuple[str, str, str, str], tuple[int, float, float, str]] = {}

    def current_epoch(self, issuer: str, subject: str, principal: str) -> int:
        """Recheck job authority without requiring a live interactive session."""
        require(self._subjects.get((issuer, subject)) == principal)
        try:
            epoch = self._clearance(principal)
        except Denied:
            raise
        except Exception:
            raise Denied(503) from None
        require(type(epoch) is int and epoch >= 0, 503)
        return epoch

    def verify(self, token: str, *, session_guard: SessionGuard | None = None) -> Identity:
        c = verify_jws(token, self._keys.__getitem__, self._typ)
        issuer = self.endpoints.issuer
        require(c.get("iss") == issuer and c.get("aud") == self.endpoints.resource, 401)
        subject = string(c, "sub")
        sid = string(c, "sid")
        client = string(c, "client_id" if "client_id" in c else "azp")
        require(client in self._clients and c.get("azp", client) == client, 401)
        require(string(c, "scope") == "kids.tools")
        # RFC 9068 leaves nbf optional. Without it the token starts at iat, which lifetime()
        # requires and never accepts from the future. A present nbf is always enforced.
        nbf = c.get("nbf", c.get("iat"))
        lifetime(c.get("iat"), nbf, c.get("exp"), self._clock())
        try:
            info = self._introspect(token)
        except Exception:
            raise Denied(503) from None
        require(isinstance(info, Mapping) and info.get("active") is True, 401)
        for name in (
            "iss",
            "sub",
            "aud",
            "sid",
            "exp",
            "iat",
            "auth_time",
            "nbf",
            "scope",
            "acr",
            "amr",
            "jti",
            "client_id",
            "azp",
        ):
            if name in info:
                require(
                    info[name] == (client if name in ("client_id", "azp") else c.get(name)), 401
                )
        binding = (issuer, subject, sid, client)
        principal = self._subjects.get((issuer, subject))
        if principal is None:
            raise Denied()
        epoch = self.current_epoch(issuer, subject, principal)
        # A refreshed token has a new iat. Only auth_time tells whether the sign-in itself
        # came after a revocation, when this broker has never seen the session.
        require("auth_time" in c or not self._require_auth_time, 401)
        authenticated = c.get("auth_time", c["iat"])
        require(type(authenticated) is int and authenticated <= c["iat"], 401)
        # Broker calls use their own transaction. Standalone verification needs
        # durable evidence once the principal has been revoked.
        guard = session_guard or self._session_guard
        if guard is None:
            require(epoch == 0, 503)
        else:
            guard(principal, sid, epoch, authenticated)
        with self._lock:
            now = self._clock()
            lifetime(c["iat"], nbf, c["exp"], now)
            previous = self._sessions.get(binding)
            if previous:
                old, start, last, acr = previous
                require(old == epoch and now - last < 600, 401)
                require(c.get("acr", acr) == acr)
                start = min(start, authenticated)
            else:
                start = authenticated
                acr = string(c, "acr") if "acr" in c else ""
                require(acr in self._acr and bool(acr) and "amr" in c)
            require(now - start < 1800, 401)
            if "amr" in c:
                methods = c["amr"]
                require(
                    isinstance(methods, list)
                    and all(isinstance(m, str) for m in methods)
                    and "pwd" in methods
                    and bool({"otp", "hwk", "webauthn"}.intersection(methods))
                )
            self._sessions[binding] = (epoch, start, now, acr)
        return Identity(
            issuer, subject, sid, client, principal, epoch, c["exp"], self._clients[client]
        )

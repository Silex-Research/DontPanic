"""Offline private records. Trusted callers supply authenticated actors and pinned
public keys. Only the user runs UserKeys. Replay releases ciphertext to that user.
The in-memory store and its consent ledger have the same lifetime.
"""

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from secrets import token_bytes, token_hex
from threading import Lock
from typing import NamedTuple, TypedDict

from cryptography.exceptions import InvalidSignature, InvalidTag
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .contracts import PRINCIPALS
from .oauth_boundary import Clock, Denied, encode, require

DAY = 86400
RETENTION = 90 * DAY
MAX_BYTES = 32768
KINDS = ("prompt", "project_note")
CATEGORIES = ("general", "code", "design")
PURPOSES = ("review", "resume")


def _principal(user_id: str) -> None:
    require(type(user_id) is str and user_id in PRINCIPALS)


def _id(value: str) -> None:
    require(type(value) is str and re.fullmatch("[a-f0-9]{32}", value) is not None)


def _time(value: float) -> None:
    require(type(value) in (int, float) and 0 <= value < 2**40)


def _now(clock: Clock) -> float:
    try:
        now = clock()
    except Exception:
        raise Denied(503) from None
    _time(now)
    return now


def _text(value: str, limit: int) -> bytes:
    require(type(value) is str and 0 < len(value) <= limit)
    try:
        raw = value.encode()
    except UnicodeError:
        raise Denied() from None
    require(len(raw) <= limit)
    return raw


def _name(value: str) -> bytes:
    raw = _text(value, 96)
    require(".." not in value and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value) is not None)
    return raw


def _canonical(domain: str, **fields) -> bytes:
    return json.dumps(
        [domain, fields], sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


class PublicKeys(NamedTuple):
    user_id: str
    encryption: bytes
    signing: bytes

    @property
    def key_id(self) -> str:
        return hashlib.sha256(self.encryption + self.signing).hexdigest()


class WrappedKeys(NamedTuple):
    user_id: str
    salt: bytes
    nonce: bytes
    ciphertext: bytes


def _wrapper(passphrase: str, salt: bytes) -> AESGCM:
    password = _text(passphrase, 1024)
    require(bool(passphrase.strip()))
    return AESGCM(Scrypt(salt=salt, length=32, n=2**17, r=8, p=1).derive(password))


class RecordMetadata(NamedTuple):
    record_id: str
    record_kind: str
    project_id: str
    category: str
    created_at: float
    expires_at: float


class Envelope(NamedTuple):
    schema_version: int
    user_id: str
    record_id: str
    record_kind: str
    project_id: str
    category: str
    created_at: float
    expires_at: float
    key_id: str
    ephemeral: bytes
    nonce: bytes
    sealed_name: bytes
    ciphertext: bytes

    def metadata(self) -> RecordMetadata:
        return RecordMetadata(
            self.record_id,
            self.record_kind,
            self.project_id,
            self.category,
            self.created_at,
            self.expires_at,
        )

    def __repr__(self) -> str:
        return f"Envelope({self.metadata()!r})"

    def aad(self, note_name: str | None) -> bytes:
        fields = self._asdict()
        del fields["ciphertext"]
        for key in ("ephemeral", "nonce", "sealed_name"):
            fields[key] = encode(fields[key])
        return _canonical("private-record", note_name=note_name, **fields)


def _ciphers(private: X25519PrivateKey, peer: bytes, nonce: bytes) -> tuple[AESGCM, AESGCM]:
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(peer))
    except ValueError:
        raise Denied() from None
    # Independent keys for the name and body, even with the same envelope nonce.
    material = HKDF(SHA256(), 64, nonce, b"private-record-v1").derive(shared)
    return AESGCM(material[:32]), AESGCM(material[32:])


class ConsentGrant(NamedTuple):
    grant_id: str
    user_id: str
    record_id: str
    purpose: str
    issued_at: float
    expires_at: float
    max_uses: int
    signature: bytes

    def message(self) -> bytes:
        _principal(self.user_id)
        _id(self.grant_id)
        _id(self.record_id)
        _time(self.issued_at)
        _time(self.expires_at)
        require(type(self.purpose) is str and self.purpose in PURPOSES)
        require(self.issued_at < self.expires_at <= self.issued_at + 3600)
        require(type(self.max_uses) is int and 1 <= self.max_uses <= 5)
        fields = self._asdict()
        del fields["signature"]
        return _canonical("private-replay-v1", **fields)


@dataclass(frozen=True, slots=True)
class UserKeys:
    """User-side only. Keep the wrapped bundle offline and unlock locally."""

    user_id: str
    _encryption: X25519PrivateKey = field(repr=False)
    _signing: Ed25519PrivateKey = field(repr=False)

    @staticmethod
    def generate(user_id: str, passphrase: str) -> WrappedKeys:
        _principal(user_id)
        salt, nonce = token_bytes(16), token_bytes(12)
        raw = (
            X25519PrivateKey.generate().private_bytes_raw()
            + Ed25519PrivateKey.generate().private_bytes_raw()
        )
        aad = _canonical("private-keys-v1", user_id=user_id)
        return WrappedKeys(
            user_id, salt, nonce, _wrapper(passphrase, salt).encrypt(nonce, raw, aad)
        )

    @classmethod
    def unlock(cls, bundle: WrappedKeys, passphrase: str) -> "UserKeys":
        require(type(bundle) is WrappedKeys)
        _principal(bundle.user_id)
        for value, size in zip(bundle[1:], (16, 12, 80), strict=True):
            require(type(value) is bytes and len(value) == size)
        aad = _canonical("private-keys-v1", user_id=bundle.user_id)
        try:
            raw = _wrapper(passphrase, bundle.salt).decrypt(bundle.nonce, bundle.ciphertext, aad)
        except InvalidTag:
            raise Denied() from None
        return cls(
            bundle.user_id,
            X25519PrivateKey.from_private_bytes(raw[:32]),
            Ed25519PrivateKey.from_private_bytes(raw[32:]),
        )

    def public(self) -> PublicKeys:
        return PublicKeys(
            self.user_id,
            self._encryption.public_key().public_bytes_raw(),
            self._signing.public_key().public_bytes_raw(),
        )

    def consent(
        self, record_id: str, purpose: str, clock: Clock, *, ttl: int = 300, max_uses: int = 1
    ) -> ConsentGrant:
        now = _now(clock)
        require(type(ttl) is int and 1 <= ttl <= 3600)
        grant = ConsentGrant(
            token_hex(16), self.user_id, record_id, purpose, now, now + ttl, max_uses, b""
        )
        return grant._replace(signature=self._signing.sign(grant.message()))

    def decrypt(self, record: Envelope, clock: Clock) -> tuple[str | None, str]:
        require(type(record) is Envelope)
        _principal(record.user_id)
        _id(record.record_id)
        _id(record.project_id)
        _time(record.created_at)
        _time(record.expires_at)
        require(
            record.user_id == self.user_id
            and type(record.key_id) is str
            and record.key_id == self.public().key_id
        )
        require(type(record.schema_version) is int and record.schema_version == 1)
        require(type(record.record_kind) is str and record.record_kind in KINDS)
        require(type(record.category) is str and record.category in CATEGORIES)
        require(
            record.expires_at == record.created_at + RETENTION
            and record.created_at <= _now(clock) < record.expires_at
        )
        require(type(record.ephemeral) is bytes and len(record.ephemeral) == 32)
        require(type(record.nonce) is bytes and len(record.nonce) == 12)
        require(type(record.sealed_name) is bytes and len(record.sealed_name) <= 112)
        require(type(record.ciphertext) is bytes and 16 < len(record.ciphertext) <= MAX_BYTES + 16)
        name_cipher, body = _ciphers(self._encryption, record.ephemeral, record.nonce)
        name = None
        try:
            if record.record_kind == "project_note":
                name = name_cipher.decrypt(record.nonce, record.sealed_name, b"note-name").decode()
                _name(name)
            else:
                require(not record.sealed_name)
            return name, body.decrypt(record.nonce, record.ciphertext, record.aad(name)).decode()
        except (InvalidTag, UnicodeError, ValueError):
            raise Denied() from None


class AggregateCell(TypedDict):
    suppressed: bool
    count: int | None


class SweepReceipt(NamedTuple):
    swept_at: float
    purged: AggregateCell
    remaining: AggregateCell


class ReplayAudit(NamedTuple):
    grant_id: str | None
    user_id: str
    record_id: str
    purpose: str
    replayed_at: float
    outcome: str


def _cell(count: int) -> AggregateCell:
    return {"suppressed": count < 5, "count": count if count >= 5 else None}


def _live_report(records: Iterable[Envelope]) -> dict[str, AggregateCell]:
    counts = dict.fromkeys(KINDS, 0)
    for record in records:
        counts[record.record_kind] += 1
    cells = {kind: _cell(n) for kind, n in counts.items()}
    hidden = any(cell["suppressed"] for cell in cells.values())
    cells["total"] = _cell(0) if hidden else _cell(sum(counts.values()))
    return cells


class PrivateRecords:
    """One trusted in-memory store. No import, overwrite or caller-selected record IDs."""

    def __init__(self, registry: tuple[PublicKeys, ...], clock: Clock):
        self._keys: dict[str, PublicKeys] = {}
        require(type(registry) is tuple and bool(registry) and callable(clock))
        seen = set()
        for keys in registry:
            require(type(keys) is PublicKeys)
            _principal(keys.user_id)
            require(keys.user_id not in self._keys)
            for key in (keys.encryption, keys.signing):
                require(type(key) is bytes and len(key) == 32 and key not in seen)
                seen.add(key)
            self._keys[keys.user_id] = keys
        self._clock = clock
        self._lock = Lock()
        self._latest = 0
        self._last_sweep: float | None = None
        self._records: dict[str, Envelope] = {}
        self._uses: dict[tuple[str, str], tuple[bytes, int]] = {}
        self._revoked: set[tuple[str, str]] = set()
        self._audit: list[ReplayAudit] = []

    def _now(self) -> float:
        now = _now(self._clock)
        require(now >= self._latest)
        self._latest = now
        return now

    def _owner(self, actor: str) -> PublicKeys:
        _principal(actor)
        require(actor in self._keys)
        return self._keys[actor]

    def store(self, actor: str, **fields) -> RecordMetadata:
        keys = self._owner(actor)
        kind = fields.get("record_kind")
        require(type(kind) is str and kind in KINDS)
        required = {"record_kind", "project_id", "content"}
        if kind == "project_note":
            required.add("note_name")
        require(
            all(type(k) is str for k in fields)
            and required <= fields.keys() <= required | {"category"}
        )
        project = fields["project_id"]
        _id(project)
        category = fields.get("category", "general")
        require(type(category) is str and category in CATEGORIES)
        raw = _text(fields["content"], MAX_BYTES)
        name = fields.get("note_name")
        ephemeral = X25519PrivateKey.generate()
        nonce = token_bytes(12)
        name_cipher, body = _ciphers(ephemeral, keys.encryption, nonce)
        sealed = (
            name_cipher.encrypt(nonce, _name(name), b"note-name") if kind == "project_note" else b""
        )
        with self._lock:
            now = self._now()
            _time(now + RETENTION)
            rid = token_hex(16)
            require(rid not in self._records)
            header = Envelope(
                1,
                actor,
                rid,
                kind,
                project,
                category,
                now,
                now + RETENTION,
                keys.key_id,
                ephemeral.public_key().public_bytes_raw(),
                nonce,
                sealed,
                b"",
            )
            record = header._replace(ciphertext=body.encrypt(nonce, raw, header.aad(name)))
            self._records[rid] = record
            return record.metadata()

    def _live(self, actor: str, record_id: str, now: float) -> Envelope:
        self._owner(actor)
        _id(record_id)
        record = self._records.get(record_id)
        require(record is not None and record.user_id == actor and now < record.expires_at)
        return record

    def read(self, actor: str, record_id: str) -> RecordMetadata:
        with self._lock:
            return self._live(actor, record_id, self._now()).metadata()

    def list_records(self, actor: str, user_id: str) -> tuple[RecordMetadata, ...]:
        self._owner(actor)
        _principal(user_id)
        require(actor == user_id)
        with self._lock:
            now = self._now()
            return tuple(
                r.metadata()
                for r in self._records.values()
                if r.user_id == actor and now < r.expires_at
            )

    export = list_records

    def delete(self, actor: str, record_id: str) -> None:
        with self._lock:
            self._live(actor, record_id, self._now())
            del self._records[record_id]

    @property
    def last_sweep(self) -> float | None:
        with self._lock:
            return self._last_sweep

    def run_expiry_sweep(self, *, force: bool = False) -> SweepReceipt | None:
        """Return None when not due. Stage a complete replacement before committing."""
        require(type(force) is bool)
        with self._lock:
            now = self._now()
            if not force and self._last_sweep is not None and now < self._last_sweep + DAY:
                return None
            try:
                live = {k: r for k, r in self._records.items() if now < r.expires_at}
                expired = (r for k, r in self._records.items() if k not in live)
                receipt = SweepReceipt(
                    now, _live_report(expired)["total"], _live_report(live.values())["total"]
                )
            except Exception:
                raise Denied(503) from None
            self._records = live
            self._last_sweep = now
            return receipt

    def revoke(self, actor: str, grant_id: str) -> None:
        self._owner(actor)
        _id(grant_id)
        with self._lock:
            self._revoked.add((actor, grant_id))

    def replay(
        self, actor: str, record_id: str, purpose: str, grant: ConsentGrant | None = None
    ) -> Envelope:
        keys = self._owner(actor)
        _id(record_id)
        require(type(purpose) is str and purpose in PURPOSES)
        with self._lock:
            now = self._now()
            verified = None
            try:
                require(
                    type(grant) is ConsentGrant
                    and type(grant.signature) is bytes
                    and len(grant.signature) == 64
                )
                message = grant.message()
                require(
                    grant.user_id == actor
                    and grant.record_id == record_id
                    and grant.purpose == purpose
                )
                try:
                    Ed25519PublicKey.from_public_bytes(keys.signing).verify(
                        grant.signature, message
                    )
                except (InvalidSignature, ValueError):
                    raise Denied() from None
                verified = grant.grant_id
                record = self._live(actor, record_id, now)
                require(grant.issued_at <= now < grant.expires_at)
                key = (actor, verified)
                # Pin the original signed terms even if the signer reuses an ID.
                signature, used = self._uses.get(key, (grant.signature, 0))
                require(signature == grant.signature)
                require(key not in self._revoked and used < grant.max_uses)
            except Denied:
                self._audit.append(ReplayAudit(verified, actor, record_id, purpose, now, "denied"))
                raise
            self._uses[key] = (signature, used + 1)
            self._audit.append(ReplayAudit(verified, actor, record_id, purpose, now, "allowed"))
            return record

    def audit(self, actor: str) -> tuple[ReplayAudit, ...]:
        self._owner(actor)
        with self._lock:
            return tuple(event for event in self._audit if event.user_id == actor)

    def owner_report(self) -> dict:
        """One fixed partition across users, without filters or other marginals.
        Zero looks identical to 1–4. Withhold the total for any hidden cell,
        including zero, so subtraction cannot reveal even a single missing count.
        """
        with self._lock:
            now = self._now()
            return _live_report(r for r in self._records.values() if now < r.expires_at)

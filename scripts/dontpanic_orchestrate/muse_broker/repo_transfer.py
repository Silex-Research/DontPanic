"""Authorized, single-use repository transfers. No filesystem extraction."""

from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256 as digest
from hmac import compare_digest
from threading import Lock
from typing import Protocol

from .contracts import COUNT, ID, NUMBER, PRINCIPALS, SHA, _valid, array, choice, obj, string
from .oauth_boundary import require

CHUNK_SIZE = 64 * 1024
_HASH = string(64, 64, pattern="[a-f0-9]{64}")
_SCHEMA = obj(
    v=NUMBER,
    manifest_id=ID,
    principal=choice(*PRINCIPALS),
    project_id=ID,
    job_id=ID,
    repo_id=COUNT,
    commit_sha=SHA,
    total_bytes=COUNT,
    chunk_size=NUMBER,
    chunk_count=NUMBER,
    chunks=array(obj(seq=COUNT, size=NUMBER, sha256=_HASH)),
    final_sha256=_HASH,
)


@dataclass(frozen=True)
class Chunk:
    seq: int
    size: int
    sha256: str


@dataclass(frozen=True)
class TransferManifest:
    v: int
    manifest_id: str
    principal: str
    project_id: str
    job_id: str
    repo_id: int
    commit_sha: str
    total_bytes: int
    chunk_size: int
    chunk_count: int
    chunks: tuple[Chunk, ...]
    final_sha256: str

    @classmethod
    def validate(cls, data: dict, max_total_bytes: int) -> "TransferManifest":
        require(_valid(data, _SCHEMA))
        manifest = cls(**{**data, "chunks": tuple(Chunk(**c) for c in data["chunks"])})
        total = manifest.total_bytes
        require(
            manifest.v == 1
            and manifest.repo_id > 0
            and type(max_total_bytes) is int
            and 0 < total <= max_total_bytes
            and manifest.chunk_size == CHUNK_SIZE
            and len(manifest.chunks)
            == manifest.chunk_count
            == (total + CHUNK_SIZE - 1) // CHUNK_SIZE
        )
        for i, chunk in enumerate(manifest.chunks):
            require(chunk.seq == i and chunk.size == min(CHUNK_SIZE, total - i * CHUNK_SIZE))
        return manifest


class TransferStore(Protocol):
    """Private staging area dedicated to one receiver."""

    def append(self, data: bytes) -> None: ...
    def read(self) -> bytes: ...


class InMemoryTransferStore:
    def __init__(self):
        self._data = bytearray()

    def append(self, data: bytes) -> None:
        self._data.extend(data)

    def read(self) -> bytes:
        return bytes(self._data)


class RepoTransferReceiver:
    def __init__(
        self,
        manifest: dict,
        store: TransferStore,
        *,
        max_total_bytes: int,
        authorize: Callable[[TransferManifest], bool],
    ):
        self._manifest = TransferManifest.validate(manifest, max_total_bytes)
        require(callable(authorize) and authorize(self._manifest) is True)
        self._store = store
        self._lock = Lock()
        self._next = 0
        self._hash = digest()
        self._aborted = False

    def accept(self, seq: int, data: bytes, sha256: str) -> None:
        with self._lock:
            require(not self._aborted)
            # Clear only on success, including after storage failures.
            self._aborted = True
            m = self._manifest
            require(type(seq) is int and seq == self._next and seq < m.chunk_count)
            chunk = m.chunks[seq]
            require(
                type(data) is bytes
                and len(data) == chunk.size
                and _valid(sha256, _HASH)
                and compare_digest(sha256, chunk.sha256)
                and compare_digest(digest(data).hexdigest(), chunk.sha256)
            )
            self._hash.update(data)
            if seq + 1 == m.chunk_count:
                require(compare_digest(self._hash.hexdigest(), m.final_sha256))
            self._store.append(data)
            self._next += 1
            self._aborted = False

    def read(self) -> bytes:
        with self._lock:
            require(not self._aborted)
            self._aborted = True
            m = self._manifest
            require(self._next == m.chunk_count)
            data = self._store.read()
            require(
                type(data) is bytes
                and len(data) == m.total_bytes
                and compare_digest(digest(data).hexdigest(), m.final_sha256)
            )
            self._aborted = False
            return data

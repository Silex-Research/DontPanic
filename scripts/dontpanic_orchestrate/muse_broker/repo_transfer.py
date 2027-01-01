"""Authorized, single-use repository transfers. No filesystem extraction."""

import json
import secrets
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from hashlib import sha256 as digest
from hmac import compare_digest
from threading import Lock
from typing import Protocol

from .contracts import (
    COUNT,
    ID,
    MAX_BYTES,
    NUMBER,
    PRINCIPALS,
    SHA,
    _valid,
    array,
    choice,
    obj,
    string,
)
from .lane_idempotency import payload_digest
from .lane_protocol import Admission, validate_request
from .oauth_boundary import require
from .patch_validator import _text, validate_names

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


@dataclass(frozen=True)
class SourceFile:
    """An approved regular blob from the pinned repository, never an archive entry."""

    path: str
    content: bytes = field(repr=False)
    mode: str = "100644"


@dataclass(frozen=True)
class Snapshot:
    """Prepared by the trusted repo adapter before B freezes its payload.

    The transfer is compared byte for byte with this bounded projection. No decoder
    gets to choose a filesystem path, a mode or a second set of opaque handles.
    """

    commit: str
    files: tuple[SourceFile, ...]
    handles: tuple[str, ...]

    @classmethod
    def prepare(cls, commit: str, files: tuple[SourceFile, ...]) -> "Snapshot":
        require(_valid(commit, SHA) and type(files) is tuple and 0 < len(files) <= 128)
        require(
            all(
                type(f) is SourceFile
                and type(f.path) is str
                and type(f.content) is bytes
                and f.mode == "100644"
                for f in files
            )
        )
        require(sum(len(f.content) for f in files) <= MAX_BYTES)
        for file in files:
            _text(file.content)
        ordered = tuple(sorted(files, key=lambda f: f.path))
        validate_names(tuple(f.path for f in ordered))
        snapshot = cls(commit, ordered, tuple(secrets.token_hex(16) for _ in ordered))
        require(len(snapshot.wire()) <= MAX_BYTES)
        return snapshot

    def wire(self) -> bytes:
        return json.dumps(
            [[f.path, f.mode, f.content.decode()] for f in self.files],
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode()

    @property
    def base_digest(self) -> str:
        return tree_digest(self.commit, self.files)

    def payload(self, prompt: str, excerpts: dict[str, tuple[int, int]]) -> dict:
        """Only approved byte ranges. Reject split UTF-8 characters and missing handles."""
        rows = []
        for handle, file in zip(self.handles, self.files, strict=True):
            if file.path in excerpts:
                start, end = excerpts[file.path]
                require(type(start) is type(end) is int and 0 <= start <= end <= len(file.content))
                rows.append(dict(file=handle, text=_text(file.content[start:end])))
        require(rows and len(rows) == len(excerpts))
        context = json.dumps(
            dict(prompt=prompt, files=rows), ensure_ascii=False, separators=(",", ":")
        )
        require(len(context.encode()) <= 64000)
        return dict(base_digest=self.base_digest, context=context)

    def repo_read(
        self, admission: Admission, current: Callable[[], bool]
    ) -> tuple[dict, tuple[bytes, ...]]:
        """Produce a transfer only inside B's redeemed, pinned repo_read step.

        Return only manifest_id on the command channel. The broker keeps these
        bytes in its private transfer store for the matching stage_manifest.
        """
        request = admission.request
        validate_request(request, "worker_to_bot")
        require(
            request["v"] == 2
            and admission.direction == "worker_to_bot"
            and request["operation"] == "repo_read"
            and request["turn"] == 1
            and admission.repo in admission.lane.allowed_repos
            and request["principal"] == admission.lane.principal
            and admission.digest == payload_digest(request["payload"])
            and request["payload"]["commit_sha"] == admission.lane.pinned_commit == self.commit
            and admission.plan.role == "build"
            and admission.plan.base_digest == self.base_digest
            and admission.plan.policy_digest == admission.lane.policy_digest
            and current() is True
        )
        wire = self.wire()
        parts = tuple(wire[i : i + CHUNK_SIZE] for i in range(0, len(wire), CHUNK_SIZE))
        chunks = [
            dict(seq=i, size=len(data), sha256=digest(data).hexdigest())
            for i, data in enumerate(parts)
        ]
        manifest = dict(
            v=1,
            manifest_id=secrets.token_hex(16),
            principal=request["principal"],
            project_id=request["project_id"],
            job_id=request["job_id"],
            repo_id=admission.repo[0],
            commit_sha=self.commit,
            total_bytes=len(wire),
            chunk_size=CHUNK_SIZE,
            chunk_count=len(parts),
            chunks=chunks,
            final_sha256=digest(wire).hexdigest(),
        )
        TransferManifest.validate(manifest, MAX_BYTES)
        require(current() is True)
        return manifest, parts

    def receive(
        self,
        manifest: dict,
        chunks: Iterable[bytes],
        *,
        principal: str,
        project_id: str,
        job_id: str,
        repo_id: int,
        manifest_id: str,
        current: Callable[[], bool],
    ) -> None:
        expected = self.wire()

        def authorize(m):
            return (
                current() is True
                and m.principal == principal
                and m.project_id == project_id
                and m.job_id == job_id
                and m.repo_id == repo_id
                and m.commit_sha == self.commit
                and m.manifest_id == manifest_id
                and m.final_sha256 == digest(expected).hexdigest()
            )

        receiver = RepoTransferReceiver(
            manifest,
            InMemoryTransferStore(),
            max_total_bytes=min(MAX_BYTES, len(expected)),
            authorize=authorize,
        )
        for seq, data in enumerate(chunks):
            require(current() is True and type(data) is bytes and len(data) <= CHUNK_SIZE)
            receiver.accept(seq, data, digest(data).hexdigest())
        require(receiver.read() == expected and current() is True)


def tree_digest(commit: str, files: tuple[SourceFile, ...]) -> str:
    return payload_digest(
        dict(
            commit=commit,
            files=sorted((f.path, f.mode, digest(f.content).hexdigest()) for f in files),
        )
    )

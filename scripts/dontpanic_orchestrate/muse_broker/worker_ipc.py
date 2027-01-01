"""One request per preconnected Unix stream. No listeners or service startup.

The trusted launcher checks paths, ACLs, profile pins and isolation probes
before handing over descriptors. Each endpoint checks its own UID, kernel
peer and socket address before accepting any bytes. Never take a UID or
path from a frame. The broker alone owns AuthorizationService and signing.
"""

import ctypes
import os
import socket
import stat
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from .contracts import ID, _valid
from .lane_protocol import (
    MAX_FRAME_BYTES,
    Direction,
    decode_frame,
    encode_frame,
    validate_request,
    validate_response,
    verify_peer_uid,
)
from .lane_registry import LaneRegistry
from .model_policy import ModelPolicy
from .oauth_boundary import Denied, require

if TYPE_CHECKING:
    from .authz_service import AuthorizationService


def peer_uid(stream: socket.socket) -> int:
    require(stream.family == socket.AF_UNIX and stream.type == socket.SOCK_STREAM)
    if sys.platform != "darwin":
        raise Denied()
    uid, gid = ctypes.c_uint(), ctypes.c_uint()
    # getpeereid(3) is in libSystem. CPython exposes no portable wrapper.
    lib = ctypes.CDLL(None)
    require(lib.getpeereid(stream.fileno(), ctypes.byref(uid), ctypes.byref(gid)) == 0)
    verify_peer_uid(uid.value, uid.value)
    return uid.value


def _protected(path: str, owner: int):
    for directory in Path(path).parents:
        info = directory.lstat()
        require(
            stat.S_ISDIR(info.st_mode) and info.st_uid in (0, owner) and not info.st_mode & 0o022
        )
    info = os.lstat(path)
    require(
        stat.S_ISSOCK(info.st_mode)
        and info.st_uid in (0, owner)
        and not info.st_mode & 0o007
        and info.st_nlink == 1
    )


@dataclass(frozen=True)
class Endpoint:
    principal: str
    direction: Direction
    path: str
    client: int
    server: int
    limit: int

    @classmethod
    def pinned(
        cls,
        registry: LaneRegistry,
        policy: ModelPolicy,
        principal: str,
        direction: Direction,
        *,
        broker: int,
        proxy: int,
        owner: int,
        worker_profile: bytes,
        test_profile: bytes,
        verify_acl: Callable[[str, int, int], bool],
        probes: Callable[[str], bool],
    ):
        """Fail closed without independent ACL and negative-probe evidence."""
        lane = registry.binding(principal)
        binding = policy.bindings[principal]
        require(
            policy.enabled
            and policy.local["enabled"]
            and registry.scoped
            and policy.digest == lane.policy_digest
            and direction in ("broker_to_worker", "worker_to_bot")
        )
        identities = (broker, proxy, owner, *(registry.binding(p).uid for p in policy.bindings))
        require(len(set(identities)) == len(identities))
        for uid in identities:
            verify_peer_uid(uid, uid)
        for name, data in (("worker", worker_profile), ("test", test_profile)):
            require(
                type(data) is bytes
                and binding[name + "_profile_digest"] == "sha256:" + sha256(data).hexdigest()
            )
        if direction == "broker_to_worker":
            path, client, server = lane.socket_path, broker, lane.uid
        else:
            path, client, server = lane.proxy_path, lane.uid, proxy
        _protected(path, owner)
        require(verify_acl(path, client, server) is True and probes(principal) is True)
        return cls(principal, direction, path, client, server, policy.limits["frame_bytes"])

    def verify(self, stream: socket.socket, *, accepting: bool) -> int:
        require(type(accepting) is bool)
        verify_peer_uid(os.geteuid(), self.server if accepting else self.client)
        path = stream.getsockname() if accepting else stream.getpeername()
        require(path == self.path)
        observed = peer_uid(stream)
        verify_peer_uid(observed, self.client if accepting else self.server)
        return observed

    def _read(self, stream, deadline):
        def exact(size):
            buf = bytearray()
            while len(buf) < size:
                stream.settimeout(_remaining(deadline))
                block = stream.recv(size - len(buf))
                require(bool(block))
                buf.extend(block)
            return bytes(buf)

        prefix = exact(4)
        size = int.from_bytes(prefix, "big")
        require(0 < size <= self.limit <= MAX_FRAME_BYTES)
        frame = prefix + exact(size)
        stream.settimeout(_remaining(deadline))
        require(stream.recv(1) == b"")
        return frame

    def _send(self, stream, message, deadline):
        frame = encode_frame(message)
        require(len(frame) - 4 <= self.limit <= MAX_FRAME_BYTES)
        stream.settimeout(_remaining(deadline))
        stream.sendall(frame)
        stream.shutdown(socket.SHUT_WR)

    def _request(self, request):
        validate_request(request, self.direction)
        require(request["v"] == 2 and request["principal"] == self.principal)

    def exchange(self, stream, request, deadline):
        with stream:
            self.verify(stream, accepting=False)
            self._request(request)
            self._send(stream, request, deadline)
            response = decode_frame(self._read(stream, deadline))
            validate_response(response, request)
            return response

    def receive(self, stream, dispatch, deadline):
        """Dispatch through the trusted authorization boundary, never a raw model handler."""
        with stream:
            caller = self.verify(stream, accepting=True)
            frame = self._read(stream, deadline)
            request = decode_frame(frame)
            self._request(request)
            response = dispatch(
                frame, principal=self.principal, caller_uid=caller, server_uid=self.server
            )
            validate_response(response, request)
            self._send(stream, response, deadline)


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    require(0 < remaining <= 1800)
    return remaining


@dataclass(frozen=True)
class WorkerAuthority:
    """Broker-side RPC surface for one worker job, over its verified proxy channel.

    Construct only after verifying the worker peer. Bind the principal and
    job from the broker dispatch. The worker supplies neither routing nor UID.
    """

    service: "AuthorizationService"
    principal: str
    job_id: str
    caller_uid: int

    def __post_init__(self):
        verify_peer_uid(self.caller_uid, self.service.registry.binding(self.principal).uid)
        require(_valid(self.job_id, ID))

    def start(self, dispatch: str) -> str:
        return self.service.start_worker(self.job_id, caller_uid=self.caller_uid, dispatch=dispatch)

    def renew(self, worker: str) -> str:
        return self.service.renew(worker, self.job_id, caller_uid=self.caller_uid)

    def step(self, worker: str, turn: int, operation: str, digest: str) -> str:
        return self.service.issue_step(
            worker, self.job_id, turn, operation, digest, caller_uid=self.caller_uid
        )

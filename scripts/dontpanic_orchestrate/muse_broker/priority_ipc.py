"""Harness end of the runner arbiter. No listener or outbound connection.

One bounded JSON message per protected Unix connection. The runner aggregates
overlapping leases. Generation increases on every state change, including the
last release, and survives restart. Heartbeats are epoch milliseconds. An
unchanged generation can only refresh the identical state.
"""

import json
import socket
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass

from .contracts import Rejected, _invalid_number, _parse_int, _unique
from .oauth_boundary import Denied, require


@dataclass(frozen=True)
class Priority:
    generation: int
    demand: int
    active: int
    stop: bool
    heartbeat: int

    @property
    def busy(self) -> bool:
        return self.stop or self.demand > 0 or self.active > 0


def peer_uid(connection: socket.socket) -> int:
    """Use only the peer of the accepted socket, never a UID in the frame."""
    require(connection.family == socket.AF_UNIX)
    if sys.platform == "darwin":
        # LOCAL_PEERCRED returns xucred, beginning with cr_version and cr_uid.
        raw = connection.getsockopt(0, socket.LOCAL_PEERCRED, 128)
        version, uid = struct.unpack_from("=II", raw)
        require(version == 0)
        return uid
    if sys.platform.startswith("linux"):
        raw = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        return struct.unpack("=iII", raw)[1]
    raise Denied()


class PriorityIPC:
    """The protected transport supplies a complete frame and its accepted socket."""

    def __init__(self, runner_uid: int, publish: Callable[[Priority], bool]):
        require(type(runner_uid) is int and runner_uid > 0)
        self._uid = runner_uid
        self._publish = publish

    def receive(self, connection: socket.socket, frame: bytes) -> bool:
        try:
            uid = peer_uid(connection)
            require(type(uid) is int and uid == self._uid)
            require(type(frame) is bytes and len(frame) <= 512)
            data = json.loads(
                frame.decode(),
                object_pairs_hook=_unique,
                parse_int=_parse_int,
                parse_float=_invalid_number,
                parse_constant=_invalid_number,
            )
            require(
                type(data) is dict
                and data.keys() == {"generation", "demand", "active", "stop", "heartbeat"}
            )
            require(
                type(data["stop"]) is bool
                and all(type(v) is int and 0 <= v < 2**63 for k, v in data.items() if k != "stop")
            )
            message = Priority(**data)
        except (Denied, Rejected, ValueError, OSError, AttributeError, struct.error):
            return False
        return self._publish(message)

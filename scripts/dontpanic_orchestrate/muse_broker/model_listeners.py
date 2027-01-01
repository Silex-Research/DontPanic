"""Read-only host inspection and validation of the supervisor's private guest inventory.

All inventories are complete snapshots, including IPv6. A missing inventory is never
equivalent to an empty one. No HTTP probes, launchctl, model commands or service changes.
"""

import ctypes
import hashlib
import ipaddress
import os
import plistlib
import re
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .contracts import MAX_BYTES, PRINCIPALS
from .model_policy import ModelPolicy


@dataclass(frozen=True)
class Listener:
    address: str
    port: int
    pid: int
    uid: int
    executable_digest: str
    parent: int


@dataclass(frozen=True)
class HostPins:
    service: Path
    service_digest: str
    executable: Path
    executable_digest: str
    uid: int


@dataclass(frozen=True)
class Guest:
    """The launcher's expected private processes, independent of the socket inspection."""

    lease: str
    principal: str
    uid: int
    daemon: int
    runners: tuple[int, ...]


@dataclass(frozen=True)
class Runtime:
    """Trusted supervisor observation. No guest means verified empty, including helpers."""

    lease: str | None
    forwarding: bool
    network_devices: int
    vsock_ports: tuple[int, ...]
    peers_restricted: bool
    listeners: tuple[Listener, ...]


def _positive(n: int) -> bool:
    return type(n) is int and n > 0


def _private(sock: Listener, uid: int, digest: str) -> bool:
    return (
        type(sock) is Listener
        and sock.address == "127.0.0.1"
        and _positive(sock.port)
        and sock.port <= 65535
        and _positive(sock.pid)
        and _positive(sock.uid)
        and sock.uid == uid
        and _positive(sock.parent)
        and re.fullmatch("[0-9a-f]{64}", digest) is not None
        and sock.executable_digest == digest
    )


def _binds(
    sockets: tuple[Listener, ...],
    authority: str,
    uid: int,
    daemon_digest: str,
    runner_digest: str,
    expected: Guest | None = None,
) -> bool:
    if type(sockets) is not tuple or not _positive(uid):
        return False
    if not sockets:
        return expected is None  # only the host service may be stopped
    if len({s.port for s in sockets}) != len(sockets) or len({s.pid for s in sockets}) != len(
        sockets
    ):
        return False
    servers = [s for s in sockets if f"{s.address}:{s.port}" == authority]
    if len(servers) != 1 or not _private(servers[0], uid, daemon_digest):
        return False
    daemon = servers[0].pid
    runners = [s for s in sockets if s.pid != daemon]
    if expected is not None and not (
        _positive(expected.daemon)
        and expected.daemon == daemon
        and type(expected.runners) is tuple
        and all(map(_positive, expected.runners))
        and sorted(expected.runners) == sorted(s.pid for s in runners)
    ):
        return False
    return all(s.parent == daemon and _private(s, uid, runner_digest) for s in runners)


def runtime_safe(
    policy: ModelPolicy,
    expected: Guest | None,
    actual: Runtime,
    daemon_digest: str,
    runner_digest: str,
) -> bool:
    """Check the guest before context and during inference. Check absence after teardown."""
    if not (
        type(actual) is Runtime
        and actual.forwarding is False
        and type(actual.network_devices) is int
        and actual.network_devices == 0
        and actual.peers_restricted is True
    ):
        return False
    if expected is None:
        return actual.lease is None and actual.listeners == () and actual.vsock_ports == ()
    return (
        type(expected) is Guest
        and expected.principal in PRINCIPALS
        and type(expected.lease) is str
        and bool(expected.lease)
        and actual.lease == expected.lease
        and actual.vsock_ports == (policy.transport["vsock_port"],)
        and type(actual.vsock_ports[0]) is int
        and _binds(
            actual.listeners,
            policy.transport["guest_authority"],
            expected.uid,
            daemon_digest,
            runner_digest,
            expected,
        )
    )


def host_safe(
    policy: ModelPolicy, pins: HostPins, service: bytes, sockets: tuple[Listener, ...]
) -> bool:
    """Check the installed LaunchAgent even if it has no running process."""
    authority = policy.transport["host_monitor_authority"]
    if hashlib.sha256(service).hexdigest() != pins.service_digest:
        return False
    spec = plistlib.loads(service)
    return (
        spec.get("ProgramArguments") == [str(pins.executable), "serve"]
        and spec.get("Program", str(pins.executable)) == str(pins.executable)
        and spec.get("EnvironmentVariables", {}).get("OLLAMA_HOST")
        in (authority, "http://" + authority)
        and "Sockets" not in spec
        and _binds(sockets, authority, pins.uid, pins.executable_digest, pins.executable_digest)
    )


def _path(pid: int) -> Path:
    # Kernel process identity, never the user-controlled command line or short name.
    buffer = ctypes.create_string_buffer(4096)
    if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buffer, len(buffer)) <= 0:
        raise OSError("process inspection failed")
    return Path(os.fsdecode(buffer.value))


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _records(output: str):
    """lsof field mode. Never coalesce multiple descriptors with the same address."""
    fields = {}
    for line in output.splitlines():
        key, value = line[:1], line[1:]
        if not value or key not in "pRcuftn":
            raise OSError
        if key == "p" and fields or key == "f" and "f" in fields:
            if fields.keys() != set("pRcuftn"):
                raise OSError
            yield fields
            fields = {} if key == "p" else {k: fields[k] for k in "pRcu"}
        if key in fields or key in "pRuf" and not value.isdecimal():
            raise OSError
        fields[key] = value
    if fields.keys() != set("pRcuftn"):
        raise OSError
    yield fields


def inspect_host(policy: ModelPolicy, pins: HostPins) -> bool:
    """Root sees all users' sockets. The fixed lsof filter includes both address families."""
    if os.geteuid() != 0 or not pins.service.is_absolute() or not pins.executable.is_absolute():
        raise PermissionError
    path = pins.executable.resolve(strict=True)
    digest = _digest(path)
    if digest != pins.executable_digest:
        return False
    result = subprocess.run(  # noqa: S603
        ["/usr/sbin/lsof", "-nPR", "-iTCP", "-sTCP:LISTEN", "-FpRcuftn"],
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        capture_output=True,
        text=True,
        timeout=1,
    )
    if result.stderr or (result.returncode != 0 and (result.returncode != 1 or result.stdout)):
        raise OSError("listener inspection failed")
    sockets = []
    other_parents = set()
    port = int(policy.transport["host_monitor_authority"].split(":")[1])
    for row in _records(result.stdout) if result.returncode == 0 else ():
        address, _, number = row["n"].rpartition(":")
        if (
            row["t"] not in ("IPv4", "IPv6")
            or not number.isdecimal()
            or not 0 < int(number) <= 65535
        ):
            raise OSError
        if address != "*":
            ip = ipaddress.ip_address(address.removeprefix("[").removesuffix("]"))
            if row["t"] != f"IPv{ip.version}":
                raise OSError
        if int(number) == policy.transport["vsock_port"]:
            return False
        pid = int(row["p"])
        executable = _path(pid)
        if executable != path:
            if (
                int(number) == port
                or "ollama" in row["c"].lower()
                or "ollama" in executable.name.lower()
            ):
                return False
            other_parents.add(int(row["R"]))
            continue
        if row["t"] != "IPv4":
            return False
        sockets.append(Listener(address, int(number), pid, int(row["u"]), digest, int(row["R"])))
    if any(s.pid in other_parents for s in sockets):
        return False  # a model child with an unpinned executable also has a listener
    fd = os.open(pins.service, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
            raise OSError
        return host_safe(policy, pins, stream.read(MAX_BYTES + 1), tuple(sockets))

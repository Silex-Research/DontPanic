"""Trusted host side of the disposable runtime. No daemon or default admission path.

Run in the independent control service, never in the worker. Control methods are
mandatory, bounded local operations. No broker or ledger lock spans a VM wait.
"""

import math
import os
import select
import stat
import subprocess
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Protocol

from dontpanic_orchestrate.muse_broker.lane_idempotency import payload_digest
from dontpanic_orchestrate.muse_broker.lane_protocol import decode_frame
from dontpanic_orchestrate.muse_broker.local_proxy import Lease, Unavailable, require, runtime_spec
from dontpanic_orchestrate.muse_broker.model_policy import ModelPolicy

ROOT = Path("/Library/Application Support/KidsHarness/Runtime")
GIB = 1 << 30


@dataclass(frozen=True)
class Health:
    """From the trusted host observer. Headroom is net of all reservations."""

    observed: float
    load5: float
    memory_free: int
    disk_free: int
    footprint: int
    normal_pressure: bool


@dataclass(frozen=True)
class Exit:
    elapsed_ms: int
    stopped: bool
    reaped: bool
    empty: bool
    forced: bool


class Controls(Protocol):
    def claim(self, lease: Lease) -> bool:
        """Atomic single-use lease, including the global slot and per-user authorization."""
        ...

    def current(self, lease: Lease) -> bool:
        """Independent stops, expiry, exposure, priority, profiles, liveness and generation."""
        ...

    def health(self, lease: Lease) -> Health: ...
    def empty(self, lease: Lease) -> bool:
        """Independent inventory. No surviving VM, launcher or helpers for this lease."""
        ...

    def settle(self, lease: Lease, evidence: Exit) -> bool:
        """Settle once. Never release the slot without confirmed emptiness."""
        ...

    def quarantine(self, lease: Lease) -> None:
        """Deny admission, retain uncertain reservations and request level 3 containment."""
        ...


def pinned(path, expected):
    for directory in path.parents:
        info = directory.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1)
        require(not info.st_mode & 0o7222)
        digest = sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        require("sha256:" + digest.hexdigest() == expected)
        return info


class Launcher:
    """Construct once per protected release from independently approved manifest pins."""

    def __init__(self, policy: ModelPolicy, *, policy_digest, kernel, images, uid, gid):
        require(policy.digest == policy_digest and set(images) == {"fast", "code"})
        require(len({*images.values(), kernel, policy.transport["guest_image_digest"]}) == 4)
        require(type(uid) is type(gid) is int and min(uid, gid) > 0)
        for slot in images:
            runtime_spec(policy, slot)
        self.digest = policy.digest
        self.uid, self.gid = uid, gid
        self.files = {
            ROOT / "launcher": policy.transport["launcher_digest"],
            ROOT / "kernel": kernel,
            **{
                ROOT / "profiles" / principal / f"{role}.sb": binding[f"{role}_profile_digest"]
                for principal, binding in policy.bindings.items()
                for role in ("worker", "test")
            },
            ROOT / "root.sqfs": policy.transport["guest_image_digest"],
            **{ROOT / f"{slot}.sqfs": value for slot, value in images.items()},
        }
        # Hash the entire immutable release at startup, outside the metered boot.
        self.identity = {p: pinned(p, value) for p, value in self.files.items()}
        subprocess.run(  # noqa: S603
            ["/usr/bin/codesign", "--verify", "--strict", ROOT / "launcher"],
            env={},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=True,
        )

    def start(self, policy, slot, heartbeat):
        require(self.digest == policy.digest)
        for path, original in self.identity.items():
            info = path.lstat()
            require(
                os.path.samestat(original, info)
                and original.st_ctime_ns == info.st_ctime_ns
                and original.st_size == info.st_size
                and original.st_mtime_ns == info.st_mtime_ns
            )
        profile = runtime_spec(policy, slot)["profile"]
        deadlines = policy.limits["deadlines"]
        return subprocess.Popen(  # noqa: S603
            [
                ROOT / "launcher",
                slot,
                str(profile["vcpus"]),
                str(profile["memory_gib"]),
                str(deadlines["boot_seconds"]),
                str(deadlines["connect_seconds"]),
                str(profile["active_seconds"] - deadlines["teardown_seconds"]),
                str(heartbeat),
            ],
            user=self.uid,
            group=self.gid,
            extra_groups=(),
            cwd="/",
            env={},
            umask=0o077,
            start_new_session=True,
            close_fds=True,
            pass_fds=(heartbeat,),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )


class Pipe:
    """Read and write one capped frame at a time, polling admission even on partial I/O."""

    def __init__(self, child, check, cap):
        self.reader = child.stdout.fileno()
        self.writer = child.stdin.fileno()
        self.check, self.cap = check, cap
        os.set_blocking(self.reader, False)
        os.set_blocking(self.writer, False)

    def read(self, size, until):
        buf = bytearray()
        while len(buf) < size:
            self.check(until)
            if select.select([self.reader], [], [], 0.1)[0]:
                data = os.read(self.reader, size - len(buf))
                require(bool(data))
                buf.extend(data)
        return bytes(buf)

    def frame(self, until):
        head = self.read(4, until)
        size = int.from_bytes(head, "big")
        require(0 < size <= self.cap)
        return head + self.read(size, until)

    def send(self, frame, until):
        require(4 < len(frame) <= self.cap + 4)
        data = memoryview(frame)
        while data:
            self.check(until)
            if select.select([], [self.writer], [], 0.1)[1]:
                self.check(until)
                data = data[os.write(self.writer, data[:4096]) :]


class Supervisor:
    def __init__(self, controls: Controls, launcher: Launcher):
        self.controls = controls
        self.launcher = launcher

    def current(self, lease):
        return self.controls.current(lease)

    def run(self, policy, lease, frame):
        spec = runtime_spec(policy, lease.slot)
        require(policy.digest == lease.policy_digest and lease.principal in policy.bindings)
        require(type(lease.deadline) in (float, int) and math.isfinite(lease.deadline))
        require(self.controls.claim(lease))
        start = time.monotonic()
        wall = time.time()
        deadlines = policy.limits["deadlines"]
        end = min(lease.deadline, start + spec["profile"]["active_seconds"])
        work = end - deadlines["teardown_seconds"]
        boot = min(work, start + deadlines["boot_seconds"])
        child = reply = beat = listen = None
        stopped = reaped = empty = forced = isolation_fault = False
        next_beat = 0

        def check(until):
            nonlocal wall, next_beat
            current = time.time()
            require(math.isfinite(current) and current >= wall)
            wall = current
            require(self.current(lease))
            sample = self.controls.health(lease)
            host = policy.limits["host"]
            now = time.monotonic()
            require(now < until and 0 <= now - sample.observed <= host["sample_seconds"])
            require(
                sample.normal_pressure is True
                and type(sample.load5) in (float, int)
                and 0 <= sample.load5 < policy.limits["load"]["block_at"]
            )
            for n in (sample.memory_free, sample.disk_free, sample.footprint):
                require(type(n) is int and n >= 0)
            require(sample.memory_free >= GIB * host["available_memory_gib"])
            require(sample.disk_free >= GIB * policy.limits["disk"]["free_gib"])
            require(sample.footprint <= GIB * host["reserved_memory_gib"])
            if beat is not None and now >= next_beat:
                require(os.write(beat, b".") == 1)
                next_beat = now + 0.4

        try:
            check(boot)
            listen, beat = os.pipe()
            os.set_blocking(beat, False)
            child = self.launcher.start(policy, lease.slot, listen)
            pipe = Pipe(child, check, spec["frame_bytes"])
            ready_frame = pipe.frame(boot)
            isolation_fault = True
            ready = decode_frame(ready_frame)
            require(ready == {"ready": payload_digest(spec)})
            isolation_fault = False
            check(boot)
            pipe.send(frame, work)
            reply = pipe.frame(work)
            check(work)
            end = min(end, time.monotonic() + deadlines["teardown_seconds"])
            stopped = pipe.read(1, end) == b"X"
            require(stopped)
            require(child.wait(timeout=max(0, min(1, end - time.monotonic()))) == 0)
            require(os.read(pipe.reader, 1) == b"")
        except Exception:
            reply = None
        finally:
            for fd in (listen, beat):
                if fd is not None:
                    os.close(fd)
            beat = None
            try:
                if child is not None:
                    forced = child.poll() is None
                    if forced:
                        child.terminate()
                        try:
                            child.wait(timeout=1)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            child.wait(timeout=2)
                    child.stdin.close()
                    child.stdout.close()
                reaped = child is None or child.poll() is not None
                empty = self.controls.empty(lease) is True
            except Exception:
                empty = False
            elapsed = math.ceil((time.monotonic() - start) * 1000) if child is not None else 0
            exit_info = Exit(elapsed, stopped, reaped, empty, forced)
            safe = reaped and empty and time.monotonic() <= end
            try:
                if not safe or isolation_fault:
                    self.controls.quarantine(lease)
            finally:
                try:
                    require(self.controls.settle(lease, exit_info))
                except Exception:
                    self.controls.quarantine(lease)
                    raise Unavailable() from None
        require(safe and stopped and not forced and reply is not None)
        check(end)
        return reply

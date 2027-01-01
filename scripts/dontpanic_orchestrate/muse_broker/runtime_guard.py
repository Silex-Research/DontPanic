"""Root-only, independent last line of containment for the disposable runtime.

The trusted supervisor publishes short lived inventory evidence beside control/.
Only the service owning the runtime may publish, never the broker or a worker.
Missing evidence cannot attest to a clean stop. A second launchd job checks
even while the broker, the supervisor, or its RPC thread is hung.
"""

import hashlib
import math
import os
import secrets
import sys
import time
from contextlib import suppress
from pathlib import Path

from .contracts import MAX_BYTES, PRINCIPALS
from .control_directory import ControlDirectory, ExposureWindow
from .funnel_watchdog import CONTROL, exact_mapping, lockdown, pinned_origin, read_routes
from .model_policy import parse_policy
from .oauth_boundary import require

CONFIG = Path("/opt/kids-harness/config/model-lanes.json")
INVENTORY = "RUNTIME-INVENTORY"


class Inventory:
    """No pid, request contents, raw lease or job identifiers on disk."""

    def __init__(self, directory, policy, *, clock=time.time, monotonic=time.monotonic):
        require(policy.enabled and policy.local["enabled"] and not policy.unapproved)
        self._store, self.policy = directory, policy
        self.clock, self.monotonic = clock, monotonic
        self.age = policy.limits["host"]["sample_seconds"]
        self._base = directory._path.parent

    def _binding(self, state, actor):
        # An unrelated disable cannot invalidate an active peer's evidence.
        key = (
            self.policy.digest,
            state.label,
            state.opened,
            state.window,
            state.stops.get("all"),
            actor,
            state.stops.get(actor),
            actor in state.disabled,
        )
        return hashlib.sha256(repr(key).encode("ascii")).hexdigest()

    def publish(self, actor, *, inspect, pins, reconciled):
        """Run from the supervisor's independent sampling loop, also while idle.

        inspect(None) must verify no lease, VM, helpers, tests or forwarding.
        inspect(actor) must verify exactly one owned slot with fresh pulses.
        Reopening also needs reconciled reservations and current release pins.
        """
        require(actor is None or actor in PRINCIPALS)
        state = self._store.snapshot()
        wall, tick = self.clock(), self.monotonic()
        require(inspect(actor) is True)
        # Broker loss cannot prevent attesting to an empty machine. It can
        # prevent reopening until the reservations have been reconciled.
        clean = False
        if actor is None:
            with suppress(Exception):
                clean = pins() is True and reconciled() is True
        if actor:
            ExposureWindow(self._store, self.clock, 30).check(state=state)
            require(not state.pending and actor not in state.disabled and "all" in state.stops)
        binding = self._binding(state, actor)
        require(binding == self._binding(self._store.snapshot(), actor))
        raw = f"{actor or 'empty'} {binding} {wall} {tick} {int(clean)}\n"
        self._store._trusted(self._base.lstat())
        temp = self._base / (".inventory-" + secrets.token_hex(12))
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write(raw)
        os.replace(temp, self._base / INVENTORY)

    def sample(self, owner, *, inspect, pins, reconciled, wait=time.sleep):
        """Independent sampler. A failed observation never refreshes the evidence."""
        while True:
            try:
                self.publish(owner(), inspect=inspect, pins=pins, reconciled=reconciled)
            except Exception:
                print("runtime_sample_failed", file=sys.stderr, flush=True)
            wait(min(0.2, self.age / 2))

    def verify(self, command, *, routes=None):
        fd = os.open(self._base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            self._store._trusted(os.fstat(fd))
            raw = self._store._content(INVENTORY, fd, limit=192)
        finally:
            os.close(fd)
        label, binding, wall, tick, clean = raw.decode("ascii").split()
        actor = None if label == "empty" else label
        require(actor is None or actor in PRINCIPALS)
        require(clean in ("0", "1"))
        # Read both route inventories before checking evidence freshness.
        mapped = routes() if routes else None
        state = self._store.snapshot()
        if routes:
            public = command == "REOPEN" and bool(state.window and state.window.public)
            require(mapped is public)
        require(binding == self._binding(state, actor))
        for now, sample in ((self.clock(), float(wall)), (self.monotonic(), float(tick))):
            require(math.isfinite(now) and 0 <= now - sample <= self.age)
        if actor:
            ExposureWindow(self._store, self.clock, 30).check(state=state)
            require(not state.pending and actor not in state.disabled)
            require(
                command
                in ("watch", "DISABLE-user-a", "DISABLE-user-b", "CLEAR-user-a", "CLEAR-user-b")
                and not command.endswith(actor)
            )
        if command == "REOPEN":
            require(state.pending and not state.marker and clean == "1" and "all" in state.stops)
            require(
                state.window and state.heartbeat and state.window.deadline == state.heartbeat[0]
            )
            now = self.clock()
            require(0 <= now - state.heartbeat[1] <= 10 and 0 < state.window.deadline - now <= 1800)
        return True


def installed():
    store = ControlDirectory(CONTROL)
    directory = os.open(CONFIG.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        store._trusted(os.fstat(directory))
        raw = store._content(CONFIG.name, directory, limit=MAX_BYTES)
    finally:
        os.close(directory)
    return Inventory(store, parse_policy(raw))


def watch(*, load=installed, stop=lockdown, wait=time.sleep, ticks=time.monotonic):
    """Allow a bounded transition to empty, then force lockdown. Never renew stale proof."""
    failed_at = None
    while True:
        try:
            load().verify("watch")
            failed_at = None
        except Exception:
            now = ticks()
            if failed_at is None:
                failed_at = now
            if not 0 <= now - failed_at < 2:
                print("runtime_closure_unverified", file=sys.stderr, flush=True)
                try:
                    stop()
                except Exception:
                    print("lockdown_failed", file=sys.stderr, flush=True)
        wait(0.2)


def main(args):
    if os.geteuid() or len(args) != 1:
        return 1
    if args == ["watch"]:
        watch()

    def mapping():
        return exact_mapping(read_routes(), pinned_origin())

    routes = mapping if args[0] in ("LOCKDOWN", "REOPEN") else None
    until = time.monotonic() + 4
    while time.monotonic() < until:
        try:
            if installed().verify(args[0], routes=routes):
                return 0
        except Exception:
            time.sleep(0.1)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

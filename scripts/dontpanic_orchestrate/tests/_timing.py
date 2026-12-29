"""Time limits for tests that wait on real threads, sockets and processes.

These limits only decide when to call something hung. A passing test never
waits for them, so they are set for a machine saturated by parallel builds,
where starting a process that normally takes 0.1s has taken more than 30s. A
real hang still fails: every limit is finite.

Never use them to assert how fast something is. Inject a clock for that.
"""

from __future__ import annotations

import time
from collections.abc import Callable

WAIT_SECONDS = 60.0
"""In-process waits: a thread to act, a loopback socket to answer."""

VALIDATOR_SECONDS = 180.0
"""The plan validator the doctor starts. Below SUBPROCESS_SECONDS, so when the
validator hangs inside a doctor subprocess the doctor reports it first."""

SUBPROCESS_SECONDS = 300.0
"""A whole CLI run in a child process."""


def wait_until(
    condition: Callable[[], object], failure: str, *, timeout: float = WAIT_SECONDS
) -> None:
    """Poll until ``condition()`` is true. Raise AssertionError at the limit."""
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"{failure} (waited {timeout:g}s)")
        time.sleep(0.02)

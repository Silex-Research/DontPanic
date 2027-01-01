"""Recording loopback receiver for the status webhook tests.

It follows the receiver rules in ``docs/ECOSYSTEM.md``: every delivery is
acknowledged, and an ``Idempotency-Key`` it already processed is not processed
again.
"""

from __future__ import annotations

import json
import os
import socket
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from dontpanic_orchestrate.tests._timing import WAIT_SECONDS

LOSE_ACK = "lose the acknowledgement"
HANG = "never answer"
DRIP = "send one byte at a time and never finish"


class Receiver(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, answers: tuple[int | str, ...]) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.answers = list(answers)
        # What was already on disk when a request arrived: see "observed".
        self.observe: Callable[[dict[str, Any]], Any] = lambda body: None
        self.requests: list[dict[str, Any]] = []
        self.processed: dict[str, dict[str, Any]] = {}
        self.closing = threading.Event()
        self.lock = threading.Lock()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/hook/synthetic-status-marker"

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [r["body"] for r in self.requests]

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A sender that gave up closes its socket. That is not a test failure."""


class _Handler(BaseHTTPRequestHandler):
    server: Receiver

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        key = self.headers["Idempotency-Key"]
        body = json.loads(raw)
        observed = self.server.observe(body)
        with self.server.lock:
            answer = self.server.answers.pop(0) if self.server.answers else 204
            self.server.requests.append(
                {
                    "method": "POST",
                    "headers": dict(self.headers),
                    "raw": raw,
                    "key": key,
                    "body": body,
                    "observed": observed,
                }
            )
            if answer == LOSE_ACK or (isinstance(answer, int) and 200 <= answer < 300):
                self.server.processed.setdefault(key, body)
        if answer == LOSE_ACK:
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
        elif answer == HANG:
            self.close_connection = True
            self.server.closing.wait(WAIT_SECONDS)
        elif answer == DRIP:
            self.close_connection = True
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: ")
            for _ in range(int(WAIT_SECONDS / 0.05)):
                self.wfile.write(b"x")
                if self.server.closing.wait(0.05):
                    return
            self.wfile.write(b"\r\nContent-Length: 0\r\n\r\n")
        else:
            self.send_response(answer, "receiver-said-this")
            if 300 <= answer < 400:
                self.send_header("Location", self.server.url)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def do_GET(self) -> None:
        self.server.requests.append({"method": "GET"})
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@contextmanager
def receiver(*answers: int | str) -> Iterator[Receiver]:
    """Answer each request from ``answers`` in turn, then 204 for the rest."""
    server = Receiver(answers)
    thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.closing.set()
        server.shutdown()
        server.server_close()
        thread.join(WAIT_SECONDS)


FILE_ENV = "DONTPANIC_STATUS_WEBHOOK_FILE"
CONTROL = "synthetic-control"
UNRELATED = "synthetic-unrelated-credential"
SAFE_RECORD = {"control": CONTROL, "marker_present": False}


def configure(monkeypatch: pytest.MonkeyPatch, url: str, name: str = "status.json") -> Path:
    """Provision a private file under the isolated test home."""
    path = Path(os.environ["DONTPANIC_HOME"]) / name
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps({"webhook_url": url}))
    path.chmod(0o600)
    monkeypatch.setenv(FILE_ENV, str(path))
    return path


def write_probe(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Only a known control and a boolean can reach the log, even on failure."""
    monkeypatch.setenv("STATUS_TEST_CONTROL", CONTROL)
    monkeypatch.setenv("DONTPANIC_TEST_CREDENTIAL", UNRELATED)
    probe = root / "probe.py"
    probe.write_text(
        f"""import json
import os

control = os.environ.get("STATUS_TEST_CONTROL")
print(json.dumps({{
    "control": control if control == {CONTROL!r} else None,
    "marker_present": any("synthetic-status-marker" in v for v in os.environ.values()),
}}))
"""
    )
    return probe


def assert_clean(text: str) -> None:
    # Keep prompts, diagnostics and evidence out of pytest's assertion diff.
    contaminated = "synthetic-status-marker" in text or UNRELATED in text
    assert not contaminated, "synthetic credential in output"


def unused_url() -> str:
    """A loopback URL that refuses connections."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}/hook/synthetic-status-marker"

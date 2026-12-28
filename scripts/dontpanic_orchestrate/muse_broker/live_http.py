"""Strict HTTP/1.1 over loopback. One bounded request per connection, no policy here."""

import re
import socket
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from http import HTTPStatus
from http.client import HTTPConnection
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import BoundedSemaphore
from typing import Protocol

from .contracts import MAX_BYTES
from .edge_policy import EdgeRequest
from .oauth_boundary import Denied, require

HOST = "127.0.0.1"
HEAD_LIMIT = 64 * 1024
RESPONSE_LIMIT = 4 * 1024 * 1024
_REQUEST = re.compile(r"([A-Z]{1,16}) (\S+) HTTP/1\.1")

Headers = tuple[tuple[str, str], ...]


@dataclass(frozen=True, repr=False)
class Reply:
    status: int
    headers: Headers = ()
    body: bytes = b""


class App(Protocol):
    def respond(self, request: EdgeRequest) -> Reply: ...
    def label(self, target: str) -> str: ...


def _receive(client: socket.socket, end: float) -> bytes:
    remaining = end - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    client.settimeout(remaining)
    data = client.recv(65536)
    if not data:
        raise ConnectionError
    return data


def read_request(client: socket.socket, peer: str, end: float) -> EdgeRequest:
    """Reject ambiguous framing. A body is read only for one valid bounded length.

    Requests with unusable framing headers come back with an empty body, so that
    EdgePolicy picks the status after its control and rate checks.
    """
    data = b""
    while b"\r\n\r\n" not in data:
        require(len(data) <= HEAD_LIMIT, 431)
        data += _receive(client, end)
    head, _, body = data.partition(b"\r\n\r\n")
    require(len(head) <= HEAD_LIMIT, 431)
    first, *lines = head.decode("latin-1").split("\r\n")
    match = _REQUEST.fullmatch(first)
    if match is None or "\r" in first or "\n" in first:
        raise Denied(400)
    headers = []
    for line in lines:
        name, colon, value = line.partition(":")
        require(bool(colon) and re.search(r"[\r\n]", line) is None, 400)
        require(re.fullmatch(r"[^\s]+", name) is not None, 400)
        headers.append((name, value.strip(" \t")))
    names = [name.lower() for name, _ in headers]
    lengths = [value for name, value in headers if name.lower() == "content-length"]
    size = 0
    if len(lengths) == 1 and re.fullmatch(r"0|[1-9][0-9]{0,6}", lengths[0]):
        size = int(lengths[0])
    if size > MAX_BYTES or "transfer-encoding" in names:
        return EdgeRequest(match[1], match[2], tuple(headers), peer)
    if size and "expect" in names and len(body) < size:
        client.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
    while len(body) < size:
        body += _receive(client, end)
    # Trailing bytes are a second request or a framing trick. Neither is served.
    require(len(body) == size, 400)
    return EdgeRequest(match[1], match[2], tuple(headers), peer, body)


def _encode(reply: Reply) -> bytes:
    lines = [f"HTTP/1.1 {reply.status} {HTTPStatus(reply.status).phrase}"]
    for name, value in reply.headers:
        if re.fullmatch(r"[A-Za-z0-9-]+", name) is None or re.search(r"[^\t -~]", value):
            raise ValueError
        lines.append(f"{name}: {value}")
    lines += [f"Content-Length: {len(reply.body)}", "Connection: close", "", ""]
    return "\r\n".join(lines).encode("ascii") + reply.body


def forward(port: int, method: str, target: str, headers: Headers, body: bytes) -> Reply:
    """Send one request to a fixed loopback service and read a bounded reply."""
    client = HTTPConnection(HOST, port, timeout=10)
    try:
        client.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        for name, value in headers:
            client.putheader(name, value)
        client.putheader("Connection", "close")
        client.endheaders(body or None)
        response = client.getresponse()
        data = response.read(RESPONSE_LIMIT + 1)
        require(len(data) <= RESPONSE_LIMIT, 502)
        return Reply(response.status, tuple(response.getheaders()), data)
    finally:
        client.close()


class LoopbackServer(ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 16

    def __init__(
        self,
        app: App,
        log: Callable[[dict[str, object]], None],
        *,
        port: int,
        host: str = HOST,
        connections: int = 16,
        seconds: float = 15,
    ) -> None:
        if host != HOST:
            raise ValueError("Refusing a bind other than 127.0.0.1")
        self._app = app
        self._log = log
        self._slots = BoundedSemaphore(connections)
        self._seconds = seconds
        super().__init__((host, port), BaseRequestHandler)

    def verify_request(self, request, client_address):
        return client_address[0] == HOST

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            with suppress(OSError):
                request.settimeout(1)
                request.sendall(_encode(Reply(503)))
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # Never let socketserver print addresses, request data or tracebacks.
        pass

    def finish_request(self, request, client_address):
        start = time.monotonic()
        method, route = "other", "[unread]"
        try:
            message = read_request(request, client_address[0], start + self._seconds)
            route = self._app.label(message.target)
            method = message.method if message.method in ("GET", "POST") else "other"
            reply = self._app.respond(message)
            data = _encode(reply)
        except Denied as error:
            reply = Reply(error.status)
            data = _encode(reply)
        except TimeoutError:
            reply = Reply(408)
            data = _encode(reply)
        except OSError:
            return
        except Exception:
            reply = Reply(500)
            data = _encode(reply)
        self._log(
            dict(
                event="request",
                method=method,
                route=route,
                status=reply.status,
                latency_ms=round((time.monotonic() - start) * 1000),
            )
        )
        with suppress(OSError):
            request.settimeout(5)
            request.sendall(data)
            # Closing with unread input resets the connection and can lose the reply.
            request.shutdown(socket.SHUT_WR)
            end = time.monotonic() + 0.1
            for _ in range(4):
                _receive(request, end)

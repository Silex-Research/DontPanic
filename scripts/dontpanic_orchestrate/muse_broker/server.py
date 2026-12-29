"""Bounded loopback HTTP transport. No shared orchestration state."""

import hmac
import json
import math
import re
import socket
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingTCPServer

from . import protocol

HOST = "127.0.0.1"
PORT = 8791


def killed(path):
    try:
        path.lstat()
    except FileNotFoundError:
        # A missing parent would make the emergency switch unusable.
        try:
            return not path.parent.is_dir()
        except OSError:
            return True
    except OSError:
        return True
    return True


def audit(start, status, method="other", tool="other", challenge="unset", extra=""):
    latency = round((time.monotonic() - start) * 1000)
    sys.stderr.write(
        f"time={protocol.utc_now()} method={method} tool={tool} status={status} "
        f"challenge={challenge} latency_ms={latency}{extra}\n"
    )


class Probe(ThreadingTCPServer):
    # Use TCPServer directly to avoid HTTPServer's hostname lookup.
    timeout = 0.05
    socket_timeout = 5
    deadline = 10

    def __init__(
        self,
        prefix,
        kill_file,
        *,
        host=HOST,
        port=PORT,
        minutes=30,
        allowed_hosts=(),
        origins=(),
        challenge="",
        wall=time.time,
        mono=time.monotonic,
    ):
        if host != HOST or not 1 <= minutes <= 30:
            raise ValueError("Invalid host or duration")
        # Keep explicit ports above the privileged bridge. Zero is for local tests.
        if port != 0 and not PORT <= port <= 65535:
            raise ValueError("Invalid probe port")
        if not prefix or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", prefix):
            raise ValueError("Invalid probe prefix")
        if not kill_file or not Path(kill_file).is_absolute() or killed(Path(kill_file)):
            raise ValueError("Invalid KILL path")
        self.kill_file = Path(kill_file)
        self.route = f"/{prefix}/mcp".encode("ascii")
        self.origins = set(origins)
        if any(origin.lower() == "null" for origin in self.origins):
            raise ValueError("Invalid probe origin")
        if any(":" in name for name in allowed_hosts):
            raise ValueError("Invalid probe host list")
        self.allowed_hosts = {
            name + suffix
            for name in allowed_hosts
            if name and name not in (HOST, "localhost")
            for suffix in ("", ":8443", ":443")
        }
        self.challenge = challenge
        self.wall, self.mono = wall, mono
        self.ends = wall() + minutes * 60, mono() + minutes * 60
        self.lock = threading.Lock()
        self.active = {}
        # Connections that still occupy one of the four concurrency slots.
        # A handler releases its slot once it has written its response, which
        # is before the client can send its next request; the ``active`` entry
        # itself stays until the handler thread exits because deadline checks
        # read it. Counting ``active`` alone let finished-but-not-yet-exited
        # handlers fill all four slots and answer a sequential client 503.
        self.slots: set = set()
        self.times = deque()
        self.stop = threading.Event()
        super().__init__((host, port), Handler)
        bound_port = self.server_address[1]
        self.allowed_hosts.update((f"{HOST}:{bound_port}", f"localhost:{bound_port}"))

    def expired(self):
        return self.wall() >= self.ends[0] or self.mono() >= self.ends[1]

    def retry_after(self):
        with self.lock:
            now = self.mono()
            while self.times and self.times[0] <= now - 60:
                self.times.popleft()
            if len(self.times) >= 30:
                return max(1, math.ceil(60 - (now - self.times[0])))
            self.times.append(now)
            return 0

    def process_request(self, request, address):
        start = time.monotonic()
        request.settimeout(self.socket_timeout)
        with self.lock:
            available = len(self.slots) < 4
            if available:
                self.active[request] = self.mono() + self.deadline
                self.slots.add(request)
        if not available:
            audit(start, 503)
            with suppress(OSError):
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
                )
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, address)
        except Exception:
            with self.lock:
                self.active.pop(request, None)
                self.slots.discard(request)
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            with self.lock:
                self.active.pop(request, None)
                self.slots.discard(request)

    def release_slot(self, request):
        """Free the concurrency slot once the response has been written."""
        with self.lock:
            self.slots.discard(request)

    def handle_error(self, request, client_address):
        # Never let socketserver dump client addresses or tracebacks.
        pass

    def interrupt_clients(self, all_clients=False):
        with self.lock:
            for client, end in self.active.items():
                if all_clients or self.mono() >= end:
                    with suppress(OSError):
                        client.shutdown(socket.SHUT_RDWR)

    def run(self):
        try:
            while not self.stop.is_set() and not self.expired():
                self.handle_request()
                self.interrupt_clients()
        finally:
            self.interrupt_clients(all_clients=True)
            self.server_close()


class Handler(BaseHTTPRequestHandler):
    server_version = sys_version = ""
    default_request_version = protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        self.send_response_only(code)
        self.send_header("Connection", "close")
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        self.reply(code)

    def handle_expect_100(self):
        return True

    def reply(self, status, payload=None, retry=0):
        body = b"" if payload is None else json.dumps(payload).encode("ascii")
        # Final response: free the concurrency slot before the bytes go out,
        # so a sequential client that reads the response and immediately
        # reconnects can never find this finished handler still holding a slot.
        self.server.release_slot(self.connection)
        self.status = status
        self.send_response(status)
        if body:
            self.send_header("Content-Type", "application/json")
        if retry:
            self.send_header("Retry-After", str(retry))
        if status == 405:
            self.send_header("Allow", "POST")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def drain_body(self):
        # One request per connection. Discard only a bounded amount after rejection.
        length = self.headers.get("Content-Length", "").lstrip("0")
        if not length and "Transfer-Encoding" not in self.headers:
            return
        remaining = 65536
        if re.fullmatch("[0-9]{1,5}", length):
            remaining = min(remaining, int(length))
        end = time.monotonic() + 0.05
        with suppress(OSError):
            while remaining:
                timeout = end - time.monotonic()
                if timeout <= 0:
                    break
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(min(8192, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)

    def handle(self):
        self.request_version = "HTTP/1.1"
        self.route_matched = False
        start = time.monotonic()
        self.status = 408
        self.method = self.tool = "other"
        self.challenge = "unset"
        self.extra = ""
        self.close_connection = True
        try:
            self.raw_requestline = self.rfile.readline(65537)
            if len(self.raw_requestline) > 65536:
                return self.reply(414)
            if self.raw_requestline and self.parse_request():
                # Deadline shutdown can look like EOF terminating the headers.
                if self.server.mono() >= self.server.active[self.connection]:
                    return self.reply(408)
                self.route_request()
        except OSError:
            return
        except Exception:
            if self.status == 408:
                if self.route_matched:
                    self.reply(*protocol.error(-32603))
                else:
                    self.reply(400)
        finally:
            audit(start, self.status, self.method, self.tool, self.challenge, self.extra)
            # The response (if any) is on the wire; a sequential client may
            # already be opening its next connection, so free the slot now
            # rather than when this thread finishes closing the socket.
            self.server.release_slot(self.connection)

    def route_request(self):
        server = self.server
        # parse_request normalizes leading slashes. Compare the original target.
        parts = self.raw_requestline.split()
        if len(parts) < 2 or not hmac.compare_digest(parts[1], server.route):
            self.extra = " path=other"
            self.reply(404)
            return self.drain_body()
        self.route_matched = True
        if server.expired() or killed(server.kill_file):
            return self.reply(503)
        if self.headers.defects:
            self.reply(400)
            return self.drain_body()
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in server.allowed_hosts:
            self.extra = " host=other"
            self.reply(421)
            return self.drain_body()
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or origins[0] not in server.origins):
            return self.reply(403)
        if self.command != "POST":
            return self.reply(405)
        retry = server.retry_after()
        if retry:
            return self.reply(429, retry=retry)
        if (
            len(self.headers.get_all("Content-Type", [])) != 1
            or self.headers.get_content_type() != "application/json"
        ):
            return self.reply(415)
        lengths = self.headers.get_all("Content-Length", [])
        if not lengths or "Transfer-Encoding" in self.headers:
            return self.reply(411)
        if len(lengths) != 1 or not re.fullmatch("[0-9]+", lengths[0]):
            return self.reply(400)
        digits = lengths[0].lstrip("0") or "0"
        if len(digits) > 4 or int(digits) > 4096:
            self.reply(413)
            return self.drain_body()
        accepts = {
            item.split(";")[0].strip().lower()
            for line in self.headers.get_all("Accept", [])
            for item in line.split(",")
        }
        if not {"application/json", "text/event-stream"} <= accepts:
            self.extra += " accept=missing"
        if self.headers.get("Expect", "").lower() == "100-continue":
            self.send_response_only(100)
            self.end_headers()
        body = self.rfile.read(int(digits))
        if server.mono() >= server.active[self.connection]:
            return self.reply(408)
        if len(body) != int(digits):
            return self.reply(400)
        if server.expired() or killed(server.kill_file):
            return self.reply(503)
        try:
            message = protocol.parse(body)
        except (ValueError, RecursionError):
            return self.reply(*protocol.error(-32700))
        status, payload = protocol.dispatch(
            message, self.headers.get_all("MCP-Protocol-Version", [])
        )
        if isinstance(message, dict) and message.get("method") in protocol.METHODS:
            self.method = message["method"]
            params = message.get("params")
            if isinstance(params, dict):
                self.describe(params, payload)
        self.reply(status, payload)

    def describe(self, params, payload):
        version = params.get("protocolVersion")
        if (
            self.method == "initialize"
            and isinstance(version, str)
            and version != self.server.challenge
            and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", version)
        ):
            self.extra += " version=" + version
        if self.method == "tools/call" and params.get("name") in ("ping", "echo"):
            self.tool = params["name"]
            if self.tool == "echo" and self.server.challenge:
                result = (payload or {}).get("result", {})
                matched = not result.get("isError") and result.get("content") == [
                    {"type": "text", "text": self.server.challenge}
                ]
                self.challenge = "match" if matched else "miss"

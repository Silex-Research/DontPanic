"""Loopback transport, shutdown and redaction tests."""

import errno
import json
import re
import secrets
import socket
import threading
import time
from contextlib import ExitStack
from http.client import HTTPConnection, HTTPResponse
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import __main__ as cli
from dontpanic_orchestrate.muse_broker.server import Handler, Probe
from dontpanic_orchestrate.tests._timing import WAIT_SECONDS, wait_until


@pytest.fixture
def probe(tmp_path):
    clocks = [0, 0]
    server = Probe(
        secrets.token_urlsafe(32),
        tmp_path / "KILL",
        port=0,
        wall=lambda: clocks[0],
        mono=lambda: clocks[1],
        minutes=1,
        allowed_hosts=["fixture"],
        challenge="private-word",
    )
    assert server.socket.getsockname()[0] == "127.0.0.1"
    assert server.socket_timeout == 5
    # Far longer than any client waits. A connection that ends was ended by the server on
    # purpose, not by its idle timeout.
    server.socket_timeout = 10 * WAIT_SECONDS
    server.timeout = 0.005
    thread = threading.Thread(target=server.run)
    thread.start()
    try:
        yield server, clocks, thread
    finally:
        server.stop.set()
        thread.join(WAIT_SECONDS)
        assert not thread.is_alive()


def rpc(method, **params):
    return json.dumps({"method": method, "params": params, "id": 1, "jsonrpc": "2.0"})


def read(response, status):
    data = response.read()
    assert response.status == status
    assert "Server" not in response.headers and "Mcp-Session-Id" not in response.headers
    assert response.getheader("Connection") == "close"
    if data:
        assert response.getheader("Content-Type") == "application/json"
        return json.loads(data)
    return None


def settle(server):
    """Wait until finished requests have given back their connection slots.

    A client has the whole response before the handler thread frees its slot.
    On a busy machine four late threads make the next request, sent one at a
    time, look like a fifth parallel client: 503 instead of the real answer.
    """
    wait_until(lambda: not server.active, "finished requests never freed their slots")


def request(server, status=200, body=b"", *, path=None, verb="POST", **headers):
    settle(server)
    client = HTTPConnection(*server.server_address, timeout=WAIT_SECONDS)
    headers.setdefault("Content-Type", "application/json")
    try:
        client.request(verb, path or server.route.decode(), body, headers)
        response = client.getresponse()
        if status == 405:
            assert response.getheader("Allow") == "POST"
        if status == 429:
            assert response.getheader("Retry-After") == "60"
        return read(response, status)
    finally:
        client.close()


def raw(server, line, status):
    settle(server)
    with socket.create_connection(server.server_address, timeout=WAIT_SECONDS) as client:
        client.sendall(line + b"\r\n\r\n")
        with HTTPResponse(client) as response:
            response.begin()
            return read(response, status)


def post_head(server, target=None):
    return (
        b"POST "
        + (target or server.route)
        + b" HTTP/1.1\r\nHost: localhost:"
        + str(server.server_address[1]).encode()
        + b"\r\nContent-Type: application/json"
    )


def test_host(probe, capsys):
    server, _, thread = probe
    port = server.server_address[1]
    for host in (
        "fixture",
        "FIXTURE:8443",
        "fixture:443",
        f"127.0.0.1:{port}",
        f"localhost:{port}",
    ):
        request(server, 200, rpc("ping"), Host=host)
    for host in (
        "",
        "fixture.",
        "[::1]",
        "unlisted",
        "fixture:80",
        "fixture:",
        "localhost",
        "127.0.0.1:443",
    ):
        assert request(server, 421, rpc("ping"), Host=host) is None
    assert raw(server, b"POST " + server.route + b" HTTP/1.1", 421) is None
    assert raw(server, post_head(server) + b"\r\nhOsT: fixture", 421) is None
    assert request(server, 421, verb="GET", Origin="other", Host="unlisted") is None
    assert request(server, 404, path="/other", Host="unlisted") is None
    assert len(server.times) == 5
    server.stop.set()
    thread.join(WAIT_SECONDS)
    logs = capsys.readouterr().err.lower()
    assert logs.count("host=other") == 11
    assert all(name not in logs for name in ("unlisted", "fixture", "localhost", "127.0.0.1"))


def test_paths_and_pipeline(probe, capsys):
    server, _, _ = probe
    path = server.route.decode()
    assert request(server, 404, path="http://fixture" + path, Host="fixture") is None
    malformed = b"\r\njunk\r\nHost: unlisted"
    assert raw(server, post_head(server) + malformed, 400) is None
    assert raw(server, post_head(server, b"/other") + malformed, 404) is None
    for verb in ("GET", "DELETE", "OPTIONS", "PATCH", "OTHER"):
        assert request(server, 405, verb=verb) is None
        for wrong in (path + "?x", path + "/", "/" + path, "/other"):
            assert request(server, 404, verb=verb, path=wrong) is None
    assert "path=other" in capsys.readouterr().err
    request(server, 403, verb="GET", Origin="tester")
    server.origins.add("tester")
    request(server, 200, rpc("ping"), Origin="tester")
    server.kill_file.touch()
    request(server, 404, path="/other")
    request(server, 503, verb="GET", Origin="other")
    request(server, 503)


def test_uncheckable_kill(probe, monkeypatch):
    server, _, _ = probe

    def denied(path):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(type(server.kill_file), "lstat", denied)
        request(server, 503)


def test_rate(probe):
    server, clocks, _ = probe
    for _ in range(31):
        request(server, 404, path="/other")
    for _ in range(30):
        request(server, 200, rpc("ping"))
    request(server, 429)
    # Test duration is one minute, extend it for a second bucket.
    server.ends = (120, 120)
    clocks[1] += 60
    request(server, 200, rpc("ping"))


def test_malformed_request_line(probe):
    server, _, _ = probe
    assert raw(server, b"GET\xa0/x\xa0HTTP/1.1", 404) is None


def test_long_request_line(probe):
    server, _, _ = probe
    assert raw(server, b"GET /" + b"x" * 65536 + b" HTTP/1.1", 414) is None


def test_error_before_route(probe, monkeypatch):
    server, _, _ = probe
    monkeypatch.setattr(Handler, "parse_request", Mock(side_effect=ValueError))
    assert raw(server, b"GET /other HTTP/1.1", 400) is None


@pytest.mark.parametrize("status", [404, 413])
def test_rejected_body(probe, status):
    server, _, _ = probe
    target = server.route if status == 413 else b"/other"
    with socket.create_connection(server.server_address, timeout=WAIT_SECONDS) as client:
        client.sendall(
            post_head(server, target) + b"\r\n" + b"Content-Length: 65536\r\n\r\n" + b"x" * 65536
        )
        with HTTPResponse(client) as response:
            response.begin()
            assert read(response, status) is None
        assert client.recv(1) == b""


def test_header_deadline(probe, monkeypatch, capsys):
    server, clocks, thread = probe
    parsing = threading.Event()
    parse = Handler.parse_request

    def signal_parse(handler):
        parsing.set()
        return parse(handler)

    monkeypatch.setattr(Handler, "parse_request", signal_parse)
    started = time.monotonic()
    with socket.create_connection(server.server_address, timeout=WAIT_SECONDS) as client:
        client.sendall(b"GET /other HTTP/1.1\r\nOrigin: tester")
        assert parsing.wait(WAIT_SECONDS)
        clocks[1] = 10
        assert client.recv(1) == b""
    assert time.monotonic() - started < server.socket_timeout
    server.stop.set()
    thread.join(WAIT_SECONDS)
    assert "status=408" in capsys.readouterr().err


def test_body(probe):
    server, _, _ = probe
    head = post_head(server)
    raw(server, b"bad", 400)
    raw(server, head, 411)
    raw(server, head + b"\r\nTransfer-Encoding: chunked\r\nContent-Length: 1", 411)
    raw(server, head + b"\r\nContent-Length: -1", 400)
    raw(server, head + b"\r\nContent-Length: 1\r\nContent-Length: 1", 400)
    raw(server, head + b"\r\nContent-Length: 4097", 413)
    request(server, 415, **{"Content-Type": "text/plain"})
    request(server, 200, rpc("ping").ljust(4096))
    for body in ("{", b"\xff", "NaN"):
        assert request(server, 400, body)["error"]["code"] == -32700
    for body in ("[]", "{}"):
        assert request(server, 400, body)["error"]["code"] == -32600


def test_headers_and_notifications(probe):
    server, _, _ = probe
    header = "MCP-Protocol-Version"
    request(server, 200, rpc("initialize"), **{header: "other"})
    request(server, 400, rpc("ping"), **{header: "other"})
    request(server, 200, rpc("ping"), **{header: "2025-03-26"})
    request(server, 200, rpc("ping"))
    for fields in ({"method": "notifications/initialized"}, {"id": 1, "result": {}}):
        assert request(server, 202, json.dumps({"jsonrpc": "2.0", **fields})) is None


def test_logging(probe, capsys):
    server, _, thread = probe
    request(server, 200, rpc("initialize", protocolVersion="2025-03-26"))
    request(server, 200, rpc("initialize", protocolVersion="private-version"))
    request(server, 200, rpc("private-method"))
    request(server, 200, rpc("tools/call", name="private-tool"))
    for word in (server.challenge, "private-text"):
        request(server, 200, rpc("tools/call", name="echo", arguments={"text": word}))
    server.challenge = ""
    request(server, 200, rpc("tools/call", name="echo", arguments={"text": "tester"}))
    server.stop.set()
    thread.join(WAIT_SECONDS)
    logs = capsys.readouterr().err
    assert len(logs.splitlines()) == 7 and "private-" not in logs
    assert server.route.decode().split("/")[1] not in logs
    assert "version=2025-03-26" in logs and "accept=missing" in logs
    for state in ("match", "miss", "unset"):
        assert "tool=echo status=200 challenge=" + state in logs


def hold(server, stack, timeout=WAIT_SECONDS):
    client = socket.create_connection(server.server_address, timeout=timeout)
    stack.callback(client.close)
    client.sendall(
        post_head(server) + b"\r\n" + b"Content-Length: 10\r\nExpect: 100-continue\r\n\r\n"
    )
    stream = client.makefile("rb")
    stack.callback(stream.close)
    assert stream.readline().startswith(b"HTTP/1.1 100 ")
    assert stream.readline() == b"\r\n"
    return stream


def test_fifth_and_deadline(probe):
    server, clocks, _ = probe
    started = time.monotonic()
    with ExitStack() as stack:
        clients = [hold(server, stack) for _ in range(4)]
        with socket.create_connection(server.server_address, timeout=WAIT_SECONDS) as fifth:
            response = HTTPResponse(fifth)
            response.begin()
            assert read(response, 503) is None
        clocks[1] = 10
        for stream in clients:
            assert stream.read() == b""
    assert time.monotonic() - started < server.socket_timeout


def test_idle_timeout(probe):
    """An idle client is dropped after ``socket_timeout``, 1s here, not the default 5s.

    The client gives up after 3s. That leaves a busy machine 2s to notice the end. The
    time is taken from before the connection, so a server that waits 5s can never pass,
    however late this thread starts to read.
    """
    server, _, _ = probe
    server.socket_timeout = 1
    started = time.monotonic()
    with ExitStack() as stack:
        assert hold(server, stack, timeout=3).read() == b""
    assert 1 <= time.monotonic() - started < Probe.socket_timeout


@pytest.mark.parametrize("index", [0, 1])
def test_expiry(probe, index):
    server, clocks, thread = probe
    with ExitStack() as stack:
        stream = hold(server, stack)
        clocks[index] = 60
        thread.join(WAIT_SECONDS)
        assert not thread.is_alive() and server.fileno() == -1
        assert stream.read() == b""


def test_startup(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Probe, "server_bind", lambda self: pytest.fail("unexpected bind"))
    prefix = secrets.token_urlsafe(32)
    kill = tmp_path / "KILL"
    monkeypatch.setenv("MUSE_PROBE_KILL_FILE", str(kill))
    monkeypatch.setenv("MUSE_PROBE_PREFIX", prefix)

    def rejected(message, *options):
        assert cli.main(["serve", *options]) == 1
        assert capsys.readouterr() == ("", message + "\n")

    for host in ("0.0.0.0", "::", "localhost"):  # noqa: S104 - rejected inputs
        rejected("Invalid probe host.", "--host", host)
    for minutes in ("0", "31", "private"):
        rejected("Invalid probe duration.", "--minutes", minutes)
    for port in ("0", "8790", "65536", "private"):
        rejected("Invalid probe port.", "--port", port)
    rejected("Invalid probe prefix.", "--prefix-env", "invalid-name")
    for bad in ("x" * 31, "x" * 129, "/" * 32):
        monkeypatch.setenv("MUSE_PROBE_PREFIX", bad)
        rejected("Invalid probe prefix.")
    monkeypatch.delenv("MUSE_PROBE_PREFIX")
    rejected("Invalid probe prefix.")
    monkeypatch.setenv("MUSE_PROBE_PREFIX", prefix)
    for hosts in ("", " , ", ".", "fixture, private:8443"):
        monkeypatch.setenv("MUSE_PROBE_ALLOWED_HOSTS", hosts)
        rejected("Invalid probe host list.")
    monkeypatch.delenv("MUSE_PROBE_ALLOWED_HOSTS")
    for origin in ("null", "NULL", "NuLl"):
        monkeypatch.setenv("MUSE_PROBE_ALLOWED_ORIGINS", f"private, {origin} ")
        rejected("Invalid probe origin.")
    monkeypatch.delenv("MUSE_PROBE_ALLOWED_ORIGINS")
    kill.touch()
    rejected("Invalid KILL path.")
    monkeypatch.setenv("MUSE_PROBE_KILL_FILE", "relative")
    rejected("Invalid KILL path.")
    monkeypatch.delenv("MUSE_PROBE_KILL_FILE")
    rejected("Invalid KILL path.")
    with pytest.raises(SystemExit):
        cli.main(["serve", "--prefix", prefix])
    captured = capsys.readouterr()
    assert prefix not in captured.err + captured.out


def test_busy_port(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("MUSE_PROBE_PREFIX", secrets.token_urlsafe(32))
    monkeypatch.setenv("MUSE_PROBE_KILL_FILE", str(tmp_path / "KILL"))
    monkeypatch.setattr(
        Probe, "server_bind", Mock(side_effect=OSError(errno.EADDRINUSE, "private"))
    )
    assert cli.main(["serve"]) == 1
    assert capsys.readouterr() == (
        "",
        "Port busy or recently closed. Check lsof, wait 60 s, retry.\n",
    )


def test_cli_defaults_and_prefix_source(tmp_path, monkeypatch, capsys):
    prefix = secrets.token_urlsafe(32)
    monkeypatch.setenv("MUSE_PROBE_KILL_FILE", str(tmp_path / "KILL"))
    monkeypatch.setenv("TESTER_PREFIX", prefix)
    monkeypatch.setenv("MUSE_PROBE_ALLOWED_ORIGINS", "tester, user-a")
    monkeypatch.delenv("MUSE_PROBE_PREFIX", raising=False)
    monkeypatch.setenv("MUSE_PROBE_ALLOWED_HOSTS", " FIXTURE., , Second.")
    captured = {}

    def record(value, kill_file, **kwargs):
        captured.update(kwargs)
        captured["prefix"] = value
        return Mock()

    monkeypatch.setattr(cli, "Probe", record)
    runner = Mock()
    monkeypatch.setattr(cli.subprocess, "run", runner)
    assert cli.main(["serve", "--prefix-env", "TESTER_PREFIX"], runner=runner) == 0
    runner.assert_not_called()
    assert captured["prefix"] == prefix
    assert captured["allowed_hosts"] == ["fixture", "second"]
    assert captured["host"] == "127.0.0.1" and captured["port"] == 8791
    assert captured["minutes"] == 30 and captured["origins"] == ["tester", "user-a"]
    out, err = capsys.readouterr()
    assert not out and not err


def test_gen_prefix(capsys):
    assert cli.main(["gen-prefix"]) == 0
    out, err = capsys.readouterr()
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}\n", out)
    assert not err


def test_selftest(capsys):
    assert cli.main(["selftest"]) == 0
    assert capsys.readouterr().out == "selftest passed\n"


def test_selftest_failure(monkeypatch, capsys):
    monkeypatch.setattr(cli, "selftest", Mock(side_effect=RuntimeError("private")))
    assert cli.main(["selftest"]) == 1
    out, err = capsys.readouterr()
    assert not out and "private" not in err

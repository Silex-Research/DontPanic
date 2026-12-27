"""OpenAI-compatible chat-completions executor core (audit-only).

Every request goes to a fake server on 127.0.0.1; nothing leaves the machine.
``_local_only`` enforces that at the socket: a lookup of, or a connection to,
anything but loopback fails the test that caused it.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import email.utils
import html
import http.client
import io
import ipaddress
import json
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dontpanic_orchestrate import failure_classes
from dontpanic_orchestrate.diagnostic_text import redact_secrets
from dontpanic_orchestrate.executors import openai_compat, result_builder
from dontpanic_orchestrate.executors.base import BaseExecutor, DispatchResult, DispatchTask
from dontpanic_orchestrate.executors.openai_compat import (
    OpenAICompatExecutor,
    chat_completions_url,
    validate_base_url,
)
from dontpanic_orchestrate.failure_classes import CLASS_POLICY, classify, retry_after_seconds

# Neither the name nor the value looks like a credential to the shared
# redactor (see test_the_shared_redactor_does_not_know_the_test_key), so only
# the adapter's own redaction can keep the key out of a result.
KEY_ENV = "TEST_ENDPOINT_SETTING"
FAKE_KEY = "TEST-COMPAT-VALUE-DO-NOT-LEAK-0123456789"
# One with every character that JSON, a URL or HTML would escape.
ODD_KEY = "TEST/COMPAT+VALUE=DO&NOT<LEAK>0123456789"
# One that holds what an HTML decoder takes for a character reference (``&not``
# is U+00AC to it, with or without a semicolon), and nothing a URL path refuses.
ENTITY_KEY = "QZ9x&notit;COMPAT&ampVALUE-0123456789"
# One with a quote in it: taken out of serialized JSON, it would close a string.
QUOTE_KEY = 'TEST-COMPAT"VALUE-DO-NOT-LEAK-0123456789'
MODEL = "local/test-model"
FEATURE = "FEAT-1"
KEY_MARK = "@KEY@"  # replaced by the key the server received


def _choice(content: object = "Audit: PASS.", finish: object = "stop", **message: object) -> dict:
    """One finished assistant choice: it names its role and its finish reason."""
    return {
        "message": {"role": "assistant", "content": content, **message},
        "finish_reason": finish,
    }


ROLE = '"role": "assistant"'
DONE = '"finish_reason": "stop"'


def _choices_text(message: str, choice: str = DONE) -> str:
    """A ``choices`` array written out by hand, so that it can hold what no
    ``dict`` can (a repeated key, bytes that are not text). ``message`` is the
    inside of the message object, ``choice`` what follows it in the choice."""
    return '[{"message": {' + message + "}, " + choice + "}]"


GOOD_CHOICES = _choices_text(ROLE + ', "content": "Audit: PASS."')
OTHER_CHOICES = _choices_text(ROLE + ', "content": "Audit: FAIL."')

OK_BODY = {
    "model": MODEL,
    "choices": [_choice()],
    "usage": {"prompt_tokens": 11, "completion_tokens": 7},
}
THROTTLED = {"error": {"message": "rate limit exceeded", "type": "rate_limit_error"}}
DEAD_PROXY = "http://127.0.0.1:9"


@dataclasses.dataclass
class Scripted:
    """What the fake server answers, and what it saw."""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    hang: bool = False
    requests: list[dict] = dataclasses.field(default_factory=list)
    release: threading.Event = dataclasses.field(default_factory=threading.Event)

    def answer(self, status: int, body: object, **headers: str) -> None:
        self.status = status
        self.body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = {name.replace("_", "-"): value for name, value in headers.items()}


class FakeEndpoint:
    def __init__(self) -> None:
        self.script = Scripted()
        script = self.script

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                sent = self.rfile.read(length)
                authorization = self.headers.get("Authorization")
                script.requests.append(
                    {
                        "path": self.path,
                        "authorization": authorization,
                        "content_type": self.headers.get("Content-Type"),
                        "body": json.loads(sent),
                    }
                )
                if script.hang:
                    script.release.wait(10)
                    return
                key = (authorization or "").removeprefix("Bearer ")
                body = script.body.replace(KEY_MARK.encode(), key.encode())
                self.send_response(script.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for name, value in script.headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: object) -> None:  # keep test output quiet
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}/v1"

    def close(self) -> None:
        self.script.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


class RawEndpoint:
    """A socket that reads one request per connection and then lets ``respond``
    write whatever bytes it likes: the test decides the framing and the pace."""

    def __init__(self, respond: Callable[[socket.socket, threading.Event], None]) -> None:
        self.respond = respond
        self.requests = 0
        self.stop = threading.Event()
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.05)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.listener.getsockname()[1]}/v1"

    def _serve(self) -> None:
        while not self.stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                continue
            threading.Thread(target=self._answer, args=(conn,), daemon=True).start()

    def _answer(self, conn: socket.socket) -> None:
        with conn:
            try:
                conn.settimeout(5)
                seen = b""
                while b"\r\n\r\n" not in seen:
                    seen += self._more(conn)
                head, _, rest = seen.partition(b"\r\n\r\n")
                length = int(head.lower().split(b"content-length:")[1].split(b"\r\n")[0])
                while len(rest) < length:
                    rest += self._more(conn)
                self.requests += 1
                self.respond(conn, self.stop)
            except OSError:
                return

    @staticmethod
    def _more(conn: socket.socket) -> bytes:
        data = conn.recv(65536)
        if not data:
            raise ConnectionError("the client went away")
        return data

    def close(self) -> None:
        self.stop.set()
        self.thread.join(5)
        self.listener.close()


@pytest.fixture(autouse=True)
def _local_only(monkeypatch):
    """No test reaches past this machine, and no proxy sees a request."""
    escapes: list[object] = []
    real_connect = socket.socket.connect
    real_getaddrinfo = socket.getaddrinfo

    def connect(self, address):
        host = address[0] if isinstance(address, tuple) else address
        try:
            local = ipaddress.ip_address(str(host).partition("%")[0]).is_loopback
        except ValueError:
            local = False
        if not local:
            escapes.append(("connect", address))
            raise OSError("test guard: connection to a non-loopback address")
        return real_connect(self, address)

    def getaddrinfo(host, *args, **kwargs):
        if host not in ("localhost", "127.0.0.1", "::1"):
            escapes.append(("lookup", host))
            raise socket.gaierror("test guard: lookup of a non-loopback host")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    # The developer's proxy settings are replaced by ones that point at a dead
    # local port: a request that consulted them would fail, not travel.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, DEAD_PROXY)
        monkeypatch.setenv(name.lower(), DEAD_PROXY)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv(KEY_ENV, raising=False)
    yield
    assert escapes == []


@pytest.fixture
def endpoint():
    fake = FakeEndpoint()
    fake.script.answer(200, OK_BODY)
    yield fake
    fake.close()


@pytest.fixture
def raw_endpoint():
    started: list[RawEndpoint] = []

    def start(respond) -> RawEndpoint:
        if isinstance(respond, bytes):
            payload = respond

            def respond(conn, _stop):
                conn.sendall(payload)

        started.append(RawEndpoint(respond))
        return started[-1]

    yield start
    for raw in started:
        raw.close()


@pytest.fixture
def given(monkeypatch) -> list[tuple[str, str]]:
    """``(reader, what it was given to read)`` for each call, from now on, of
    whatever parses or classifies what an endpoint sent: the JSON decoder, the
    date parser, and the classifier with the two decoders in front of it."""
    calls: list[tuple[str, str]] = []

    def watch(holder: object, name: str, at: int = 0) -> None:
        real = getattr(holder, name)

        def watched(*args, **kwargs):
            read = args[at]
            if isinstance(read, DispatchResult):
                read = dataclasses.asdict(read)
            calls.append((name, "\n".join([*_strings(read), json.dumps(read, default=repr)])))
            return real(*args, **kwargs)

        monkeypatch.setattr(holder, name, watched)

    watch(json.JSONDecoder, "raw_decode", at=1)  # after ``self``
    watch(email.utils, "parsedate_to_datetime")
    watch(result_builder, "normalize_diagnostic")
    watch(result_builder, "stated_signals")
    watch(failure_classes, "classify")
    return calls


def _task(role: str = "auditor", model: str | None = MODEL, **kw) -> DispatchTask:
    defaults = dict(
        plan_id="p-test",
        plan_dir=Path("/tmp/plan"),
        feature_id=FEATURE,
        feature_description="desc",
        feature_acceptance="acc",
        feature_steps=["step one"],
        agent_role=role,
        model=model,
    )
    defaults.update(kw)
    return DispatchTask(**defaults)


def _keyed_task(key: str = FAKE_KEY, **kw) -> DispatchTask:
    return _task(subprocess_env={KEY_ENV: key}, **kw)


def _executor(endpoint, **kw) -> OpenAICompatExecutor:
    kw.setdefault("api_key_env", KEY_ENV)
    kw.setdefault("timeout_seconds", 10)
    return OpenAICompatExecutor(endpoint.base_url, **kw)


def _strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, bytes):
        return [value.decode(errors="replace")]
    if isinstance(value, dict):
        return [text for pair in value.items() for item in pair for text in _strings(item)]
    if isinstance(value, list | tuple):
        return [text for item in value for text in _strings(item)]
    return []


def _everything(result: DispatchResult) -> str:
    """Every string of a result as it is held (the fields ``repr`` hides
    included), its JSON form and its ``repr``."""
    held = dataclasses.asdict(result)
    return "\n".join([*_strings(held), json.dumps(held, default=repr), repr(result)])


def _spellings(key: str) -> dict[str, str]:
    """The ways an endpoint may spell the key it was sent."""
    quoted = urllib.parse.quote(key, safe="")
    return {
        "plain": key,
        "json": json.dumps(key)[1:-1],
        "json-slash": key.replace("/", "\\/"),
        "unicode-escapes": "".join(f"\\u{ord(ch):04x}" for ch in key),
        "partly-escaped": f"\\u{ord(key[0]):04X}" + key[1:],
        "percent": quoted,
        "percent-lowercase": "".join(f"%{ord(ch):02x}" for ch in key),
        "percent-mixed": quoted.replace("%2F", "%2f"),
        "html": html.escape(key),
        "html-numeric": "".join(f"&#x{ord(ch):x};" for ch in key),
    }


def _assert_keyless(result: DispatchResult, key: str = FAKE_KEY) -> None:
    everything = _everything(result)
    for name, spelling in _spellings(key).items():
        assert spelling not in everything, name
    verdict = classify(result, subprocess_env={KEY_ENV: key})
    assert key not in str(verdict)


def _fail(endpoint: FakeEndpoint, status: int, body: object, **headers: str) -> DispatchResult:
    endpoint.script.answer(status, body, **headers)
    result = _executor(endpoint).dispatch(_keyed_task())
    assert not result.success
    assert len(endpoint.script.requests) == 1
    return result


def _code(result: DispatchResult) -> str:
    verdict = classify(result)
    assert verdict is not None
    return verdict.code


def _http(status: str, body: bytes, *headers: str, length: int | None = None) -> bytes:
    """A raw HTTP/1.1 response. ``length`` overrides the true Content-Length."""
    lines = [f"HTTP/1.1 {status}", "Content-Type: application/json", *headers]
    if not any(h.lower().startswith(("content-length", "transfer-encoding")) for h in headers):
        lines.append(f"Content-Length: {len(body) if length is None else length}")
    return "\r\n".join(lines).encode() + b"\r\n\r\n" + body


# ── interface and capability ───────────────────────────────────────────────


def test_executor_is_an_audit_only_non_interactive_harness():
    executor = OpenAICompatExecutor("https://llm.example.test/v1")
    assert isinstance(executor, BaseExecutor)
    assert executor.agent_name == "openai_compat"
    assert executor.cli_binary is None
    assert executor.capabilities == frozenset({"non_interactive"})
    assert openai_compat.CAPABILITIES == frozenset({"non_interactive"})
    assert "implementer" not in openai_compat.AUDIT_ROLES


# ── happy path ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["auditor", "goal_auditor", "audit", "goal_audit"])
def test_audit_roles_get_a_parsed_completion(endpoint, role):
    result = _executor(endpoint).dispatch(_keyed_task(role=role))

    assert result.success
    assert result.error is None
    assert result.agent == "openai_compat"
    assert result.agent_role == role
    assert result.summary == "Audit: PASS."
    assert result.raw_response == "Audit: PASS."
    assert result.quota_consumed == {"tokens_in": 11, "tokens_out": 7}
    assert result.identity_model == MODEL
    assert classify(result) is None

    (request,) = endpoint.script.requests
    assert request["path"] == "/v1/chat/completions"
    assert request["authorization"] == f"Bearer {FAKE_KEY}"
    assert request["content_type"] == "application/json"
    assert request["body"]["model"] == MODEL
    assert request["body"]["stream"] is False
    (message,) = request["body"]["messages"]
    assert message["role"] == "user"
    assert FEATURE in message["content"]


def test_prompt_override_is_sent_as_the_user_message(endpoint):
    task = _keyed_task(extra_context={"prompt_override": "audit this exactly"})
    assert _executor(endpoint).dispatch(task).success
    assert endpoint.script.requests[0]["body"]["messages"][0]["content"] == "audit this exactly"


def test_key_from_process_environment_is_sent(endpoint, monkeypatch):
    monkeypatch.setenv(KEY_ENV, FAKE_KEY)
    executor = _executor(endpoint)
    assert executor.is_available()
    assert executor.dispatch(_task()).success
    assert endpoint.script.requests[0]["authorization"] == f"Bearer {FAKE_KEY}"


def test_endpoint_without_a_key_sends_no_authorization(endpoint, monkeypatch):
    monkeypatch.setenv(KEY_ENV, FAKE_KEY)  # present, but not configured: never read
    executor = _executor(endpoint, api_key_env=None)
    assert executor.is_available()
    assert executor.dispatch(_task()).success
    assert endpoint.script.requests[0]["authorization"] is None


# ── non_interactive enforcement ────────────────────────────────────────────


@pytest.mark.parametrize("role", ["implementer", "verifier", "security", "planner", ""])
def test_other_roles_are_refused_before_any_request(endpoint, role):
    result = _executor(endpoint).dispatch(_keyed_task(role=role))

    assert not result.success
    assert endpoint.script.requests == []
    assert "audit roles only" in result.error
    assert "non_interactive" in result.error
    assert FAKE_KEY not in _everything(result)


def test_implementer_permission_policy_is_refused_before_any_request(endpoint):
    result = _executor(endpoint).dispatch(_keyed_task(permission_policy="implementer"))
    assert not result.success
    assert endpoint.script.requests == []
    assert "audit roles only" in result.error


def test_missing_model_is_refused_before_any_request(endpoint):
    result = _executor(endpoint).dispatch(_keyed_task(model=None))
    assert not result.success
    assert endpoint.script.requests == []
    assert "no model configured" in result.error


# ── base URL validation ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("https://llm.example.test/v1", "https://llm.example.test/v1/chat/completions"),
        ("https://llm.example.test/v1/", "https://llm.example.test/v1/chat/completions"),
        ("https://llm.example.test/v1///", "https://llm.example.test/v1/chat/completions"),
        ("https://llm.example.test", "https://llm.example.test/chat/completions"),
        ("https://llm.example.test/", "https://llm.example.test/chat/completions"),
        ("HTTPS://llm.example.test/v1", "https://llm.example.test/v1/chat/completions"),
        # Plain HTTP, but only to this machine.
        ("http://127.0.0.1:8080/api/v1", "http://127.0.0.1:8080/api/v1/chat/completions"),
        ("http://[::1]:8080/v1", "http://[::1]:8080/v1/chat/completions"),
        ("http://localhost:11434/v1", "http://localhost:11434/v1/chat/completions"),
        ("HTTP://LOCALHOST/v1", "http://LOCALHOST/v1/chat/completions"),
        ("https://localhost:8443/v1", "https://localhost:8443/v1/chat/completions"),
    ],
)
def test_valid_base_urls_join_without_double_slashes(given, expected):
    assert chat_completions_url(given) == expected
    assert OpenAICompatExecutor(given).endpoint == expected
    assert "//" not in expected.split("://", 1)[1]


@pytest.mark.parametrize(
    "bad",
    [
        "",
        None,
        42,
        "llm.example.test/v1",
        "ftp://llm.example.test/v1",
        "file:///etc/passwd",
        "ws://llm.example.test/v1",
        "javascript:alert(1)",
        "http:/llm.example.test/v1",
        "http://",
        "http:///v1",
        "https://:8080/v1",
        "https://user@llm.example.test/v1",
        "https://user:hunter2-hunter2@llm.example.test/v1",
        "https://llm.example.test/v1?api-version=1",
        "https://llm.example.test/v1?",
        "https://llm.example.test/v1#frag",
        "https://llm.example.test/v1#",
        "https://llm.example.test:notaport/v1",
        "https://llm.example.test:99999/v1",
        "https://llm.example.test:0/v1",
        "https://llm.example.test:/v1",
        "https://llm.example.test/v1 ",
        " https://llm.example.test/v1",
        "https://llm.example.test/v1\r\nX-Injected: 1",
        "https://llm.example.test/a//b",
        "https://llm.example.test/a/../b",
        "https://llm.example.test/./v1",
        "https://llm.example.test\\v1",
        "https://llm.exämple.test/v1",
        # A percent sign that starts no encoding, and an encoding inside another.
        "https://llm.example.test/v1%",
        "https://llm.example.test/v1%4",
        "https://llm.example.test/v%zz",
        "https://llm.example.test/v%2541",
        "https://llm.example.test/%25",
        "https://llm.example.test/%252541",
        # Plain HTTP would send the key in the clear.
        "http://llm.example.test/v1",
        "HTTP://llm.example.test/v1",
        "http://192.168.1.10:8080/v1",
        "http://10.0.0.5/v1",
        "http://127.0.0.2:8080/v1",
        "http://[::2]:8080/v1",
        "http://localhost.example.test/v1",
        "http://127.0.0.1.example.test/v1",
        "http://localhost.:8080/v1",
    ],
)
def test_invalid_base_urls_are_rejected(bad):
    with pytest.raises(ValueError) as caught:
        validate_base_url(bad)
    with pytest.raises(ValueError):
        OpenAICompatExecutor(bad)
    # The message never repeats the URL: its userinfo may be a credential.
    if isinstance(bad, str) and bad.strip():
        assert bad.strip() not in str(caught.value)
    assert "hunter2" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("name", ["", "1KEY", "MY KEY", "MY-KEY", "KEY=value", 7])
def test_invalid_key_variable_names_are_rejected(name):
    with pytest.raises(ValueError):
        OpenAICompatExecutor("https://llm.example.test/v1", api_key_env=name)


@pytest.mark.parametrize(
    "kw",
    [
        {"timeout_seconds": 0},
        {"timeout_seconds": -1},
        {"timeout_seconds": float("nan")},
        {"timeout_seconds": float("inf")},
        {"timeout_seconds": True},
        {"max_response_bytes": 0},
        {"max_response_bytes": 1.5},
        {"max_response_bytes": True},
    ],
)
def test_invalid_bounds_are_rejected(kw):
    with pytest.raises(ValueError):
        OpenAICompatExecutor("https://llm.example.test/v1", **kw)


# ── where a request may go ─────────────────────────────────────────────────


def test_loopback_request_ignores_the_environment_proxy(endpoint, monkeypatch):
    proxy = FakeEndpoint()
    try:
        proxy.script.answer(200, OK_BODY)
        for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.setenv(name, proxy.base_url)
        assert urllib.request.getproxies()["http"] == proxy.base_url
        result = _executor(endpoint).dispatch(_keyed_task())
    finally:
        proxy.close()

    assert result.success
    assert len(endpoint.script.requests) == 1
    assert proxy.script.requests == []  # the key never went to the proxy


def test_opener_has_no_proxy_for_loopback_and_no_redirect_or_error_handler():
    deadline = time.monotonic() + 5
    local = openai_compat._opener("http://127.0.0.1:8080/v1/chat/completions", deadline)
    remote = openai_compat._opener("https://llm.example.test/v1/chat/completions", deadline)

    # A proxy handler with no proxies handles nothing, so it is not even kept.
    assert [type(h).__name__ for h in local.handlers] == ["_Transport"]
    # Elsewhere the environment's proxy may carry the TLS tunnel, and only that.
    assert sorted(type(h).__name__ for h in remote.handlers) == ["ProxyHandler", "_Transport"]


def test_localhost_that_resolves_elsewhere_is_never_connected_to(monkeypatch):
    attempts: list[object] = []
    elsewhere = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.7", 8080))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: elsewhere)
    monkeypatch.setattr(socket.socket, "connect", lambda self, addr: attempts.append(addr))
    executor = OpenAICompatExecutor(
        "http://localhost:8080/v1", api_key_env=KEY_ENV, timeout_seconds=5
    )
    result = executor.dispatch(_keyed_task())

    assert not result.success
    assert attempts == []
    assert _code(result) == "capacity"
    _assert_keyless(result)


# ── API key handling and redaction ─────────────────────────────────────────


def test_the_shared_redactor_does_not_know_the_test_key():
    # A key the shared heuristics would catch anyway proves nothing.
    for key in (FAKE_KEY, ODD_KEY, ENTITY_KEY, QUOTE_KEY):
        assert redact_secrets(f"echo {key}", {KEY_ENV: key}) == f"echo {key}"


def test_missing_key_is_reported_without_a_request(endpoint):
    executor = _executor(endpoint)
    assert not executor.is_available()
    assert KEY_ENV in executor.availability_hint()

    result = executor.dispatch(_task())

    assert not result.success
    assert endpoint.script.requests == []
    assert result.error == f"{KEY_ENV} is not set; export it or add it to the dispatch env"


def test_blank_key_counts_as_missing(endpoint):
    result = _executor(endpoint).dispatch(_task(subprocess_env={KEY_ENV: "   "}))
    assert not result.success
    assert endpoint.script.requests == []
    assert "is not set" in result.error


def test_child_environment_is_the_whole_environment(endpoint, monkeypatch):
    # A task that carries its own environment does not fall back to ours.
    monkeypatch.setenv(KEY_ENV, FAKE_KEY)
    result = _executor(endpoint).dispatch(_task(subprocess_env={"PATH": "/usr/bin"}))
    assert not result.success
    assert endpoint.script.requests == []
    assert FAKE_KEY not in _everything(result)


def test_key_that_cannot_be_a_header_is_refused_without_a_request(endpoint):
    bad_key = "line-one\r\nX-Injected: line-two-secret"
    result = _executor(endpoint).dispatch(_task(subprocess_env={KEY_ENV: bad_key}))
    assert not result.success
    assert endpoint.script.requests == []
    assert KEY_ENV in result.error
    assert "line-two-secret" not in _everything(result)


def test_key_echoed_in_an_error_body_never_reaches_the_result(endpoint, capfd, caplog):
    caplog.set_level(0)
    echo = {
        "error": {
            "message": f"Incorrect API key provided: {KEY_MARK}",
            "type": "invalid_request_error",
            "code": "invalid_api_key",
            "param": KEY_MARK,
        },
        "model": f"echo-{KEY_MARK}",
        "debug": [KEY_MARK, {"headers": {"authorization": f"Bearer {KEY_MARK}"}}],
        KEY_MARK: "the key as a key",
    }
    result = _fail(endpoint, 401, echo)

    assert endpoint.script.requests[0]["authorization"] == f"Bearer {FAKE_KEY}"
    assert _code(result) == "auth_failure"
    _assert_keyless(result)
    assert result.error.startswith("unrecognized failed: class=auth_failure ")
    captured = capfd.readouterr()
    assert FAKE_KEY not in captured.out + captured.err + caplog.text


def test_key_echoed_in_a_reply_is_redacted(endpoint):
    body = {
        "model": f"echo-{KEY_MARK}",
        "choices": [_choice(f"You sent {KEY_MARK}.")],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task())

    assert result.success
    assert result.summary == "You sent [REDACTED]."
    assert result.raw_response == "You sent [REDACTED]."
    assert result.identity_models == ("echo-[REDACTED]",)
    _assert_keyless(result)


# Spellings the adapter does not know letter for letter. It finds the key under
# them all the same, and then withholds the whole string that holds it.
UNSPELLED = {"percent-lowercase", "percent-mixed", "html-numeric"}
# Spellings that are JSON escapes: written into the body as they are, so
# decoding the JSON string is what turns them back into the key.
JSON_ESCAPES = {"unicode-escapes", "partly-escaped", "json-slash"}


@pytest.mark.parametrize("spelling", sorted(_spellings(ODD_KEY)))
@pytest.mark.parametrize("status", [200, 401, 429])
def test_key_echoed_under_any_escaping_is_redacted(endpoint, status, spelling):
    # The key is looked for in what the JSON decodes to, not in its text.
    echoed = _spellings(ODD_KEY)[spelling]
    quoted = echoed if spelling in JSON_ESCAPES else json.dumps(echoed)[1:-1]
    if status == 200:
        said = (
            '"choices": [{"message": {"role": "assistant", "content": "You sent '
            + quoted
            + '."}, "finish_reason": "stop"}]'
        )
    else:
        said = '"error": {"message": "rate limit exceeded for ' + quoted + '"}'
    text = '{"model": "m-' + quoted + '", ' + said + ', "' + quoted + '": 1}'
    endpoint.script.answer(status, text.encode())
    result = _executor(endpoint).dispatch(_keyed_task(ODD_KEY))

    assert len(endpoint.script.requests) == 1
    _assert_keyless(result, ODD_KEY)
    verdict = classify(result, subprocess_env={KEY_ENV: ODD_KEY})
    if status == 200 and spelling in UNSPELLED:
        # The whole reply had to go, and a placeholder is not an audit.
        _assert_no_completion(result)
    elif status == 200:
        assert result.success
        assert result.summary == result.raw_response == "You sent [REDACTED]."
    elif status == 401:
        assert verdict.code == "auth_failure"
    else:
        # A body that could not be read whole is never transient.
        assert verdict.code == ("spend_cap" if spelling in UNSPELLED else "rate_limit")


@pytest.mark.parametrize("status", [200, 401, 429])
@pytest.mark.parametrize("escaped", [False, True])
def test_key_inside_json_nested_in_a_string_is_redacted(endpoint, status, escaped):
    # JSON inside a JSON string, each level escaping the key once more. The
    # classifier's decoder unwraps such text, so the key must not survive it.
    sent = "".join(f"\\u{ord(ch):04x}" for ch in ODD_KEY) if escaped else ODD_KEY
    nested = json.dumps({"detail": '{"sent": "' + sent + '"}', "type": "billing"})
    if status == 200:
        body = {"choices": [_choice(nested)]}
    else:
        body = {"error": {"message": nested, "type": "rate_limit_error"}}
    endpoint.script.answer(status, body)
    result = _executor(endpoint).dispatch(_keyed_task(ODD_KEY))

    _assert_keyless(result, ODD_KEY)
    # Spelled plainly, the key is cut out and the rest of the reply is kept.
    # Escaped once more, the whole reply goes, and then there is no reply.
    assert result.success == (status == 200 and not escaped)
    if status == 200 and escaped:
        _assert_no_completion(result)
    if status == 429:
        # Hidden or not, the message is read for what rules a retry out; and
        # one that had to be withheld whole is never transient.
        assert not classify(result, subprocess_env={KEY_ENV: ODD_KEY}).retry


def _unicode_escaped(text: str) -> str:
    return "".join(f"\\u{ord(ch):04x}" for ch in text)


def _percent_nested(text: str, levels: int) -> str:
    for _ in range(levels):
        text = urllib.parse.quote(text, safe="")
    return text


def _plainest(text: str) -> str:
    """``text`` with percent-encoding undone until nothing changes."""
    while (plainer := urllib.parse.unquote(text)) != text:
        text = plainer
    return text


def _echo(endpoint: FakeEndpoint, status: int, said: str, key: str) -> DispatchResult:
    """The result of a reply (200) or an error (anything else) that says ``said``."""
    if status == 200:
        body = {"choices": [_choice(said)]}
    else:
        body = {"error": {"message": said, "type": "rate_limit_error"}}
    endpoint.script.requests.clear()
    endpoint.script.answer(status, body)
    result = _executor(endpoint).dispatch(_keyed_task(key))
    assert len(endpoint.script.requests) == 1
    return result


WITHHELD = "the completion was withheld whole: it could not be shown not to contain the API key"


def _assert_no_completion(result: DispatchResult) -> None:
    """A reply of which nothing could be kept is a failure that is not retried."""
    assert not result.success
    assert result.error == WITHHELD
    assert result.opaque
    assert result.summary == "" and result.raw_response == ""
    assert "[REDACTED]" not in (result.summary, result.raw_response)
    assert not classify(result).retry


def _assert_withheld(result: DispatchResult, status: int, said: str, key: str) -> None:
    """``said`` hid the key, so nothing of it is in the result."""
    everything = _everything(result)
    assert said not in everything
    assert key not in _plainest(everything)
    _assert_keyless(result, key)
    assert not result.success
    if status == 200:
        _assert_no_completion(result)
    # What had to be withheld was not read, so it proves no throttle.
    assert not classify(result, subprocess_env={KEY_ENV: key}).retry


@pytest.mark.parametrize("status", [200, 401, 429])
def test_key_with_an_entity_lookalike_is_found_under_a_json_escape(endpoint, status):
    # Text nested in a string, the key's first character a Unicode escape. A
    # reader that undid JSON and HTML escapes in one pass would turn the key's
    # own ``&not`` into U+00AC while decoding ``Q``, and never see the key.
    nested = '{"sent": "' + f"\\u{ord(ENTITY_KEY[0]):04x}" + ENTITY_KEY[1:] + '"}'
    assert ENTITY_KEY not in nested
    assert html.unescape(ENTITY_KEY) != ENTITY_KEY

    result = _echo(endpoint, status, f"You sent {nested}.", ENTITY_KEY)

    _assert_withheld(result, status, nested, ENTITY_KEY)
    assert ENTITY_KEY[1:] not in _everything(result)


def test_each_family_of_escaping_is_undone_on_its_own():
    secret = openai_compat._Secret(ENTITY_KEY)
    first = f"\\u{ord(ENTITY_KEY[0]):04x}"
    hidden = {
        "plain": ENTITY_KEY,
        "json": first + ENTITY_KEY[1:],
        "json-all": _unicode_escaped(ENTITY_KEY),
        "percent": urllib.parse.quote(ENTITY_KEY, safe=""),
        "percent-first": f"%{ord(ENTITY_KEY[0]):02x}" + ENTITY_KEY[1:],
        "html": html.escape(ENTITY_KEY),
        "html-first": f"&#{ord(ENTITY_KEY[0])};" + ENTITY_KEY[1:],
        "html-numeric": "".join(f"&#x{ord(ch):x};" for ch in ENTITY_KEY),
    }
    for name, text in hidden.items():
        assert secret.within(f"said {text} here"), name
        assert secret.scrub(f"said {text} here") in ("said [REDACTED] here", "[REDACTED]"), name
    for clean in ("", "plain words", "100% of 5 & 6 \\ 7", "&notit; %51 \\u0051", ENTITY_KEY[:-1]):
        assert not secret.within(clean), clean
        assert secret.scrub(clean) == clean


@pytest.mark.parametrize("status", [200, 429])
@pytest.mark.parametrize("levels", [2, 8, 9, 12, 40])
def test_key_under_any_depth_of_percent_encoding_is_withheld(endpoint, status, levels):
    # Nothing is decoded layer by layer: a text that is encoded more than once
    # is withheld for that alone, however deep the key is in it.
    nested = _percent_nested(ODD_KEY, levels)
    result = _echo(endpoint, status, nested, ODD_KEY)

    _assert_withheld(result, status, nested, ODD_KEY)


def test_text_escaped_more_than_once_is_withheld_whatever_it_hides():
    secret = openai_compat._Secret(ODD_KEY)
    for levels in (2, 3, 9, 40):
        assert secret.within(_percent_nested(ODD_KEY, levels))
        # Nothing of the key in it, but no one can say so.
        assert secret.scrub(_percent_nested("a/b", levels)) == "[REDACTED]", levels
    for nested in (
        "a%2520b",
        "&amp;lt;",
        "&amp;#65;",
        "&#38;amp;",
        "%26lt;",
        "a\\\\nb",  # two backslashes: the first escapes the second, which escapes the n
        "\\\\u0041",
        "%5Cn",
        "\\%41",
        "%4&#49;",
        "&#x25;41",
        "\\u00&#52;1",
        "&l&#116;;",
    ):
        assert secret.scrub(f"said {nested} here") == "[REDACTED]", nested
    # One layer, and what only looks like the start of a second, is read.
    for flat in (
        _percent_nested("a/b", 1),
        "a%20b and c&amp;d",
        "R&amp;D, 100%25 sure, ?a=1&amp;b=2&amp;page=3",
        "a\\nb \\u0041 \\d+ C:\\Users\\name",  # single backslashes
        "&lt;b&gt; &#65; &#x41; %41%42 100% & more \\",
    ):
        assert secret.scrub(flat) == flat, flat


# One that looks percent-encoded itself: decoding all of a text rewrites it.
SELF_ENCODED_KEY = "TEST%41COMPAT%2fVALUE-0123456789"


def _twice(ch: str) -> str:
    """``ch`` percent-encoded, and the percent sign of that encoded again."""
    return f"%25{ord(ch):02x}"


# Some characters of the key under more layers than others. No decoding of the
# whole text gives the key back, and a reader that undoes one escape at a time
# does.
MIXED_DEPTH = {
    "first-twice": lambda key: _twice(key[0]) + key[1:],
    "last-twice": lambda key: key[:-1] + _twice(key[-1]),
    "middle-twice": lambda key: key[:9] + _twice(key[9]) + key[10:],
    "first-twice-second-once": lambda key: _twice(key[0]) + f"%{ord(key[1]):02X}" + key[2:],
    "three-apart-twice": lambda key: "".join(
        _twice(ch) if at in (0, 7, 14) else ch for at, ch in enumerate(key)
    ),
    "first-as-reference-of-reference": lambda key: f"&amp;#{ord(key[0])};" + key[1:],
    "first-as-escaped-escape": lambda key: f"\\\\u{ord(key[0]):04x}" + key[1:],
    "percent-from-a-reference": lambda key: f"&#37;{ord(key[0]):02x}" + key[1:],
    "percent-from-an-escape": lambda key: f"\\u0025{ord(key[0]):02x}" + key[1:],
    "digit-from-a-reference": lambda key: (
        "%" + f"&#{ord(f'{ord(key[0]):02x}'[0])};" + f"{ord(key[0]):02x}"[1] + key[1:]
    ),
    # A reference with no ``;`` of its own, ended by one that an escape gives.
    "semicolon-from-a-reference": lambda key: f"&#{ord(key[0])}&#59;" + key[1:],
    "semicolon-from-an-encoding": lambda key: f"&#{ord(key[0])}%3b" + key[1:],
    "three-layers": lambda key: f"%2525{ord(key[0]):02x}" + key[1:],
}


_ONE_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}|&#[0-9]+;|&amp;|\\u[0-9a-f]{4}")


def _selectively_decoded(text: str) -> set[str]:
    """Every text a reader gets from ``text`` by undoing escapes one at a time,
    any of them, in any order. For texts with a handful of escapes."""
    assert len(_ONE_ESCAPE_RE.findall(text)) <= 12
    seen = {text}
    layer = {text}
    while layer:
        ahead = set()
        for form in layer:
            for match in _ONE_ESCAPE_RE.finditer(form):
                found = match[0]
                if found.startswith("%"):
                    plain = chr(int(found[1:], 16))
                elif found.startswith("\\"):
                    plain = chr(int(found[2:], 16))
                else:
                    plain = html.unescape(found)
                ahead.add(form[: match.start()] + plain + form[match.end() :])
        layer = ahead - seen
        seen |= layer
    return seen


@pytest.mark.parametrize("key", [SELF_ENCODED_KEY, ODD_KEY, ENTITY_KEY])
@pytest.mark.parametrize("mixed", sorted(MIXED_DEPTH))
@pytest.mark.parametrize("status", [200, 429])
def test_key_under_escapes_of_mixed_depth_is_withheld(endpoint, status, mixed, key):
    said = MIXED_DEPTH[mixed](key)
    assert key not in said
    assert any(key in form for form in _selectively_decoded(said)), "the key can be recovered"
    assert openai_compat._Secret(key).within(f"sent {said}.")

    result = _echo(endpoint, status, f"sent {said}.", key)

    _assert_withheld(result, status, said, key)
    assert not any(key in form for form in _selectively_decoded(result.summary))
    assert not any(key in form for form in _selectively_decoded(result.diagnostic_signals))


def _every_reading(text: str, limit: int = 2000) -> set[str] | None:
    """Every text a reader gets from ``text`` by undoing one escape at a time, of
    any family, with or without a reference's ``;``. None past ``limit``."""
    seen = {text}
    layer = {text}
    while layer:
        ahead = set()
        for form in layer:
            for at, ch in enumerate(form):
                if ch in "%\\&":
                    for plain, length in openai_compat._escapes_at(form, at):
                        ahead.add(form[:at] + plain + form[at + length :])
        layer = ahead - seen
        seen |= layer
        if len(seen) > limit:
            return None
    return seen


def test_no_key_that_some_reader_can_recover_is_ever_called_clean():
    # Texts made of the key's characters under none to three escapes each, and
    # of loose pieces of escapes. Whatever any order of undoing them gives back
    # the key from must be found, or withheld.
    rng = random.Random(20261223)  # noqa: S311 — a fixed seed for test texts, no secret
    spell = (
        lambda ch: f"%{ord(ch):02x}",
        lambda ch: f"\\u{ord(ch):04x}",
        lambda ch: f"\\x{ord(ch):02x}",
        lambda ch: f"&#{ord(ch)};",
        lambda ch: f"&#x{ord(ch):x}",
        lambda ch: ch,
    )
    pieces = list("%\\&#;254130uxamplt")
    recovered = 0
    for _ in range(600):
        key = rng.choice(("ab%41c&d", "T%2fx\\y", "k&amp9;z", "u0041\\u", "a&notb%5", "x;y&lt;z"))
        if rng.random() < 0.6:
            text = ""
            for ch in key:
                for _ in range(rng.choice((0, 0, 1, 1, 2, 3))):
                    ch = "".join(rng.choice(spell)(c) if rng.random() < 0.7 else c for c in ch)
                text += ch
        else:
            text = "".join(rng.choice([*key, *pieces]) for _ in range(rng.randrange(4, 14)))
        readings = _every_reading(text)
        if key in text or readings is None or not any(key in form for form in readings):
            continue
        recovered += 1
        assert openai_compat._Secret(key).within(text), (key, text)
    assert recovered > 40


def test_key_that_starts_inside_what_one_reference_stands_for_is_found():
    # ``&fjlig;`` is two characters, and the key starts at the second.
    assert openai_compat._Secret("j-0123456789abcdef").within("con&fjlig;-0123456789abcdef")
    # ``\u`` to a reader that knows no such escape is the letter alone.
    assert openai_compat._Secret("au0041-0123456789").within("a\\u0041-0123456789")


MIXED = {
    "percent-twice-in-html": lambda key: html.escape(_percent_nested(key, 2)),
    "html-in-percent": lambda key: urllib.parse.quote(html.escape(key), safe=""),
    "percent-in-json": lambda key: _unicode_escaped(urllib.parse.quote(key, safe="")),
    "json-in-percent": lambda key: urllib.parse.quote(_unicode_escaped(key), safe=""),
    "html-in-json": lambda key: _unicode_escaped(html.escape(key)),
    "json-in-html": lambda key: html.escape(_unicode_escaped(key)),
    "all-three": lambda key: html.escape(urllib.parse.quote(_unicode_escaped(key), safe="")),
    "all-three-twice": lambda key: _percent_nested(
        html.escape(html.escape(_unicode_escaped(_unicode_escaped(key)))), 2
    ),
    "first-character-each": lambda key: (
        f"\\u{ord(key[0]):04x}%{ord(key[1]):02X}&#{ord(key[2])};" + key[3:]
    ),
}


@pytest.mark.parametrize("key", [ODD_KEY, ENTITY_KEY])
@pytest.mark.parametrize("mixed", sorted(MIXED))
@pytest.mark.parametrize("status", [200, 429])
def test_key_under_mixed_encodings_is_withheld(endpoint, status, mixed, key):
    said = MIXED[mixed](key)
    assert key not in said
    result = _echo(endpoint, status, f"sent {said}", key)

    _assert_withheld(result, status, said, key)


def _references(text: str, zeros: int, *, base: int = 10, end: str = ";") -> str:
    """``text`` as numeric character references with ``zeros`` leading zeros."""
    mark, digits = ("", "d") if base == 10 else ("x", "x")
    return "".join(f"&#{mark}{'0' * zeros}{ord(ch):{digits}}{end}" for ch in text)


@pytest.mark.parametrize("zeros", [1, 5, 6, 7, 8, 40, 600])
@pytest.mark.parametrize("base", [10, 16])
@pytest.mark.parametrize("status", [200, 429])
def test_key_under_zero_padded_references_is_withheld(endpoint, status, base, zeros):
    # However many zeros lead a reference, it is one reference to one
    # character. Read only up to some length, it would leave a different
    # character and loose digits, and the key would come through unseen.
    for said in (
        _references(ODD_KEY, zeros, base=base),
        _references(ODD_KEY, zeros, base=base, end=""),
        _references(ODD_KEY[:3], zeros, base=base) + ODD_KEY[3:],
        ODD_KEY[:-3] + _references(ODD_KEY[-3:], zeros, base=base),
    ):
        assert html.unescape(said) == ODD_KEY
        result = _echo(endpoint, status, f"sent {said}", ODD_KEY)

        _assert_withheld(result, status, said, ODD_KEY)
        assert ODD_KEY not in html.unescape(_everything(result))


def test_reference_is_read_whole_or_not_at_all():
    def decoded(text: str) -> str:
        return openai_compat._HTML_REFERENCE_RE.sub(openai_compat._html_reference, text)

    assert decoded("&#65;&#x41;&#065&#x041") == "AAAA"
    for zeros in (0, 1, 7, 8, 9, 100, 10_000):
        assert decoded(f"&#{'0' * zeros}65;") == "A", zeros
        assert decoded(f"&#x{'0' * zeros}41;") == "A", zeros
    # Past the last code point there is no character, and no digit is left over.
    assert decoded("&#1114112;") == decoded("&#x110000;") == "\ufffd"
    assert decoded("&#" + "9" * 10_000 + ";") == "\ufffd"
    assert decoded("&#x" + "f" * 10_000 + ";") == "\ufffd"
    assert decoded("&#;&#x;&#xg;& amp;") == "&#;&#x;&#xg;& amp;"


@pytest.mark.parametrize(
    "said",
    [
        "&#4294967361;",  # 2**32 + 65: 'A' to a reader whose number wraps
        "&#x100000041;",
        "&#00000000004294967361;",
        "&#10000065",
        "&#x1000041",
        "see &#99999999; and nothing else",
        # Past the last code point with no more digits than a code point has.
        "&#9999999;",
        "&#xFFFFFF;",
        "&#1114112;",
        "&#x110000",
        # A code point HTML gives another character for, or none.
        "&#0;",
        "&#x0000;",
        "&#xD800;",
        "&#57343;",
        "&#128;",
        "&#x9f;",
        "&#1114111;",
        "&#x10FFFF;",
        "&#xFFFE;",
        "&#1;",
        # A character of the key to a reader that keeps only 8 or 16 bits.
        f"&#{0x100 + ord('T')};",
        f"&#x{0x2000 + ord('-'):x};",
        f"&#{0x10000 + ord('9')};",
        f"&#x{0x100000 + ord('E'):X}",
        # A character an escape is written with, to the same reader: no
        # character of the key, but the start or a part of another escape.
        "&#293;",  # 0x125: '%' in 8 bits
        "&#x2025;",
        f"&#{0x10000 + ord('%')};",
        f"&#{0x100 + ord('&')};",
        f"&#{0x100 + ord('#')};",
        f"&#{0x300 + ord(';')};",
        f"&#x{0x100 + ord(chr(92)):x};",
        f"&#{0x100 + ord('u')};",
        f"&#{0x100 + ord('x')};",
        f"&#{0x100 + ord('f')};",
        f"&#{0x10000 + ord('7')};",
    ],
)
def test_reference_to_no_character_is_not_known_to_be_clean(endpoint, said):
    # No reader agrees on what a number past the last code point means, so a
    # text that holds one is withheld whatever else it holds.
    secret = openai_compat._Secret(FAKE_KEY)
    assert secret.within(said)
    assert secret.scrub(f"sent {said}") == "[REDACTED]"
    assert not openai_compat._Secret("").within(said)
    _assert_no_completion(_echo(endpoint, 200, said, FAKE_KEY))
    assert not classify(_echo(endpoint, 429, f"rate limit exceeded {said}", FAKE_KEY)).retry


_NUMERIC_REFERENCE = re.compile(r"&#(?:([0-9]+)|[xX]([0-9A-Fa-f]+));?")
_UNICODE_ESCAPE = re.compile(r"\\u([0-9A-Fa-f]{4})")


def _cut(text: str, bits: int) -> str:
    """``text`` as a reader takes it that keeps only the low ``bits`` bits of
    the number of a character reference. Written here from scratch: nothing of
    the executor's own reading of escapes is used."""
    mask = (1 << bits) - 1

    def kept(match: re.Match[str]) -> str:
        number = int(match[1]) if match[1] is not None else int(match[2], 16)
        return chr(number & mask)

    return _NUMERIC_REFERENCE.sub(kept, text)


def _recovered(text: str, bits: int) -> set[str]:
    """What a second, ordinary decoder makes of what :func:`_cut` gave: percent
    decoding, HTML references, ``\\u`` escapes. Standard library only."""
    cut = _cut(text, bits)
    return {
        cut,
        urllib.parse.unquote(cut),
        html.unescape(cut),
        _UNICODE_ESCAPE.sub(lambda match: chr(int(match[1], 16)), cut),
    }


def _above(ch: str, bits: int, page: int = 1) -> int:
    """A code point that is ``ch`` once it is cut to ``bits`` bits."""
    return (page << bits) + ord(ch)


# The key, spelled so that no character of it and no escape of it is in the
# text until a reference is cut short: the cut gives the character that
# starts an escape, or one of its digits.
CUT_TO_AN_ESCAPE: dict[str, tuple[int, Callable[[str], str]]] = {
    "percent-sign-8-bit": (
        8,
        lambda key: "".join(f"&#293;{ord(ch):02X}" for ch in key),
    ),
    "percent-sign-8-bit-hex": (
        8,
        lambda key: "".join(f"&#x2025;{ord(ch):02x}" for ch in key),
    ),
    "percent-sign-16-bit": (
        16,
        lambda key: "".join(f"&#{_above('%', 16)};{ord(ch):02X}" for ch in key),
    ),
    "percent-digits-8-bit": (
        8,
        lambda key: "".join(
            "%" + "".join(f"&#{_above(digit, 8)};" for digit in f"{ord(ch):02X}") for ch in key
        ),
    ),
    "percent-one-character-only": (
        8,
        lambda key: f"&#293;{ord(key[0]):02X}" + key[1:],
    ),
    "ampersand-8-bit": (
        8,
        lambda key: "".join(f"&#{_above('&', 8)};#{ord(ch)};" for ch in key),
    ),
    "hash-16-bit": (
        16,
        lambda key: "".join(f"&&#{_above('#', 16)};{ord(ch)};" for ch in key),
    ),
    "backslash-8-bit": (
        8,
        lambda key: "".join(f"&#{_above(chr(92), 8, 2)};u{ord(ch):04x}" for ch in key),
    ),
    "unicode-letter-8-bit": (
        8,
        lambda key: "".join(f"\\&#{_above('u', 8)};{ord(ch):04x}" for ch in key),
    ),
}


@pytest.mark.parametrize("key", [FAKE_KEY, ODD_KEY])
@pytest.mark.parametrize("shape", sorted(CUT_TO_AN_ESCAPE))
@pytest.mark.parametrize("status", [200, 429])
def test_key_behind_a_reference_cut_to_an_escape_is_withheld(endpoint, status, shape, key):
    # ``&#293;`` is U+0125 to HTML and ``%`` to a reader that keeps 8 bits, and
    # ``%54`` after it is then one character of the key.
    bits, spell = CUT_TO_AN_ESCAPE[shape]
    said = spell(key)
    assert key not in said
    assert key not in html.unescape(said) and key not in urllib.parse.unquote(said)
    assert any(key in form for form in _recovered(said, bits)), "the key can be recovered"
    assert openai_compat._Secret(key).within(f"sent {said}.")

    result = _echo(endpoint, status, f"sent {said}.", key)

    _assert_withheld(result, status, said, key)
    for held in (_everything(result), result.summary, result.diagnostic_signals):
        for width in (8, 16):
            assert not any(key in form for form in _recovered(held, width))


def test_reference_with_one_meaning_is_read():
    # One character to every reader, zeros and all, and no character of the
    # key however it is cut.
    secret = openai_compat._Secret(FAKE_KEY)
    clean = "&#0000000097; &#x61; &#233; &#8217; &#x1F600; &#10; &#x10FFFD;"
    assert not secret.within(clean)
    assert secret.scrub(clean) == clean


def test_key_is_found_whichever_way_its_escapes_can_be_read():
    # ``;`` after a reference is the end of it, or the next character.
    secret = openai_compat._Secret("QA;B;;C-0123456789")
    for said in (
        "Q&#65;;B;;C-0123456789",
        "Q&#65;B&#59;;C-0123456789",
        "QA&semi;B;&#x3b;C-0123456789",
    ):
        assert secret.within(f"sent {said}."), said
    assert not secret.within("Q&#65;B;C-0123456789")
    # A backslash is itself, or the start of an escape of itself.
    slashes = openai_compat._Secret("a\\\\b-0123456789")
    for said in (
        "a\\\\b-0123456789",
        "a\\\\\\b-0123456789",
        "a\\\\\\\\b-0123456789",
        "a\\%5cb-0123456789",
    ):
        assert slashes.within(said), said
    assert not slashes.within("a\\b-0123456789")
    # One reference that stands for two characters of the key.
    assert openai_compat._Secret("config-fj-0123456789").within("con&#102;ig-&fjlig;-0123456789")


def test_looking_for_the_key_costs_no_more_than_the_text_is_long():
    # A key of backslashes, and a text of them: each can be read as itself or
    # as half of an escaped one, in more ways than could ever be tried in turn.
    key = "\\" * 60 + "KEY-0123456789"
    secret = openai_compat._Secret(key)
    began = time.monotonic()
    for text in ("\\" * 30_000, "\\" * 30_000 + "KEY-012345678", "&amp" * 10_000, "%5c" * 10_000):
        secret.scrub(text)
    assert time.monotonic() - began < 20
    assert secret.within("\\" * 75 + "KEY-0123456789")
    assert secret.within("x" + "%5C" * 60 + "KEY-0123456789")


def test_key_search_has_a_budget_and_fails_closed_when_it_is_spent(monkeypatch):
    monkeypatch.setattr(openai_compat, "_MAX_MATCH_WORK", 200)
    secret = openai_compat._Secret(FAKE_KEY)
    assert secret.scrub("a%20b and c&amp;d") == "a%20b and c&amp;d"
    assert secret.scrub("100%" * 200) == "[REDACTED]"  # the budget went here
    # From now on nothing that has an escape in it is known to be clean ...
    assert secret.scrub("a%20b") == "[REDACTED]"
    # ... and what has none still is, and the key is still found as it is.
    assert secret.scrub("plain words, 2026-01-01T00:00:00Z") == "plain words, 2026-01-01T00:00:00Z"
    assert secret.scrub(f"sent {FAKE_KEY}") == "sent [REDACTED]"


def test_key_too_long_to_look_for_is_refused_without_a_request(endpoint):
    long_key = "k" * (openai_compat._MAX_KEY_LENGTH + 1)
    result = _executor(endpoint).dispatch(_keyed_task(long_key))
    assert not result.success
    assert endpoint.script.requests == []
    assert result.error == f"{KEY_ENV} holds a value too long to be an API key"
    assert _executor(endpoint).dispatch(_keyed_task(long_key[:-1])).success


# ── a key that is a number ─────────────────────────────────────────────────

DIGIT_KEY = "90731842650417"  # nothing but digits: a number can spell it


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": int(DIGIT_KEY), "completion_tokens": 7},
        {"prompt_tokens": 11, "completion_tokens": int(DIGIT_KEY)},
        {"prompt_tokens": int("1" + DIGIT_KEY), "completion_tokens": -int(DIGIT_KEY)},
        {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": int(DIGIT_KEY)},
        {"prompt_tokens": float(DIGIT_KEY[:8] + "." + DIGIT_KEY[8:]), "completion_tokens": 7},
    ],
)
def test_numeric_key_in_a_token_count_never_reaches_the_result(endpoint, usage):
    body = {**OK_BODY, "usage": usage, "created": int(DIGIT_KEY), "id": f"cmpl-{DIGIT_KEY}"}
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task(DIGIT_KEY))

    assert endpoint.script.requests[0]["authorization"] == f"Bearer {DIGIT_KEY}"
    assert result.success
    assert result.summary == "Audit: PASS."
    for name, sent in (("tokens_in", "prompt_tokens"), ("tokens_out", "completion_tokens")):
        clean = type(usage[sent]) is int and DIGIT_KEY not in repr(usage[sent])
        assert result.quota_consumed[name] == (usage[sent] if clean else 0)
    assert DIGIT_KEY not in _everything(result)
    _assert_keyless(result, DIGIT_KEY)


def test_numeric_key_as_a_number_in_a_number_key_is_not_read(endpoint):
    decimal = DIGIT_KEY[:8] + "." + DIGIT_KEY[8:]
    endpoint.script.answer(200, {**OK_BODY, "usage": {"prompt_tokens": float(decimal)}})
    result = _executor(endpoint).dispatch(_keyed_task(decimal))
    assert result.success
    assert decimal not in _everything(result)


@pytest.mark.parametrize("status", [401, 429, 500])
@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "rate limit exceeded", "code": int(DIGIT_KEY)}},
        {"error": {"message": "rate limit exceeded"}, "status": int(DIGIT_KEY)},
        {"error": {"message": "rate limit exceeded"}, "retry_after": int(DIGIT_KEY)},
        {"error": {"message": "rate limit exceeded"}, "meta": [{"n": [1.5, int(DIGIT_KEY)]}]},
        {"error": {"message": "rate limit exceeded", "request": float(DIGIT_KEY)}},
    ],
)
def test_numeric_key_in_a_failure_never_reaches_the_result(endpoint, status, body):
    endpoint.script.answer(status, body)
    result = _executor(endpoint).dispatch(_keyed_task(DIGIT_KEY))

    assert not result.success
    assert DIGIT_KEY not in _everything(result)
    _assert_keyless(result, DIGIT_KEY)
    # A number that was not read proves nothing: never transient.
    assert not classify(result, subprocess_env={KEY_ENV: DIGIT_KEY}).retry


def test_numeric_key_as_a_retry_after_header_never_reaches_the_result(endpoint, given):
    key = DIGIT_KEY[:9]  # as long as a delay may be
    endpoint.script.answer(429, THROTTLED, Retry_After=key)
    result = _executor(endpoint).dispatch(_keyed_task(key))

    # Classified once, and without the key: not with it first and then again.
    assert [name for name, _ in given].count("classify") == 1
    for name, held in given:
        assert key not in held, name
    assert result.error.startswith("unrecognized failed: class=spend_cap ")
    assert key not in _everything(result)
    _assert_keyless(result, key)
    assert not classify(result, subprocess_env={KEY_ENV: key}).retry
    assert retry_after_seconds(result) is None


def test_sealing_reaches_the_numbers_of_a_result():
    secret = openai_compat._Secret(DIGIT_KEY)
    number = int(DIGIT_KEY)
    result = DispatchResult(
        agent="openai_compat",
        agent_role="auditor",
        iteration=number,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        success=True,
        summary="ok",
        quota_consumed={"tokens_in": number, "nested": [number, 2.5, True, {"n": (number, 3)}]},
        provider_len=number,
    )
    sealed = secret.seal(result)

    assert DIGIT_KEY not in _everything(sealed)
    assert sealed.iteration == 0 and sealed.provider_len == 0
    assert sealed.quota_consumed == {"tokens_in": 0, "nested": [0, 2.5, True, {"n": (0, 3)}]}
    assert sealed.success is True


@pytest.mark.parametrize(
    "body",
    [
        {**OK_BODY, "error": int(DIGIT_KEY)},
        {**OK_BODY, "error": float(DIGIT_KEY)},
        {**OK_BODY, "error": -int(DIGIT_KEY)},
        {**OK_BODY, "errors": int("7" + DIGIT_KEY)},
        {"choices": [{**_choice(), "error": int(DIGIT_KEY)}]},
        {"choices": [{**_choice(), "errors": float(DIGIT_KEY)}]},
        {"choices": [_choice(refusal=int(DIGIT_KEY))]},
        {"choices": [_choice(tool_calls=int(DIGIT_KEY))]},
    ],
)
def test_numeric_key_as_an_error_value_is_still_an_error(endpoint, body):
    # Taken out, the number must not become nothing: the field is still there
    # and still says what it said.
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task(DIGIT_KEY))

    assert not result.success
    assert result.summary == "" and result.raw_response == ""
    assert DIGIT_KEY not in _everything(result)
    _assert_keyless(result, DIGIT_KEY)
    assert not classify(result, subprocess_env={KEY_ENV: DIGIT_KEY}).retry


def test_number_that_is_withheld_keeps_its_place_and_its_truth():
    reports = openai_compat._reports_error
    number = int(DIGIT_KEY)
    for text, key, error in (
        (f'{{"error": {number}}}', DIGIT_KEY, True),
        (f'{{"error": {number}.5}}', DIGIT_KEY, True),
        (f'{{"error": 0, "created": {number}}}', "0", False),
        ('{"error": 0.0}', "0.0", False),
        (f'{{"error": null, "created": {number}}}', DIGIT_KEY, False),
    ):
        body = openai_compat._parse_body(text, openai_compat._Secret(key))
        assert body.withheld, text
        assert reports(body.root) is error, text
        assert reports(openai_compat._parse_body(text).root) is error, text
        assert key not in json.dumps(openai_compat._plain(body.root)), text
    # Never a count, and never the same as another number that was withheld.
    body = openai_compat._parse_body(
        f'{{"usage": {{"prompt_tokens": {number}}}, "n": {number}, "n": {number}}}',
        openai_compat._Secret(DIGIT_KEY),
    )
    usage = openai_compat._one(body.root, "usage")
    assert openai_compat._token_count(usage, "prompt_tokens") == 0
    assert openai_compat._one(body.root, "n") is None


def _numbered(key: str = DIGIT_KEY) -> DispatchTask:
    """A task whose own iteration number spells the key."""
    return _keyed_task(key, iteration=int(key))


def _assert_sealed(result: DispatchResult, key: str = DIGIT_KEY) -> None:
    assert not result.success
    assert result.iteration == 0
    assert key not in _everything(result)
    _assert_keyless(result, key)


def test_failure_built_in_place_of_a_withheld_completion_is_sealed(endpoint):
    for content in (KEY_MARK, f"{KEY_MARK} {KEY_MARK}", f"cmpl {KEY_MARK[:0]}%{KEY_MARK}"):
        endpoint.script.answer(200, {"model": f"m-{KEY_MARK}", "choices": [_choice(content)]})
        ordinary = _executor(endpoint).dispatch(_keyed_task(DIGIT_KEY, iteration=7))
        result = _executor(endpoint).dispatch(_numbered())

        if content != KEY_MARK and "%" in content:
            assert result.success and result.iteration == 0
            assert DIGIT_KEY not in _everything(result)
            continue
        _assert_no_completion(result)
        _assert_sealed(result)
        assert ordinary.iteration == 7 and ordinary.error == result.error


def test_failure_for_a_url_that_holds_the_key_is_sealed(endpoint):
    executor = OpenAICompatExecutor(f"{endpoint.base_url}/{DIGIT_KEY}", api_key_env=KEY_ENV)
    result = executor.dispatch(_numbered())

    assert endpoint.script.requests == []
    assert result.error == openai_compat._KEY_IN_URL_ERROR
    _assert_sealed(result)


def test_failure_for_a_response_that_could_not_be_processed_is_sealed(endpoint, monkeypatch):
    def explode(*_args, **_kwargs):
        raise RuntimeError(f"broke on {DIGIT_KEY}")

    endpoint.script.answer(200, OK_BODY)
    monkeypatch.setattr(OpenAICompatExecutor, "_read_reply", explode)
    result = _executor(endpoint).dispatch(_numbered())

    assert result.error == "the endpoint's response could not be processed safely"
    assert result.opaque
    _assert_sealed(result)


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, {"error": {"message": "bad key"}}),
        (429, THROTTLED),
        (200, {"choices": []}),
        (200, {**OK_BODY, "error": {"message": "invalid model"}}),
        (200, b"not json"),
        (204, b""),
        (302, b""),
    ],
)
def test_every_failure_of_an_exchange_is_sealed(endpoint, status, body):
    endpoint.script.answer(status, body)
    _assert_sealed(_executor(endpoint).dispatch(_numbered()))


def test_timeout_and_unreachable_endpoint_are_sealed(endpoint):
    endpoint.script.hang = True
    try:
        _assert_sealed(_executor(endpoint, timeout_seconds=0.3).dispatch(_numbered()))
    finally:
        endpoint.script.release.set()
    port = endpoint.base_url.rsplit(":", 1)[1]
    endpoint.close()
    executor = OpenAICompatExecutor(f"http://127.0.0.1:{port}", api_key_env=KEY_ENV)
    _assert_sealed(executor.dispatch(_numbered()))


def test_reply_that_is_only_the_key_is_no_completion(endpoint):
    endpoint.script.answer(200, {"choices": [_choice(f" {KEY_MARK}\n")]})
    _assert_no_completion(_executor(endpoint).dispatch(_keyed_task()))
    # With something left to read, it is one.
    endpoint.script.answer(200, {"choices": [_choice(f"PASS {KEY_MARK}")]})
    result = _executor(endpoint).dispatch(_keyed_task())
    assert result.success and result.summary == "PASS [REDACTED]"


@pytest.mark.parametrize(
    "content",
    [
        f"{KEY_MARK} {KEY_MARK}",
        f"{KEY_MARK}{KEY_MARK}",
        f"  {KEY_MARK}\n\n{KEY_MARK}\t{KEY_MARK}\r\n",
        f"{KEY_MARK}\u00a0{KEY_MARK}\u2003{KEY_MARK}",
        f"{KEY_MARK}, {KEY_MARK}.",
        f"- {KEY_MARK}\n- {KEY_MARK}",
        f"[REDACTED] {KEY_MARK}",
        "[REDACTED]\n[REDACTED]",
    ],
)
def test_reply_that_is_only_placeholders_is_no_completion(endpoint, content):
    endpoint.script.answer(200, {"model": MODEL, "choices": [_choice(content)]})
    result = _executor(endpoint).dispatch(_keyed_task())

    _assert_no_completion(result)
    _assert_keyless(result)


@pytest.mark.parametrize(
    ("content", "kept"),
    [
        (
            f"PASS: {KEY_MARK} and {KEY_MARK} were echoed.",
            "PASS: [REDACTED] and [REDACTED] were echoed.",
        ),
        (f"{KEY_MARK}\n{KEY_MARK}\nFAIL", "[REDACTED]\n[REDACTED]\nFAIL"),
        (f"{KEY_MARK} {KEY_MARK} 3 criteria unmet", "[REDACTED] [REDACTED] 3 criteria unmet"),
        (f"Audit: PASS. ({KEY_MARK})", "Audit: PASS. ([REDACTED])"),
    ],
)
def test_reply_with_something_left_beside_its_placeholders_is_kept(endpoint, content, kept):
    endpoint.script.answer(200, {"choices": [_choice(content)]})
    result = _executor(endpoint).dispatch(_keyed_task())

    assert result.success
    assert result.summary == result.raw_response == kept
    _assert_keyless(result)


@pytest.mark.parametrize("spelling", ["unicode-escapes", "percent", "html-numeric", "json"])
def test_escaped_key_cut_anywhere_by_the_byte_limit_leaves_nothing(endpoint, spelling):
    # A piece of a reply can end inside an escaped key, and what is left of one
    # is not found by looking for the whole. So nothing of a piece is read.
    echoed = _spellings(ODD_KEY)[spelling]
    quoted = echoed if spelling in JSON_ESCAPES else json.dumps(echoed)[1:-1]
    body = ('{"error": {"message": "invalid api key ' + quoted + '"}}').encode()
    endpoint.script.answer(401, b"")
    bare = _executor(endpoint).dispatch(_keyed_task(ODD_KEY))
    endpoint.script.answer(401, body)
    for limit in range(1, len(body)):
        result = _executor(endpoint, max_response_bytes=limit).dispatch(_keyed_task(ODD_KEY))

        assert _code(result) == "auth_failure"
        assert result.diagnostic_signals == bare.diagnostic_signals, limit
        assert result.diagnostic_stated == bare.diagnostic_stated, limit
        _assert_keyless(result, ODD_KEY)


def test_key_cut_in_half_by_the_byte_limit_is_redacted(endpoint):
    padding = "x" * 1000
    endpoint.script.answer(401, (padding + KEY_MARK + padding).encode())
    for cut in range(8, len(FAKE_KEY)):
        limit = len(padding) + cut
        result = _executor(endpoint, max_response_bytes=limit).dispatch(_keyed_task())

        assert _code(result) == "auth_failure"
        assert FAKE_KEY[:cut] not in result.diagnostic_signals.replace(padding, "")
        _assert_keyless(result)


def test_sealing_reaches_every_field_of_a_result():
    secret = openai_compat._Secret(FAKE_KEY)
    escaped = "".join(f"%{ord(ch):02X}" for ch in FAKE_KEY)
    result = DispatchResult(
        agent=f"a {FAKE_KEY}",
        agent_role=f"r {FAKE_KEY}",
        iteration=0,
        started_at=FAKE_KEY,
        completed_at=FAKE_KEY,
        success=False,
        summary=f"s {FAKE_KEY}",
        model_version=FAKE_KEY,
        raw_response=f"raw {escaped}",
        error=f"e {FAKE_KEY}",
        quota_consumed={FAKE_KEY: [FAKE_KEY, {"n": (FAKE_KEY, 1)}]},
        subprocess_result=openai_compat.SubprocessResult(
            exit_code=None,
            stdout=FAKE_KEY.encode() + b"\xff",
            stderr=FAKE_KEY.encode(),
            timed_out=True,
            timeout_seconds=1,
            grace_period_used=False,
            captured_stdout_bytes=0,
            captured_stderr_bytes=0,
            worktree_changed=False,
            pgid=0,
        ),
        fallback={"reason": FAKE_KEY},
        requested_model=FAKE_KEY,
        producer={"model": FAKE_KEY},
        error_local=True,
        provider_fp=FAKE_KEY,
        reported_models=(FAKE_KEY, "other"),
        reported_identity=FAKE_KEY,
        tree_state=FAKE_KEY,
    )
    sealed = secret.seal(result)

    _assert_keyless(sealed)
    assert sealed.summary == "s [REDACTED]"
    assert sealed.raw_response == "[REDACTED]"  # an escaping it does not spell: all of it goes
    assert sealed.reported_models == ("[REDACTED]", "other")
    assert sealed.subprocess_result.stdout == b"[REDACTED]\xff"
    assert openai_compat._Secret("").seal(result) is result


def test_key_echoed_in_malformed_and_oversized_bodies_is_redacted(endpoint):
    endpoint.script.answer(200, f"<html>{KEY_MARK} is not JSON".encode())
    malformed = _executor(endpoint).dispatch(_keyed_task())
    endpoint.script.answer(200, (KEY_MARK + " " + "x" * 5000).encode())
    oversized = _executor(endpoint, max_response_bytes=1024).dispatch(_keyed_task())
    escaped = "".join(f"\\u{ord(ch):04x}" for ch in FAKE_KEY)
    endpoint.script.answer(429, f'{{"error": "rate limit {escaped}"'.encode())
    broken = _executor(endpoint).dispatch(_keyed_task())

    for result in (malformed, oversized, broken):
        assert not result.success
        _assert_keyless(result)
        assert not classify(result).retry


# ── the key is gone before anything is parsed or classified ────────────────

ECHOES: dict[str, str] = {  # @SAID@: the key under one spelling
    "reply": '{"model": "m-@SAID@", "choices": '
    + _choices_text(ROLE + ', "content": "You sent @SAID@."')
    + "}",
    "error": '{"error": {"message": "rate limit exceeded for @SAID@"}, "@SAID@": ["@SAID@"]}',
    "nested": '{"error": {"message": "{\\"rate limit\\": \\"@SAID@\\"}"}}',
    "cut-short": '{"error": {"message": "rate limit exceeded for @SAID@"}',
    "trailing": '{"error": {"message": "rate limit exceeded"}} @SAID@',
    "bare": '{"error": {"message": "rate limit exceeded"}, "sent": @SAID@}',
    "page": "<html>rate limit exceeded for @SAID@</html>",
    "not-utf-8": '{"error": "rate limit exceeded for @SAID@ \udcff"}',
}


@pytest.mark.parametrize("key", [FAKE_KEY, ODD_KEY, QUOTE_KEY, DIGIT_KEY, "0" + DIGIT_KEY])
@pytest.mark.parametrize("shape", sorted(ECHOES))
@pytest.mark.parametrize("status", [200, 429])
def test_no_parser_and_no_classifier_is_ever_given_the_key(endpoint, given, status, shape, key):
    spellings = _spellings(key)
    for name, said in spellings.items():
        given.clear()
        body = ECHOES[shape].replace("@SAID@", said).encode(errors="surrogateescape")
        endpoint.script.answer(status, body, Retry_After=said)
        result = _executor(endpoint).dispatch(_keyed_task(key))

        readers = {reader for reader, _ in given}
        assert "raw_decode" in readers
        assert status == 200 or {"classify", "parsedate_to_datetime"} <= readers
        for reader, held in given:
            for spelling in spellings.values():
                assert spelling not in held, (name, reader)
        _assert_keyless(result, key)
        assert result.success or not classify(result, subprocess_env={KEY_ENV: key}).retry


def test_removing_the_key_neither_breaks_a_document_nor_repairs_one():
    secret = openai_compat._Secret(DIGIT_KEY)
    for template in (
        '{"a": 0#}',
        '{"a": #.}',
        '{"a": #e}',
        '{"a": --#}',
        '{"a": +#}',
        '{"a": # #}',
        '{"a": "#}',
        '{"a": "# \\x"}',
        '{"a": "# \x01"}',
        '{"a": "# \\ud800"}',
        '{"a": "\\ud800 %#%2525"}',  # withheld whole, and still no text
        '{"a": #, "n": NaN}',
        '{"a": #, "n": -Infinity}',
        '{"#": 1,}',
        "{'a': #}",
        '{"a": "#"} #',
        "[#]",
        "#",
    ):
        text = template.replace("#", DIGIT_KEY)
        assert openai_compat._parse_body(text) is None, template
        assert openai_compat._parse_body(text, secret) is None, template
    for template, read in (
        ('{"a": #, "b": 1.5}', {"a": "[REDACTED]", "b": 1.5}),
        ('{"a": -#.5e3}', {"a": "[REDACTED]"}),
        ('{"a": 9.0731842650417e13}', {"a": "[REDACTED]"}),  # written out, it spells the key
        ('{"#": [null, {"#": "#"}]}', {"[REDACTED]": [None, {"[REDACTED]": "[REDACTED]"}]}),
        (
            '{"a": "\\ud83d\\ude00 # \\n\\" \\\\ caf\u00e9"}',
            {"a": '\U0001f600 [REDACTED] \n" \\ caf\u00e9'},
        ),
    ):
        body = openai_compat._parse_body(template.replace("#", DIGIT_KEY), secret)
        assert openai_compat._plain(body.root) == read, template


@pytest.mark.parametrize(
    "template",
    [
        '{"error": {"message": "rate limit exceeded for @KEY@", "type": "rate_limit_error"}}',
        '{"error": {"message": "rate limit exceeded", "param": "@KEY@"}}',
        '{"error": {"message": "rate limit exceeded"}, "@KEY@": 1}',
        '{"error": {"message": "rate limit exceeded"}, "sent": @KEY@}',
    ],
)
def test_malformed_json_is_not_repaired_by_removing_the_key(endpoint, template):
    # The quote inside the key ends a JSON string early: the document is
    # broken. With the key taken out of the text first it would read as a
    # clean throttle, and be retried.
    sent = template.replace(KEY_MARK, QUOTE_KEY)
    with pytest.raises(ValueError):
        json.loads(sent)
    json.loads(sent.replace(QUOTE_KEY, "[REDACTED]").replace("[REDACTED]}", "1}"))

    endpoint.script.answer(429, template.encode(), Retry_After="1")
    result = _executor(endpoint).dispatch(_keyed_task(QUOTE_KEY))

    assert len(endpoint.script.requests) == 1
    assert endpoint.script.requests[0]["authorization"] == f"Bearer {QUOTE_KEY}"
    assert not result.success
    verdict = classify(result, subprocess_env={KEY_ENV: QUOTE_KEY})
    assert (verdict.code, verdict.retry) == ("spend_cap", False)
    _assert_keyless(result, QUOTE_KEY)
    for half in QUOTE_KEY.split('"'):
        assert half not in _everything(result)


def test_malformed_reply_is_not_repaired_by_removing_the_key(endpoint):
    template = '{"choices": [{"message": {"role": "assistant", "content": "ok @KEY@"}, '
    template += '"finish_reason": "stop"}]}'
    endpoint.script.answer(200, template.encode())
    result = _executor(endpoint).dispatch(_keyed_task(QUOTE_KEY))

    assert not result.success
    assert result.opaque
    _assert_keyless(result, QUOTE_KEY)


def test_parser_failure_carries_nothing_of_the_document():
    secret = openai_compat._Secret(QUOTE_KEY)
    for text in ('{"a": "' + QUOTE_KEY + '"}', '{"a": ' + "9" * 5000 + "}", "{" * 100_000):
        assert openai_compat._parse_body(text, secret) is None


@pytest.mark.parametrize(
    "error",
    [
        OSError(f"connect failed with header Bearer {FAKE_KEY}"),
        urllib.error.URLError(f"bad header {FAKE_KEY}"),
        http.client.HTTPException(f"got more than 100 headers: {FAKE_KEY}"),
        TimeoutError(f"timed out sending {FAKE_KEY}"),
        RuntimeError(f"unexpected {FAKE_KEY}"),
        ValueError(f"Invalid header value b'Bearer {FAKE_KEY}'"),
    ],
)
def test_key_in_an_exception_message_never_reaches_the_result(endpoint, monkeypatch, error):
    def explode(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(openai_compat, "_post_chat", explode)
    result = _executor(endpoint).dispatch(_keyed_task())

    assert not result.success
    _assert_keyless(result)
    assert not classify(result).retry


def test_other_secret_shapes_in_an_error_body_are_redacted(endpoint):
    token = "ghp_" + "a1B2" * 9
    result = _fail(endpoint, 500, {"error": {"message": f"upstream said {token}"}})
    assert token not in _everything(result)


# ── a URL that contains the key ────────────────────────────────────────────


@pytest.mark.parametrize(
    "spelling",
    ["plain", "percent", "percent-lowercase", "percent-mixed", "lowercase", "uppercase"],
)
def test_url_that_contains_the_key_is_refused_before_any_request(endpoint, spelling):
    key = "TEST+COMPAT=VALUE-DO-NOT-LEAK-0123456789"
    spelled = {**_spellings(key), "lowercase": key.lower(), "uppercase": key.upper()}[spelling]
    base_url = f"{endpoint.base_url}/{spelled}"
    executor = OpenAICompatExecutor(base_url, api_key_env=KEY_ENV, timeout_seconds=5)
    result = executor.dispatch(_keyed_task(key))

    assert not result.success
    assert endpoint.script.requests == []
    assert result.error == (
        "the configured base URL contains the API key; remove it from the URL "
        "(the key is sent in the Authorization header only)"
    )
    assert spelled not in _everything(result)
    assert base_url not in _everything(result)
    _assert_keyless(result, key)
    assert not classify(result).retry


URL_KEY = "TEST+COMPAT=VALUE-DO-NOT-LEAK-0123456789"
PERCENT_KEY = SELF_ENCODED_KEY
AMBIGUOUS = (
    "the configured base URL is percent-encoded in a way that cannot be shown "
    "not to contain the API key; write it plainly"
)
IN_URL = (
    "the configured base URL contains the API key; remove it from the URL "
    "(the key is sent in the Authorization header only)"
)


@pytest.mark.parametrize(
    ("key", "path", "problem"),
    [
        (URL_KEY, URL_KEY, IN_URL),
        (URL_KEY, urllib.parse.quote(URL_KEY, safe=""), IN_URL),
        (URL_KEY, "".join(f"%{ord(ch):02x}" for ch in URL_KEY), IN_URL),
        (URL_KEY, f"%{ord(URL_KEY[0]):02X}" + URL_KEY[1:], IN_URL),
        (URL_KEY, URL_KEY[:-1] + f"%{ord(URL_KEY[-1]):02x}", IN_URL),
        (URL_KEY, "".join(f"%{ord(c):02X}" if i % 2 else c for i, c in enumerate(URL_KEY)), IN_URL),
        # Nested, at one depth or at several: no single reading, so no request.
        (URL_KEY, _percent_nested(URL_KEY, 2), AMBIGUOUS),
        (URL_KEY, _percent_nested(URL_KEY, 9), AMBIGUOUS),
        (URL_KEY, _percent_nested(URL_KEY[:5], 2) + URL_KEY[5:], AMBIGUOUS),
        (URL_KEY, _percent_nested(URL_KEY[:5], 3) + _percent_nested(URL_KEY[5:], 1), AMBIGUOUS),
        (URL_KEY, "x%2541y", AMBIGUOUS),
        # A percent sign that starts no encoding.
        (URL_KEY, "v1%", AMBIGUOUS),
        (URL_KEY, "v1%4", AMBIGUOUS),
        (URL_KEY, "v%zz1", AMBIGUOUS),
        # A key with a percent-encoding of its own: found as written ...
        (PERCENT_KEY, PERCENT_KEY, IN_URL),
        (PERCENT_KEY, PERCENT_KEY.lower(), IN_URL),
        # ... and where a reader that decoded only some of the URL could
        # assemble it, which no whole decoding shows.
        (PERCENT_KEY, "%54EST%41COMPAT%2fVALUE-0123456789", AMBIGUOUS),
        (PERCENT_KEY, "TEST%2541COMPAT%2fVALUE-0123456789", AMBIGUOUS),
        (PERCENT_KEY, "TEST%2541COMPAT%252fVALUE-0123456789", IN_URL),
        (PERCENT_KEY, "v%31", AMBIGUOUS),
        # Nothing of the key, and one way to read it.
        (URL_KEY, "v1", None),
        (URL_KEY, "v%31/a%2Fb", None),
        (URL_KEY, URL_KEY[:-1], None),
        (PERCENT_KEY, "v1", None),
        ("", URL_KEY, None),
    ],
)
def test_url_is_requested_only_when_it_shows_it_has_no_key(key, path, problem):
    url = f"https://llm.example.test/{path}/chat/completions"
    assert openai_compat._Secret(key).url_problem(url) == problem


def test_ambiguous_url_is_refused_before_any_request(endpoint):
    # The URL is valid, and so is the key: together they have no single reading.
    executor = OpenAICompatExecutor(
        f"{endpoint.base_url}/a%2Fb", api_key_env=KEY_ENV, timeout_seconds=5
    )
    result = executor.dispatch(_keyed_task(PERCENT_KEY))

    assert not result.success
    assert endpoint.script.requests == []
    assert result.error == AMBIGUOUS
    assert "a%2Fb" not in _everything(result)
    _assert_keyless(result, PERCENT_KEY)
    assert not classify(result).retry
    # The same key to a URL that has no encoding in it is sent.
    assert _executor(endpoint).dispatch(_keyed_task(PERCENT_KEY)).success


@pytest.mark.parametrize("levels", [2, 3, 9, 40])
def test_url_with_a_nested_encoding_is_refused_as_configuration(endpoint, levels):
    for nested in (_percent_nested(URL_KEY, levels), _percent_nested("a/b", levels)):
        with pytest.raises(ValueError) as caught:
            OpenAICompatExecutor(f"{endpoint.base_url}/{nested}", api_key_env=KEY_ENV)
        assert nested not in str(caught.value)
    assert endpoint.script.requests == []


def test_url_without_the_key_is_not_refused(endpoint):
    assert _executor(endpoint).dispatch(_keyed_task()).success


# ── failure classification ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (
            401,
            {"error": {"message": "Incorrect API key provided.", "code": "invalid_api_key"}},
            "auth_failure",
        ),
        (401, {}, "auth_failure"),
        (
            403,
            {"error": {"message": "Country, region, or territory not supported"}},
            "auth_failure",
        ),
        (403, b"", "auth_failure"),
        (
            404,
            {"error": {"message": "The model `nope` does not exist", "code": "model_not_found"}},
            "model_rejected",
        ),
        (404, b"404 page not found", "model_rejected"),
        (
            400,
            {"error": {"message": "invalid model ID", "code": "model_not_found"}},
            "model_rejected",
        ),
        (
            500,
            {"error": {"message": "The server had an error", "type": "server_error"}},
            "capacity",
        ),
        (500, b"", "capacity"),
        (502, b"<html>Bad Gateway</html>", "capacity"),
        (503, {"error": {"message": "The engine is currently overloaded"}}, "capacity"),
        (503, b"", "capacity"),
        (504, b"", "capacity"),
        # Not shown to be anything specific: fail closed.
        (400, {"error": {"message": "messages: field required"}}, "spend_cap"),
        (402, {"error": {"message": "Payment Required"}}, "credits_depleted"),
        # A billing signal wins over what the status says.
        (503, {"error": {"message": "billing hard limit reached"}}, "spend_cap"),
        (403, {"error": {"code": "insufficient_quota"}}, "credits_depleted"),
        # ... wherever in the body it is.
        (
            503,
            {"error": {"message": "x"}, "meta": [{"note": "insufficient_quota"}]},
            "credits_depleted",
        ),
    ],
)
def test_http_errors_map_to_failure_classes(endpoint, status, body, code):
    result = _fail(endpoint, status, body)

    assert _code(result) == code
    assert result.error.startswith(f"unrecognized failed: class={code} exit=None len=")
    assert result.error_local
    assert result.summary == ""
    assert result.raw_response == ""
    assert not CLASS_POLICY[code].retries


def test_auth_failure_closes_the_lane_and_is_not_rerouted(endpoint):
    verdict = classify(_fail(endpoint, 401, {"error": {"message": "invalid api key"}}))
    assert (verdict.code, verdict.eligible, verdict.retry) == ("auth_failure", False, False)
    assert verdict.lane_closed and verdict.operator_action_required


def test_429_with_a_stated_throttle_is_a_retryable_rate_limit(endpoint):
    body = {
        "error": {
            "message": "Rate limit reached: 3 requests per minute. Please slow down.",
            "type": "rate_limit_error",
            "code": "rate_limit_exceeded",
        }
    }
    result = _fail(endpoint, 429, body, Retry_After="7")

    verdict = classify(result)
    assert (verdict.code, verdict.retry, verdict.eligible) == ("rate_limit", True, True)
    assert not verdict.lane_closed
    assert retry_after_seconds(result) == 7.0
    assert result.error.startswith("unrecognized failed: class=rate_limit ")


def test_429_throttle_without_retry_after_names_no_delay(endpoint):
    result = _fail(endpoint, 429, {"error": {"message": "rate limit exceeded (RPM)"}})
    assert _code(result) == "rate_limit"
    assert retry_after_seconds(result) is None


def test_retry_after_as_an_http_date_becomes_seconds(endpoint):
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=90)
    when = email.utils.format_datetime(later, usegmt=True)
    result = _fail(endpoint, 429, THROTTLED, Retry_After=when)

    assert _code(result) == "rate_limit"
    assert 80 <= retry_after_seconds(result) <= 91


def test_unreadable_retry_after_is_dropped(endpoint):
    result = _fail(endpoint, 429, THROTTLED, Retry_After="soon")
    assert _code(result) == "rate_limit"
    assert retry_after_seconds(result) is None


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (429, THROTTLED, "rate_limit"),
        (503, {"error": {"message": "overloaded"}}, "capacity"),
        (500, b"", "capacity"),
        (404, {"error": {"message": "no such model", "code": "model_not_found"}}, "model_rejected"),
        (400, {"error": {"message": "messages: field required"}}, "spend_cap"),
        (401, {"error": {"message": "bad key"}}, "auth_failure"),
    ],
)
@pytest.mark.parametrize("delay", ["401", "402", "403", "429", "503", "0", "7"])
def test_retry_after_value_never_decides_the_class(endpoint, status, body, code, delay):
    # A delay of 401 seconds is not an HTTP 401, and so on for every status
    # code the classifier looks for.
    result = _fail(endpoint, status, body, Retry_After=delay)

    assert _code(result) == code
    assert retry_after_seconds(result) == float(delay)
    assert f"Retry-After:{delay}" in result.diagnostic_stated
    assert delay not in result.diagnostic_signals.replace(f"HTTP {status}", "")


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            {
                "error": {
                    "message": "You exceeded your current quota, please check your plan "
                    "and billing details.",
                    "type": "insufficient_quota",
                    "code": "insufficient_quota",
                }
            },
            "credits_depleted",
        ),
        ({"error": {"message": "Monthly spend cap reached", "code": "spend_cap"}}, "spend_cap"),
        ({"error": {"message": "Daily quota exceeded for this key"}}, "daily_quota"),
        # A 429 that states no throttle is not shown to be transient.
        ({"error": {"message": "Too Many Requests"}}, "spend_cap"),
        (b"", "spend_cap"),
        (b"<html>slow down</html>", "spend_cap"),
    ],
)
def test_429_cap_or_quota_is_never_retried_even_with_retry_after(endpoint, body, code):
    result = _fail(endpoint, 429, body, Retry_After="5")

    verdict = classify(result)
    assert verdict.code == code
    assert not verdict.retry
    assert verdict.lane_closed


THROTTLED_TEXT = json.dumps(THROTTLED).encode()
THROTTLE = "rate limit exceeded"
VAGUE = {"message": "Too Many Requests"}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        # Anything but one complete JSON object is no evidence of a throttle.
        (THROTTLED_TEXT + b" rate limit exceeded", "spend_cap"),
        (THROTTLED_TEXT + b"}", "spend_cap"),
        (THROTTLED_TEXT + THROTTLED_TEXT, "spend_cap"),
        (THROTTLED_TEXT + b"\n" + THROTTLED_TEXT, "spend_cap"),
        (b"[" + THROTTLED_TEXT + b"]", "spend_cap"),
        (THROTTLED_TEXT[:-1], "spend_cap"),
        (THROTTLED_TEXT[:-2], "spend_cap"),
        (b"rate limit exceeded, retry in a minute", "spend_cap"),
        (b"<html>rate limit exceeded</html>", "spend_cap"),
        (b"data: " + THROTTLED_TEXT, "spend_cap"),
        (b"\xef\xbb\xbf" + THROTTLED_TEXT, "spend_cap"),
        (b'{"error": {"message": "rate limit exceeded \xff"}}', "spend_cap"),
        (b'{"error": {"message": "rate limit exceeded \xed\xa0\x80"}}', "spend_cap"),
        (b'{"error": {"message": "rate limit exceeded \\ud800"}}', "spend_cap"),
        (b'{"error": {"message": "rate limit exceeded", "n": NaN}}', "spend_cap"),
        # A throttle named anywhere but in the error's own fields.
        ({"error": VAGUE, "debug": THROTTLE}, "spend_cap"),
        ({"error": {**VAGUE, "hint": THROTTLE}}, "spend_cap"),
        ({"error": {**VAGUE, "metadata": {"message": THROTTLE}}}, "spend_cap"),
        ({"error": VAGUE, "message": THROTTLE}, "spend_cap"),
        ({"choices": [_choice(THROTTLE)]}, "spend_cap"),
        # A repeated key: which value the endpoint meant is unknown.
        (b'{"error": {"message": "rate limit exceeded", "message": "slow"}}', "spend_cap"),
        (b'{"error": {"type": "rate_limit_error", "type": "rate_limit_error"}}', "spend_cap"),
        (b'{"error": {"message": "rate limit exceeded"}, "error": null}', "spend_cap"),
        # A key that only looks like a duplicate marker is not the key.
        ({"error": VAGUE, "error__dup1": {"message": THROTTLE}}, "spend_cap"),
        ({"error": {**VAGUE, "message__dup1": THROTTLE}}, "spend_cap"),
        # What rules a retry out still counts wherever it is.
        (THROTTLED_TEXT + b" insufficient_quota", "credits_depleted"),
        (THROTTLED_TEXT[:-1] + b' "billing hard limit reached"', "spend_cap"),
        (b'{"error": {"message": "rate limit exceeded \xff invalid api key"}}', "auth_failure"),
        ({**THROTTLED, "detail": {"note": ["billing hard limit reached"]}}, "spend_cap"),
        ({**THROTTLED, "x": {"y": "insufficient_quota"}}, "credits_depleted"),
        ({**THROTTLED, "error__dup1": {"message": "Daily quota exceeded"}}, "daily_quota"),
    ],
)
def test_429_that_is_not_one_clean_throttle_object_is_never_retried(endpoint, body, code):
    result = _fail(endpoint, 429, body, Retry_After="2")

    verdict = classify(result)
    assert verdict.code == code
    assert not verdict.retry


@pytest.mark.parametrize(
    "body",
    [
        THROTTLED,
        b"  \r\n" + THROTTLED_TEXT + b"\n\t ",
        {"error": {"message": "slow down", "code": "rate_limit_exceeded"}},
        {"error": "rate limit exceeded"},
        {"errors": [{"message": "rate limit exceeded"}]},
        {"message": "rate limit exceeded", "code": 429},
        {"error": {"error": {"reason": "rate limit exceeded"}}},
    ],
)
def test_429_throttle_in_a_diagnostic_field_is_retried(endpoint, body):
    assert classify(_fail(endpoint, 429, body)).retry


def _throttle_with(extra: dict | None = None, message: str = THROTTLE) -> dict:
    return {"error": {"message": message, "type": "rate_limit_error"}, **(extra or {})}


DELAY_SHAPES: dict[str, Callable[[int], dict]] = {
    "field": lambda n: _throttle_with({"retry_after": n}),
    "field-float": lambda n: _throttle_with({"retry_after": float(n)}),
    "field-text": lambda n: _throttle_with({"Retry-After": str(n)}),
    "field-text-unit": lambda n: _throttle_with({"retry after": f"{n} seconds"}),
    "field-ms": lambda n: _throttle_with({"retry_after_ms": n}),
    "field-in-error": lambda n: {"error": {**THROTTLED["error"], "retry-after": n}},
    "field-deep": lambda n: _throttle_with({"meta": [{"limits": {"retry_after_seconds": n}}]}),
    "fields-spelled-two-ways": lambda n: _throttle_with({"retry_after": n, "retry-after": n}),
    "prose": lambda n: _throttle_with(message=f"rate limit exceeded, retry after {n} seconds"),
    "prose-header": lambda n: _throttle_with(message=f"rate limit exceeded (Retry-After: {n})"),
    # A delay only once the text it is in has been decoded.
    "json-in-text": lambda n: _throttle_with(
        message=json.dumps({"detail": "rate limit exceeded", "retry_after": n})
    ),
    "json-in-text-text": lambda n: _throttle_with(
        message=json.dumps({"detail": "rate limit exceeded", "retry_after": str(n)})
    ),
    "json-in-json-in-text": lambda n: _throttle_with(
        message=json.dumps({"inner": json.dumps({"retry-after": n, "why": "rate limit"})})
    ),
    "json-in-prose": lambda n: _throttle_with(
        message=f'rate limit exceeded: {{"retry_after": {n}}} (slow down)'
    ),
    "json-in-another-field": lambda n: _throttle_with(
        {"debug": json.dumps([{"retry_after": n}, {"Retry-After": f"{n}"}])}
    ),
    "json-with-escapes": lambda n: _throttle_with(
        {"debug": '{"retry\\u005fafter": ' + str(n) + ', "note": "slow\\u0020down"}'}
    ),
    # A delay that is an object or a list: its items, and its fields that are
    # named for a duration, are the delay.
    "object": lambda n: _throttle_with({"retry_after": {"seconds": n}}),
    "object-deep": lambda n: _throttle_with(
        {"limits": [{"retry-after": {"window": {"value": float(n), "unit": "s"}}}]}
    ),
    "object-text": lambda n: _throttle_with({"Retry-After": {"value": f"{n} seconds"}}),
    "object-in-error": lambda n: {"error": {**THROTTLED["error"], "retry_after": {"ms": n}}},
    "list": lambda n: _throttle_with({"retry_after": [n, {"seconds": n}]}),
    "json-object-in-text": lambda n: _throttle_with(
        message=json.dumps({"detail": "rate limit exceeded", "retry_after": {"seconds": n}})
    ),
    "json-object-in-prose": lambda n: _throttle_with(
        message=f'rate limit exceeded: {{"retry_after": {{"seconds": {n}}}}} (slow down)'
    ),
    "json-object-in-json-in-text": lambda n: _throttle_with(
        message=json.dumps({"inner": json.dumps({"retry-after": {"s": n}, "why": "rate limit"})})
    ),
    "json-text-as-the-field": lambda n: _throttle_with({"retry_after": json.dumps({"seconds": n})}),
    "json-object-in-another-field": lambda n: _throttle_with(
        {"debug": json.dumps([{"retry_after": {"seconds": n}}])}
    ),
}


@pytest.mark.parametrize("shape", sorted(DELAY_SHAPES))
@pytest.mark.parametrize("delay", [401, 402, 403, 429, 503, 30])
def test_delay_named_in_a_body_is_never_read_as_a_status_code(endpoint, shape, delay):
    result = _fail(endpoint, 429, DELAY_SHAPES[shape](delay))

    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("rate_limit", True)
    standing_alone = f"(?<![\\w:.]){delay}(?![\\w:])"
    assert not re.search(standing_alone, result.diagnostic_signals.replace("HTTP 429", ""))
    assert not re.search(standing_alone, result.diagnostic_stated.replace("HTTP 429", ""))


@pytest.mark.parametrize(
    ("body", "code"),
    [
        # The same numbers where they are not a delay are still read.
        (_throttle_with({"status": 401}), "auth_failure"),
        (_throttle_with({"code": 402}), "credits_depleted"),
        (_throttle_with({"upstream": [403]}), "spend_cap"),
        (_throttle_with({"debug": json.dumps({"status": 401})}), "auth_failure"),
        (_throttle_with({"retry_after": 5, "status": 401}), "auth_failure"),
        (_throttle_with({"retry_after": None, "upstream_status": 401}), "auth_failure"),
        (_throttle_with({"retry_after": {"seconds": 5}, "then": 402}), "credits_depleted"),
        (_throttle_with({"retry_after": 5, "retry": 5, "next": 401}), "auth_failure"),
        # A field of a delay object that names a status is one.
        (_throttle_with({"retry_after": {"seconds": 5, "status": 401}}), "auth_failure"),
        (
            _throttle_with({"retry_after": {"seconds": 5, "http": {"code": 402}}}),
            "credits_depleted",
        ),
        (
            _throttle_with(message=json.dumps({"retry_after": {"s": 5, "status_code": 401}})),
            "auth_failure",
        ),
        # Beside a delay object, the same names are fields like any other.
        (_throttle_with({"retry_after": {"seconds": 5}, "seconds": 401}), "auth_failure"),
        (
            _throttle_with({"limits": [{"retry_after": {"seconds": 5}}, {"seconds": 402}]}),
            "credits_depleted",
        ),
        # What a delay field says in words is read like any other text.
        (_throttle_with({"retry_after": "billing hard limit reached"}), "spend_cap"),
        (_throttle_with({"retry_after": "5 (insufficient_quota)"}), "credits_depleted"),
    ],
)
def test_marking_delays_hides_nothing_else(endpoint, body, code):
    verdict = classify(_fail(endpoint, 429, body, Retry_After="3"))
    assert (verdict.code, verdict.retry) == (code, False)


@pytest.mark.parametrize(
    "names",
    [
        ("retry_after", "retry-after"),
        ("Retry-After", "retry after"),
        ("retry_after_ms", "retry-after-ms"),
        ("retry_after", " retry_after "),
        ("retry after 5", "Retry-After:5"),
    ],
)
@pytest.mark.parametrize("swapped", [False, True])
def test_keys_that_differ_only_in_spelling_are_all_read(endpoint, names, swapped):
    # Two keys that say "retry after" are two keys. Made one, the first would
    # be lost, and with it what rules a retry out.
    values = ("billing hard limit reached", 5)
    pairs = zip(names, reversed(values) if swapped else values, strict=True)
    result = _fail(endpoint, 429, _throttle_with(dict(pairs)), Retry_After="3")

    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("spend_cap", False)


# A number that is no delay, right after a delay of the same value. What makes
# a number a delay is where it is, never that it equals the delay before it.
BESIDE_A_DELAY: dict[str, Callable[[int], dict]] = {
    "after-prose-in-a-list": lambda n: _throttle_with({"notes": [f"retry_after: {n}", n]}),
    "after-prose-on-its-own-line": lambda n: _throttle_with({"note": f"retry_after: {n}\n{n}"}),
    "after-header-prose-on-its-own-line": lambda n: _throttle_with(
        {"note": f"Retry-After: {n} seconds\n{n} seconds"}
    ),
    "after-prose-in-the-message": lambda n: _throttle_with(
        message=f"rate limit exceeded\nretry_after: {n}\n{n}"
    ),
    "after-a-field-in-a-list": lambda n: _throttle_with({"limits": [{"retry_after": n}, n]}),
    "after-a-text-field-in-a-list": lambda n: _throttle_with(
        {"limits": [{"Retry-After": str(n)}, str(n)]}
    ),
    "in-the-next-field": lambda n: _throttle_with({"retry_after": n, "upstream": n}),
    "in-the-next-status": lambda n: _throttle_with({"retry_after": n, "status": n}),
    "in-the-error-code": lambda n: {"error": {**THROTTLED["error"], "retry_after": n, "code": n}},
    "after-an-empty-delay": lambda n: _throttle_with({"retry_after": f"{n}", "then": [n]}),
    "in-json-in-text": lambda n: _throttle_with(
        message=json.dumps({"detail": "rate limit exceeded", "x": [f"retry_after: {n}", n]})
    ),
    "in-json-in-prose": lambda n: _throttle_with(
        message=f'rate limit exceeded: ["retry_after: {n}", {n}] (slow down)'
    ),
    "after-json-in-text": lambda n: _throttle_with({"debug": f'{{"retry_after": {n}}}\n{n}'}),
}


@pytest.mark.parametrize("shape", sorted(BESIDE_A_DELAY))
@pytest.mark.parametrize(
    ("number", "code"),
    [(401, "auth_failure"), (402, "credits_depleted"), (403, "spend_cap")],
)
@pytest.mark.parametrize("header", [None, "same", "3"])
def test_number_beside_a_delay_of_the_same_value_is_not_a_delay(
    endpoint, shape, number, code, header
):
    headers = {} if header is None else {"Retry_After": str(number) if header == "same" else "3"}
    result = _fail(endpoint, 429, BESIDE_A_DELAY[shape](number), **headers)

    verdict = classify(result)
    assert (verdict.code, verdict.retry) == (code, False)
    # The delay itself, alone, is still only a delay.
    endpoint.script.requests.clear()
    assert _code(_fail(endpoint, 429, _throttle_with({"retry_after": number}))) == "rate_limit"


def test_delays_are_marked_where_the_structure_says_they_are():
    marked = openai_compat._delays_marked
    assert marked({"retry_after": 401}) == {"retry_after": "Retry-After:401"}
    assert marked({"retry-after-ms": 503.0}) == {"retry-after-ms": "Retry-After:503.0"}
    assert marked({"Retry-After": " 401 seconds"}) == {"Retry-After": "Retry-After:401 seconds"}
    assert marked({"retry_after": {"seconds": 401, "unit": "s", "exact": True, "note": None}}) == {
        "retry_after": {"seconds": "Retry-After:401", "unit": "s", "exact": True, "note": None}
    }
    assert marked({"retry_after": {"seconds": 5, "status": 401, "more": {"code": [402]}}}) == {
        "retry_after": {"seconds": "Retry-After:5", "status": 401, "more": {"code": [402]}}
    }
    assert marked("retry after 30s, Retry-After: 7") == "Retry-After:30s, Retry-After:7"
    assert marked(marked("retry after 30s, Retry-After:7")) == "Retry-After:30s, Retry-After:7"
    # JSON inside text is marked as the structure it is, and written back.
    assert json.loads(marked('{"retry_after": {"seconds": 401}, "status": 401}')) == {
        "retry_after": {"seconds": "Retry-After:401"},
        "status": 401,
    }
    assert marked('slow down {"retry_after": 401} and [401]') == (
        'slow down {"retry_after": "Retry-After:401"} and [401]'
    )
    inner = json.loads(json.loads(marked(json.dumps({"inner": '{"retry-after": 401}'})))["inner"])
    assert inner == {"retry-after": "Retry-After:401"}
    # A repeated key keeps every one of its values.
    assert marked('{"retry_after": 401, "retry_after": "billing"}') == (
        '{"retry_after": "Retry-After:401", "retry_after": "billing"}'
    )
    # A number that is no delay's value stays what it is, wherever it is.
    for untouched in (
        401,
        [401],
        "401",
        "retry_after\n401",
        ["retry_after", 401],
        {"retry_after": None, "status": 401},
        {"retry_after": "soon", "then": 401},
        {"retry after 401": True},
        {"status": 401, "retry": 401, "after": 401},
        "{broken json 401",
    ):
        assert marked(untouched) == untouched, untouched
    assert marked(["retry_after: 401", 401]) == ["Retry-After:401", 401]
    assert marked("retry_after: 401\n401") == "Retry-After:401\n401"
    assert marked("retry_after: 401\nretry_after\n401") == "Retry-After:401\nretry_after\n401"


UPSTREAM = [(401, "auth_failure"), (402, "credits_depleted")]


def _upstream(status: int) -> str:
    return f"{status} (upstream HTTP status)"


# What a delay holds beside its duration, each stating an upstream status.
BESIDE_A_DURATION: dict[str, Callable[[int], object]] = {
    "reason": lambda n: {"seconds": 5, "reason": _upstream(n)},
    "reason-first": lambda n: {"reason": _upstream(n), "seconds": 5},
    "reason-deep": lambda n: {"seconds": 5, "why": {"detail": [_upstream(n)]}},
    "reason-under-a-duration": lambda n: {"window": {"value": 5, "reason": _upstream(n)}},
    "number-under-another-name": lambda n: {"seconds": 5, "upstream": n},
    "number-in-a-list-item": lambda n: [5, {"or": n}],
    "words-under-a-duration-name": lambda n: {"seconds": _upstream(n)},
    "words-as-the-delay": _upstream,
    "words-after-a-duration": lambda n: f"5 seconds ({_upstream(n)})",
    "words-after-a-separator": lambda n: f"5 seconds; {_upstream(n)}",
    "number-on-the-next-line": lambda n: f"5\n{n}",
    "number-before-a-comma": lambda n: f"{n}, the HTTP status returned by upstream",
    "number-before-a-semicolon": lambda n: f"{n}; the HTTP status returned by upstream",
    "number-before-a-comma-under-a-duration-name": lambda n: {
        "seconds": 5,
        "value": f"{n}, the HTTP status returned by upstream",
    },
    "number-before-a-semicolon-under-a-duration-name": lambda n: {
        "seconds": 5,
        "value": f"{n}; the HTTP status returned by upstream",
    },
    "status-after-a-sentence": lambda n: f"5 seconds. Upstream returned {n}",
    "status-after-a-unit-and-words": lambda n: f"5 seconds until upstream returned {n}",
    "json-reason-after-a-duration": lambda n: (
        "5 seconds; details: " + json.dumps({"reason": _upstream(n)})
    ),
    "json-status-after-a-duration": lambda n: "5s, " + json.dumps({"status": n}),
    "json-duration-name-after-a-duration": lambda n: "5; " + json.dumps({"seconds": n}),
    "json-list-after-a-duration": lambda n: f"5 seconds; see [{n}]",
    "json-reason-in-a-delay-in-json": lambda n: (
        "5 seconds; " + json.dumps({"retry_after": {"seconds": 5, "reason": _upstream(n)}})
    ),
    "json-among-words": lambda n: "wait " + json.dumps({"seconds": n}),
    "json-text-with-a-reason": lambda n: json.dumps({"seconds": 5, "reason": _upstream(n)}),
}


@pytest.mark.parametrize("shape", sorted(BESIDE_A_DURATION))
@pytest.mark.parametrize(("status", "code"), UPSTREAM)
@pytest.mark.parametrize("header", [None, "5"])
def test_what_a_delay_holds_beside_its_duration_is_still_read(
    endpoint, shape, status, code, header
):
    # A throttle with a delay of five seconds, and an upstream 401 or 402
    # stated inside the delay field: the status is evidence, not a duration.
    headers = {} if header is None else {"Retry_After": header}
    body = _throttle_with({"retry_after": BESIDE_A_DURATION[shape](status)})

    verdict = classify(_fail(endpoint, 429, body, **headers))

    assert (verdict.code, verdict.retry) == (code, False)


# A delay text that starts with its duration and goes on with JSON that names
# a delay of its own.
DELAY_AFTER_A_DURATION: dict[str, Callable[[int], str]] = {
    "object": lambda n: "5 seconds; details: " + json.dumps({"retry_after": {"seconds": n}}),
    "number": lambda n: "5 seconds; details: " + json.dumps({"retry_after": n}),
    "text": lambda n: "5s, " + json.dumps({"Retry-After": f"{n} seconds"}),
    "in-a-list": lambda n: "5; " + json.dumps([{"retry_after_ms": n}, "slow down"]),
    "json-in-json": lambda n: (
        "5 seconds; " + json.dumps({"inner": json.dumps({"retry-after": {"ms": n}})})
    ),
    "prose": lambda n: f"5 seconds; then retry after {n} seconds",
}


@pytest.mark.parametrize("shape", sorted(DELAY_AFTER_A_DURATION))
@pytest.mark.parametrize("delay", [401, 402, 403, 429, 503, 30])
def test_delay_in_json_after_a_leading_duration_is_still_a_delay(endpoint, shape, delay):
    body = _throttle_with({"retry_after": DELAY_AFTER_A_DURATION[shape](delay)})

    result = _fail(endpoint, 429, body)

    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("rate_limit", True)
    standing_alone = f"(?<![\\w:.]){delay}(?![\\w:])"
    assert not re.search(standing_alone, result.diagnostic_signals.replace("HTTP 429", ""))


# A delay text that is a duration with its unit and then ordinary words.
WORDS_AFTER_A_DURATION = [
    "{n} seconds. Please wait.",
    "{n} seconds (estimated)",
    "{n} seconds until reset",
    "{n} seconds, please wait",
    "{n}s; slow down",
    "{n} secs.",
    "{n}ms (estimated)",
    "{n} minutes until reset",
    "{n} hrs. Please wait.",
]


@pytest.mark.parametrize("words", WORDS_AFTER_A_DURATION)
@pytest.mark.parametrize("delay", [401, 402, 403, 429, 503, 30])
@pytest.mark.parametrize("nested", [False, True])
def test_duration_with_a_unit_is_a_delay_whatever_follows_it(endpoint, words, delay, nested):
    text = words.format(n=delay)
    body = _throttle_with({"retry_after": {"seconds": 5, "value": text} if nested else text})

    verdict = classify(_fail(endpoint, 429, body))

    assert (verdict.code, verdict.retry) == ("rate_limit", True)


def test_only_a_duration_is_marked_inside_a_delay_field():
    marked = openai_compat._delays_marked
    reason = "401 (upstream HTTP status)"
    assert marked({"retry_after": {"seconds": 5, "reason": reason}}) == {
        "retry_after": {"seconds": "Retry-After:5", "reason": reason}
    }
    assert marked({"retry_after": {"seconds": 5, "upstream": 401, "or": [402]}}) == {
        "retry_after": {"seconds": "Retry-After:5", "upstream": 401, "or": [402]}
    }
    assert marked({"retry_after": {"delay_ms": 401, "window": {"value": "402s"}}}) == {
        "retry_after": {"delay_ms": "Retry-After:401", "window": {"value": "Retry-After:402s"}}
    }
    for text in ("5", "5s", "5 seconds", "500ms", "1.5 secs", " 401 ", "2 minutes"):
        assert marked({"retry_after": text}) == {"retry_after": f"Retry-After:{text.lstrip()}"}
    for untouched in (
        {"retry_after": reason},
        {"retry_after": {"seconds": reason}},
        {"retry_after": "401 402"},
        {"retry_after": "401\n402"},
        {"retry_after": "about 401 seconds"},
        {"retry_after": "5.5.401"},
        {"retry_after": "-401"},
        {"retry_after": "401status"},
        {"retry_after": "401s_total"},
        {"retry_after": "401 seconds2"},
        {"retry_after": "401, the HTTP status returned by upstream"},
        {"retry_after": "401; the HTTP status returned by upstream"},
        {"retry_after": "401."},
        {"retry_after": {"seconds": "402, the HTTP status returned by upstream"}},
        {"retry_after": 'wait {"seconds": 401}'},
        {"retry_after": [reason, {"reason": 401}]},
    ):
        assert marked(untouched) == untouched, untouched
    # Past the duration a text starts with, it is read as any text is.
    assert marked({"retry_after": "5 seconds; " + reason}) == {
        "retry_after": "Retry-After:5 seconds; " + reason
    }
    said = marked(
        {"retry_after": '5 seconds; details: {"retry_after": {"seconds": 401}, "status": 402}'}
    )
    lead, _, rest = said["retry_after"].partition("; details: ")
    assert lead == "Retry-After:5 seconds"
    assert json.loads(rest) == {"retry_after": {"seconds": "Retry-After:401"}, "status": 402}
    assert marked({"retry_after": '5s, {"reason": "401 (upstream HTTP status)"}'}) == {
        "retry_after": 'Retry-After:5s, {"reason": "401 (upstream HTTP status)"}'
    }
    for said, rest in (
        ("401 seconds", ". Please wait."),
        ("402 seconds", " (estimated)"),
        ("401 seconds", " until reset"),
        ("5 seconds", ". Upstream returned 401"),
        ("2 min", ", then 402"),
    ):
        assert marked({"retry_after": said + rest}) == {"retry_after": f"Retry-After:{said}{rest}"}
    # A number with no unit and words after it is no duration; the JSON after
    # it is still read as JSON anywhere is.
    assert marked({"retry_after": '5; {"seconds": 401} [402]'}) == {
        "retry_after": '5; {"seconds": 401} [402]'
    }
    assert json.loads(marked({"retry_after": '5; {"retry_after": 401}'})["retry_after"][3:]) == {
        "retry_after": "Retry-After:401"
    }


@pytest.mark.parametrize("prefix", [10_000, 500_000, 2_000_000])
@pytest.mark.parametrize("opener", ["{", "[", '{"a": ', '{"retry_after": 401,'])
@pytest.mark.parametrize("tail", [0, 300_000])
def test_malformed_documents_after_a_long_prefix_cost_no_more_than_a_short_one(
    prefix, opener, tail
):
    # A parse that fails must not cost as much as the text before it is long:
    # a thousand of them after two million characters would be seconds of work.
    flood = "x" * prefix + (opener + " ") * 1000 + "y" * tail
    for value, where in (
        (flood, lambda found: found),
        ({"retry_after": 401, "note": flood}, lambda found: found["note"]),
        ({"retry_after": "5 seconds; " + flood}, lambda found: found["retry_after"]),
        (flood + '{"retry_after": 401}', lambda found: found),
    ):
        delays = openai_compat._Delays()
        began = time.perf_counter()
        try:
            delays.value(value)
        except openai_compat._Unmarked:
            pass
        elapsed = time.perf_counter() - began
        assert elapsed < 0.2, elapsed
        assert delays.parses <= openai_compat._MAX_DELAY_PARSES + 1
        assert delays.scanned <= openai_compat._MAX_DELAY_SCAN + openai_compat._MAX_DELAY_WINDOW + 1
        # Too much to read, so nothing is marked: every number in it is read
        # as what rules a retry out.
        began = time.perf_counter()
        found = openai_compat._delays_marked(value)
        assert time.perf_counter() - began < 0.2
        assert found == value
        assert "Retry-After:" not in where(found)


@pytest.mark.parametrize(
    "payload",
    [
        "[" * 1200,
        '{"a": ' * 1200,
        "[" * 1200 + "]" * 1200,
        '{"retry_after": 401, "note": "' + "[" * 1200 + '"}',
    ],
)
def test_deeply_nested_json_in_delay_scan_fails_closed_without_recursion_error(payload):
    assert openai_compat._delays_marked(payload) == payload
    assert "Retry-After:" not in openai_compat._delays_marked(payload)


def test_parse_for_delays_never_reads_what_is_before_or_far_past_its_start(monkeypatch):
    seen: list[int] = []

    class Watched:
        def raw_decode(self, text: str, *start: int):
            seen.append(len(text))
            assert not start or start == (0,)
            return openai_compat.json.JSONDecoder().raw_decode(text)

    monkeypatch.setattr(openai_compat, "_PAIRS_DECODER", Watched())
    openai_compat._delays_marked("x" * 500_000 + " {" * 20 + "z" * 500_000)
    assert seen and max(seen) <= openai_compat._MAX_DELAY_WINDOW
    # A document longer than one parse is given is not read for delays.
    long = json.dumps({"pad": "p" * openai_compat._MAX_DELAY_WINDOW, "retry_after": 401})
    assert openai_compat._delays_marked(long) == long
    assert openai_compat._delays_marked(f"see {long}") == f"see {long}"


def test_a_flood_of_malformed_documents_in_a_throttle_is_never_retried(endpoint):
    flood = "x" * 500_000 + "{ " * 1000
    body = _throttle_with({"retry_after": 401, "note": flood})

    began = time.perf_counter()
    marked = openai_compat._delays_marked(body)
    assert time.perf_counter() - began < 0.2
    assert marked == body

    verdict = classify(_fail(endpoint, 429, body, Retry_After="5"))
    assert (verdict.code, verdict.retry) == ("auth_failure", False)


def test_text_too_large_to_read_for_delays_is_left_unmarked(monkeypatch):
    # Unmarked, every number is read as what rules a retry out.
    monkeypatch.setattr(openai_compat, "_MAX_NODES", 50)
    flood = {"retry_after": 401, "more": list(range(100))}
    assert openai_compat._delays_marked(flood) == flood
    deep: object = {"retry_after": 401}
    for _ in range(200):
        deep = [deep]
    monkeypatch.setattr(openai_compat, "_MAX_NODES", 100_000)
    assert openai_compat._delays_marked(deep) == deep
    # Text that opens many documents and closes none is not parsed over and over.
    opened = "[" * 200_000 + '{"retry_after": 401}'
    began = time.monotonic()
    assert openai_compat._delays_marked(opened) == opened
    assert openai_compat._delays_marked({"note": opened, "retry_after": 401}) == {
        "note": opened,
        "retry_after": 401,
    }
    assert time.monotonic() - began < 20


def test_503_keeps_its_retry_after(endpoint):
    result = _fail(endpoint, 503, {"error": {"message": "overloaded"}}, Retry_After="12")
    assert _code(result) == "capacity"
    assert retry_after_seconds(result) == 12.0


def test_conflicting_retry_after_headers_name_no_delay(raw_endpoint):
    reply = _http("429 Too Many Requests", THROTTLED_TEXT, "Retry-After: 3", "Retry-After: 900")
    result = _executor(raw_endpoint(reply)).dispatch(_keyed_task())
    assert _code(result) == "rate_limit"
    assert retry_after_seconds(result) is None


def test_connection_refused_is_capacity_and_does_not_raise():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    executor = OpenAICompatExecutor(
        f"http://127.0.0.1:{port}/v1", api_key_env=KEY_ENV, timeout_seconds=5
    )
    result = executor.dispatch(_keyed_task())

    assert not result.success
    verdict = classify(result)
    assert (verdict.code, verdict.eligible, verdict.lane_closed) == ("capacity", True, False)
    assert result.subprocess_result is None
    assert FAKE_KEY not in _everything(result)
    assert str(port) not in result.error


def test_timeout_is_classified_as_timeout(endpoint):
    endpoint.script.hang = True
    result = _executor(endpoint, timeout_seconds=0.3).dispatch(_keyed_task())

    assert not result.success
    assert len(endpoint.script.requests) == 1
    assert result.error == "timeout after 1s"
    verdict = classify(result)
    assert (verdict.code, verdict.eligible) == ("timeout", True)
    assert result.subprocess_result.timed_out
    assert result.subprocess_result.worktree_changed is False
    assert FAKE_KEY not in _everything(result)


# ── one deadline, and a body that arrives as framed ────────────────────────


def _trickle(prefix: bytes):
    """Send ``prefix``, then one byte every 20 ms for as long as it is taken."""

    def respond(conn: socket.socket, stop: threading.Event) -> None:
        conn.sendall(prefix)
        until = time.monotonic() + 8
        while time.monotonic() < until and not stop.is_set():
            conn.sendall(b" ")
            time.sleep(0.02)

    return respond


@pytest.mark.parametrize(
    "prefix",
    [
        b"HTTP/1.1 200 OK\r\nX-Slow: ",  # headers that never end
        b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n",  # a body that never ends
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n186a0\r\n",
        b"HTTP/1.1 200 OK\r\n\r\n",  # a body that ends with the connection
    ],
)
def test_endpoint_that_trickles_bytes_cannot_outlast_the_deadline(raw_endpoint, prefix):
    raw = raw_endpoint(_trickle(prefix))
    began = time.monotonic()
    result = _executor(raw, timeout_seconds=0.4).dispatch(_keyed_task())
    elapsed = time.monotonic() - began

    assert raw.requests == 1
    assert elapsed < 3  # each byte arrived well inside any per-read timeout
    assert not result.success
    assert result.error == "timeout after 1s"
    assert _code(result) == "timeout"
    _assert_keyless(result)


def test_lookup_that_never_returns_is_given_up_on_at_the_deadline(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: release.wait(8) and [])
    executor = OpenAICompatExecutor(
        "http://localhost:8080/v1", api_key_env=KEY_ENV, timeout_seconds=0.3
    )
    began = time.monotonic()
    result = executor.dispatch(_keyed_task())
    elapsed = time.monotonic() - began
    release.set()

    assert elapsed < 3
    assert _code(result) == "timeout"


class _Clock:
    """The executor's clock, moved only by the test."""

    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr(openai_compat, "_now", lambda: self.now)


class _TimedSocket:
    """A socket that connects, sends and receives nothing: every step takes
    ``cost`` seconds of the clock, and records the timeout it was given."""

    def __init__(self, clock: _Clock, cost: float, incoming: bytes = b"") -> None:
        self.clock, self.cost = clock, cost
        self.timeout: float | None = None
        self.steps: list[tuple[str, float | None]] = []
        self.incoming = io.BytesIO(incoming)

    def _step(self, name: str) -> None:
        self.steps.append((name, self.timeout))
        self.clock.now += self.cost

    def settimeout(self, timeout: float | None) -> None:
        self.timeout = timeout

    def setsockopt(self, *_args: object) -> None:
        return

    def connect(self, _address: object) -> None:
        self._step("connect")
        raise ConnectionRefusedError

    def send(self, data: bytes) -> int:
        self._step("send")
        return len(data)

    def makefile(self, *_args: object, **_kwargs: object) -> io.RawIOBase:
        sock = self

        class Reader(io.RawIOBase):
            def readable(self) -> bool:
                return True

            def readinto(self, buffer) -> int:
                sock._step("read")
                return sock.incoming.readinto(buffer)

        return Reader()

    def close(self) -> None:
        return


def test_remaining_time_is_what_is_left_and_never_nothing(monkeypatch):
    clock = _Clock(monkeypatch)
    assert openai_compat._remaining(clock.now + 5) == 5
    clock.now += 4.75
    assert openai_compat._remaining(1005.0) == 0.25
    for late in (0.25, 0.5, 100):
        clock.now = 1004.75 + late
        with pytest.raises(TimeoutError):
            openai_compat._remaining(1005.0)


def test_each_connection_attempt_gets_only_the_time_that_is_left(monkeypatch):
    clock = _Clock(monkeypatch)
    made: list[_TimedSocket] = []

    def make(*_args: object) -> _TimedSocket:
        made.append(_TimedSocket(clock, cost=2))
        return made[-1]

    target = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 9))
    monkeypatch.setattr(openai_compat, "_addresses", lambda *_a: [target] * 5)
    monkeypatch.setattr(openai_compat.socket, "socket", make)

    with pytest.raises(TimeoutError):
        openai_compat._connect(("localhost", 9), clock.now + 5, loopback_only=True)

    # Three attempts fit into five seconds; the fourth is never made.
    assert [sock.steps for sock in made[:3]] == [
        [("connect", 5.0)],
        [("connect", 3.0)],
        [("connect", 1.0)],
    ]
    assert [sock.steps for sock in made[3:]] == [[]]


def test_each_write_gets_only_the_time_that_is_left(monkeypatch):
    clock = _Clock(monkeypatch)
    conn = openai_compat._HttpConnection("127.0.0.1", 9, deadline=clock.now + 5, loopback_only=True)
    conn.sock = _TimedSocket(clock, cost=2)
    piece = openai_compat._WRITE_CHUNK

    conn.send(bytes(3 * piece))
    assert conn.sock.steps == [("send", 5.0), ("send", 3.0), ("send", 1.0)]
    with pytest.raises(TimeoutError):
        conn.send(b"one more byte")
    assert len(conn.sock.steps) == 3


def test_tls_handshake_gets_only_the_time_that_is_left(monkeypatch):
    clock = _Clock(monkeypatch)
    handshakes: list[float | None] = []

    class Context:
        verify_mode = ssl.CERT_REQUIRED
        check_hostname = True

        def wrap_socket(self, sock: _TimedSocket, server_hostname: str) -> _TimedSocket:
            assert server_hostname == "llm.example.test"
            handshakes.append(sock.timeout)
            return sock

    def connect(_address: object, _deadline: float, _loopback_only: bool) -> _TimedSocket:
        clock.now += slow
        return _TimedSocket(clock, cost=0)

    monkeypatch.setattr(openai_compat, "_connect", connect)

    def handshake() -> None:
        openai_compat._HttpsConnection(
            "llm.example.test", 443, context=Context(), deadline=clock.now + 5, loopback_only=False
        ).connect()

    slow = 3.5
    handshake()
    assert handshakes == [1.5]
    slow = 5
    with pytest.raises(TimeoutError):
        handshake()  # connecting took it all: no handshake is started
    assert handshakes == [1.5]


@pytest.mark.parametrize("cost", [1, 3, 5, 6])
def test_proxy_tunnel_is_set_up_under_the_same_deadline(monkeypatch, cost):
    clock = _Clock(monkeypatch)
    answer = b"HTTP/1.1 200 Connection established\r\n\r\n"
    sock = _TimedSocket(clock, cost=cost, incoming=answer)
    monkeypatch.setattr(openai_compat, "_connect", lambda *_args: sock)
    conn = openai_compat._HttpConnection(
        "127.0.0.1", 9, deadline=clock.now + 5, loopback_only=False
    )
    conn.set_tunnel("llm.example.test", 443)

    if cost < 5:
        # ``CONNECT`` is sent with all of the time, and the proxy's answer is
        # read with what sending left.
        conn.connect()
        assert sock.steps[:2] == [("send", 5.0), ("read", 5.0 - cost)]
    else:
        # Sending took it all: the answer is not waited for.
        with pytest.raises(TimeoutError):
            conn.connect()
        assert sock.steps == [("send", 5.0)]


def test_status_survives_a_body_that_never_arrives(raw_endpoint):
    prefix = b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 100000\r\n\r\n"
    raw = raw_endpoint(_trickle(prefix))
    began = time.monotonic()
    result = _executor(raw, timeout_seconds=0.4).dispatch(_keyed_task())

    assert time.monotonic() - began < 3
    assert _code(result) == "auth_failure"


OK_TEXT = json.dumps(OK_BODY).encode()


def _chunked(*chunks: bytes, end: bytes = b"0\r\n\r\n") -> bytes:
    framed = b"".join(b"%x\r\n%s\r\n" % (len(chunk), chunk) for chunk in chunks)
    return _http("200 OK", framed + end, "Transfer-Encoding: chunked")


@pytest.mark.parametrize(
    "reply",
    [
        _http("200 OK", OK_TEXT),
        _chunked(OK_TEXT),
        _chunked(OK_TEXT[:10], OK_TEXT[10:40], OK_TEXT[40:]),
        b"HTTP/1.0 200 OK\r\n\r\n" + OK_TEXT,  # ends with the connection
    ],
)
def test_body_that_arrives_as_framed_is_accepted(raw_endpoint, reply):
    result = _executor(raw_endpoint(reply)).dispatch(_keyed_task())
    assert result.success
    assert result.summary == "Audit: PASS."


@pytest.mark.parametrize(
    "reply",
    [
        # The whole of a valid reply, in a body declared longer than it is.
        _http("200 OK", OK_TEXT, length=len(OK_TEXT) + 1),
        _http("200 OK", OK_TEXT + b" ", length=len(OK_TEXT) + 500),
        _http("200 OK", OK_TEXT, f"Content-Length: {len(OK_TEXT)}", "Content-Length: 9999"),
        _http("200 OK", OK_TEXT, "Content-Length: many"),
        _http("200 OK", OK_TEXT, "Content-Length: -1"),
        _chunked(OK_TEXT, end=b""),  # no terminating chunk
        _chunked(OK_TEXT, end=b"5\r\nab"),  # ends inside a chunk
        _http("200 OK", b"%x\r\n%s" % (len(OK_TEXT) + 4, OK_TEXT), "Transfer-Encoding: chunked"),
    ],
)
def test_body_that_ends_early_is_never_a_completion(raw_endpoint, reply):
    result = _executor(raw_endpoint(reply)).dispatch(_keyed_task())

    assert not result.success
    assert result.summary == ""
    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("capacity", False)


@pytest.mark.parametrize(
    ("status", "code"),
    [("429 Too Many Requests", "spend_cap"), ("401 Unauthorized", "auth_failure")],
)
def test_error_body_that_ends_early_keeps_its_status_and_is_never_retried(
    raw_endpoint, status, code
):
    short = _http(status, THROTTLED_TEXT, "Retry-After: 1", length=len(THROTTLED_TEXT) + 1)
    unterminated = _http(
        status,
        b"%x\r\n%s\r\n" % (len(THROTTLED_TEXT), THROTTLED_TEXT),
        "Retry-After: 1",
        "Transfer-Encoding: chunked",
    )
    for reply in (short, unterminated):
        result = _executor(raw_endpoint(reply)).dispatch(_keyed_task())

        verdict = classify(result)
        assert (verdict.code, verdict.retry) == (code, False)

    complete = _http(status, THROTTLED_TEXT, "Retry-After: 1")
    result = _executor(raw_endpoint(complete)).dispatch(_keyed_task())
    assert classify(result).retry == (code == "spend_cap")


def _framed(status: str, body: bytes, framing: bytes, *headers: str) -> bytes:
    """``body`` in one chunk, with ``@`` in ``framing`` standing for it:
    ``SIZE\\r\\n@\\r\\n0\\r\\n\\r\\n`` is a well-formed chunked body."""
    framed = framing.replace(b"SIZE", b"%x" % len(body)).replace(b"@", body)
    return _http(status, framed, "Transfer-Encoding: chunked", *headers)


GOOD_FRAMING = [
    b"SIZE\r\n@\r\n0\r\n\r\n",
    b"000SIZE\r\n@\r\n000\r\n\r\n",
    # Trailer fields, which are not read.
    b"SIZE\r\n@\r\n0\r\nX-Checksum: abc123\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\nX-One:\r\nX-Two: \t two words \r\n\r\n",
]
BAD_FRAMING = [
    # A chunk extension, well-formed or not, on any chunk.
    b"SIZE;\r\n@\r\n0\r\n\r\n",
    b"SIZE;ext\r\n@\r\n0\r\n\r\n",
    b"SIZE;ext=1\r\n@\r\n0\r\n\r\n",
    b'SIZE;ext="quoted"\r\n@\r\n0\r\n\r\n',
    b'SIZE;ext="never closed\r\n@\r\n0\r\n\r\n',
    b"SIZE;=\r\n@\r\n0\r\n\r\n",
    b"SIZE; a b ; ;; =\r\n@\r\n0\r\n\r\n",
    b"SIZE ;ext\r\n@\r\n0\r\n\r\n",
    b"SIZE\r\n@\r\n0;ext=1\r\n\r\n",
    b"SIZE\r\n@\r\n0;\r\n\r\n",
    # A size that is not one.
    b" SIZE\r\n@\r\n0\r\n\r\n",
    b"SIZE \r\n@\r\n0\r\n\r\n",
    b"0xSIZE\r\n@\r\n0\r\n\r\n",
    b"+SIZE\r\n@\r\n0\r\n\r\n",
    b"zz\r\n@\r\n0\r\n\r\n",
    b"\r\n@\r\n0\r\n\r\n",
    # A line that does not end in CRLF.
    b"SIZE\n@\r\n0\r\n\r\n",
    b"SIZE\r\n@\n0\r\n\r\n",
    b"SIZE\r\n@0\r\n\r\n",
    b"SIZE\r\n@XX0\r\n\r\n",
    b"SIZE\r\n@\r\n0\n\n",
    # No last chunk, or no end to it.
    b"SIZE\r\n@\r\n",
    b"SIZE\r\n@\r\n0\r\n",
    b"SIZE\r\n@\r\n0",
    # A trailer that is no field.
    b"SIZE\r\n@\r\n0\r\nno colon here\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\n: no name\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\nBad Name: x\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\nX-Name : x\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\nX-Folded: a\r\n b\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\nX-Bare: a\n\r\n",
    b"SIZE\r\n@\r\n0\r\nX-Control: a\x00b\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\nX-Bytes: \xff\r\n\r\n",
    b"SIZE\r\n@\r\n0\r\nX-Unfinished: a\r\n",
    b"SIZE\r\n@\r\n0\r\n" + b"X-Many: 1\r\n" * 200 + b"\r\n",
    b"SIZE\r\n@\r\n0\r\nX-Long: " + b"a" * 5000 + b"\r\n\r\n",
]
BAD_HEADERS = [
    ("Transfer-Encoding: chunked", "Content-Length: 5"),
    ("Transfer-Encoding: gzip, chunked",),
    ("Transfer-Encoding: identity",),
    ("Transfer-Encoding: chunked", "Transfer-Encoding: chunked"),
    ("Transfer-Encoding: chunked, chunked",),
]


@pytest.mark.parametrize("framing", GOOD_FRAMING)
def test_well_framed_chunked_body_is_read(raw_endpoint, framing):
    result = _executor(raw_endpoint(_framed("200 OK", OK_TEXT, framing))).dispatch(_keyed_task())
    assert result.success
    assert result.summary == "Audit: PASS."

    throttled = _framed("429 Too Many Requests", THROTTLED_TEXT, framing, "Retry-After: 1")
    assert classify(_executor(raw_endpoint(throttled)).dispatch(_keyed_task())).retry


@pytest.mark.parametrize("framing", BAD_FRAMING)
def test_chunk_extension_or_malformed_framing_is_never_read(raw_endpoint, framing):
    # The whole of a valid reply is in every one of these.
    result = _executor(raw_endpoint(_framed("200 OK", OK_TEXT, framing))).dispatch(_keyed_task())
    assert not result.success
    assert result.summary == "" and "PASS" not in _everything(result)
    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("capacity", False)

    # ... and the whole of a throttle, which must not be retried on this.
    throttled = _framed("429 Too Many Requests", THROTTLED_TEXT, framing, "Retry-After: 1")
    verdict = classify(_executor(raw_endpoint(throttled)).dispatch(_keyed_task()))
    assert (verdict.code, verdict.retry) == ("spend_cap", False)


@pytest.mark.parametrize("headers", BAD_HEADERS)
def test_transfer_encoding_that_is_not_exactly_chunked_is_never_read(raw_endpoint, headers):
    framed = b"%x\r\n%s\r\n0\r\n\r\n"
    reply = _http("200 OK", framed % (len(OK_TEXT), OK_TEXT), *headers)
    assert not _executor(raw_endpoint(reply)).dispatch(_keyed_task()).success

    throttle = framed % (len(THROTTLED_TEXT), THROTTLED_TEXT)
    reply = _http("429 Too Many Requests", throttle, "Retry-After: 1", *headers)
    verdict = classify(_executor(raw_endpoint(reply)).dispatch(_keyed_task()))
    assert (verdict.code, verdict.retry) == ("spend_cap", False)


def test_connection_closed_without_a_response_is_capacity(raw_endpoint):
    result = _executor(raw_endpoint(b"")).dispatch(_keyed_task())
    assert (_code(result), classify(result).retry) == ("capacity", False)


# ── malformed and unusable bodies ──────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        b"<html>not json</html>",
        b'{"choices": [',
        b"",
        b"[1, 2, 3]",
        b'"just a string"',
        b"null",
        OK_TEXT + b" trailing",
        OK_TEXT + OK_TEXT,
        b"\xef\xbb\xbf" + OK_TEXT,
        OK_TEXT[:-1] + b', "n": NaN}',
        OK_TEXT[:-1] + b', "n": -Infinity}',
        OK_TEXT[:-1] + b', "n": 01}',
        OK_TEXT[:-1] + b",}",
        OK_TEXT[:-1] + b', "deep": ' + b"[" * 70 + b"]" * 70 + b"}",
        OK_TEXT[:-1] + b', "deep": ' + b"[" * 100_000 + b"]" * 100_000 + b"}",
        OK_TEXT[:-1] + b', "many": [' + b"0," * 100_000 + b"0]}",
    ],
)
def test_malformed_json_fails_closed(endpoint, body):
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task())

    assert not result.success
    assert result.opaque
    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("spend_cap", False)
    assert result.error.startswith("unrecognized failed: class=spend_cap ")
    # The body is read for classification only; nothing that is shown has it.
    assert "not json" not in repr(result)
    assert "PASS" not in repr(result)


@pytest.mark.parametrize(
    "content",
    [
        b"Audit: PASS \xff",  # not UTF-8 at all
        b"Audit: PASS \xc3",  # a sequence cut short
        b"Audit: PASS \xc0\xaf",  # overlong
        b"Audit: PASS \xed\xa0\x80",  # a surrogate, encoded
        b"Audit: PASS \\ud800",  # an unpaired high surrogate, escaped
        b"Audit: PASS \\udc00",  # an unpaired low surrogate
        b"Audit: PASS \\ude00\\ud83d",  # a pair the wrong way round
    ],
)
def test_text_that_is_not_valid_unicode_is_never_a_completion(endpoint, content):
    # Nothing is replaced or guessed.
    # The reply is complete in every other way (see the test below, which
    # sends the same document with text that is valid).
    body = b'{"choices": %s}' % _choices_text(ROLE + ', "content": "@"').encode()
    endpoint.script.answer(200, body.replace(b"@", content))
    result = _executor(endpoint).dispatch(_keyed_task())

    assert not result.success
    assert result.opaque
    assert result.summary == "" and result.raw_response == ""
    assert "PASS" not in repr(result)
    assert not classify(result).retry

    key = b'{"choices": %s, "@": 1}' % GOOD_CHOICES.encode()
    endpoint.script.answer(200, key.replace(b"@", content))
    assert not _executor(endpoint).dispatch(_keyed_task()).success
    endpoint.script.answer(200, key)
    assert _executor(endpoint).dispatch(_keyed_task()).success


def test_valid_unicode_is_kept_as_it_is(endpoint):
    content = b"caf\xc3\xa9 \\ud83d\\ude00 \xf0\x9f\x98\x80"
    body = b'{"choices": %s}' % _choices_text(ROLE + ', "content": "@"').encode()
    endpoint.script.answer(200, body.replace(b"@", content))
    result = _executor(endpoint).dispatch(_keyed_task())
    assert result.success
    assert result.summary == "café 😀 😀"


def test_oversized_response_is_cut_off_and_fails_closed(endpoint):
    huge = dict(OK_BODY, padding="x" * 50_000)
    endpoint.script.answer(200, huge)
    result = _executor(endpoint, max_response_bytes=4096).dispatch(_keyed_task())

    assert not result.success
    assert result.error == "response exceeded the 4096-byte limit"
    assert result.summary == ""
    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("spend_cap", False)


def test_response_at_the_limit_is_accepted(endpoint):
    size = len(json.dumps(OK_BODY).encode())
    assert _executor(endpoint, max_response_bytes=size).dispatch(_keyed_task()).success
    assert not _executor(endpoint, max_response_bytes=size - 1).dispatch(_keyed_task()).success


def test_oversized_error_body_keeps_the_status_class_out_of_retries(endpoint):
    body = {"error": {"message": "rate limit exceeded " + "x" * 50_000}}
    endpoint.script.answer(429, body, Retry_After="3")
    result = _executor(endpoint, max_response_bytes=1024).dispatch(_keyed_task())

    assert not result.success
    assert not classify(result).retry


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"message": "model_not_found", "code": 404}},
        {"object": "error", "message": "The model does not exist", "code": 404},
        {"choices": [{**_choice("x"), "error": {"message": "model_not_found"}}]},
        dict(OK_BODY, error={"message": "invalid model"}),
    ],
)
def test_error_object_in_a_200_body_is_a_failure(endpoint, body):
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task())
    assert not result.success
    assert _code(result) == "model_rejected"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"choices": []},
        # Finished assistant choices, with no text in them.
        {"choices": [_choice("")]},
        {"choices": [_choice("  \n")]},
        {"choices": [_choice(None)]},
        {"choices": [_choice([{"type": "text", "text": "x"}])]},
        {"choices": "nope"},
        {"choices": ["nope"]},
        {"choices": [{"message": "nope", "finish_reason": "stop"}]},
        {"choices": [{"text": "a legacy completion", "finish_reason": "stop"}]},
        # Finished assistant choices that do not agree.
        {"choices": [_choice("a"), _choice("b")]},
        {"choices": [_choice("a"), _choice(None)]},
    ],
)
def test_body_without_one_reply_is_a_failure(endpoint, body):
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task())
    assert not result.success
    assert result.error == "empty completion from the endpoint"
    assert not classify(result).retry


def test_body_without_a_reply_may_explain_itself_in_a_bare_message(endpoint):
    endpoint.script.answer(200, {"message": "invalid api key", "choices": []})
    result = _executor(endpoint).dispatch(_keyed_task())
    assert not result.success
    assert _code(result) == "auth_failure"


def _reply(message: dict, **choice: object) -> dict:
    """One finished assistant choice (:func:`_choice`) with ``message`` and
    ``choice`` laid over it: a case changes the one thing it is about."""
    whole = _choice()
    return {"choices": [{**whole, **choice, "message": {**whole["message"], **message}}]}


def _lacking(*path: str) -> dict:
    """One finished assistant choice without the field at ``path``."""
    choice = _choice()
    holder = choice
    for name in path[:-1]:
        holder = holder[name]
    del holder[path[-1]]
    return choice


@pytest.mark.parametrize(
    ("body", "why"),
    [
        # Not an assistant message, or not said to be one.
        (_reply({"role": "user"}), "not an assistant message"),
        (_reply({"role": "system"}), "not an assistant message"),
        (_reply({"role": "tool"}), "not an assistant message"),
        (_reply({"role": "Assistant"}), "not an assistant message"),
        (_reply({"role": None}), "not an assistant message"),
        (_reply({"role": ["assistant"]}), "not an assistant message"),
        ({"choices": [_lacking("message", "role")]}, "not an assistant message"),
        # Not finished, or not said to be.
        (_reply({}, finish_reason="length"), "did not finish normally"),
        (_reply({}, finish_reason="content_filter"), "did not finish normally"),
        (_reply({}, finish_reason="tool_calls"), "did not finish normally"),
        (_reply({}, finish_reason="function_call"), "did not finish normally"),
        (_reply({}, finish_reason="STOP"), "did not finish normally"),
        (_reply({}, finish_reason=0), "did not finish normally"),
        (_reply({}, finish_reason=False), "did not finish normally"),
        (_reply({}, finish_reason=None), "did not finish normally"),
        ({"choices": [_lacking("finish_reason")]}, "did not finish normally"),
        # A refusal.
        (_reply({"refusal": "I can't help with that."}), "is a refusal"),
        (_reply({"content": None, "refusal": "No."}), "is a refusal"),
        # A tool or function call.
        (_reply({"tool_calls": [{"id": "c1", "type": "function"}]}), "tool or function call"),
        (_reply({"function_call": {"name": "rm", "arguments": "{}"}}), "tool or function call"),
        (_reply({}, tool_calls=[{"id": "c1"}]), "tool or function call"),
        # One bad choice among good ones.
        ({"choices": [_choice(), _choice(finish="length")]}, "did not finish normally"),
        ({"choices": [_choice(), _lacking("finish_reason")]}, "did not finish normally"),
        ({"choices": [_choice(), _lacking("message", "role")]}, "not an assistant message"),
    ],
)
def test_reply_that_is_not_a_finished_assistant_message_is_rejected(endpoint, body, why):
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task())

    assert not result.success
    assert why in result.error
    assert result.summary == "" and result.raw_response == ""
    assert "PASS" not in _everything(result)
    assert not classify(result).retry


@pytest.mark.parametrize(
    "body",
    [
        _reply({}),
        _reply({"content": "  Audit: PASS.\n"}),
        _reply({"refusal": None, "tool_calls": None, "function_call": None}),
        _reply({"refusal": "", "tool_calls": []}, logprobs=None, index=0),
        {"choices": [_choice(), _choice()]},
    ],
)
def test_finished_assistant_reply_is_accepted(endpoint, body):
    endpoint.script.answer(200, body)
    result = _executor(endpoint).dispatch(_keyed_task())
    assert result.success
    assert result.summary == "Audit: PASS."


@pytest.mark.parametrize("status", [201, 202, 203, 206, 207, 226])
def test_only_http_200_is_a_completion(endpoint, status):
    # A whole, valid reply, under a status that says it is something else.
    endpoint.script.answer(status, OK_BODY)
    result = _executor(endpoint).dispatch(_keyed_task())

    assert not result.success
    assert f"HTTP {status}" in result.error
    assert result.summary == "" and result.raw_response == ""
    assert "PASS" not in _everything(result)
    assert not classify(result).retry


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_not_followed(endpoint, status):
    other = FakeEndpoint()
    try:
        other.script.answer(200, OK_BODY)
        endpoint.script.answer(status, OK_BODY, Location=other.base_url + "/chat/completions")
        result = _executor(endpoint).dispatch(_keyed_task())
    finally:
        other.close()

    assert not result.success
    assert "redirect" in result.error
    assert len(endpoint.script.requests) == 1
    assert other.script.requests == []  # the key was not carried to another address
    assert not classify(result).retry


# ── repeated keys ──────────────────────────────────────────────────────────

SAID = ROLE + ', "content": "Audit: PASS."'


@pytest.mark.parametrize(
    "body",
    [
        # A key spelled like the shared reader's duplicate marker is its own key.
        '{"choices__dup1": ' + GOOD_CHOICES + "}",
        '{"choices__dup1__dup2": ' + GOOD_CHOICES + "}",
        '{"choices": [{"message__dup1": {' + SAID + "}, " + DONE + "}]}",
        '{"choices": ' + _choices_text(ROLE + ', "content__dup1": "Audit: PASS."') + "}",
        # A key that really is repeated, with different values.
        '{"choices": ' + GOOD_CHOICES + ', "choices": ' + OTHER_CHOICES + "}",
        '{"choices": ' + GOOD_CHOICES + ', "choices": []}',
        '{"choices": [{"message": {'
        + SAID
        + '}, "message": {'
        + ROLE
        + ', "content": "no"}, '
        + DONE
        + "}]}",
        '{"choices": ' + _choices_text(SAID + ', "content": "Audit: FAIL."') + "}",
        '{"choices": ' + _choices_text(SAID + ', "content": null') + "}",
    ],
)
def test_spoofed_or_conflicting_reply_keys_are_no_reply(endpoint, body):
    # Role and finish reason are in order in every one of these: what is
    # refused is the reply key that is spoofed or that conflicts.
    endpoint.script.answer(200, body.encode())
    result = _executor(endpoint).dispatch(_keyed_task())

    assert not result.success
    assert result.error == "empty completion from the endpoint"
    assert "PASS" not in _everything(result)


@pytest.mark.parametrize(
    "extra",
    [
        '"choices__dup1": ' + OTHER_CHOICES,
        '"choices__dup1": []',
        '"choices": ' + GOOD_CHOICES,  # repeated, but exactly the same
        '"model__dup1": "spoofed/model", "usage__dup1": {"prompt_tokens": 999}',
    ],
)
def test_marker_lookalikes_do_not_shadow_the_real_keys(endpoint, extra):
    real = f'"model": "{MODEL}", "choices": {GOOD_CHOICES}, "usage": {{"prompt_tokens": 3}}'
    endpoint.script.answer(200, ("{" + real + ", " + extra + "}").encode())
    result = _executor(endpoint).dispatch(_keyed_task())

    assert result.success
    assert result.summary == "Audit: PASS."
    assert result.identity_models == (MODEL,)
    assert result.quota_consumed == {"tokens_in": 3, "tokens_out": 0}


@pytest.mark.parametrize(
    ("message", "choice", "accepted"),
    [
        (SAID + ', "role": "user"', DONE, False),
        ('"role": "user", ' + SAID, DONE, False),
        (SAID + ', "role": null', DONE, False),
        (SAID, DONE + ', "finish_reason": "length"', False),
        (SAID, '"finish_reason": "length", ' + DONE, False),
        (SAID, DONE + ', "finish_reason": null', False),
        # Repeated, and every occurrence says the same acceptable thing.
        (SAID + ", " + ROLE, DONE + ", " + DONE, True),
    ],
)
def test_repeated_role_or_finish_reason_must_all_be_acceptable(endpoint, message, choice, accepted):
    endpoint.script.answer(200, ('{"choices": ' + _choices_text(message, choice) + "}").encode())
    result = _executor(endpoint).dispatch(_keyed_task())

    assert result.success == accepted
    if not accepted:
        assert "PASS" not in _everything(result)


def test_repeated_model_keys_are_all_reported(endpoint):
    body = '{"model": "vendor/one", "model": "vendor/two", "choices": ' + GOOD_CHOICES + "}"
    endpoint.script.answer(200, body.encode())
    result = _executor(endpoint).dispatch(_keyed_task())
    assert result.success
    assert result.reported_models == ("vendor/one", "vendor/two")


@pytest.mark.parametrize("status", [200, 429])
def test_body_with_a_flood_of_repeated_keys_is_refused_in_linear_time(endpoint, status):
    # 300 000 repeats of one key. Renaming each (key__dup1, key__dup2, ...)
    # by probing is quadratic: about 4.5e10 dictionary lookups.
    flood = ", ".join(['"k": 1'] * 300_000)
    if status == 200:
        body = '{"choices": ' + GOOD_CHOICES + ", " + flood + "}"
    else:
        body = '{"error": {"message": "rate limit exceeded"}, ' + flood + "}"
    endpoint.script.answer(status, body.encode())
    began = time.monotonic()
    result = _executor(endpoint, timeout_seconds=60).dispatch(_keyed_task())
    elapsed = time.monotonic() - began

    assert elapsed < 20
    assert not result.success
    assert not classify(result).retry


def test_parser_time_grows_linearly_with_repeated_keys():
    def seconds(repeats: int) -> float:
        # One object, so every pair is read before the repeat limit refuses it.
        text = "{" + ", ".join(['"k": 1'] * repeats) + "}"
        began = time.perf_counter()
        assert openai_compat._parse_body(text) is None
        return time.perf_counter() - began

    small = min(seconds(10_000) for _ in range(3))
    large = min(seconds(320_000) for _ in range(3))
    # 32 times the input. Linear is about 32 times the time; quadratic is 1024.
    assert large < max(small, 0.005) * 32 * 8


def test_parser_keeps_every_occurrence_in_order():
    body = openai_compat._parse_body('{"a": 1, "b": {"a": 2, "a": 2}, "a": true, "a__dup1": 9}')

    assert body.repeated
    assert list(body.root.all("a")) == [1, True]
    assert [type(value) for value in body.root.all("a")] == [int, bool]
    assert list(body.root.all("a__dup1")) == [9]
    assert openai_compat._one(body.root, "a") is None  # 1 is not true
    assert openai_compat._one(openai_compat._one(body.root, "b"), "a") == 2
    assert not openai_compat._parse_body('{"a": 1, "b": {"a": 2}}').repeated
    assert openai_compat._parse_body('{"a": 1}' * 2) is None
    at_limit = ", ".join(['"k": 1'] * (openai_compat._MAX_REPEATED_KEYS + 1))
    assert openai_compat._parse_body("{" + at_limit + "}") is not None
    assert openai_compat._parse_body("{" + at_limit + ', "k": 1}') is None


# ── usage token counts ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ('{"prompt_tokens": 11, "completion_tokens": 7}', (11, 7)),
        ('{"prompt_tokens": true, "completion_tokens": false}', (0, 0)),
        ('{"prompt_tokens": 1e999, "completion_tokens": -1e999}', (0, 0)),
        ('{"prompt_tokens": -5, "completion_tokens": 3}', (0, 3)),
        ('{"prompt_tokens": "12", "completion_tokens": [7]}', (0, 0)),
        ('{"prompt_tokens": 1.5, "completion_tokens": 4}', (0, 4)),
        ('{"prompt_tokens": 2.0, "completion_tokens": 4}', (0, 4)),
        ('{"prompt_tokens": 99999999999999999999, "completion_tokens": 2}', (0, 2)),
        ('{"prompt_tokens": null}', (0, 0)),
        ('{"prompt_tokens": 1, "prompt_tokens": 2, "completion_tokens": 3}', (0, 3)),
        # The same count twice is that count; 1, 1.0 and true are not the same.
        ('{"prompt_tokens": 4, "prompt_tokens": 4, "completion_tokens": 3}', (4, 3)),
        ('{"prompt_tokens": 1, "prompt_tokens": true, "completion_tokens": 3}', (0, 3)),
        ('{"prompt_tokens": true, "prompt_tokens": 1, "completion_tokens": 3}', (0, 3)),
        ('{"prompt_tokens": 1, "prompt_tokens": 1.0, "completion_tokens": 3}', (0, 3)),
        ('{"prompt_tokens": 0, "prompt_tokens": false, "completion_tokens": 0}', (0, 0)),
        ('{"prompt_tokens": 5, "prompt_tokens__dup1": 6}', (5, 0)),
        ('{"prompt_tokens__dup1": 6}', (0, 0)),
        ("{}", (0, 0)),
        ("null", (0, 0)),
        ('"many"', (0, 0)),
        ("[11, 7]", (0, 0)),
    ],
)
def test_token_counts_are_read_safely(endpoint, usage, expected):
    body = '{"choices": ' + GOOD_CHOICES + ', "usage": ' + usage + "}"
    endpoint.script.answer(200, body.encode())
    result = _executor(endpoint).dispatch(_keyed_task())

    assert result.success
    assert result.quota_consumed == {"tokens_in": expected[0], "tokens_out": expected[1]}
    assert all(type(count) is int for count in result.quota_consumed.values())


def test_conflicting_usage_objects_count_nothing(endpoint):
    usage = '"usage": {"prompt_tokens": 1}, "usage": {"prompt_tokens": true}'
    body = '{"choices": ' + GOOD_CHOICES + ", " + usage + "}"
    endpoint.script.answer(200, body.encode())
    result = _executor(endpoint).dispatch(_keyed_task())
    assert result.success
    assert result.quota_consumed == {"tokens_in": 0, "tokens_out": 0}


def test_missing_usage_is_zero(endpoint):
    endpoint.script.answer(200, {"choices": [_choice("ok")]})
    result = _executor(endpoint).dispatch(_keyed_task())
    assert result.success
    assert result.quota_consumed == {"tokens_in": 0, "tokens_out": 0}

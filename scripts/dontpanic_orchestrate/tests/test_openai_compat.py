"""OpenAI-compatible chat-completions executor core (audit-only).

Every request goes to a fake server on 127.0.0.1; nothing leaves the machine.
``_local_only`` enforces that at the socket: a lookup of, or a connection to,
anything but loopback fails the test that caused it.
"""

from __future__ import annotations

import dataclasses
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
from dontpanic_orchestrate.diagnostic_text import raw_digest, redact_secrets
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
# One with what JSON writes twice and a careless reader drops.
BACKSLASH_KEY = "TEST\\COMPAT\\VALUE-DO-NOT-LEAK-0123456789"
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
    whatever parses or classifies what an endpoint sent: the JSON decoder and the
    errors it raises, the date parser, and the classifier with every decoder in
    front of it. A result is held with all of its fields, the ones ``repr`` hides
    included. The fake server reads its request on another thread, and what the
    test itself classifies goes past the spies: neither is recorded."""
    calls: list[tuple[str, str]] = []
    under_test = threading.get_ident()

    def held(read: object) -> str:
        if isinstance(read, DispatchResult):
            read = dataclasses.asdict(read)
        return "\n".join([*_strings(read), json.JSONEncoder(default=repr).encode(read)])

    def watch(holder: object, name: str, at: int = 0) -> None:
        real = getattr(holder, name)

        def watched(*args, **kwargs):
            if threading.get_ident() != under_test:
                return real(*args, **kwargs)
            calls.append((name, held(args[at])))
            try:
                return real(*args, **kwargs)
            except json.JSONDecodeError as exc:
                calls.append(("JSONDecodeError", held([exc.doc, str(exc)])))
                raise

        monkeypatch.setattr(holder, name, watched)

    watch(json, "loads")
    watch(json.JSONDecoder, "decode", at=1)  # after ``self``
    watch(json.JSONDecoder, "raw_decode", at=1)
    watch(email.utils, "parsedate_to_datetime")
    for reader in (result_builder, failure_classes):
        watch(reader, "normalize_diagnostic")
        watch(reader, "stated_signals")
    watch(failure_classes, "classify")
    return calls


def _classified(given: list[tuple[str, str]]) -> int:
    """How often the shared classifier was called."""
    return [reader for reader, _ in given].count("classify")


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
    digits = key.replace(".", "").lstrip("0")
    numbers = {
        "exponent": f"{digits[0]}.{digits[1:]}e{len(digits) - 1}",
        "exponent-capital": f"0.{digits}E+{len(digits)}",
        "whole": digits,
        "decimal": f"{digits}.0",
    }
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
        **(numbers if digits.isdigit() else {}),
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
    for key in (FAKE_KEY, ODD_KEY, ENTITY_KEY, QUOTE_KEY, BACKSLASH_KEY):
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


@pytest.mark.parametrize("status", [200, 401, 429, 500])
def test_key_echoed_in_an_error_body_never_reaches_the_result(endpoint, capfd, caplog, status):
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
    result = _fail(endpoint, status, echo)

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


# Spellings the adapter does not decode. A string that has one is withheld whole.
UNDECODED = {"percent", "percent-lowercase", "percent-mixed", "html", "html-numeric"}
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
    if status == 200 and spelling in UNDECODED:
        # The whole reply had to go, and a placeholder is not an audit.
        _assert_no_completion(result)
    elif status == 200:
        assert result.success
        assert result.summary == result.raw_response == "You sent [REDACTED]."
    else:
        # A body of which anything was taken out is never transient.
        verdict = classify(result, subprocess_env={KEY_ENV: ODD_KEY})
        assert verdict.code == ("auth_failure" if status == 401 else "spend_cap")
        assert not verdict.retry


@pytest.mark.parametrize("status", [200, 401, 429])
@pytest.mark.parametrize("escaped", [False, True])
def test_key_inside_json_nested_in_a_string_is_redacted(endpoint, status, escaped):
    # JSON inside a JSON string, each level escaping the key once more.
    sent = _unicode_escaped(ODD_KEY) if escaped else ODD_KEY
    nested = json.dumps({"detail": '{"sent": "' + sent + '"}', "type": "billing"})
    result = _echo(endpoint, status, nested, ODD_KEY)

    _assert_keyless(result, ODD_KEY)
    # Spelled plainly, the key is cut out and the rest of the reply is kept.
    # Escaped once more, the whole reply goes, and then there is no reply.
    assert result.success == (status == 200 and not escaped)
    if status == 200 and escaped:
        _assert_no_completion(result)
    if status == 429:
        assert not classify(result, subprocess_env={KEY_ENV: ODD_KEY}).retry


def _unicode_escaped(text: str) -> str:
    return "".join(f"\\u{ord(ch):04x}" for ch in text)


def _percent(text: str) -> str:
    return "".join(f"%{ord(ch):02x}" for ch in text)


def _percent_nested(text: str, levels: int) -> str:
    for _ in range(levels):
        text = urllib.parse.quote(text, safe="")
    return text


def _references(text: str, zeros: int, *, base: int = 10, end: str = ";") -> str:
    """``text`` as numeric character references with ``zeros`` leading zeros."""
    mark, digits = ("", "d") if base == 10 else ("x", "x")
    return "".join(f"&#{mark}{'0' * zeros}{ord(ch):{digits}}{end}" for ch in text)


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
    assert not classify(result).retry


# One that holds a percent-encoding itself: decoding all of a text rewrites it.
SELF_ENCODED_KEY = "TEST%41COMPAT%2fVALUE-0123456789"


def _twice(ch: str) -> str:
    """``ch`` percent-encoded, and the percent sign of that encoded again."""
    return f"%25{ord(ch):02x}"


def _above(ch: str, bits: int) -> int:
    """A code point that is ``ch`` to a reader that keeps only its low ``bits``."""
    return (1 << bits) + ord(ch)


# The key under encodings that nothing here decodes: more than one layer, some
# characters under more layers than others, several families at once, and
# references that readers do not agree on.
HIDDEN: dict[str, Callable[[str], str]] = {
    "percent-once": _percent,
    "percent-twice": lambda key: _percent_nested(_percent(key), 1),
    "percent-40-times": lambda key: _percent_nested(_percent(key), 39),
    "first-twice": lambda key: _twice(key[0]) + key[1:],
    "last-twice": lambda key: key[:-1] + _twice(key[-1]),
    "middle-twice": lambda key: key[:9] + _twice(key[9]) + key[10:],
    "first-twice-second-once": lambda key: _twice(key[0]) + f"%{ord(key[1]):02X}" + key[2:],
    "three-apart-twice": lambda key: "".join(
        _twice(ch) if at in (0, 7, 14) else ch for at, ch in enumerate(key)
    ),
    "three-layers": lambda key: f"%2525{ord(key[0]):02x}" + key[1:],
    "first-as-reference-of-reference": lambda key: f"&amp;#{ord(key[0])};" + key[1:],
    "first-as-escaped-escape": lambda key: f"\\\\u{ord(key[0]):04x}" + key[1:],
    "first-as-hex-escape": lambda key: f"\\x{ord(key[0]):02X}" + key[1:],
    "percent-from-a-reference": lambda key: f"&#37;{ord(key[0]):02x}" + key[1:],
    "percent-from-a-named-reference": lambda key: f"&percnt;{ord(key[0]):02x}" + key[1:],
    "percent-from-an-escape": lambda key: f"\\u0025{ord(key[0]):02x}" + key[1:],
    "digit-from-a-reference": lambda key: (
        "%" + f"&#{ord(f'{ord(key[0]):02x}'[0])};" + f"{ord(key[0]):02x}"[1] + key[1:]
    ),
    "semicolon-from-a-reference": lambda key: f"&#{ord(key[0])}&#59;" + key[1:],
    "semicolon-from-an-encoding": lambda key: f"&#{ord(key[0])}%3b" + key[1:],
    "backslashes": lambda key: "\\".join(key),
    "backslash-before-the-last": lambda key: key[:-1] + "\\" + key[-1],
    "percent-twice-in-html": lambda key: html.escape(_percent_nested(_percent(key), 1)),
    "html-in-percent": lambda key: _percent(html.escape(key)),
    "percent-in-json": lambda key: _unicode_escaped(_percent(key)),
    "json-in-percent": lambda key: _percent(_unicode_escaped(key)),
    "html-in-json": lambda key: _unicode_escaped(html.escape(key)),
    "json-in-html": lambda key: html.escape(_unicode_escaped(key)),
    "all-three": lambda key: html.escape(_percent(_unicode_escaped(key))),
    "all-three-twice": lambda key: _percent_nested(
        html.escape(html.escape(_unicode_escaped(_unicode_escaped(key)))), 2
    ),
    "one-character-each": lambda key: (
        f"\\u{ord(key[0]):04x}%{ord(key[1]):02X}&#{ord(key[2])};" + key[3:]
    ),
    "references": lambda key: _references(key, 0),
    "references-without-an-end": lambda key: _references(key, 0, end=" ").replace(" ", ""),
    "references-with-zeros": lambda key: _references(key, 7),
    "hex-references-with-many-zeros": lambda key: _references(key, 600, base=16),
    "last-three-as-references": lambda key: key[:-3] + _references(key[-3:], 8),
    # ``&#293;`` is U+0125 to HTML and ``%`` to a reader that keeps 8 bits.
    "percent-cut-to-8-bits": lambda key: "".join(f"&#293;{ord(ch):02X}" for ch in key),
    "percent-cut-to-16-bits": lambda key: f"&#{_above('%', 16)};{ord(key[0]):02X}" + key[1:],
    "ampersand-cut-to-8-bits": lambda key: f"&#{_above('&', 8)};#{ord(key[0])};" + key[1:],
    "past-the-last-code-point": lambda key: f"&#{(1 << 32) + ord(key[0])};" + key[1:],
}


@pytest.mark.parametrize("key", [ODD_KEY, ENTITY_KEY, SELF_ENCODED_KEY])
@pytest.mark.parametrize("shape", sorted(HIDDEN))
def test_key_under_encodings_that_are_not_decoded_is_withheld(endpoint, given, shape, key):
    said = HIDDEN[shape](key)
    assert key not in said
    for status in (200, 429):
        given.clear()
        result = _echo(endpoint, status, f"sent {said}.", key)

        assert _classified(given) == (status == 429)
        written = json.dumps(said)[1:-1]
        for text in (*(held for _, held in given), _everything(result)):
            assert said not in text and written not in text and key not in text
        _assert_keyless(result, key)
        assert not result.success
        if status == 200:
            _assert_no_completion(result)
        # What had to be withheld was not read, so it proves no throttle.
        assert not classify(result, subprocess_env={KEY_ENV: key}).retry


_ESCAPE = re.compile(
    r"%[0-9A-Fa-f]{2}|\\(?:u[0-9A-Fa-f]{4}|x[0-9A-Fa-f]{2}|.)"
    r"|&(?:#[0-9]{1,7}|#[xX][0-9A-Fa-f]{1,6}|[A-Za-z][A-Za-z0-9]{1,31});?",
    re.DOTALL,
)


def _one_undone(text: str) -> set[str]:
    """Every text a reader gets from ``text`` by undoing one escape, of any
    family. Written here from scratch: the executor has no such code."""
    found = set()
    for at in range(len(text)):
        if not (match := _ESCAPE.match(text, at)):
            continue
        whole, rest = match[0], text[match.end() :]
        if whole[0] == "&":
            found |= {text[:at] + html.unescape(whole) + rest}
            if whole.endswith(";"):
                found |= {text[:at] + html.unescape(whole[:-1]) + ";" + rest}
            continue
        code = whole[1:] if whole[0] == "%" else whole[2:]
        if code:
            found |= {text[:at] + chr(int(code, 16)) + rest}
        if whole[0] == "\\":  # to a reader that does not know the escape
            found |= {text[:at] + text[at + 1 :]}
    return found - {text}


def test_no_key_that_some_reader_can_recover_is_ever_called_clean():
    # Texts made of the key's characters under none to three escapes each, and
    # of loose pieces of escapes. Whatever any order of undoing them gives back
    # the key from must be withheld.
    rng = random.Random(20261228)  # noqa: S311 — a fixed seed for test texts, no secret
    spell = (
        lambda ch: f"%{ord(ch):02x}",
        lambda ch: f"\\u{ord(ch):04x}",
        lambda ch: f"\\x{ord(ch):02x}",
        lambda ch: f"\\{ch}",
        lambda ch: f"&#{ord(ch)};",
        lambda ch: f"&#x{ord(ch):x}",
        lambda ch: ch,
    )
    pieces = list("%\\&#;254130uxamplt")
    recovered = 0
    for _ in range(1500):
        key = rng.choice(("ab%41c&d", "T%2fx\\y", "k&amp9;z", "u0041\\u", "a&notb%5", "x;y&lt;z"))
        if rng.random() < 0.7:
            text = ""
            for ch in key:
                for _ in range(rng.choice((0, 0, 0, 1, 1, 2, 3))):
                    ch = "".join(rng.choice(spell)(c) if rng.random() < 0.7 else c for c in ch)
                text += ch
        else:
            text = "".join(rng.choice([*key, *pieces]) for _ in range(rng.randrange(4, 14)))
        if key in text:
            continue
        seen = layer = {text}
        while layer and len(seen) < 2000 and not any(key in form for form in layer):
            layer = {form for one in layer for form in _one_undone(one)} - seen
            seen = seen | layer
        if any(key in form for form in layer):
            recovered += 1
            assert openai_compat._Key(key).cut(text) == "[REDACTED]", (key, text)
    assert recovered > 200


@pytest.mark.parametrize(
    "content",
    [
        "100% of 5 & 6, R&D, x&y; a\\b and C:\\dir\\name, \\d+ \\n \\.",
        "a%20b, 90%, %d, %zz, &nbsp;caf&eacute;&hellip; &unknown; & # ;",
        # Text about HTML and JSON, with no character that this key has.
        "&lt;b&gt; is escaped, and so is \\u003cb\\u003e",
        json.dumps({"verdict": "PASS", "note": 'said "hi"\n\t\\d+ caf\u00e9 \u2019 \U0001f600'}),
        json.dumps({"inner": json.dumps({"verdict": "PASS", "path": "a/b"})}),
        "tokens: 9.07e8, 1e999, 401, $5, [1, 2]",
    ],
)
def test_reply_with_escapes_that_cannot_hide_the_key_is_kept(endpoint, content):
    # An audit of code quotes such text, and an audit that answers in JSON is
    # full of it.
    result = _echo(endpoint, 200, content, FAKE_KEY)
    assert result.success
    assert result.summary == result.raw_response == content


def test_key_too_long_to_be_one_is_refused_without_a_request(endpoint):
    long_key = "k" * (openai_compat._MAX_KEY_LENGTH + 1)
    result = _executor(endpoint).dispatch(_keyed_task(long_key))
    assert not result.success
    assert endpoint.script.requests == []
    assert result.error == f"{KEY_ENV} holds a value too long to be an API key"
    assert _executor(endpoint).dispatch(_keyed_task(long_key[:-1])).success


# ── a key that is a number ─────────────────────────────────────────────────

DIGIT_KEY = "90731842650417"  # nothing but digits: a number can spell it
SHORT_DIGIT_KEY = "907318426"  # as long as a delay may be


@pytest.mark.parametrize(
    "usage",
    [
        {"prompt_tokens": int(DIGIT_KEY), "completion_tokens": 7},
        {"prompt_tokens": 11, "completion_tokens": int(DIGIT_KEY)},
        {"prompt_tokens": int("1" + DIGIT_KEY), "completion_tokens": -int(DIGIT_KEY)},
        {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": int(DIGIT_KEY)},
        {"prompt_tokens": float(DIGIT_KEY[:8] + "." + DIGIT_KEY[8:]), "completion_tokens": 7},
        {"prompt_tokens": 11, "details": [{"n": [1.5, int(DIGIT_KEY)]}]},
    ],
)
def test_reply_with_a_number_that_spells_the_key_is_withheld(endpoint, given, usage):
    endpoint.script.answer(200, {**OK_BODY, "usage": usage})
    result = _executor(endpoint).dispatch(_keyed_task(DIGIT_KEY))

    assert endpoint.script.requests[0]["authorization"] == f"Bearer {DIGIT_KEY}"
    # The document is not cut up: nothing of it is parsed, counted or kept.
    assert given == []
    _assert_no_completion(result)
    assert result.quota_consumed == {}
    _assert_keyless(result, DIGIT_KEY)
    # The same reply to any other key is a completion.
    assert _executor(endpoint).dispatch(_keyed_task()).success


def test_key_with_a_decimal_point_is_found_in_a_number(endpoint):
    decimal = DIGIT_KEY[:8] + "." + DIGIT_KEY[8:]
    for number in (decimal, DIGIT_KEY, f"{decimal}0", f"0.{DIGIT_KEY}e8"):
        body = '{"choices": ' + GOOD_CHOICES + ', "usage": {"prompt_tokens": ' + number + "}}"
        endpoint.script.answer(200, body.encode())
        result = _executor(endpoint).dispatch(_keyed_task(decimal))
        _assert_no_completion(result)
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
        {"error": {"message": f"rate limit exceeded, {DIGIT_KEY[0]}.{DIGIT_KEY[1:]}e13 left"}},
    ],
)
def test_numeric_key_in_a_failure_never_reaches_the_result(endpoint, given, status, body):
    endpoint.script.answer(status, body)
    result = _executor(endpoint).dispatch(_keyed_task(DIGIT_KEY))

    assert not result.success
    assert _classified(given) == 1
    assert all(DIGIT_KEY not in held for _, held in given)
    assert DIGIT_KEY not in _everything(result)
    _assert_keyless(result, DIGIT_KEY)
    # A number that was not read proves nothing: never transient.
    assert not classify(result, subprocess_env={KEY_ENV: DIGIT_KEY}).retry


@pytest.mark.parametrize(
    "body",
    [
        {**OK_BODY, "error": int(DIGIT_KEY)},
        {**OK_BODY, "errors": float(DIGIT_KEY)},
        {"choices": [{**_choice(), "error": -int(DIGIT_KEY)}]},
        {"choices": [_choice(refusal=int(DIGIT_KEY))]},
        {"choices": [_choice(tool_calls=int("7" + DIGIT_KEY))]},
    ],
)
def test_numeric_key_as_an_error_value_is_still_an_error(endpoint, body):
    # Taken out, the number must not become nothing, and the reply good.
    endpoint.script.answer(200, body)
    _assert_no_completion(_executor(endpoint).dispatch(_keyed_task(DIGIT_KEY)))
    # Any other number says the same, and zero says that there is no error.
    for number, success in ((7, False), (7.5, False), (0, True), (0.0, True), (-0.0, True)):
        other = json.loads(re.sub(rf"-?7?{DIGIT_KEY}(\.0)?", str(number), json.dumps(body)))
        endpoint.script.answer(200, other)
        assert _executor(endpoint).dispatch(_keyed_task()).success is success, number


def _numbered(key: str = DIGIT_KEY) -> DispatchTask:
    """A task whose own iteration number spells the key."""
    return _keyed_task(key, iteration=int(key))


def _assert_unnumbered(result: DispatchResult, key: str = DIGIT_KEY) -> None:
    assert not result.success
    assert result.iteration == 0
    assert key not in _everything(result)
    _assert_keyless(result, key)


def test_iteration_that_spells_the_key_is_in_no_result(endpoint, given):
    ordinary = _executor(endpoint).dispatch(_keyed_task(DIGIT_KEY, iteration=7))
    assert ordinary.success and ordinary.iteration == 7
    result = _executor(endpoint).dispatch(_numbered())
    assert result.success and result.iteration == 0
    assert DIGIT_KEY not in _everything(result)
    assert all(DIGIT_KEY not in held for _, held in given)


def test_failure_for_a_withheld_completion_has_no_number_of_the_task(endpoint):
    for content in (KEY_MARK, f"{KEY_MARK} {KEY_MARK}"):
        endpoint.script.answer(200, {"model": f"m-{KEY_MARK}", "choices": [_choice(content)]})
        result = _executor(endpoint).dispatch(_numbered())
        _assert_no_completion(result)
        _assert_unnumbered(result)


def test_failure_for_a_url_that_holds_the_key_has_no_number_of_the_task(endpoint):
    executor = OpenAICompatExecutor(f"{endpoint.base_url}/{DIGIT_KEY}", api_key_env=KEY_ENV)
    result = executor.dispatch(_numbered())

    assert endpoint.script.requests == []
    assert result.error == openai_compat._KEY_IN_URL_ERROR
    _assert_unnumbered(result)


@pytest.mark.parametrize("step", ["sanitize_response", "_diagnosis", "with_failure_line"])
def test_failure_to_process_a_response_says_nothing_of_it(endpoint, monkeypatch, step):
    def explode(*_args, **_kwargs):
        raise RuntimeError(f"broke on {DIGIT_KEY}")

    endpoint.script.answer(429, THROTTLED)
    monkeypatch.setattr(openai_compat, step, explode)
    result = _executor(endpoint).dispatch(_numbered())

    assert result.error == "the endpoint's response could not be processed safely"
    assert result.opaque
    _assert_unnumbered(result)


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
def test_no_failure_of_an_exchange_has_the_number_of_the_task(endpoint, given, status, body):
    endpoint.script.answer(status, body)
    _assert_unnumbered(_executor(endpoint).dispatch(_numbered()))
    # Safe before it is classified, and not only in what comes of it.
    assert all(DIGIT_KEY not in held for _, held in given)


def test_timeout_and_unreachable_endpoint_have_no_number_of_the_task(endpoint, given):
    endpoint.script.hang = True
    try:
        _assert_unnumbered(_executor(endpoint, timeout_seconds=0.3).dispatch(_numbered()))
    finally:
        endpoint.script.release.set()
    port = endpoint.base_url.rsplit(":", 1)[1]
    endpoint.close()
    executor = OpenAICompatExecutor(f"http://127.0.0.1:{port}", api_key_env=KEY_ENV)
    _assert_unnumbered(executor.dispatch(_numbered()))
    assert all(DIGIT_KEY not in held for _, held in given)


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
    # is not found by looking for the whole. So nothing of a piece is kept.
    echoed = _spellings(ODD_KEY)[spelling]
    quoted = echoed if spelling in JSON_ESCAPES else json.dumps(echoed)[1:-1]
    body = ('{"error": {"message": "invalid api key ' + quoted + '"}}').encode()

    class Response:
        def __init__(self) -> None:
            self.headers = http.client.HTTPMessage()
            self.headers["Content-Length"] = str(len(body))
            self.fp = io.BufferedReader(io.BytesIO(body))

    for limit in range(1, len(body)):
        assert openai_compat._read_body(Response(), limit) == (b"", "truncated"), limit
    assert openai_compat._read_body(Response(), len(body)) == (body, "complete")

    endpoint.script.answer(401, b"")
    bare = _executor(endpoint).dispatch(_keyed_task(ODD_KEY))
    endpoint.script.answer(401, body)
    for limit in (1, len(body) // 2, len(body) - 20, len(body) - 4, len(body) - 1):
        result = _executor(endpoint, max_response_bytes=limit).dispatch(_keyed_task(ODD_KEY))

        assert _code(result) == "auth_failure"
        assert result.diagnostic_signals == bare.diagnostic_signals, limit
        assert result.diagnostic_stated == bare.diagnostic_stated, limit
        assert result.provider_fp == bare.provider_fp
        _assert_keyless(result, ODD_KEY)


def test_key_echoed_in_malformed_and_oversized_bodies_is_redacted(endpoint):
    endpoint.script.answer(200, f"<html>{KEY_MARK} is not JSON".encode())
    malformed = _executor(endpoint).dispatch(_keyed_task())
    endpoint.script.answer(200, (KEY_MARK + " " + "x" * 5000).encode())
    oversized = _executor(endpoint, max_response_bytes=1024).dispatch(_keyed_task())
    escaped = _unicode_escaped(FAKE_KEY)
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
    "nested-number": '{"error": {"message": "rate limit exceeded {\\"n\\": @SAID@}"}}',
    "number": '{"error": {"message": "rate limit exceeded"}, "sent": [[{"n": @SAID@}]]}',
    "cut-short": '{"error": {"message": "rate limit exceeded for @SAID@"}',
    "trailing": '{"error": {"message": "rate limit exceeded"}} @SAID@',
    "page": "<html>rate limit exceeded for @SAID@</html>",
    "not-utf-8": '{"error": "rate limit exceeded for @SAID@ \udcff"}',
}


@pytest.mark.parametrize(
    "key",
    [
        FAKE_KEY,
        ODD_KEY,
        QUOTE_KEY,
        BACKSLASH_KEY,
        DIGIT_KEY,
        "0" + DIGIT_KEY,
        SHORT_DIGIT_KEY,
        DIGIT_KEY[:4] + "." + DIGIT_KEY[4:],
    ],
)
@pytest.mark.parametrize("shape", sorted(ECHOES))
@pytest.mark.parametrize("status", [200, 429])
def test_no_parser_and_no_classifier_is_ever_given_the_key(endpoint, given, status, shape, key):
    spellings = _spellings(key)
    for name, said in spellings.items():
        given.clear()
        body = ECHOES[shape].replace("@SAID@", said).encode(errors="surrogateescape")
        endpoint.script.answer(status, body, Retry_After=said)
        result = _executor(endpoint).dispatch(_keyed_task(key))

        for reader, held in given:
            for spelling in spellings.values():
                assert spelling not in held, (name, reader)
        _assert_keyless(result, key)
        assert _classified(given) <= 1
        if status == 429:
            assert _classified(given) == 1
        if result.success:
            assert _classified(given) == 0
        else:
            assert not classify(result, subprocess_env={KEY_ENV: key}).retry


def test_what_the_spies_record(endpoint, given):
    # The test above proves nothing if they miss a reader.
    endpoint.script.answer(429, THROTTLED, Retry_After="5")
    result = _executor(endpoint).dispatch(_keyed_task())
    assert [reader for reader, _ in given] == ["loads", "decode", "raw_decode", "classify"]
    assert all("rate limit exceeded" in held for _, held in given)
    # Hidden fields too, and everything is in place by the one classification.
    assert "Retry-After:5" in given[-1][1] and result.provider_fp in given[-1][1]
    given.clear()
    with pytest.raises(ValueError):
        json.loads('{"broken": ')
    assert ("JSONDecodeError", '{"broken": ') in [
        (name, held.split("\n")[0]) for name, held in given
    ]
    given.clear()
    result_builder.normalize_diagnostic("text")
    result_builder.stated_signals("text")
    email.utils.parsedate_to_datetime("Mon, 28 Dec 2026 00:00:00 GMT")
    readers = {reader for reader, _ in given}
    assert {"normalize_diagnostic", "stated_signals", "parsedate_to_datetime"} <= readers


@pytest.mark.parametrize("levels", [0, 1, 2, 3, 4])
@pytest.mark.parametrize(
    "number", ["9.07318426e8", "90.7318426E+7", "0.907318426e9", "907318426.0", "907318426"]
)
def test_number_that_spells_the_key_inside_nested_json_is_never_decoded(
    endpoint, given, number, levels
):
    # The last audit: a decoder in front of the classifier read this number out
    # of JSON inside a string, and wrote it back as the key.
    said = '{"retry_after": ' + number + "}"
    for _ in range(levels):
        said = json.dumps({"inner": said})
    for message in (said, f"rate limit exceeded: {said}"):
        given.clear()
        result = _echo(endpoint, 429, message, SHORT_DIGIT_KEY)

        assert [reader for reader, _ in given] == ["loads", "decode", "raw_decode", "classify"]
        for reader, held in given:
            assert SHORT_DIGIT_KEY not in held and number not in held, reader
        _assert_keyless(result, SHORT_DIGIT_KEY)
        verdict = classify(result, subprocess_env={KEY_ENV: SHORT_DIGIT_KEY})
        assert (verdict.code, verdict.retry) == ("spend_cap", False)


@pytest.mark.parametrize(
    "header",
    [
        SHORT_DIGIT_KEY,
        f" {SHORT_DIGIT_KEY} ",
        f"0{SHORT_DIGIT_KEY}",
        "9.07318426e8",
        f"{SHORT_DIGIT_KEY}.0",
        "".join(f"%{ord(ch):02x}" for ch in SHORT_DIGIT_KEY),
        f"Mon, 28 Dec 2026 00:00:00 GMT {SHORT_DIGIT_KEY}",
    ],
)
def test_retry_after_that_holds_the_key_is_dropped_and_never_retried(endpoint, given, header):
    endpoint.script.answer(429, THROTTLED, Retry_After=header)
    result = _executor(endpoint).dispatch(_keyed_task(SHORT_DIGIT_KEY))

    # Classified once, and without the key: not with it first and then again.
    assert [reader for reader, _ in given] == ["loads", "decode", "raw_decode", "classify"]
    for reader, held in given:
        assert SHORT_DIGIT_KEY not in held and "Retry-After" not in held, reader
    assert result.error.startswith("unrecognized failed: class=spend_cap ")
    _assert_keyless(result, SHORT_DIGIT_KEY)
    assert not classify(result, subprocess_env={KEY_ENV: SHORT_DIGIT_KEY}).retry
    assert retry_after_seconds(result) is None


@pytest.mark.parametrize(
    ("status", "body", "calls"),
    [
        (200, OK_BODY, 0),
        # An HTTP failure, whatever its body is.
        (400, {"error": {"message": "messages: field required"}}, 1),
        (401, {"error": {"message": "bad key"}}, 1),
        (403, b"", 1),
        (404, b"404 page not found", 1),
        (429, THROTTLED, 1),
        (429, {**THROTTLED, "retry_after": 5}, 1),
        (429, {"error": {"message": "rate limit exceeded, retry after 5 seconds"}}, 1),
        (429, {"error": {"message": '{"retry_after": 5}'}}, 1),
        (429, {"error": {"message": f"rate limit exceeded for {KEY_MARK}"}}, 1),
        (429, b"<html>slow down</html>", 1),
        (500, b"", 1),
        (503, {"error": {"message": "overloaded"}}, 1),
        # A 200 whose body states a failure, or cannot be read.
        (200, {"error": {"message": "invalid model"}}, 1),
        (200, {"message": "invalid api key", "choices": []}, 1),
        (200, b"not json", 1),
        # What the adapter itself refuses is reported in its own words.
        (200, {"choices": []}, 0),
        (200, {"choices": [_choice(KEY_MARK)]}, 0),
        (204, b"", 0),
        (302, b"", 0),
    ],
)
def test_failure_is_classified_once_and_a_completion_never(endpoint, given, status, body, calls):
    endpoint.script.answer(status, body, Retry_After="5")
    result = _executor(endpoint).dispatch(_keyed_task())

    assert _classified(given) == calls
    assert result.success == (body is OK_BODY)
    assert calls == 0 or result.error.startswith("unrecognized failed: class=")
    # Nothing reads provider text a second time.
    readers = [reader for reader, _ in given]
    assert readers.count("loads") <= 1
    assert not {"normalize_diagnostic", "stated_signals", "parsedate_to_datetime"} & {*readers}
    if calls:
        # What it was classified from is what the result still says.
        verdict = classify(result)
        assert f"class={verdict.code} " in result.error
        digest = raw_digest(result.diagnostic_signals, result.diagnostic_stated)
        assert (result.provider_len, result.provider_fp) == digest


def _safe(
    body: str | bytes, key: str = "", *retry_after: str, status: int = 200
) -> openai_compat.SafeResponse:
    """What crosses the boundary of a body that arrived whole."""
    raw = body.encode(errors="surrogatepass") if isinstance(body, str) else body
    return openai_compat.sanitize_response(
        openai_compat._HttpReply(status, raw, "complete", retry_after), key
    )


def _plain(value: object) -> object:
    """A sanitized document as dicts and lists, its numbers as they are written."""
    if isinstance(value, openai_compat._Object):
        return {name: _plain(item) for name, item in value.pairs}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return float(value.lexeme) if isinstance(value, openai_compat._Number) else value


def test_safe_response_is_immutable_and_holds_nothing_raw():
    body = {"error": {"message": f"sent {FAKE_KEY}", "n": [1, [2.5, None]]}, FAKE_KEY: FAKE_KEY}
    safe = _safe(json.dumps(body), FAKE_KEY, "12", status=429)

    assert _plain(safe.document) == {
        "error": {"message": "sent [REDACTED]", "n": [1, [2.5, None]]},
        "[REDACTED]": "[REDACTED]",
    }
    assert (safe.status, safe.retry_after, safe.withheld) == (429, "12", False)
    assert FAKE_KEY not in repr(safe) and "b'" not in repr(safe)
    hash(safe)  # nothing in it, at any depth, can be changed
    with pytest.raises(dataclasses.FrozenInstanceError):
        safe.document = None
    for state in ("truncated", "timed_out", "broken"):
        reply = openai_compat._HttpReply(429, json.dumps(THROTTLED).encode(), state, ("5",))
        assert openai_compat.sanitize_response(reply, FAKE_KEY).document is None


def test_removing_the_key_neither_breaks_a_document_nor_repairs_one():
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
        '{"a": "#", "n": NaN}',
        '{"a": "#", "n": -Infinity}',
        '{"#": 1,}',
        "{'a': \"#\"}",
        '{"a": "#"} "#"',
        '{"a": "#"}}',
        '{"a": "#" "b"}',
        '["#"]',
        '"#"',
        "#",
    ):
        text = template.replace("#", DIGIT_KEY)
        assert _safe(text).document is None, template
        assert _safe(text, DIGIT_KEY).document is None, template
    for template, read in (
        ('{"a": "#", "b": 1.5}', {"a": "[REDACTED]", "b": 1.5}),
        ('{"a": "9.0731842650417e13"}', {"a": "[REDACTED]"}),  # it spells the key
        ('{"#": [null, {"#": "x#y"}]}', {"[REDACTED]": [None, {"[REDACTED]": "x[REDACTED]y"}]}),
        (
            '{"a": "\\ud83d\\ude00 # \\n\\" \\\\ caf\u00e9"}',
            {"a": '\U0001f600 [REDACTED] \n" \\ caf\u00e9'},
        ),
    ):
        assert _plain(_safe(template.replace("#", DIGIT_KEY), DIGIT_KEY).document) == read, template
    # A number has no part to cut out: the document goes.
    for template in ('{"a": #}', '{"a": -#.5e3}', '{"a": [{"b": 9.0731842650417e13}]}'):
        text = template.replace("#", DIGIT_KEY)
        assert _safe(text).document is not None, template
        safe = _safe(text, DIGIT_KEY)
        assert safe.document is None and safe.withheld, template


def test_key_that_spans_the_tokens_of_a_document_is_not_passed_on(given):
    # No string of these holds the key, and the text of the document does.
    for key, text in (
        ('ab","cd', '{"a": ["xab","cdx"]}'),
        ("7,8", '{"a": [7,8]}'),
        ('b\\"c', '{"a": "b\\"c"}'),
    ):
        assert key in text
        assert _safe(text, key).withheld and _safe(text, key).document is None
        assert given == []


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


def test_parser_failure_carries_nothing_of_the_document(given):
    for text in ('{"a": "' + QUOTE_KEY + '"}', '{"a": ' + "9" * 5000 + "", "{" * 100_000):
        assert _safe(text, QUOTE_KEY) == openai_compat.SafeResponse(200, "complete")
    assert all(QUOTE_KEY not in held for _, held in given)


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


def test_other_secrets_of_the_environment_are_redacted(endpoint):
    other = "another-credential-of-this-machine"
    task = _keyed_task()
    task.subprocess_env["OTHER_SERVICE_TOKEN"] = other

    endpoint.script.answer(500, {"error": {"message": f"upstream said {other}"}})
    failed = _executor(endpoint).dispatch(task)
    endpoint.script.answer(200, {"model": other, "choices": [_choice(f"PASS {other}")]})
    kept = _executor(endpoint).dispatch(task)
    endpoint.script.answer(200, {"choices": [_choice(other)]})
    nothing_left = _executor(endpoint).dispatch(task)

    assert _code(failed) == "capacity"
    assert kept.success and kept.summary == kept.raw_response == "PASS [REDACTED]"
    _assert_no_completion(nothing_left)
    for result in (failed, kept, nothing_left):
        assert other not in _everything(result)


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
    assert openai_compat._url_problem(url, key) == problem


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
        (THROTTLED_TEXT + b" insufficient_quota", "spend_cap"),
        (THROTTLED_TEXT[:-1] + b' "billing hard limit reached"', "spend_cap"),
        (b'{"error": {"message": "rate limit exceeded \xff invalid api key"}}', "spend_cap"),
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


@pytest.mark.parametrize(
    "message",
    [
        # What providers say: numbers, model names, links and punctuation.
        "Rate limit reached for gpt-4o-mini on requests per min (RPM): Limit 3, Used 3, "
        "Requested 1. Please try again in 20s. Visit https://llm.example.test/account/billing "
        "to learn more.",
        "Rate limit reached for model `llama-3.1-70b` in organization `org_01hx402zz` on tokens "
        "per minute (TPM): Limit 6000, Used 5993, Requested 401k.",
        "Error code: 429 - Requests rate limit exceeded; retry after 30 seconds!",
        "rate_limit_exceeded: you can't send more than 60 requests per minute",
    ],
)
def test_429_in_the_words_of_a_provider_is_retried(endpoint, message):
    body = {"error": {"message": message, "type": "requests", "param": None, "code": "slow_down"}}
    result = _fail(endpoint, 429, body, Retry_After="20")
    verdict = classify(result)
    assert (verdict.code, verdict.retry) == ("rate_limit", True)
    assert retry_after_seconds(result) == 20


# Evidence that is left out of what the classifier reads, or that it could not
# read, beside a clean throttle.
UNREAD: dict[str, dict] = {
    "status-number": _throttle_with({"status": 401}),
    "status-number-deep": _throttle_with({"upstream": [{"http": {"code": 402}}]}),
    "status-number-in-the-error": {"error": {**THROTTLED["error"], "code": 403}},
    "status-text": _throttle_with({"upstream_status": "401"}),
    "status-in-prose": _throttle_with(message="rate limit exceeded (upstream answered 401)"),
    "status-in-json": _throttle_with({"debug": '{"status": 401}'}),
    "status-in-a-delay": _throttle_with({"retry_after": {"seconds": 5, "reason": "402 upstream"}}),
    "money": _throttle_with(message="rate limit exceeded, you have $0 left"),
    "money-in-another-currency": _throttle_with(message="rate limit exceeded, 5 \u20ac left"),
    "another-language": _throttle_with(message="rate limit exceeded \u4f59\u989d\u4e0d\u8db3"),
    "json-object": _throttle_with({"debug": '{"why": "slow"}'}),
    "json-list": _throttle_with({"debug": '["slow"]'}),
    "json-message": _throttle_with(message='{"message": "rate limit exceeded"}'),
    "json-in-prose": _throttle_with(message='rate limit exceeded: {"scope": "minute"}'),
    "backslash": _throttle_with({"debug": "slow\\u0020down"}),
    "percent-encoding": _throttle_with({"debug": "slow%20down"}),
    "html-reference": _throttle_with({"debug": "slow&nbsp;down"}),
    "placeholder": _throttle_with({"debug": "[REDACTED]"}),
    "json-after-a-link": _throttle_with({"debug": 'see https://a.test/x","code":"y"}'}),
    "too-long": _throttle_with({"debug": "slow down " * 10_000}),
}


@pytest.mark.parametrize("where", sorted(UNREAD))
def test_429_with_anything_unread_beside_its_throttle_is_never_retried(endpoint, where):
    for headers in ({}, {"Retry_After": "5"}):
        endpoint.script.requests.clear()
        result = _fail(endpoint, 429, UNREAD[where], **headers)
        verdict = classify(result)
        assert (verdict.code, verdict.retry) == ("spend_cap", False)
        assert result.opaque


def test_what_rules_a_retry_out_is_read_beside_text_that_is_not(endpoint):
    for body, code in (
        (_throttle_with({"debug": '{"code": "insufficient_quota"}'}), "credits_depleted"),
        (_throttle_with({"debug": "slow%20down", "why": "invalid api key"}), "auth_failure"),
        (_throttle_with({"retry_after": "billing hard limit reached"}), "spend_cap"),
        (_throttle_with({"insufficient_quota": True, "status": 401}), "credits_depleted"),
    ):
        endpoint.script.requests.clear()
        verdict = classify(_fail(endpoint, 429, body, Retry_After="5"))
        assert (verdict.code, verdict.retry) == (code, False)


DELAYS: dict[str, Callable[[int], dict]] = {
    "field": lambda n: _throttle_with({"retry_after": n}),
    "field-text": lambda n: _throttle_with({"Retry-After": f"{n} seconds"}),
    "field-in-the-error": lambda n: {"error": {**THROTTLED["error"], "retry-after": n}},
    "field-deep": lambda n: _throttle_with({"meta": [{"limits": {"retry_after_ms": float(n)}}]}),
    "object": lambda n: _throttle_with({"retry_after": {"seconds": n}}),
    "prose": lambda n: _throttle_with(message=f"rate limit exceeded, retry after {n} seconds"),
    "prose-header": lambda n: _throttle_with(message=f"rate limit exceeded (Retry-After: {n})"),
}


@pytest.mark.parametrize("shape", sorted(DELAYS))
def test_delay_in_a_body_is_never_honored(endpoint, shape):
    result = _fail(endpoint, 429, DELAYS[shape](30))
    assert classify(result).retry
    assert retry_after_seconds(result) is None
    endpoint.script.requests.clear()
    assert retry_after_seconds(_fail(endpoint, 429, DELAYS[shape](30), Retry_After="7")) == 7
    # One that reads like a refusal is taken for one: it is no throttle.
    for number in (401, 402, 403):
        endpoint.script.requests.clear()
        verdict = classify(_fail(endpoint, 429, DELAYS[shape](number), Retry_After="7"))
        assert (verdict.code, verdict.retry) == ("spend_cap", False)


@pytest.mark.parametrize(
    "header", ["soon", "", "-5", "1.5", "5s", "0x10", "9" * 10, "\u0665", "5, 5", "5;", "1e3"]
)
def test_retry_after_that_is_not_plain_seconds_is_dropped(raw_endpoint, header):
    reply = _http("429 Too Many Requests", THROTTLED_TEXT, f"Retry-After: {header}")
    result = _executor(raw_endpoint(reply)).dispatch(_keyed_task())
    assert _code(result) == "rate_limit"
    assert retry_after_seconds(result) is None
    assert "Retry-After" not in _everything(result)


def test_retry_after_as_an_http_date_is_dropped_unread(endpoint, given):
    result = _fail(endpoint, 429, THROTTLED, Retry_After="Mon, 28 Dec 2026 00:00:00 GMT")
    assert _code(result) == "rate_limit"
    assert retry_after_seconds(result) is None
    assert "parsedate_to_datetime" not in {reader for reader, _ in given}


def test_words_that_punctuation_keeps_apart_are_not_joined(endpoint):
    for apart in ("at this rate. Limit reached", "rate/limit", "rate: 5 limit", "rate\nlimit"):
        endpoint.script.requests.clear()
        result = _fail(endpoint, 429, {"error": {"message": apart}})
        assert not classify(result).retry, apart
        assert _code(result) == "spend_cap"


def test_classifier_is_given_plain_words_only(endpoint):
    body = _throttle_with(
        {"debug": 'a "b" {c: [1, 2.5]} <d>|e; f=g & h%20i \\u0041 \u4f59 https://x.test/j k'}
    )
    result = _fail(endpoint, 429, body, Retry_After="5")
    said = result.diagnostic_signals.removeprefix("HTTP 429")
    assert re.fullmatch(r"[A-Za-z_' \n\t-]+", said)
    stated = result.diagnostic_stated.removeprefix("HTTP 429").replace("Retry-After:5", "")
    assert re.fullmatch(r"[A-Za-z_' \n\t-]+", stated)
    assert "x.test" not in said and "rate limit exceeded" in said


def test_fingerprint_is_of_the_words_that_were_classified(endpoint):
    def fingerprint(message: str) -> str:
        endpoint.script.requests.clear()
        return _fail(endpoint, 400, {"error": {"message": message}}).provider_fp

    assert fingerprint("too long: 5000 of 4096") == fingerprint("too long: 7123 of 8192")
    assert fingerprint("too long") != fingerprint("too short")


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


def test_boundary_costs_no_more_than_the_body_is_long():
    key = "\\" * 60 + "KEY-0123456789"
    size = 1_000_000
    for body in (
        '{"a": "' + "\\\\" * size + '"}',
        '{"a": "' + "%5c" * size + '"}',
        '{"a": "' + "&am" * size + '"}',
        '{"a": "' + "9.0" * size + '"}',
        '{"a": "' + "\\u005c" * (size // 2) + '"}',
        '{"a": ' + "9" * size + "}",
        '{"a": "' + "x" * size,  # a string that never ends
        '{"a": ' + "[" * size,
        "{" + '"k": 1, ' * (size // 2) + '"k": 1}',
        '{"a": [' + "0, " * size + "0]}",
    ):
        for one in (key, DIGIT_KEY):
            began = time.monotonic()
            _safe(body, one)
            assert time.monotonic() - began < 5, body[:20]


def test_document_keeps_every_occurrence_in_order():
    safe = _safe('{"a": 1, "b": {"a": 2, "a": 2}, "a": true, "a": 1.0, "a__dup1": 9}')
    number = openai_compat._Number

    assert safe.repeated
    assert safe.document.all("a") == [number("1"), True, number("1.0")]
    assert safe.document.all("a__dup1") == [number("9")]
    assert openai_compat._one(safe.document, "a") is None  # 1, 1.0 and true are three values
    assert openai_compat._one(openai_compat._one(safe.document, "b"), "a") == number("2")
    assert not _safe('{"a": 1, "b": {"a": 2}}').repeated
    assert _safe('{"a": 1}' * 2).document is None
    at_limit = ", ".join(['"k": 1'] * (openai_compat._MAX_REPEATED_NAMES + 1))
    assert _safe("{" + at_limit + "}").document is not None
    assert _safe("{" + at_limit + ', "k": 1}').document is None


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

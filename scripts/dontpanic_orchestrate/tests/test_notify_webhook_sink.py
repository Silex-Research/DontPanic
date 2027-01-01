"""Status webhook sink: configuration, payload, retries and diagnostics (#183).

Deliveries go to a recording receiver on 127.0.0.1. The journey through a real
plan is in ``test_status_webhook_journey.py``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import socket
import ssl
import threading
import types
import urllib.error
import urllib.request
from typing import Any

import pytest

from dontpanic_orchestrate import notify_webhook
from dontpanic_orchestrate.decision_brief import BriefStatus, DecisionBrief
from dontpanic_orchestrate.notify_event import NotifyEvent
from dontpanic_orchestrate.tests._status_receiver import (
    DRIP,
    FILE_ENV,
    HANG,
    LOSE_ACK,
    configure,
    receiver,
    unused_url,
)
from dontpanic_orchestrate.tests._timing import WAIT_SECONDS, wait_until

PLAN_ID = "2026-12-30-901-feat-status-webhook"
WHEN = dt.datetime(2026, 12, 30, 9, 15, 30, 250_000, tzinfo=dt.timezone(dt.timedelta(hours=-7)))
AWS_KEY = "AKIA" + "Q7ZXCV2BNM4LKJH8"


SHIPPED = {
    name: getattr(notify_webhook, name)
    for name in ("ATTEMPT_WAITS", "ATTEMPT_TIMEOUT_SECONDS", "DEADLINE_SECONDS")
}


@pytest.fixture(autouse=True)
def _quick_and_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.delenv("JARVIS_NOTIFY_DISABLE", raising=False)
    monkeypatch.delenv(notify_webhook.DISABLE_ENV, raising=False)
    monkeypatch.setattr(notify_webhook, "ATTEMPT_WAITS", (0.0, 0.01, 0.01))
    # Generous, so a busy machine cannot fail a test that is not about time.
    monkeypatch.setattr(notify_webhook, "ATTEMPT_TIMEOUT_SECONDS", WAIT_SECONDS)
    monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", WAIT_SECONDS)


def _pause(**overrides: Any) -> NotifyEvent:
    fields: dict[str, Any] = {
        "kind": "gate_paused",
        "severity": "action_required",
        "plan_id": PLAN_ID,
        "feature_id": "F001",
        "body": "Gate pause",
        "timestamp": WHEN,
        "inbox_event": "gate_hit",
        "technical_metadata": {"pending_gates": "on_escalation, pre_merge", "stage": "upfront"},
    }
    return NotifyEvent(**(fields | overrides))


def _signoff(**overrides: Any) -> NotifyEvent:
    fields: dict[str, Any] = {
        "kind": "signoff",
        "severity": "info",
        "plan_id": PLAN_ID,
        "feature_id": "F001",
        "body": "signed_off",
        "timestamp": WHEN,
        "inbox_event": "volley_terminal",
        "technical_metadata": {"final_status": "signed_off", "rounds": 1},
    }
    return NotifyEvent(**(fields | overrides))


# ───────────────────────── payload ─────────────────────────


def test_gate_pause_and_signoff_payloads_are_exactly_the_documented_fields() -> None:
    pause, signoff = _pause(), _signoff()
    assert notify_webhook.build_payload(pause) == {
        "schema_version": "1.0",
        "event_id": pause.occurrence_id,
        "event_type": "gate_paused",
        "occurred_at": "2026-12-30T16:15:30.250Z",
        "plan_id": PLAN_ID,
        "feature_id": "F001",
        "stage": "upfront",
        "gates": ["on_escalation", "pre_merge"],
    }
    assert notify_webhook.build_payload(signoff) == {
        "schema_version": "1.0",
        "event_id": signoff.occurrence_id,
        "event_type": "signoff_complete",
        "occurred_at": "2026-12-30T16:15:30.250Z",
        "plan_id": PLAN_ID,
        "feature_id": "F001",
        "signoff_scope": "feature",
        "final_status": "signed_off",
    }


@pytest.mark.parametrize("make", [_pause, _signoff])
def test_nothing_outside_the_allowlist_reaches_the_receiver(
    make: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    private = "PRIVATE"
    metadata = dict(make().technical_metadata)
    event = make(
        body=f"{private} body",
        evidence_uri=f"/{private}/INBOX.md",
        subtype=private,
        breaker_kind=private,
        feature_display_name=private,
        aggregate_class=private,
        target_env=private,
        target_project=private,
        technical_metadata=metadata | {"gate": private, "command": private, private: private},
        decision_brief=DecisionBrief(
            what_changes=private,
            user_impact=private,
            affected_audience=private,
            decision_consequence=private,
            reversible=False,
            status=BriefStatus.DECLARED,
            surfaces=(private,),
        ),
    )
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(event) is True
    (request,) = hook.requests
    assert private not in request["raw"].decode() + json.dumps(request["headers"])
    assert request["body"] == notify_webhook.build_payload(event)
    assert request["key"] == event.occurrence_id
    assert request["headers"]["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    "value", ["waiting for legal", "/srv/work/plan", "someone@example.com", AWS_KEY, "a\nb"]
)
def test_a_value_that_is_not_a_plain_identifier_is_redacted(value: str) -> None:
    payload = notify_webhook.build_payload(
        _pause(
            plan_id=value,
            feature_id=value,
            technical_metadata={"pending_gates": f"{value}, pre_merge", "stage": value},
        )
    )
    assert payload is not None
    assert payload["plan_id"] == payload["feature_id"] == payload["stage"] == "[REDACTED]"
    assert payload["gates"] == ["[REDACTED]", "pre_merge"]


def test_synthetic_gate_names_are_sent_as_they_are() -> None:
    gates = ["breaker:no_progress", "defer:quota_threshold", f"pre_resume_after_child:{PLAN_ID}"]
    payload = notify_webhook.build_payload(
        _pause(technical_metadata={"pending_gates": ", ".join(gates)})
    )
    assert payload is not None
    assert payload["gates"] == gates
    assert payload["stage"] is None


@pytest.mark.parametrize(
    "event",
    [
        _signoff(kind="volley_terminal", technical_metadata={"final_status": "blocked"}),
        _signoff(kind="volley_terminal"),
        _signoff(technical_metadata={"final_status": "blocked"}),
        _signoff(technical_metadata={}),
        _signoff(inbox_event=None),
        _signoff(feature_id=None),
        _signoff(kind="volley_start", inbox_event="volley_start"),
        _pause(technical_metadata={"stage": "upfront"}),
        _pause(inbox_event="breaker_tripped"),
        _pause(kind="breaker_tripped", evidence_uri="INBOX.md", severity="escalation"),
    ],
    ids=lambda event: f"{event.kind}-{event.inbox_event}-{event.technical_metadata}",
)
def test_every_other_event_is_ignored(
    event: NotifyEvent, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(event) is False
    assert hook.requests == []
    assert capsys.readouterr().err == ""


# ───────────────────────── configuration ─────────────────────────


def test_off_and_silent_until_a_file_is_set(capsys: pytest.CaptureFixture[str]) -> None:
    assert notify_webhook.notify(_pause()) is False
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("name", [notify_webhook.DISABLE_ENV, "JARVIS_NOTIFY_DISABLE"])
@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_either_switch_turns_the_sink_off(
    name: str, value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        monkeypatch.setenv(name, value)
        assert notify_webhook.notify(_pause()) is False
        assert hook.requests == []
        monkeypatch.setenv(name, "0")
        assert notify_webhook.notify(_pause()) is True
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "url",
    [
        "synthetic-status-marker",
        "ftp://example.invalid/synthetic-status-marker",
        "file:///etc/synthetic-status-marker",
        "https:///synthetic-status-marker",
        "https://user:synthetic-status-marker@example.invalid/",
        "https://synthetic-status-marker@example.invalid/",
        "https://example.invalid:synthetic-status-marker/",
        "https://example.invalid:0/synthetic-status-marker",
        "https://example.invalid/a synthetic-status-marker",
        "http://[synthetic-status-marker/",
    ],
)
def test_an_unusable_url_is_reported_without_quoting_it(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(monkeypatch, url)
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *a: pytest.fail("no attempt may be made")
    )
    assert notify_webhook.notify(_pause()) is False
    err = capsys.readouterr().err
    assert err == f"[notify_webhook] Invalid {FILE_ENV} configuration.\n"
    assert "synthetic-status-marker" not in err


def test_configure_after_import_replace_rotate_and_remove(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with receiver() as first, receiver() as second:
        path = configure(monkeypatch, first.url)
        assert notify_webhook.notify(_pause())
        other = configure(monkeypatch, second.url, "other.json")
        assert notify_webhook.notify(_signoff())
        monkeypatch.setenv(FILE_ENV, str(path))
        other.replace(path)
        assert notify_webhook.notify(_pause())
        path.unlink()
        assert not notify_webhook.notify(_signoff())
        assert len(capsys.readouterr().err.splitlines()) == 1
        monkeypatch.delenv(FILE_ENV)
        assert not notify_webhook.notify(_pause())
        assert capsys.readouterr().err == ""
    assert [b["event_type"] for b in first.bodies] == ["gate_paused"]
    assert [b["event_type"] for b in second.bodies] == ["signoff_complete", "gate_paused"]


def test_rotation_during_retry_applies_only_to_the_next_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with receiver(LOSE_ACK) as first, receiver() as second:
        path = configure(monkeypatch, first.url)
        first.observe = lambda body: path.write_text(json.dumps({"webhook_url": second.url}))
        event = _pause()
        assert notify_webhook.notify(event)
        assert notify_webhook.notify(_signoff())
    assert [r["key"] for r in first.requests] == [event.occurrence_id] * 2
    assert len({r["raw"] for r in first.requests}) == 1
    assert [b["event_type"] for b in second.bodies] == ["signoff_complete"]


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "relative",
        "directory",
        "fifo",
        "unreadable",
        "oversize",
        "repository",
        "malformed",
        "encoding",
        "array",
        "absent-field",
        "wrong-type",
        "empty",
    ],
)
def test_bad_file_is_reported_once_without_disclosing_anything(
    case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with receiver() as hook:
        path = configure(monkeypatch, hook.url, "private-example.json")
        if case == "missing":
            path.unlink()
        elif case == "relative":
            monkeypatch.chdir(path.parent)
            monkeypatch.setenv(FILE_ENV, path.name)
        elif case == "directory":
            monkeypatch.setenv(FILE_ENV, str(path.parent))
        elif case == "fifo":
            path.unlink()
            os.mkfifo(path)
        elif case == "unreadable":
            original_open = os.open

            def guarded_open(file: Any, flags: int, *args: Any, **kwargs: Any) -> int:
                if file == str(path):
                    raise PermissionError("synthetic-status-marker")
                return original_open(file, flags, *args, **kwargs)

            monkeypatch.setattr(os, "open", guarded_open)
        elif case == "oversize":
            path.write_text(path.read_text() + " " * 16384)
        elif case == "repository":
            (path.parent / ".git").mkdir()
        else:
            path.write_bytes(
                {
                    "malformed": b'{"synthetic-status-marker":',
                    "encoding": b"\xff",
                    "array": b"[]",
                    "absent-field": b'{"other":"synthetic-status-marker"}',
                    "wrong-type": b'{"webhook_url":123}',
                    "empty": b'{"webhook_url":""}',
                }[case]
            )
        assert not notify_webhook.notify(_pause())
    assert hook.requests == []
    assert capsys.readouterr().err == f"[notify_webhook] Invalid {FILE_ENV} configuration.\n"


def test_only_enabled_eligible_events_read_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = []
    monkeypatch.setenv(FILE_ENV, "/example/private.json")
    monkeypatch.setattr(notify_webhook, "_read_url", lambda path: reads.append(path))
    for name in (notify_webhook.DISABLE_ENV, "JARVIS_NOTIFY_DISABLE"):
        monkeypatch.setenv(name, "1")
        assert not notify_webhook.notify(_pause())
        monkeypatch.delenv(name)
    assert not notify_webhook.notify(_signoff(feature_id=None))
    assert reads == []


def test_late_configuration_cannot_start_delivery(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    release = threading.Event()
    workers = []
    read_url = notify_webhook._read_url
    now = _stopped_clock(monkeypatch)

    def delayed(path: str) -> str:
        workers.append(threading.current_thread())
        release.wait(WAIT_SECONDS)
        now[0] += 1.0
        return read_url(path)

    monkeypatch.setattr(notify_webhook, "_read_url", delayed)
    monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", 0.2)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert not notify_webhook.notify(_pause())
        release.set()
        wait_until(lambda: workers, "configuration was never read")
        workers[0].join(WAIT_SECONDS)
        assert not workers[0].is_alive()
        assert hook.requests == []
    assert len(capsys.readouterr().err.splitlines()) == 1


# ───────────────────────── attempts ─────────────────────────


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, LOSE_ACK])
def test_a_transient_failure_is_retried_under_the_same_event_id(
    status: int | str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    event = _pause()
    with receiver(status, status) as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(event) is True
    assert [r["key"] for r in hook.requests] == [event.occurrence_id] * 3
    assert len({r["raw"] for r in hook.requests}) == 1
    assert list(hook.processed) == [event.occurrence_id]
    assert capsys.readouterr().err == ""


def test_three_failures_are_the_limit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    event = _signoff()
    with receiver(503, 429, 500) as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(event) is False
    assert len(hook.requests) == 3
    assert capsys.readouterr().err == (
        f"[notify_webhook] signoff_complete {event.occurrence_id} not confirmed: "
        "HTTP 503, HTTP 429, HTTP 500. INBOX.md has the event.\n"
    )


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308, 400, 401, 403, 404, 410, 413, 422])
def test_a_permanent_answer_stops_after_one_attempt(
    status: int, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with receiver(status) as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(_pause()) is False
    assert [r["method"] for r in hook.requests] == ["POST"], "a redirect must not be followed"
    err = capsys.readouterr().err
    assert f"HTTP {status}. " in err
    assert "synthetic-status-marker" not in err and "receiver-said-this" not in err


def test_an_unavailable_receiver_is_tried_three_times(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configure(monkeypatch, unused_url())
    assert notify_webhook.notify(_pause()) is False
    err = capsys.readouterr().err
    assert err.count("ConnectionRefusedError") == 3
    assert "synthetic-status-marker" not in err


def test_a_receiver_that_never_answers_times_out_each_attempt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(notify_webhook, "ATTEMPT_TIMEOUT_SECONDS", 0.2)
    event = _pause()
    with receiver(HANG, HANG, HANG) as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(event) is False
        wait_until(lambda: len(hook.requests) == 3, "the receiver saw fewer than three attempts")
    assert {r["key"] for r in hook.requests} == {event.occurrence_id}
    assert capsys.readouterr().err.count("TimeoutError") == 3


def test_a_receiver_that_drips_bytes_cannot_outlast_the_deadline(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Each byte restarts the socket timeout. Without an overall deadline this
    waits for the whole answer, which is a 200, and reports a delivery."""
    monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", 1.0)
    with receiver(DRIP) as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(_pause()) is False
        assert "not confirmed: no answer" in capsys.readouterr().err
        wait_until(lambda: hook.requests, "the receiver never saw the attempt")
    assert len(hook.requests) == 1


def test_an_https_url_gets_a_tls_handshake_and_no_plain_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notify_webhook, "ATTEMPT_WAITS", (0.0,))
    monkeypatch.setattr(notify_webhook, "ATTEMPT_TIMEOUT_SECONDS", 0.2)
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        configure(monkeypatch, f"https://127.0.0.1:{port}/synthetic-status-marker")
        assert notify_webhook.notify(_pause()) is False  # the listener never answers
        listener.settimeout(WAIT_SECONDS)
        connection, _ = listener.accept()
        with connection:
            sent = connection.recv(1 << 16)
    assert sent.startswith(b"\x16\x03"), "not a TLS handshake"
    assert b"synthetic-status-marker" not in sent and PLAN_ID.encode() not in sent


def _stopped_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The sender's time is the number in this list, so a slow machine cannot
    use up a deadline."""
    now = [100.0]
    clock = types.SimpleNamespace(sleep=lambda seconds: None, monotonic=lambda: now[0])
    monkeypatch.setattr(notify_webhook, "time", clock)
    return now


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("step", ["getaddrinfo", "create_connection"])
def test_a_connection_that_is_ready_too_late_sends_nothing(
    step: str, scheme: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The name is found, or the connection made, after notify() gave up."""
    gave_up = threading.Event()
    now = _stopped_clock(monkeypatch)
    on_time = getattr(socket, step)

    def late(*args: Any, **kwargs: Any) -> Any:
        result = on_time(*args, **kwargs)
        assert gave_up.wait(WAIT_SECONDS)
        now[0] += 1.0
        return result

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(WAIT_SECONDS)
        port = listener.getsockname()[1]
        configure(monkeypatch, f"{scheme}://127.0.0.1:{port}/synthetic-status-marker")
        monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(socket, step, late)
        assert notify_webhook.notify(_pause()) is False
        assert "not confirmed: no answer" in capsys.readouterr().err
        gave_up.set()
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(WAIT_SECONDS)
            assert connection.recv(1 << 16) == b"", "something was sent after the deadline"


def test_tls_finishing_after_the_deadline_sends_no_request(monkeypatch: pytest.MonkeyPatch) -> None:
    now = _stopped_clock(monkeypatch)
    handshakes = []

    def handshake(self: Any, sock: socket.socket, **kwargs: Any) -> socket.socket:
        handshakes.append(True)
        now[0] += WAIT_SECONDS + 1
        return sock

    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", handshake)
    with receiver() as hook:
        configure(monkeypatch, hook.url.replace("http:", "https:"))
        assert not notify_webhook.notify(_pause())
    assert handshakes == [True]
    assert hook.requests == []


def test_the_deadline_also_holds_between_two_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Headers and body are separate writes, and over https a handshake comes
    before both. Here time runs out during the first write."""
    connect = socket.create_connection
    now = _stopped_clock(monkeypatch)
    writes: list[float | None] = []

    class SlowSocket(socket.socket):
        def sendall(self, data: Any, *args: Any) -> None:
            writes.append(self.gettimeout())
            super().sendall(data, *args)
            now[0] += 6.0

    def slow_connect(*args: Any, **kwargs: Any) -> socket.socket:
        now[0] += 5.0
        return SlowSocket(fileno=connect(*args, **kwargs).detach())

    monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", 10.0)
    monkeypatch.setattr(socket, "create_connection", slow_connect)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert notify_webhook.notify(_pause()) is False
        assert hook.requests == []
    assert writes == [5.0], "one write, allowed to take no longer than what was left"


def _run_attempts(monkeypatch: pytest.MonkeyPatch, *, each_takes: float) -> tuple[list, list, list]:
    """Drive the attempt loop on a fake clock with the shipped limits."""
    for name, value in SHIPPED.items():
        monkeypatch.setattr(notify_webhook, name, value)
    now = [100.0]
    waits: list[float] = []
    timeouts: list[float] = []
    outcomes: list[str] = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        now[0] += seconds

    def post(
        url: str, body: bytes, event_id: str, timeout: float, deadline: float
    ) -> tuple[str, bool]:
        timeouts.append(timeout)
        now[0] += min(each_takes, timeout)
        return "HTTP 503", True

    monkeypatch.setattr(
        notify_webhook, "time", types.SimpleNamespace(sleep=sleep, monotonic=lambda: now[0])
    )
    monkeypatch.setattr(notify_webhook, "_post", post)
    notify_webhook._deliver("u", b"", "id", 110.0, outcomes)
    assert now[0] <= 110.0
    return waits, timeouts, outcomes


def test_shipped_limits_back_off_and_fit_three_attempts_in_ten_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert SHIPPED["DEADLINE_SECONDS"] == 10.0
    assert _run_attempts(monkeypatch, each_takes=0.0) == (
        [0.0, 0.5, 1.0],
        [3.0, 3.0, 3.0],
        ["HTTP 503"] * 3,
    )
    # Three full timeouts and the waits would take 10.5 seconds, so the last
    # attempt gets what is left.
    assert _run_attempts(monkeypatch, each_takes=99.0)[1] == [3.0, 3.0, 2.5]


def test_no_attempt_starts_after_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    outcomes: list[str] = []
    monkeypatch.setattr(notify_webhook, "_post", lambda *a: pytest.fail("too late to send"))
    notify_webhook._deliver("u", b"", "id", notify_webhook.time.monotonic(), outcomes)
    assert outcomes == []


@pytest.mark.parametrize(
    ("error", "attempts"),
    [
        (urllib.error.URLError(ssl.SSLCertVerificationError("synthetic-status-marker")), 1),
        (urllib.error.URLError(ConnectionResetError("synthetic-status-marker")), 3),
        (urllib.error.URLError(OSError("name lookup failed for synthetic-status-marker")), 3),
        (ValueError("synthetic-status-marker"), 1),
    ],
    ids=["untrusted-certificate", "reset", "lookup", "not-a-transport-error"],
)
def test_only_transport_errors_that_can_pass_are_retried(
    error: Exception,
    attempts: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[int] = []

    def open_(*args: Any, **kwargs: Any) -> None:
        calls.append(1)
        raise error

    configure(monkeypatch, "https://example.invalid/synthetic-status-marker")
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *a: types.SimpleNamespace(open=open_)
    )
    assert notify_webhook.notify(_pause()) is False
    assert len(calls) == attempts
    assert "synthetic-status-marker" not in capsys.readouterr().err


def test_a_broken_stderr_does_not_turn_a_failed_delivery_into_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(text: str) -> int:
        raise BrokenPipeError

    configure(monkeypatch, unused_url())
    monkeypatch.setattr("sys.stderr", types.SimpleNamespace(write=broken, flush=lambda: None))
    try:
        result: object = notify_webhook.notify(_pause())
    except BrokenPipeError as exc:
        result = exc
    monkeypatch.undo()
    assert result is False


# ───────────────────────── duplicates ─────────────────────────


def test_a_repeated_send_is_one_occurrence_and_a_repeated_pause_is_two(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, second = _pause(), _pause()
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        for event in (first, first, second):
            assert notify_webhook.notify(event) is True
    assert [r["key"] for r in hook.requests] == [
        first.occurrence_id,
        first.occurrence_id,
        second.occurrence_id,
    ]
    assert [b["event_id"] for b in hook.bodies] == [r["key"] for r in hook.requests]
    assert list(hook.processed) == [first.occurrence_id, second.occurrence_id]

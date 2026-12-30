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
import subprocess
import sys
import threading
import types
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from dontpanic_orchestrate import evidence_cli, notify_webhook
from dontpanic_orchestrate.decision_brief import BriefStatus, DecisionBrief
from dontpanic_orchestrate.execution_environment import ExecutionEnvironment
from dontpanic_orchestrate.notify_event import NotifyEvent
from dontpanic_orchestrate.subprocess_runner import run_subprocess
from dontpanic_orchestrate.tests._status_receiver import (
    DRIP,
    HANG,
    LOSE_ACK,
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
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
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
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
        assert notify_webhook.notify(event) is False
    assert hook.requests == []
    assert capsys.readouterr().err == ""


# ───────────────────────── configuration ─────────────────────────


def test_off_and_silent_until_a_url_is_set(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(notify_webhook.URL_ENV, raising=False)
    assert notify_webhook.notify(_pause()) is False
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("name", [notify_webhook.DISABLE_ENV, "JARVIS_NOTIFY_DISABLE"])
@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_either_switch_turns_the_sink_off(
    name: str, value: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with receiver() as hook:
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
        monkeypatch.setenv(name, value)
        assert notify_webhook.notify(_pause()) is False
        assert hook.requests == []
        monkeypatch.setenv(name, "0")
        assert notify_webhook.notify(_pause()) is True
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "url",
    [
        "url-secret",
        "ftp://example.invalid/url-secret",
        "file:///etc/url-secret",
        "https:///url-secret",
        "https://user:url-secret@example.invalid/",
        "https://url-secret@example.invalid/",
        "https://example.invalid:url-secret/",
        "https://example.invalid:0/url-secret",
        "https://example.invalid/a url-secret",
        "http://[url-secret/",
    ],
)
def test_an_unusable_url_is_reported_without_quoting_it(
    url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(notify_webhook.URL_ENV, url)
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *a: pytest.fail("no attempt may be made")
    )
    assert notify_webhook.notify(_pause()) is False
    err = capsys.readouterr().err
    assert notify_webhook.URL_ENV in err
    assert "url-secret" not in err


# ───────────────────────── child processes ─────────────────────────

SHOW_ENVIRONMENT = [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"]


def _volley_child(cwd: Path) -> bytes:
    """How a volley starts its verification command, and what it gives agents."""
    with ExecutionEnvironment(plan_id=PLAN_ID) as env:
        return subprocess.run(
            SHOW_ENVIRONMENT, env=env.subprocess_env(), cwd=cwd, capture_output=True, check=True
        ).stdout


@pytest.mark.parametrize(
    "start",
    [
        pytest.param(_volley_child, id="volley"),
        # Goal audits, sufficiency audits and design reviews pass no environment.
        pytest.param(lambda cwd: run_subprocess(SHOW_ENVIRONMENT, cwd=cwd).stdout, id="agent"),
        pytest.param(
            lambda cwd: run_subprocess(SHOW_ENVIRONMENT, cwd=cwd, env=dict(os.environ)).stdout,
            id="agent-with-an-environment",
        ),
        pytest.param(
            lambda cwd: evidence_cli._run_command(SHOW_ENVIRONMENT, cwd, 60)[1], id="evidence-run"
        ),
    ],
)
def test_child_processes_do_not_get_the_url_and_the_sender_does(
    start: Callable[[Path], bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with receiver() as hook:
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
        monkeypatch.setenv("SOMETHING_ELSE", "kept")
        seen = start(tmp_path).decode()
        assert notify_webhook.notify(_pause()) is True
    assert json.loads(seen).get("SOMETHING_ELSE") == "kept"
    assert notify_webhook.URL_ENV not in seen
    assert "url-secret" not in seen


# ───────────────────────── attempts ─────────────────────────


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, LOSE_ACK])
def test_a_transient_failure_is_retried_under_the_same_event_id(
    status: int | str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    event = _pause()
    with receiver(status, status) as hook:
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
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
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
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
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
        assert notify_webhook.notify(_pause()) is False
    assert [r["method"] for r in hook.requests] == ["POST"], "a redirect must not be followed"
    err = capsys.readouterr().err
    assert f"HTTP {status}. " in err
    assert "url-secret" not in err and "receiver-said-this" not in err


def test_an_unavailable_receiver_is_tried_three_times(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(notify_webhook.URL_ENV, unused_url())
    assert notify_webhook.notify(_pause()) is False
    err = capsys.readouterr().err
    assert err.count("ConnectionRefusedError") == 3
    assert "url-secret" not in err


def test_a_receiver_that_never_answers_times_out_each_attempt(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(notify_webhook, "ATTEMPT_TIMEOUT_SECONDS", 0.2)
    event = _pause()
    with receiver(HANG, HANG, HANG) as hook:
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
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
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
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
        monkeypatch.setenv(notify_webhook.URL_ENV, f"https://127.0.0.1:{port}/url-secret")
        assert notify_webhook.notify(_pause()) is False  # the listener never answers
        listener.settimeout(WAIT_SECONDS)
        connection, _ = listener.accept()
        with connection:
            sent = connection.recv(1 << 16)
    assert sent.startswith(b"\x16\x03"), "not a TLS handshake"
    assert b"url-secret" not in sent and PLAN_ID.encode() not in sent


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
        monkeypatch.setenv(notify_webhook.URL_ENV, f"{scheme}://127.0.0.1:{port}/url-secret")
        monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", 0.2)
        monkeypatch.setattr(socket, step, late)
        assert notify_webhook.notify(_pause()) is False
        assert "not confirmed: no answer" in capsys.readouterr().err
        gave_up.set()
        connection, _ = listener.accept()
        with connection:
            connection.settimeout(WAIT_SECONDS)
            assert connection.recv(1 << 16) == b"", "something was sent after the deadline"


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
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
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
        (urllib.error.URLError(ssl.SSLCertVerificationError("url-secret")), 1),
        (urllib.error.URLError(ConnectionResetError("url-secret")), 3),
        (urllib.error.URLError(OSError("name lookup failed for url-secret")), 3),
        (ValueError("url-secret"), 1),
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

    monkeypatch.setenv(notify_webhook.URL_ENV, "https://example.invalid/url-secret")
    monkeypatch.setattr(
        urllib.request, "build_opener", lambda *a: types.SimpleNamespace(open=open_)
    )
    assert notify_webhook.notify(_pause()) is False
    assert len(calls) == attempts
    assert "url-secret" not in capsys.readouterr().err


def test_a_broken_stderr_does_not_turn_a_failed_delivery_into_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(text: str) -> int:
        raise BrokenPipeError

    monkeypatch.setenv(notify_webhook.URL_ENV, unused_url())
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
        monkeypatch.setenv(notify_webhook.URL_ENV, hook.url)
        for event in (first, first, second):
            assert notify_webhook.notify(event) is True
    assert [r["key"] for r in hook.requests] == [
        first.occurrence_id,
        first.occurrence_id,
        second.occurrence_id,
    ]
    assert [b["event_id"] for b in hook.bodies] == [r["key"] for r in hook.requests]
    assert list(hook.processed) == [first.occurrence_id, second.occurrence_id]

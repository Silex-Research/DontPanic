"""Status webhook sink: POST gate pauses and feature signoffs to one receiver.

Off until ``DONTPANIC_STATUS_WEBHOOK_FILE`` is set.
``DONTPANIC_STATUS_WEBHOOK_DISABLE=1`` silences this sink and
``JARVIS_NOTIFY_DISABLE=1`` silences all of them.

Only two events are sent. ``gate_paused`` is a pause that names the gates an
operator must clear. ``signoff_complete`` is one feature whose signoff file is
already written; it never means the whole plan is finished. Every other event,
unsuccessful volleys included, is ignored here.

:func:`build_payload` is the whole wire format. It copies named fields and
nothing else, so event bodies, decision briefs, commands, evidence locations
and metadata cannot reach the receiver.

Delivery is advisory. It makes at most three attempts within
``DEADLINE_SECONDS`` and then gives up. Supervisor events remain in INBOX.md
and finalizer signoffs remain in the plan's audit directory. All attempts
carry the event's ``occurrence_id``, so a receiver that saw one of them can
ignore the rest. Only the delivery worker reads the private URL. Child processes
can inherit the file reference and nested runs can send their own events.

The receiver's side of the contract is in ``docs/ECOSYSTEM.md``.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import http.client
import json
import os
import re
import ssl
import stat
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from dontpanic_orchestrate.secret_patterns import SECRET_REGEXES

if TYPE_CHECKING:
    from dontpanic_orchestrate.notify_event import NotifyEvent

FILE_ENV: Final[str] = "DONTPANIC_STATUS_WEBHOOK_FILE"
_MAX_CONFIG_BYTES = 16 * 1024
DISABLE_ENV: Final[str] = "DONTPANIC_STATUS_WEBHOOK_DISABLE"
_GLOBAL_DISABLE_ENV: Final[str] = "JARVIS_NOTIFY_DISABLE"

SCHEMA_VERSION: Final[str] = "1.0"
IDEMPOTENCY_HEADER: Final[str] = "Idempotency-Key"

# One entry per attempt: the wait before it.
ATTEMPT_WAITS: Final[tuple[float, ...]] = (0.0, 0.5, 1.0)
ATTEMPT_TIMEOUT_SECONDS: Final[float] = 3.0
DEADLINE_SECONDS: Final[float] = 10.0

_DELIVERED: Final[str] = "delivered"
_REDACTED: Final[str] = "[REDACTED]"
# Plan, feature, gate and stage names. Prose, paths and addresses do not fit.
_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Fail on a redirect. Following one would drop the body and could report
    success for a page the operator never configured."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class _Connection(http.client.HTTPConnection):
    """Sends nothing once ``deadline`` has passed. Name lookup has no timeout and
    connecting has one per address, so a connection can be ready too late."""

    deadline: float

    def _check_deadline(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(min(self.timeout, remaining))

    def connect(self) -> None:
        super().connect()
        self._check_deadline()

    def send(self, data: Any) -> None:
        if self.sock is None:
            self.connect()
        self._check_deadline()
        super().send(data)


class _TLSConnection(http.client.HTTPSConnection, _Connection):
    """In this order, the check in ``_Connection.connect`` precedes the handshake."""


class _Handler(urllib.request.HTTPHandler, urllib.request.HTTPSHandler):
    """Opens http and https URLs with the connections above."""

    def __init__(self, deadline: float) -> None:
        super().__init__()
        self._deadline = deadline

    def _connection(self, kind: type[_Connection], host: str, **kwargs: Any) -> _Connection:
        connection = kind(host, **kwargs)
        connection.deadline = self._deadline
        return connection

    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(partial(self._connection, _Connection), req)

    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(partial(self._connection, _TLSConnection), req)


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes"}


def _say(message: str) -> None:
    # A closed stderr must not turn a failed delivery into a failed volley.
    with contextlib.suppress(OSError, ValueError):
        print(f"[notify_webhook] {message}", file=sys.stderr)


def _is_usable(url: str) -> bool:
    if any(c.isspace() or not c.isprintable() for c in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
        return (
            parsed.scheme in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.port != 0  # reading .port raises on a malformed one
        )
    except ValueError:
        return False


def _read_url(reference: str) -> str:
    path = Path(reference)
    if not path.is_absolute():
        raise ValueError
    path = path.resolve(strict=True)
    if not path.is_file() or any((parent / ".git").exists() for parent in path.parents):
        raise ValueError

    # A FIFO substituted between stat and open must not strand the worker.
    with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NONBLOCK)) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError
        data = source.read(_MAX_CONFIG_BYTES + 1)
    if len(data) > _MAX_CONFIG_BYTES:
        raise ValueError
    config = json.loads(data.decode("utf-8"))
    url = config.get("webhook_url") if isinstance(config, dict) else None
    if not isinstance(url, str) or not _is_usable(url):
        raise ValueError
    return url


def _identifier(value: object) -> str | None:
    if not value:
        return None
    text = str(value)
    if not _IDENTIFIER_RE.fullmatch(text) or any(rx.search(text) for rx in SECRET_REGEXES):
        return _REDACTED
    return text


def build_payload(event: NotifyEvent) -> dict[str, Any] | None:
    """The complete JSON body for ``event``, or None when it is not sent."""
    facts = event.technical_metadata
    details: dict[str, Any]
    if event.kind == "gate_paused" and event.inbox_event == "gate_hit":
        gates = [g for g in str(facts.get("pending_gates") or "").split(", ") if g]
        if not gates:
            return None
        event_type = "gate_paused"
        details = {
            "stage": _identifier(facts.get("stage")),
            "gates": [_identifier(g) for g in gates],
        }
    elif (
        event.kind == "signoff"
        and (
            event.inbox_event == "volley_terminal"
            or (event.inbox_event is None and event.subtype == "finalize")
        )
        and facts.get("final_status") == "signed_off"
        and event.feature_id
    ):
        event_type = "signoff_complete"
        details = {"signoff_scope": "feature", "final_status": "signed_off"}
    else:
        return None
    occurred_at = event.timestamp.astimezone(dt.timezone.utc)
    return {
        "schema_version": SCHEMA_VERSION,
        "event_id": event.occurrence_id,
        "event_type": event_type,
        "occurred_at": occurred_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "plan_id": _identifier(event.plan_id),
        "feature_id": _identifier(event.feature_id),
        **details,
    }


def _post(
    url: str, body: bytes, event_id: str, timeout: float, deadline: float
) -> tuple[str, bool]:
    """Make one attempt. Returns its outcome, safe to print, and whether
    another attempt could help."""
    try:
        request = urllib.request.Request(  # noqa: S310 — scheme checked by _is_usable.
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "DontPanic-Status-Webhook/1.0",
                IDEMPOTENCY_HEADER: event_id,
            },
        )
        opener = urllib.request.build_opener(_NoRedirect, _Handler(deadline))
        with opener.open(request, timeout=timeout):
            return _DELIVERED, False
    except urllib.error.HTTPError as exc:
        exc.close()
        return f"HTTP {exc.code}", exc.code in {408, 429} or 500 <= exc.code < 600
    except Exception as exc:  # noqa: BLE001 — name the type only: messages can quote the URL.
        reason = getattr(exc, "reason", None)
        cause = reason if isinstance(reason, Exception) else exc
        permanent = isinstance(cause, (ssl.SSLCertVerificationError, http.client.InvalidURL))
        transport = isinstance(cause, (OSError, http.client.HTTPException))
        return type(cause).__name__, transport and not permanent


def _deliver(url: str, body: bytes, event_id: str, deadline: float, outcomes: list[str]) -> None:
    """Append the outcome of each attempt to ``outcomes`` until one is final."""
    for wait in ATTEMPT_WAITS:
        time.sleep(wait)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        timeout = min(ATTEMPT_TIMEOUT_SECONDS, remaining)
        outcome, retry = _post(url, body, event_id, timeout, deadline)
        outcomes.append(outcome)
        if not retry:
            return


def _deliver_from_file(
    reference: str, body: bytes, event_id: str, deadline: float, outcomes: list[str]
) -> None:
    try:
        url = _read_url(reference)
    except (OSError, ValueError, RuntimeError):
        # File errors and parser messages may contain private configuration.
        outcomes.append("invalid configuration")
        return
    _deliver(url, body, event_id, deadline, outcomes)


def notify(event: NotifyEvent) -> bool:
    """Send ``event`` to the configured receiver. True once it answers 2xx.

    False when the sink is off, the event is not one of the two sent, or
    delivery failed. A failure prints one line that holds no URL and no
    receiver response.
    """
    if _truthy(DISABLE_ENV) or _truthy(_GLOBAL_DISABLE_ENV):
        return False
    payload = build_payload(event)
    if payload is None:
        return False
    reference = os.environ.get(FILE_ENV)
    if not reference:
        return False

    # Socket timeouts restart with every byte and do not cover name lookup, so
    # only waiting on a thread can hold the overall deadline. The thread may go
    # on after that, but _Connection lets it send nothing.
    outcomes: list[str] = []
    deadline = time.monotonic() + DEADLINE_SECONDS
    worker = threading.Thread(
        target=_deliver_from_file,
        args=(reference, json.dumps(payload).encode(), event.occurrence_id, deadline, outcomes),
        name="status-webhook",
        daemon=True,
    )
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if _DELIVERED in outcomes:
        return True
    if "invalid configuration" in outcomes:
        _say(f"Invalid {FILE_ENV} configuration.")
        return False
    what = f"{payload['event_type']} {event.occurrence_id}"
    record = "INBOX.md has the event." if event.inbox_event else "The signoff is on disk."
    _say(f"{what} not confirmed: {', '.join(outcomes) or 'no answer'}. {record}")
    return False


def notify_finalized_signoff(plan_id: str, feature_id: str) -> None:
    """Report a newly persisted signoff without creating a volley or an INBOX entry."""
    if not os.environ.get(FILE_ENV):
        return
    try:
        from dontpanic_orchestrate import notify_event

        event = notify_event.NotifyEvent(
            kind="signoff",
            subtype="finalize",
            severity=notify_event.SEVERITY_INFO,
            plan_id=plan_id,
            feature_id=feature_id,
            body="",
            technical_metadata={"final_status": "signed_off"},
        )
        if notify_event._allowed_at_level(event):
            notify(event)
    except Exception:  # noqa: BLE001 — delivery is advisory and errors may contain private data.
        _say("signoff_complete not confirmed. The signoff is on disk.")


__all__ = ["build_payload", "notify", "notify_finalized_signoff"]

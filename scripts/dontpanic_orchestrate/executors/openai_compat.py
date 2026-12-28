"""OpenAI-compatible chat-completions executor core, audit-only.

One transport adapter for any endpoint that speaks ``POST
<base_url>/chat/completions``. The base URL and the *name* of the environment
variable that holds the API key are operator configuration; the model id is
data on ``DispatchTask.model``, never a registry key.

Read-oriented harness: a chat completion has no sandboxed tool use or file
editing, so the adapter declares ``non_interactive`` only and serves the audit
roles (:data:`AUDIT_ROLES`). Every other role is refused before any request.

The key is read from the dispatch environment at call time, by name only, and
travels in the ``Authorization`` header and nowhere else: only over TLS, or to
this machine itself (:data:`LOOPBACK_HOSTS`), and never to a URL that contains
it, percent-encoded or not.

**One credential boundary.** :func:`sanitize_response` is the only code that is
given both the key and what the endpoint sent. It runs before anything is parsed
and returns a :class:`SafeResponse`: no raw bytes, no headers but a plain
``Retry-After`` number, no exception, no key. The key is cut out of the strings
of the JSON text, once that text is known to be made of whole tokens. What
cannot be cut out is thrown away: a string with an encoding that could spell a
part of the key is withheld whole, and a document with a number that spells the
key is not read at all. Nothing is decoded layer by layer, and nothing after the
boundary looks for the key again. Not covered: an encoding other than JSON,
percent, HTML and ``\\x`` escapes, and a value that equals a very short key by
coincidence.

The response is read strictly. The request has one deadline, checked before
every blocking step from the first address lookup to the last body byte. The
headers must parse without a defect, the body must arrive exactly as framed
(:func:`_framing`, :func:`_body_pieces`), and it must be exactly one JSON object
in valid UTF-8. Anything less is never a completion and never transient, and
none of it is read. Only HTTP 200 with an assistant message that finished with
``stop`` is a completion.

**One classification.** An HTTP failure is classified by the shared classifier
(:mod:`dontpanic_orchestrate.failure_classes`), exactly once, in
:meth:`OpenAICompatExecutor._classified`. It is given the status in the fixed
words of :data:`_STATUS_SIGNALS` and the plain words of the sanitized body
(:func:`_diagnosis`), so no decoder ever reads provider text a second time. A
429 is a retryable ``rate_limit`` only when all of its body could be read and
its error fields state a throttle, and a spend cap or quota otherwise (fail
closed). The only delay that is honored is the ``Retry-After`` header, in
seconds. A response this module itself refuses (a redirect, a reply that is not
finished) is reported in its own fixed words and not classified here.

This module is the executor core only. Registering it (``AGENT_REGISTRY``,
``config.worker_profiles.HARNESS_CAPABILITIES``) is configuration wiring and is
not done here.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import functools
import html.entities
import http.client
import io
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import string
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate import subprocess_runner
from dontpanic_orchestrate.diagnostic_text import raw_digest, redact_secrets
from dontpanic_orchestrate.executors.base import (
    BaseExecutor,
    DispatchResult,
    DispatchTask,
)
from dontpanic_orchestrate.executors.result_builder import build_result, with_failure_line
from dontpanic_orchestrate.subprocess_runner import SubprocessResult

AGENT_NAME = "openai_compat"
CHAT_COMPLETIONS_PATH = "/chat/completions"
DEFAULT_TIMEOUT_SECONDS = 600.0
DEFAULT_MAX_RESPONSE_BYTES = 4 * 1024 * 1024

CAPABILITIES: frozenset[str] = frozenset({"non_interactive"})
"""Chat-only: no file_edit / tool_use, so never the implementer."""

AUDIT_ROLES: frozenset[str] = frozenset({"auditor", "goal_auditor", "audit", "goal_audit"})
"""The roles this harness serves: the audit and goal-audit roles, under the
names dispatch tasks (``auditor``) and role configuration (``goal_auditor``)
use, and their short forms."""

LOOPBACK_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})
"""The only hosts plain ``http://`` is accepted for. A request to one of them
connects to a loopback address only and never goes through a proxy."""

_REDACTED = "[REDACTED]"
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STRAY_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_CONTENT_LENGTH_RE = re.compile(r"[0-9]{1,18}")
_READ_CHUNK = 64 * 1024
_WRITE_CHUNK = 64 * 1024

# What an HTTP status means, in words the classifier's patterns match. A billing
# or authentication signal in the body still wins over any of these.
_AUTH_SIGNAL = "authentication_error"
_MODEL_SIGNAL = "model_not_found"
_CAPACITY_SIGNAL = "capacity"
_STATUS_SIGNALS: dict[int, str] = {
    401: _AUTH_SIGNAL,
    403: _AUTH_SIGNAL,
    404: _MODEL_SIGNAL,
    500: _CAPACITY_SIGNAL,
    502: _CAPACITY_SIGNAL,
    503: _CAPACITY_SIGNAL,
    504: _CAPACITY_SIGNAL,
}
# No response, or one that broke off: the endpoint is down or unreachable.
_UNREACHABLE_SIGNAL = "connection failed: endpoint unavailable"

_KEY_IN_URL_ERROR = (
    "the configured base URL contains the API key; remove it from the URL "
    "(the key is sent in the Authorization header only)"
)
_URL_AMBIGUOUS_ERROR = (
    "the configured base URL is percent-encoded in a way that cannot be shown "
    "not to contain the API key; write it plainly"
)
_KEY_TOO_LONG_ERROR = "holds a value too long to be an API key"
_WITHHELD_COMPLETION = (
    "the completion was withheld whole: it could not be shown not to contain the API key"
)
_EMPTY_COMPLETION = "empty completion from the endpoint"
_UNUSABLE_RESPONSE = "the endpoint's response could not be processed safely"


def validate_base_url(base_url: object) -> str:
    """The base URL without a trailing slash, or ValueError.

    Accepted: ``https://``, or ``http://`` to one of :data:`LOOPBACK_HOSTS`
    (anywhere else it would send the key in the clear); a host, an optional port
    and path. Refused: any other scheme, userinfo, a query or fragment,
    whitespace, control or non-ASCII characters, backslashes, empty or dot path
    segments, a ``%`` that starts no percent-encoding, and a percent-encoded
    percent sign (so no encoding is nested in another, and the URL decodes in
    exactly one way). No message repeats the URL: a refused one may hold a
    credential.
    """
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("base URL must be a non-empty string")
    if "\\" in base_url or any(not "!" <= ch <= "~" for ch in base_url):
        raise ValueError("base URL must be printable ASCII without spaces or backslashes")
    if "?" in base_url or "#" in base_url:
        raise ValueError("base URL must not carry a query or fragment")
    if _STRAY_PERCENT_RE.search(base_url):
        raise ValueError("base URL holds a '%' that is not a percent-encoding")
    if "%25" in base_url:
        # An encoded percent sign is how one encoding is nested in another, and
        # a nested encoding has no single reading.
        raise ValueError("base URL must not percent-encode a percent sign")
    if "@" in base_url:
        raise ValueError("base URL must not carry credentials (userinfo)")
    if not base_url.lower().startswith(("http://", "https://")):
        raise ValueError("base URL must start with http:// or https://")
    try:
        parts = urllib.parse.urlsplit(base_url)
        port = parts.port
    except ValueError:
        raise ValueError("base URL is not a valid URL") from None
    if not parts.hostname or parts.netloc.endswith(":") or port == 0:
        raise ValueError("base URL must name a host (and a valid port, if any)")
    if parts.scheme != "https" and parts.hostname not in LOOPBACK_HOSTS:
        raise ValueError(
            "base URL must use https:// (plain http:// is accepted only for "
            "localhost, 127.0.0.1 and [::1])"
        )
    path = parts.path.rstrip("/")
    if any(segment in ("", ".", "..") for segment in path.split("/")[1:]):
        raise ValueError("base URL path must not contain empty or dot segments")
    return f"{parts.scheme}://{parts.netloc}{path}"


def chat_completions_url(base_url: str) -> str:
    """``<base_url>/chat/completions`` for a validated base URL."""
    return validate_base_url(base_url) + CHAT_COMPLETIONS_PATH


_MAX_KEY_LENGTH = 4096
"""A longer value is no API key (a file, say) and is refused before any request."""


def _url_problem(url: str, key: str) -> str | None:
    """Why ``url`` must not be requested with ``key``, or None.

    A URL is logged by servers and proxies, so one that holds the key is never
    opened. The key is looked for in the URL as written and as decoded, without
    case (host names and percent hex compare that way). That is every reading
    only when there is exactly one way to decode: so a ``%`` that starts no
    encoding, an encoding nested in another, and a key that itself holds a ``%``
    in a URL that has encodings (a reader that decoded some and not others could
    assemble it) are all refused. No message repeats the URL."""
    if not key:
        return None
    key = key.lower()
    if key in url.lower():
        return _KEY_IN_URL_ERROR
    if "%" not in url:
        return None
    if _STRAY_PERCENT_RE.search(url):
        return _URL_AMBIGUOUS_ERROR
    plain = urllib.parse.unquote(url, encoding="latin-1")
    if key in plain.lower():
        return _KEY_IN_URL_ERROR
    if "%" in plain or "%" in key:
        return _URL_AMBIGUOUS_ERROR
    return None


# ── the credential boundary ───────────────────────────────────────────────

_MAX_NESTING = 64
_MAX_TOKENS = 100_000
_MAX_REPEATED_NAMES = 32
_DELAY_RE = re.compile(r"[0-9]{1,9}")
_DIGIT_RUN_RE = re.compile(r"[0-9.]+")
_JSON_ESCAPE_RE = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|(.))")
_JSON_NAMED = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_UNPAIRED_RE = re.compile("[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]")
# One token of JSON (RFC 8259), a run of separators and space, or, as ``other``,
# a character that starts none of these.
_TOKEN_RE = re.compile(
    r'"(?P<string>[^"\\\x00-\x1f]*(?:\\(?:["\\/bfnrt]|u[0-9A-Fa-f]{4})[^"\\\x00-\x1f]*)*)"'
    r"|(?P<number>-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)"
    r"|(?P<open>[\[{])|(?P<close>[\]}])|(?P<literal>true|false|null)"
    r"|[:, \t\r\n]+|(?P<other>.)",
    re.DOTALL,
)


class _Unreadable(ValueError):
    """The body is not one plain JSON object. Carries no text of it."""


class _Withheld(_Unreadable):
    """The body holds the key where it cannot be cut out."""


@dataclass(frozen=True)
class _Number:
    """A JSON number, as it was written. Only :func:`_token_count` ever converts
    one, and nothing writes one out."""

    lexeme: str

    def __bool__(self) -> bool:
        return bool(self.lexeme.strip("-0."))


@dataclass(frozen=True)
class _Object:
    """One JSON object: its pairs in document order, every occurrence of a
    repeated name kept as written. Nothing is renamed, so a name the endpoint
    spells ``choices__dup1`` is only ever that name. Arrays in it are tuples."""

    pairs: tuple[tuple[str, Any], ...]

    def __len__(self) -> int:
        return len(self.pairs)

    def all(self, name: str) -> list[Any]:
        """Every value ``name`` has, in document order."""
        return [value for key, value in self.pairs if key == name]


@dataclass(frozen=True)
class SafeResponse:
    """All that is known of a response past the credential boundary."""

    status: int
    state: str
    """How the body arrived: one of the four states of :class:`_HttpReply`."""
    document: _Object | None = None
    """The body, without the key. None when any of it could not be read."""
    repeated: bool = False
    """Some object of the document, at any depth, repeats a name."""
    retry_after: str = ""
    """The digits of the ``Retry-After`` header, when it is a plain number."""
    withheld: bool = False
    """The document or the header was thrown away because of the key."""


class _Key:
    """The API key, as something to cut out of text. Lives as long as one call
    of :func:`sanitize_response`."""

    def __init__(self, key: str) -> None:
        self.text = key
        digits = key.replace(".", "").strip("0")
        self._digits = digits if digits.isdigit() else ""
        # An encoding can hide a part of the key only by standing for a
        # character that the key has, or that another encoding is written with.
        # So any one of those is enough to give a string up, at whatever depth
        # it is and in whatever mix, and nothing ever has to be decoded.
        chars = sorted({*key, *string.ascii_letters, *string.digits, *"%&#;\\"})
        codes = "|".join(f"{ord(ch):02x}" for ch in chars)
        names = "|".join(name for name, meant in html.entities.html5.items() if meant[0] in chars)
        self._encoded = re.compile(
            rf"(?:%|\\x|\\u00)(?:{codes})|&(?:#[0-9x]|{names})", re.IGNORECASE
        )

    def in_number(self, text: str) -> bool:
        """The key is a number, and one in ``text`` has its digits, wherever
        the point and the exponent are (``9.07e2`` for ``907``)."""
        return bool(self._digits) and any(
            self._digits in run.replace(".", "") for run in _DIGIT_RUN_RE.findall(text)
        )

    def cut(self, text: str) -> str:
        """``text`` without the key, or only the placeholder when what is left
        could still spell it."""
        if not self.text:
            return text
        text = text.replace(self.text, _REDACTED)
        slashed = "\\" in text and self.text.replace("\\", "") in text.replace("\\", "")
        if slashed or self._encoded.search(text) or self.in_number(text):
            return _REDACTED
        return text


def _json_char(match: re.Match[str]) -> str:
    return chr(int(match[1], 16)) if match[1] else _JSON_NAMED.get(match[2], match[2])


def _without_key(text: str, key: _Key) -> str:
    """The JSON ``text`` with the key cut out of its strings, for the parser.

    Every token is checked before the parser sees any, and a string is only ever
    replaced by another valid string, so a broken document stays broken: cutting
    the key out of the text wherever it is could repair one."""
    pieces: list[str] = []
    tokens = depth = 0
    for token in _TOKEN_RE.finditer(text):
        kind, piece = token.lastgroup, token[0]
        tokens += kind is not None
        depth += (kind == "open") - (kind == "close")
        if kind == "other" or tokens > _MAX_TOKENS or depth > _MAX_NESTING:
            raise _Unreadable
        if kind == "number" and key.in_number(piece):
            raise _Withheld
        if kind == "string":
            said = _JSON_ESCAPE_RE.sub(_json_char, token["string"])
            if _UNPAIRED_RE.search(said):
                raise _Unreadable
            clean = key.cut(said)
            if clean != said:
                piece = json.dumps(clean)
        pieces.append(piece)
    document = "".join(pieces)
    if key.text and key.text in document:
        raise _Withheld  # in a number, or across tokens
    return document


def _frozen(value: Any) -> Any:
    return tuple(map(_frozen, value)) if isinstance(value, list) else value


def _parsed(document: str) -> tuple[_Object, bool]:
    """A document without the key as one JSON object, and whether any object in
    it repeats a name. The one place where anything an endpoint sent is parsed."""
    repeats = 0

    def keep(pairs: list[tuple[str, Any]]) -> _Object:
        nonlocal repeats
        repeats += len(pairs) - len({name for name, _ in pairs})
        if repeats > _MAX_REPEATED_NAMES:
            raise _Unreadable
        return _Object(tuple((name, _frozen(value)) for name, value in pairs))

    root = json.loads(document, object_pairs_hook=keep, parse_int=_Number, parse_float=_Number)
    if not isinstance(root, _Object):
        raise _Unreadable
    return root, repeats > 0


def sanitize_response(reply: _HttpReply, api_key: str) -> SafeResponse:
    """What may be known of ``reply``. The only function that is given both the
    key and what the endpoint sent; see the module docstring."""
    key = _Key(api_key)
    withheld = any(key.cut(value) != value for value in reply.retry_after)
    delays = {value.strip() for value in reply.retry_after}
    delay = delays.pop() if len(delays) == 1 and not withheld else ""
    document, repeated = None, False
    if reply.state == _COMPLETE:
        try:
            document, repeated = _parsed(_without_key(reply.body.decode("utf-8"), key))
        except _Withheld:
            withheld = True
        except ValueError:
            pass  # not UTF-8, not one JSON object, or past a limit
    return SafeResponse(
        status=reply.status,
        state=reply.state,
        document=document,
        repeated=repeated,
        retry_after=delay if _DELAY_RE.fullmatch(delay) else "",
        withheld=withheld,
    )


# ── what a document says ──────────────────────────────────────────────────

_ERROR_KEYS = ("error", "errors")
_STATUS_KEYS = ("code", "status")
_TEXT_KEYS = ("message", "type", "reason")
_MODEL_KEYS = ("model", "model_version", "modelVersion")
_TOKEN_COUNT_RE = re.compile(r"[0-9]{1,12}")


def _one(holder: Any, key: str) -> Any:
    """The value of ``key``. None when it is absent, or repeated with values that
    are not exactly the same: an ambiguous field is not a usable one."""
    values = holder.all(key) if isinstance(holder, _Object) else []
    return values[0] if values and all(value == values[0] for value in values) else None


def _stated_by(value: Any) -> list[str]:
    """What one error value states: itself when it is text, its fixed fields
    when it is an object, and the same of each item when it is a list."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, _Object):
        return _stated(value)
    if isinstance(value, tuple):
        return [text for item in value for text in _stated_by(item)]
    return []


def _stated(body: _Object) -> list[str]:
    """What ``body`` states as an error: only its fixed diagnostic fields, under
    exactly these names, at any depth of ``error`` / ``errors``. A ``message``
    beside an error field states nothing. No other field is evidence of a
    transient failure, whatever it says."""
    errors = [value for key in _ERROR_KEYS for value in body.all(key) if value]
    names = _STATUS_KEYS if errors else (*_STATUS_KEYS, *_TEXT_KEYS)
    stated = [value for key in names for value in body.all(key) if isinstance(value, str)]
    errors += [
        error for choice in _choices(body) for key in _ERROR_KEYS for error in choice.all(key)
    ]
    return stated + [text for error in errors for text in _stated_by(error)]


def _choices(body: _Object) -> Iterator[_Object]:
    for choices in body.all("choices"):
        for choice in choices if isinstance(choices, tuple) else ():
            if isinstance(choice, _Object):
                yield choice


def _reports_error(body: _Object) -> bool:
    """A body that came with a success status says that it is an error."""
    if any(value for key in _ERROR_KEYS for value in body.all(key)):
        return True
    if any(value == "error" for key in ("object", "type") for value in body.all(key)):
        return True
    return any(
        any(value for key in _ERROR_KEYS for value in choice.all(key))
        or any(value == "error" for value in choice.all("finish_reason"))
        for choice in _choices(body)
    )


def _models(body: _Object) -> Iterator[str]:
    """Every model the body names, every occurrence of a repeated key included.
    Reply text is never searched."""
    for key in _MODEL_KEYS:
        for value in body.all(key):
            if isinstance(value, str) and value.strip():
                yield value
    for key in ("message", "error"):
        for value in body.all(key):
            if isinstance(value, _Object):
                yield from _models(value)


def _completion(body: _Object) -> tuple[str, str]:
    """``(reply, "")``, or ``("", why this is no finished assistant reply)``.

    Every choice must say that it is an assistant message (``role`` is there
    and is ``assistant``) and that it is finished (``finish_reason`` is there
    and is ``stop``), with no refusal and no tool or function call, and all of
    them must carry the same non-empty text. A reply that leaves the role or
    the finish reason out, or gives ``null``, is not known to be complete."""
    choices = _one(body, "choices")
    if not isinstance(choices, tuple) or not choices:
        return "", _EMPTY_COMPLETION
    replies: list[str] = []
    for choice in choices:
        message = _one(choice, "message")
        if not isinstance(message, _Object):
            return "", _EMPTY_COMPLETION
        roles = message.all("role")
        if not roles or any(role != "assistant" for role in roles):
            return "", "the completion is not an assistant message"
        reasons = choice.all("finish_reason")
        if not reasons or any(reason != "stop" for reason in reasons):
            return "", "the completion did not finish normally (finish_reason is not stop)"
        if any(message.all("refusal")):
            return "", "the completion is a refusal"
        for holder in (choice, message):
            if any(value for key in ("tool_calls", "function_call") for value in holder.all(key)):
                return "", "the completion is a tool or function call, which no audit role runs"
        content = _one(message, "content")
        if not isinstance(content, str) or not content.strip():
            return "", _EMPTY_COMPLETION
        replies.append(content.strip())
    if any(reply != replies[0] for reply in replies):
        return "", _EMPTY_COMPLETION
    return replies[0], ""


def _says_something(reply: str) -> bool:
    """``reply`` has a letter or a digit that is not part of a redaction
    placeholder. Placeholders, however many, with only space and punctuation
    around them are no assessment."""
    return any(ch.isalnum() for ch in reply.replace(_REDACTED, " "))


def _token_count(usage: Any, key: str) -> int:
    """A token count of the usage object. Missing, repeated with different
    values, or anything but a plain whole number (so not ``true``) is 0."""
    count = _one(usage, key)
    if isinstance(count, _Number) and _TOKEN_COUNT_RE.fullmatch(count.lexeme):
        return int(count.lexeme)
    return 0


# ── what the classifier is told ───────────────────────────────────────────

_MAX_DIAGNOSTIC = 64 * 1024
# A link decides no class. It ends where JSON around it would go on.
_LINK_RE = re.compile(r"""https?://[^\s"'<>{}\[\]\\]+""", re.IGNORECASE)
# What is not flat, readable text: JSON inside text, any escape syntax (and the
# redaction placeholder), an amount of money, letters the classifier does not
# know, and the numbers of a refusal (401, 402, 403).
_NOT_FLAT_RE = re.compile(r"[{}\[\]\\%&$]|[^\x00-\x7f]|(?<!\w)40[123](?!\w)")
_NOT_WORDS_RE = re.compile(r"[^A-Za-z_' \n-]+")


def _texts(value: Any) -> Iterator[str]:
    """Every name, string and number of a document."""
    if isinstance(value, _Object):
        for name, item in value.pairs:
            yield name
            yield from _texts(item)
    elif isinstance(value, tuple):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, _Number):
        yield value.lexeme
    elif isinstance(value, str):
        yield value


def _flat(texts: Iterable[str], env: Mapping[str, str] | None) -> tuple[str, bool]:
    """The words of ``texts``, one text a line, and whether they are all there
    was to read. Digits and punctuation become a tab, which is in no key and
    which no pattern of the classifier takes for the space inside a phrase."""
    text = _LINK_RE.sub(" ", redact_secrets("\n".join(texts), env))
    readable = len(text) <= _MAX_DIAGNOSTIC and not _NOT_FLAT_RE.search(text)
    return _NOT_WORDS_RE.sub("\t", text[:_MAX_DIAGNOSTIC]), readable


def _diagnosis(response: SafeResponse, env: Mapping[str, str] | None) -> tuple[str, str, bool]:
    """``(signals, stated, readable)``: what the classifier is told of a
    response, and whether nothing of it was withheld, repeated or left out.

    Signals are the words of the whole document, which can rule a retry out.
    Stated is what can show a failure to be transient: the words of the error
    fields, and the delay."""
    said = f"HTTP {response.status}\n{_STATUS_SIGNALS.get(response.status, '')}\n"
    delay = f"Retry-After:{response.retry_after}\n" if response.retry_after else ""
    if response.document is None:
        return said, said + delay, False
    words, flat = _flat(_texts(response.document), env)
    stated, _ = _flat(_stated(response.document), env)
    readable = flat and not response.repeated and not response.withheld
    return said + words, said + delay + stated, readable


# ── transport ─────────────────────────────────────────────────────────────

_COMPLETE = "complete"
_TRUNCATED = "truncated"  # longer than the byte limit
_TIMED_OUT = "timed_out"  # the deadline passed while the body was read
_BROKEN = "broken"  # the response was not framed, or did not arrive, as HTTP requires


@dataclass(frozen=True)
class _HttpReply:
    status: int
    body: bytes
    """The whole body, or nothing: a piece of one is never kept."""
    state: str
    """One of the four states above."""
    retry_after: tuple[str, ...]
    """Every ``Retry-After`` header as it was sent."""


def _now() -> float:
    """The clock every deadline is measured on."""
    return time.monotonic()


def _remaining(deadline: float) -> float:
    """Seconds until ``deadline`` (on :func:`_now`), or TimeoutError. Called
    immediately before every step that can block, so that each one gets what is
    left of the request's time and not a timeout of its own."""
    left = deadline - _now()
    if left <= 0:
        raise TimeoutError
    return left


def _addresses(host: str, port: int, deadline: float) -> list[Any]:
    """``socket.getaddrinfo``, given up on at the deadline: a lookup cannot be
    interrupted, so it runs on a thread that is left behind when it is slow."""
    found: list[Any] = []

    def lookup() -> None:
        try:
            found.append(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception as exc:  # noqa: BLE001 — reported to the caller below
            found.append(exc)

    worker = threading.Thread(target=lookup, name="openai-compat-lookup", daemon=True)
    worker.start()
    worker.join(_remaining(deadline))
    if not found:
        raise TimeoutError
    if not isinstance(found[0], list):
        raise ConnectionError("address lookup failed")
    return found[0]


def _connect(address: tuple[str, int], deadline: float, loopback_only: bool) -> socket.socket:
    """A connected socket, each attempt given only the time that is left. With
    ``loopback_only``, an address that is not this machine is never tried,
    whatever the name resolved to."""
    failure: OSError = ConnectionError("no address to connect to")
    for family, kind, proto, _name, target in _addresses(*address, deadline):
        if loopback_only and not ipaddress.ip_address(target[0].partition("%")[0]).is_loopback:
            continue
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(_remaining(deadline))
            sock.connect(target)
        except TimeoutError:
            sock.close()
            raise
        except OSError as exc:
            sock.close()
            failure = exc
        else:
            return sock
    raise failure


class _DeadlineReader(io.RawIOBase):
    """The read side of a socket. Before every single read the socket's timeout
    becomes the time left until the deadline, so an endpoint that sends one byte
    at a time gets no more time than one that sends nothing."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        super().__init__()
        self._sock = sock
        self._raw = sock.makefile("rb", buffering=0)
        self._deadline = deadline

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.settimeout(_remaining(self._deadline))
        return self._raw.readinto(buffer)

    def close(self) -> None:
        if not self.closed:
            self._raw.close()
        super().close()


class _DeadlineResponse(http.client.HTTPResponse):
    """Status line, headers and body all read through :class:`_DeadlineReader`."""

    def __init__(self, sock: socket.socket, *args: Any, deadline: float, **kwargs: Any) -> None:
        super().__init__(sock, *args, **kwargs)
        self.fp.close()
        self.fp = io.BufferedReader(_DeadlineReader(sock, deadline))


class _DeadlineConnection:
    """Mixin: every blocking step of a connection is given only the time that
    is left. It connects through :func:`_connect`, sends through :meth:`send`
    and answers with :class:`_DeadlineResponse`, which is also what reads a
    proxy's answer to ``CONNECT``."""

    def __init__(self, *args: Any, deadline: float, loopback_only: bool, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._deadline = deadline
        self._loopback_only = loopback_only
        self.response_class = functools.partial(_DeadlineResponse, deadline=deadline)

    def _arm(self) -> None:
        """Give the socket's next operation the time that is left, and no more."""
        self.sock.settimeout(_remaining(self._deadline))

    def connect(self) -> None:
        self.sock = _connect((self.host, self.port), self._deadline, self._loopback_only)
        with contextlib.suppress(OSError):
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        if self._tunnel_host:
            # ``CONNECT`` goes out through :meth:`send`, and the proxy's answer
            # comes in through the deadline reader.
            self._arm()
            self._tunnel()

    def send(self, data: Any) -> None:
        """Write ``data`` (bytes: the request head, then its body) in pieces,
        each one under the time that is left when it starts."""
        if self.sock is None:
            self.connect()
        sys.audit("http.client.send", self, data)
        with memoryview(data) as view, view.cast("B") as octets:
            sent = 0
            while sent < len(octets):
                self._arm()
                sent += self.sock.send(octets[sent : sent + _WRITE_CHUNK])


class _HttpConnection(_DeadlineConnection, http.client.HTTPConnection):
    pass


class _HttpsConnection(_DeadlineConnection, http.client.HTTPSConnection):
    def connect(self) -> None:
        super().connect()
        # The handshake is one blocking step, bounded by the socket's timeout.
        self._arm()
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._tunnel_host or self.host
        )


class _Transport(urllib.request.AbstractHTTPHandler):
    """The only handler that opens anything: one request, one response."""

    def __init__(self, deadline: float, loopback_only: bool) -> None:
        super().__init__()
        self._bounds = {"deadline": deadline, "loopback_only": loopback_only}

    def http_open(self, request: urllib.request.Request) -> Any:
        return self.do_open(functools.partial(_HttpConnection, **self._bounds), request)

    def https_open(self, request: urllib.request.Request) -> Any:
        return self.do_open(
            functools.partial(_HttpsConnection, **self._bounds),
            request,
            context=ssl.create_default_context(),
        )

    http_request = urllib.request.AbstractHTTPHandler.do_request_
    https_request = urllib.request.AbstractHTTPHandler.do_request_


def _opener(url: str, deadline: float) -> urllib.request.OpenerDirector:
    """The opener for one request to ``url``.

    It has a proxy handler and :class:`_Transport`, and nothing else: no handler
    follows a redirect (which would resend the Authorization header to another
    address), raises for a status, answers an authentication challenge or opens
    a file. A loopback endpoint gets a proxy handler with no proxies, so the
    environment's proxy settings cannot route local traffic anywhere, and its
    socket connects to loopback addresses only. Any other endpoint is HTTPS, so
    a proxy from the environment only ever carries the TLS tunnel."""
    loopback = urllib.parse.urlsplit(url).hostname in LOOPBACK_HOSTS
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.ProxyHandler({} if loopback else None))
    opener.add_handler(_Transport(deadline, loopback_only=loopback))
    return opener


class _BadFraming(http.client.HTTPException):
    """The response is not framed as HTTP requires. Carries no text of it."""


_CHUNKED = -1  # :func:`_framing`: the body is chunked
_MAX_FRAME_LINE = 4096
_MAX_TRAILERS = 64
# chunk-size CRLF, and one trailer field: RFC 9112, section 7.1. A chunk
# extension is refused, not skipped: nothing here needs one, and one that is
# skipped unread can be anything at all.
_CHUNK_SIZE_RE = re.compile(rb"([0-9A-Fa-f]{1,16})\r\n")
_TRAILER_RE = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+:[\t\x20-\x7e]*\r\n")


def _framing(response: http.client.HTTPResponse) -> int | None:
    """How the body is framed: its length, :data:`_CHUNKED`, or None when it
    ends with the connection (nothing to check it against but the strict
    parse). :class:`_BadFraming` for anything a lenient reader would guess at:

    * headers that did not parse cleanly: a line that is no header ends the
      header block for ``http.client``, which hides every header after it;
    * ``Transfer-Encoding`` together with ``Content-Length``;
    * a ``Transfer-Encoding`` that is not exactly ``chunked``, once;
    * a ``Content-Length`` that is not a decimal number, or that is repeated
      with a different value.
    """
    headers = response.headers
    if headers.defects or headers.get_payload():
        raise _BadFraming
    if any("\r" in str(value) or "\n" in str(value) for value in headers.values()):
        raise _BadFraming  # a folded header
    encodings = headers.get_all("Transfer-Encoding") or []
    lengths = {str(value).strip() for value in headers.get_all("Content-Length") or ()}
    if encodings:
        if lengths or len(encodings) != 1 or str(encodings[0]).strip().lower() != "chunked":
            raise _BadFraming
        return _CHUNKED
    if not lengths:
        return None
    if len(lengths) != 1 or not _CONTENT_LENGTH_RE.fullmatch(next(iter(lengths))):
        raise _BadFraming
    return int(lengths.pop())


def _frame_line(fp: Any) -> bytes:
    """One CRLF-terminated line of chunked framing, of a bounded length."""
    line = fp.readline(_MAX_FRAME_LINE + 1)
    if len(line) > _MAX_FRAME_LINE or not line.endswith(b"\r\n"):
        raise _BadFraming
    return line


def _exactly(fp: Any, count: int) -> Iterator[bytes]:
    """The next ``count`` bytes, in pieces. :class:`_BadFraming` when the
    connection ends first."""
    while count:
        piece = fp.read1(min(count, _READ_CHUNK))
        if not piece:
            raise _BadFraming
        count -= len(piece)
        yield piece


def _body_pieces(response: http.client.HTTPResponse) -> Iterator[bytes]:
    """The body, in pieces, read from the connection itself and not through
    ``http.client``'s own body reader, which accepts a chunk that is not
    followed by CRLF and a last chunk with no final CRLF.

    Every byte of the framing is checked: each chunk is a hex size and CRLF
    (with no chunk extension), then exactly that many bytes, then CRLF; the
    last chunk is ``0``, then any well-formed trailer fields (which are not
    read), then an empty line. The generator ends
    only when the body is complete; :class:`_BadFraming` otherwise. Every read
    is under the deadline (:class:`_DeadlineReader`)."""
    framing = _framing(response)
    fp = response.fp
    if fp is None:
        raise _BadFraming
    if framing is None:
        while piece := fp.read1(_READ_CHUNK):
            yield piece
        return
    if framing != _CHUNKED:
        yield from _exactly(fp, framing)
        return
    while True:
        size_line = _CHUNK_SIZE_RE.fullmatch(_frame_line(fp))
        if size_line is None:
            raise _BadFraming
        size = int(size_line[1], 16)
        if size == 0:
            break
        yield from _exactly(fp, size)
        if b"".join(_exactly(fp, 2)) != b"\r\n":
            raise _BadFraming
    for _ in range(_MAX_TRAILERS + 1):
        line = _frame_line(fp)
        if line == b"\r\n":
            return
        if not _TRAILER_RE.fullmatch(line):
            raise _BadFraming
    raise _BadFraming


def _read_body(response: http.client.HTTPResponse, limit: int) -> tuple[bytes, str]:
    """The body, of at most ``limit`` bytes, and the state it was read in. Nothing
    of a body that is not complete is kept. Never raises: by now the status is
    known, and it outlives a body that fails."""
    chunks: list[bytes] = []
    size = 0
    try:
        for piece in _body_pieces(response):
            chunks.append(piece)
            size += len(piece)
            if size > limit:
                break
    except TimeoutError:
        state = _TIMED_OUT
    except (OSError, http.client.HTTPException, ValueError):
        state = _BROKEN
    else:
        state = _TRUNCATED if size > limit else _COMPLETE
    return (b"".join(chunks) if state == _COMPLETE else b""), state


def _post_chat(
    url: str, payload: dict[str, Any], api_key: str, timeout: float, limit: int
) -> _HttpReply:
    """POST the payload and read a bounded body, whatever the status.

    ``timeout`` is one deadline for the whole exchange: address lookup, every
    connection attempt, a proxy's tunnel, the TLS handshake, every write of the
    request, the headers and every read of the body. Raises only when no status
    was read (timeout, connection failure)."""
    deadline = _now() + timeout
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "dontpanic-openai-compat",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(  # noqa: S310 — scheme checked by validate_base_url
        url, data=json.dumps(payload).encode(), headers=headers, method="POST"
    )
    response = _opener(url, deadline).open(request, timeout=timeout)
    with response:
        retry_after = tuple(response.headers.get_all("Retry-After") or ())
        body, state = _read_body(response, limit)
        return _HttpReply(response.status, body, state, retry_after)


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)


class OpenAICompatExecutor(BaseExecutor):
    """Chat completions against an operator-configured OpenAI-compatible endpoint.

    ``api_key_env`` is the name of the environment variable that holds the key.
    None means the endpoint takes no key; a name means the key is required.
    Invalid configuration raises ValueError here, at construction; ``dispatch``
    never raises for a failed request.
    """

    agent_name = AGENT_NAME
    cli_binary = None  # API harness: there is no binary
    capabilities = CAPABILITIES

    def __init__(
        self,
        base_url: str,
        *,
        api_key_env: str | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
    ) -> None:
        self.base_url = validate_base_url(base_url)
        self.endpoint = self.base_url + CHAT_COMPLETIONS_PATH
        if api_key_env is not None and (
            not isinstance(api_key_env, str) or not _ENV_NAME_RE.fullmatch(api_key_env)
        ):
            raise ValueError("api_key_env must be an environment variable name")
        self.api_key_env = api_key_env
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int | float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive number")
        self.timeout_seconds = float(timeout_seconds)
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or max_response_bytes <= 0
        ):
            raise ValueError("max_response_bytes must be a positive integer")
        self.max_response_bytes = max_response_bytes

    def is_available(self) -> bool:
        return self.api_key_env is None or bool(os.environ.get(self.api_key_env, "").strip())

    def availability_hint(self) -> str:
        if self.api_key_env is None:
            return f"{self.agent_name}: check the configured base URL"
        return f"{self.agent_name}: set {self.api_key_env}"

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        started = dt.datetime.now(dt.timezone.utc)

        refusal = self._refusal_error(task)
        if refusal is not None:
            return self._failure(task, started, refusal)
        api_key, problem = self._api_key(task)
        if problem is not None:
            return self._failure(task, started, problem)
        if api_key and api_key in str(task.iteration):
            # A key may be nothing but digits, and this number is the one field
            # of the task that every result repeats.
            task = dataclasses.replace(task, iteration=0)
        # Before any connection is opened: a URL is logged by servers and proxies.
        problem = _url_problem(self.endpoint, api_key)
        if problem is not None:
            return self._failure(task, started, problem)
        # No subprocess here, so the spawn-boundary check is made directly.
        subprocess_runner.check_launch_baseline(task.cwd)
        try:
            return self._exchange(task, started, api_key)
        except Exception:  # noqa: BLE001 — dispatch must not raise (BaseExecutor contract)
            # Nothing of the exception, which may quote what the endpoint sent,
            # is in this result.
            return self._failure(task, started, _UNUSABLE_RESPONSE, opaque=True)

    def _exchange(self, task: DispatchTask, started: dt.datetime, api_key: str) -> DispatchResult:
        payload = {
            "model": task.model,
            "messages": [{"role": "user", "content": self._build_prompt(task)}],
            "stream": False,
        }
        try:
            reply = _post_chat(
                self.endpoint, payload, api_key, self.timeout_seconds, self.max_response_bytes
            )
        except Exception as exc:  # noqa: BLE001 — dispatch must not raise (BaseExecutor contract)
            # The exception text is never used: it can repeat a header value.
            if _is_timeout(exc):
                return self._timeout(task, started)
            if isinstance(exc, OSError | http.client.HTTPException):
                return self._classified(task, started, _UNREACHABLE_SIGNAL, _UNREACHABLE_SIGNAL)
            return self._failure(task, started, "request failed before a response was read")
        return self._read(task, started, sanitize_response(reply, api_key))

    # ── refusals ──────────────────────────────────────────────────────

    def _refusal_error(self, task: DispatchTask) -> str | None:
        if task.permission_policy == "implementer" or task.agent_role not in AUDIT_ROLES:
            return (
                f"{self.agent_name} harness serves audit roles only (auditor, goal_auditor) "
                "and refuses this dispatch: chat completions have no file_edit/tool_use "
                "sandbox (capabilities: non_interactive only). Assign a coding harness "
                "to the implementer role."
            )
        if not isinstance(task.model, str) or not task.model.strip():
            return (
                f"no model configured for {self.agent_name} dispatch; set profile.model or "
                "a role-level model override. Models are data, never registry keys."
            )
        return None

    def _api_key(self, task: DispatchTask) -> tuple[str, str | None]:
        """``(key, None)`` or ``("", our own message)``. The child environment,
        when the task has one, is the whole environment."""
        if self.api_key_env is None:
            return "", None
        env = task.child_env()
        key = ((os.environ if env is None else env).get(self.api_key_env) or "").strip()
        if not key:
            return "", (f"{self.api_key_env} is not set; export it or add it to the dispatch env")
        if any(not "!" <= ch <= "~" for ch in key):
            return "", f"{self.api_key_env} holds a value that cannot be sent as an HTTP header"
        if len(key) > _MAX_KEY_LENGTH:
            return "", f"{self.api_key_env} {_KEY_TOO_LONG_ERROR}"
        return key, None

    # ── results ───────────────────────────────────────────────────────

    def _read(
        self, task: DispatchTask, started: dt.datetime, response: SafeResponse
    ) -> DispatchResult:
        env = task.child_env()
        status, body = response.status, response.document
        # Read before any status branch.
        models: tuple[str, ...] = ()
        if body is not None:
            models = tuple(dict.fromkeys(redact_secrets(m, env) for m in _models(body)))

        if 300 <= status < 400:
            return self._failure(
                task,
                started,
                "the endpoint answered with a redirect; redirects are not followed "
                "(fix the configured base URL)",
                opaque=True,
            )
        if 200 < status < 300:
            # 206 is a part of a reply, 202 a promise of one, 204 none at all.
            return self._failure(
                task,
                started,
                f"the endpoint answered with HTTP {status}; only HTTP 200 is a "
                "finished chat completion",
                opaque=True,
                models=models,
            )
        if status != 200:
            return self._diagnosed(task, started, response, models)
        if response.state == _TIMED_OUT:
            return self._timeout(task, started)
        if response.state == _TRUNCATED:
            return self._failure(
                task,
                started,
                f"response exceeded the {self.max_response_bytes}-byte limit",
                opaque=True,
            )
        if response.state == _BROKEN:
            # The connection failed part-way: there is no reply.
            return self._classified(task, started, _UNREACHABLE_SIGNAL, _UNREACHABLE_SIGNAL)
        if body is None and response.withheld:
            return self._failure(task, started, _WITHHELD_COMPLETION, opaque=True)
        if body is None or _reports_error(body):
            return self._diagnosed(task, started, response, models)

        reply, problem = _completion(body)
        if problem == _EMPTY_COMPLETION and any(body.all("message")):
            # A body with no reply may explain itself in a bare ``message``.
            return self._diagnosed(task, started, response, models)
        summary = redact_secrets(reply, env)
        if not problem and not _says_something(summary):
            # Nothing of the reply could be kept, so there is no audit in it.
            problem = _WITHHELD_COMPLETION
        if problem:
            return self._failure(task, started, problem, opaque=True, models=models)
        usage = _one(body, "usage")
        return build_result(
            task,
            agent=self.agent_name,
            started=started,
            success=True,
            summary=summary,
            # The reply text, not the vendor envelope: audit callers parse it.
            raw=summary,
            model_version=models[0] if models else None,
            reported_models=models,
            quota={
                "tokens_in": _token_count(usage, "prompt_tokens"),
                "tokens_out": _token_count(usage, "completion_tokens"),
            },
        )

    def _failure(
        self,
        task: DispatchTask,
        started: dt.datetime,
        error: str,
        *,
        opaque: bool = False,
        models: tuple[str, ...] = (),
    ) -> DispatchResult:
        """A failure in our own fixed words, which are shown as they are."""
        return build_result(
            task,
            agent=self.agent_name,
            started=started,
            error=error,
            opaque=opaque,
            reported_models=models,
            model_version=models[0] if models else None,
        )

    def _diagnosed(
        self,
        task: DispatchTask,
        started: dt.datetime,
        response: SafeResponse,
        models: tuple[str, ...],
    ) -> DispatchResult:
        """The failure that an error status, or a body that is no reply, states."""
        signals, stated, readable = _diagnosis(response, task.child_env())
        # Only a 429 may turn out to be transient, and only when all of it was read.
        opaque = response.status != 429 or not readable
        return self._classified(task, started, signals, stated, opaque=opaque, models=models)

    def _classified(
        self,
        task: DispatchTask,
        started: dt.datetime,
        signals: str,
        stated: str,
        *,
        opaque: bool = False,
        models: tuple[str, ...] = (),
    ) -> DispatchResult:
        """A failure that the shared classifier names, from plain words. The only
        place that calls it, once, on a result that is complete by then: nothing
        a classification was made from is changed after it.

        ``provider_len`` and ``provider_fp`` describe these words and not the
        bytes the endpoint sent, so two bodies that differ only in what was left
        out (numbers, say) have the same fingerprint."""
        length, digest = raw_digest(signals, stated)
        result = build_result(
            task,
            agent=self.agent_name,
            started=started,
            opaque=opaque,
            reported_models=models,
            model_version=models[0] if models else None,
        )
        return with_failure_line(
            dataclasses.replace(
                result,
                diagnostic_signals=signals,
                diagnostic_stated=stated,
                provider_len=length,
                provider_fp=digest,
            )
        )

    def _timeout(self, task: DispatchTask, started: dt.datetime) -> DispatchResult:
        seconds = math.ceil(self.timeout_seconds)
        # The classifier and the audit envelope read a timeout from the runner's
        # record, so the request is described as one. An HTTP call writes
        # nothing to the worktree.
        record = SubprocessResult(
            exit_code=None,
            stdout=b"",
            stderr=b"",
            timed_out=True,
            timeout_seconds=seconds,
            grace_period_used=False,
            captured_stdout_bytes=0,
            captured_stderr_bytes=0,
            worktree_changed=False,
            pgid=0,
        )
        return build_result(
            task,
            agent=self.agent_name,
            started=started,
            error=f"timeout after {seconds}s",
            proc=record,
        )

    def _build_prompt(self, task: DispatchTask) -> str:
        override = (task.extra_context or {}).get("prompt_override")
        if override:
            return str(override)
        steps_block = "\n".join(f"- {s}" for s in task.feature_steps) or "(none specified)"
        return f"""You are the {task.agent_role} for plan {task.plan_id}, iteration {task.iteration}.

Plan directory: {task.plan_dir}
Feature: {task.feature_id}
Description: {task.feature_description}
Acceptance: {task.feature_acceptance}

Steps:
{steps_block}

You are a read-oriented reviewer: assess the feature against its acceptance criteria.
Reply with a single concise paragraph (3-6 sentences) summarizing your assessment.
Do NOT output JSON; the supervisor wraps your reply.
"""


__all__ = [
    "AGENT_NAME",
    "AUDIT_ROLES",
    "CAPABILITIES",
    "CHAT_COMPLETIONS_PATH",
    "DEFAULT_MAX_RESPONSE_BYTES",
    "DEFAULT_TIMEOUT_SECONDS",
    "LOOPBACK_HOSTS",
    "OpenAICompatExecutor",
    "chat_completions_url",
    "validate_base_url",
]

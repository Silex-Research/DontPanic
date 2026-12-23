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
it, percent-encoded or not (a URL whose encoding is nested or malformed is
refused as configuration). What the endpoint returns is parsed as it arrived,
and only then is the key removed: from every decoded JSON key, string and
number, and from every field of the finished result (:class:`_Secret`). A
string that hides the key under an escaping, that is escaped more deeply than
is unfolded, or that cannot be read in one safe way, is withheld whole; a reply
that had to be withheld whole is a failure, not a completion.

The response is read strictly. The request has one deadline, checked before
every blocking step from the first address lookup to the last body byte. The
headers must parse without a defect, the body must arrive exactly as framed
(:func:`_framing`, :func:`_body_pieces`), it must be valid UTF-8, and it must
be exactly one JSON object (:func:`_parse_body`). Anything less is never a
completion and never transient, and nothing of a body that was cut short is
read at all. Only HTTP 200 with an assistant message that finished with
``stop`` is a completion.

Failures are classified by the shared failure classifier
(:mod:`dontpanic_orchestrate.failure_classes`). That classifier reads text, and
an HTTP status is a fact only this transport knows, so the status is stated to
it in the fixed words of :data:`_STATUS_SIGNALS`. A 429 gets no such words: it
is a retryable ``rate_limit`` only when the fixed diagnostic fields of its
complete JSON body state a throttle, and a spend cap or quota otherwise (fail
closed). A delay the endpoint names (``Retry-After: 401``) is rewritten, in
the evidence as the classifier decoded it, so that its number is never read as
a status code (:func:`_delays_marked`).

This module is the executor core only. Registering it (``AGENT_REGISTRY``,
``config.worker_profiles.HARNESS_CAPABILITIES``) is configuration wiring and is
not done here.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import email.utils
import functools
import html
import http.client
import io
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate import subprocess_runner
from dontpanic_orchestrate.diagnostic_text import redact_secrets
from dontpanic_orchestrate.executors.base import (
    BaseExecutor,
    DispatchResult,
    DispatchTask,
)
from dontpanic_orchestrate.executors.result_builder import (
    ErrorPart,
    build_result,
    with_failure_line,
)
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
_DELTA_SECONDS_RE = re.compile(r"[0-9]{1,9}")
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


# ── the API key, as something to find and remove ──────────────────────────

_MAX_KEY_LENGTH = 4096
"""A longer value is refused before any request: what the key costs to look for
grows with its length."""
_MAX_UNFOLDINGS = 8
"""How many layers of escaping are undone, one family at a time."""
_MAX_FORMS = 64
"""How many distinct readings of one text are looked at."""
_MAX_UNFOLD_WORK = 32 * 1024 * 1024
"""How many characters are decoded for one text, over all of its readings."""
_MAX_MATCH_WORK = 4_000_000
"""How many steps one dispatch spends looking for its key under escapes
(:meth:`_Secret._hidden`). Past that, nothing escaped is known to be clean."""

_PERCENT_RE = re.compile(r"%([0-9A-Fa-f]{2})")
_UPPER_PERCENT_RE = re.compile(r"%[0-9A-F]{2}")
_JSON_ESCAPE_RE = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2})|(.))", re.DOTALL)
_JSON_NAMED = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
# A character reference, numeric ones with every digit they have: a reference
# is never read up to some length and its remaining digits left behind as text.
_HTML_REFERENCE_RE = re.compile(r"&(?:#([0-9]+)|#[xX]([0-9A-Fa-f]+)|[A-Za-z][A-Za-z0-9]{1,31});?")
# A numeric reference to no character there is: more digits, leading zeros
# aside, than any code point has. A lenient reader may wrap or cut such a
# number into a real character, so no reading of it is safe.
_OVERLONG_REFERENCE_RE = re.compile(r"&#(?:0*[1-9][0-9]{7}|[xX]0*[1-9A-Fa-f][0-9A-Fa-f]{6})")
_MAX_REFERENCE_DIGITS = {10: 7, 16: 6}
_MARK_RE = re.compile(r"[%\\&]")


def _percent_char(match: re.Match[str]) -> str:
    return chr(int(match[1], 16))


def _json_char(match: re.Match[str]) -> str:
    code = match[1] or match[2]
    return chr(int(code, 16)) if code else _JSON_NAMED.get(match[3], match[3])


def _html_reference(match: re.Match[str]) -> str:
    """What one character reference stands for. Leading zeros count for
    nothing, however many there are, and a number past the last code point is
    U+FFFD, as HTML has it. No more digits than a code point has are ever
    converted (``html.unescape`` converts all of them, and raises past the
    interpreter's limit on the length of an integer string)."""
    if match[1] is None and match[2] is None:
        return html.unescape(match[0])
    base = 10 if match[1] is not None else 16
    digits = (match[1] if base == 10 else match[2]).lstrip("0") or "0"
    if len(digits) > _MAX_REFERENCE_DIGITS[base]:
        return "�"
    return html.unescape(f"&#{'' if base == 10 else 'x'}{digits};")


def _percent_decoded(text: str) -> str:
    """``text`` with one layer of percent-encoding undone, and nothing else."""
    return _PERCENT_RE.sub(_percent_char, text)


def _json_decoded(text: str) -> str:
    """``text`` with one layer of JSON string escapes undone, and nothing else."""
    return _JSON_ESCAPE_RE.sub(_json_char, text)


def _html_decoded(text: str) -> str:
    """``text`` with one layer of HTML character references undone, and nothing
    else (:func:`_html_reference`)."""
    return _HTML_REFERENCE_RE.sub(_html_reference, text)


# One family of escaping each, with the character no escape of it is without.
# They are never applied together: ``&not`` in a key is four characters to the
# JSON decoder, and must still be those four when the key is looked for.
_FAMILIES: tuple[tuple[str, Callable[[str], str]], ...] = (
    ("\\", _json_decoded),
    ("%", _percent_decoded),
    ("&", _html_decoded),
)


def _escapes_at(text: str, at: int) -> Iterator[tuple[str, int]]:
    """Each ``(what it stands for, its length)`` of the escape that starts at
    ``text[at]``, a ``%``, ``\\`` or ``&``. The same readings the decoders
    above give, and for a reference that ends in ``;`` the one that leaves the
    ``;`` as text too."""
    mark = text[at]
    if mark == "%":
        if match := _PERCENT_RE.match(text, at):
            yield _percent_char(match), 3
    elif mark == "\\":
        if match := _JSON_ESCAPE_RE.match(text, at):
            yield _json_char(match), len(match[0])
    elif match := _HTML_REFERENCE_RE.match(text, at):
        whole = match[0]
        meant = _html_reference(match)
        if meant != whole:
            yield meant, len(whole)
        if whole.endswith(";"):
            numeric = match[1] is not None or match[2] is not None
            bare = meant if numeric else html.unescape(whole[:-1])
            if bare != whole[:-1]:
                yield bare, len(whole) - 1


def _shows(text: str, found: Callable[[str], bool]) -> bool:
    """``found`` holds for ``text`` or for some reading of it, or no one can say.

    The readings are ``text`` itself and everything it becomes when one family
    of escaping at a time is undone, up to :data:`_MAX_UNFOLDINGS` times in any
    order. Each reading is checked on its own, so mixed and nested escapings
    are followed without one decoder rewriting what another has to read. A text
    that is still changing when a bound is reached is not known to be clean:
    that is True as well, and the caller withholds it."""
    if found(text):
        return True
    seen = {text}
    layer = [text]
    work = 0
    for step in range(_MAX_UNFOLDINGS + 1):
        deeper: list[str] = []
        for form in layer:
            for mark, decoded in _FAMILIES:
                if mark not in form:
                    continue
                work += len(form)
                if work > _MAX_UNFOLD_WORK:
                    return True
                plainer = decoded(form)
                if plainer in seen:  # unchanged, or already reached another way
                    continue
                if step == _MAX_UNFOLDINGS or len(seen) >= _MAX_FORMS:
                    return True
                seen.add(plainer)
                if found(plainer):
                    return True
                deeper.append(plainer)
        if not deeper:
            return False
        layer = deeper
    return True


class _Secret:
    """The API key of one dispatch. Never printed, logged or compared in public:
    it exists to be found (:meth:`within`, :meth:`in_number`,
    :meth:`url_problem`) and removed (:meth:`scrub`, :meth:`seal`). An empty key
    (an endpoint that takes none) removes nothing."""

    def __init__(self, key: str) -> None:
        self._key = key
        quoted = urllib.parse.quote(key, safe="")
        spellings = {
            key,
            json.dumps(key)[1:-1],
            json.dumps(key)[1:-1].replace("/", "\\/"),
            quoted,
            _UPPER_PERCENT_RE.sub(lambda match: match[0].lower(), quoted),
            html.escape(key),
        }
        self._spellings = sorted(spellings, key=len, reverse=True) if key else []
        # For each character, the places of the key it is at, as a bit set.
        self._places: dict[str, int] = {}
        for place, ch in enumerate(key):
            self._places[ch] = self._places.get(ch, 0) | 1 << place
        self._whole = 1 << len(key)
        self._work = 0

    def _hidden(self, text: str) -> bool:
        """The key is in ``text`` with each of its characters as it is or under
        one escape of its own, or the dispatch has no work left to say.

        Decoding a whole text cannot find a key of which only some characters
        are escaped while others look like escapes (``&not``, ``%41``): the
        decoder rewrites those too. Reading character by character can.

        Every way of reading the text is followed at once, as a set of how much
        of the key has been read so far, so the cost of a character does not
        depend on how many ways lead to it: at most one step for each character
        of ``text``, and none for plain text far from any escape (the key is
        known not to be in it as it is). Every step is counted against
        :data:`_MAX_MATCH_WORK`."""
        places, whole = self._places, self._whole
        reach = len(self._key) - 1
        later: dict[int, int] = {}  # position -> what an escape that ends there has read
        read = 0  # what has been read of the key, up to here
        mark = -1  # where the next escape starts
        at, end = 0, len(text)
        while at < end:
            read |= later.pop(at, 0)
            if mark < at:
                found = _MARK_RE.search(text, at)
                mark = end if found is None else found.start()
            if not read and not later:
                # Nothing is being read: only the plain characters that the key
                # could reach an escape from matter.
                if mark == end:
                    return False
                at = max(at, mark - reach)
            self._work += 1
            if self._work > _MAX_MATCH_WORK:
                return True
            read |= 1  # the key may start anywhere
            if at == mark:
                for meant, length in _escapes_at(text, at):
                    some = read
                    for ch in meant:
                        some = (some & places.get(ch, 0)) << 1
                        if some & whole:
                            return True
                    if some:
                        later[at + length] = later.get(at + length, 0) | some
            read = (read & places.get(text[at], 0)) << 1
            if read & whole:
                return True
            at += 1
        return False

    def _found(self, form: str) -> bool:
        if self._key in form:
            return True
        if _MARK_RE.search(form) is None:
            return False
        if _OVERLONG_REFERENCE_RE.search(form):
            return True  # no one safe reading: not known to be clean
        return self._hidden(form)

    def within(self, text: str) -> bool:
        """The key is in ``text``, as it is or under some escaping, or ``text``
        is escaped too deeply or too oddly to tell (:func:`_shows`)."""
        if not self._key:
            return False
        return _shows(text, self._found)

    def in_number(self, value: int | float) -> bool:
        """The key is in ``value`` as it is written out. A key may be nothing
        but digits, and a number is written out wherever a result is."""
        return bool(self._key) and self._key in repr(value)

    def url_problem(self, url: str) -> str | None:
        """Why ``url`` must not be requested, or None.

        A URL is logged by servers and proxies, so one that holds the key is
        never opened. The key is looked for in the URL as written and as
        decoded, without case (host names and percent hex compare that way).
        That is every reading only when there is exactly one way to decode: so
        a ``%`` that starts no encoding, an encoding nested in another, and a
        key that itself holds a ``%`` in a URL that has encodings (a reader
        that decoded some and not others could assemble it) are all refused.
        No message repeats the URL."""
        if not self._key:
            return None
        key = self._key.lower()
        if key in url.lower():
            return _KEY_IN_URL_ERROR
        if "%" not in url:
            return None
        if _STRAY_PERCENT_RE.search(url):
            return _URL_AMBIGUOUS_ERROR
        plain = _percent_decoded(url)
        if key in plain.lower():
            return _KEY_IN_URL_ERROR
        if "%" in plain or "%" in key:
            return _URL_AMBIGUOUS_ERROR
        return None

    def replace(self, text: str) -> str:
        """``text`` without the key in its known spellings: as sent, JSON-escaped,
        percent-encoded and HTML-escaped. The rest of the text stays readable."""
        for spelling in self._spellings:
            text = text.replace(spelling, _REDACTED)
        return text

    def scrub(self, text: str) -> str:
        """:meth:`replace`, and nothing at all of a text that still holds the
        key under some other escaping, or that may."""
        if not self._key or not text:
            return text
        text = self.replace(text)
        return _REDACTED if self.within(text) else text

    def _scrubbed(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, bytes):
            text = value.decode("utf-8", errors="surrogateescape")
            return self.scrub(text).encode("utf-8", errors="surrogateescape")
        if type(value) in (int, float):
            # A number has no part to keep: it goes whole.
            return type(value)() if self.in_number(value) else value
        if isinstance(value, dict):
            return {self._scrubbed(k): self._scrubbed(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._scrubbed(item) for item in value]
        if isinstance(value, tuple):
            return tuple(self._scrubbed(item) for item in value)
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            fields = [f.name for f in dataclasses.fields(value) if f.init]
            changes = {name: self._scrubbed(getattr(value, name)) for name in fields}
            return dataclasses.replace(value, **changes)
        return value

    def seal(self, result: DispatchResult) -> DispatchResult:
        """The last thing done to a result: the key is removed from every field,
        the ones ``repr`` hides and the numbers included. The classifier's
        decoder reads text inside text, so it can dig the key out of a nesting
        this module did not decode. A result that happened to is no longer what
        was classified, so it is marked unreadable and classified again (never
        transient)."""
        if not self._key:
            return result
        sealed = self._scrubbed(result)
        read = (result.diagnostic_signals, result.diagnostic_stated)
        if read == (sealed.diagnostic_signals, sealed.diagnostic_stated):
            return sealed
        return with_failure_line(dataclasses.replace(sealed, opaque=True, diagnostic_opaque=True))


# ── strict JSON ───────────────────────────────────────────────────────────

_MAX_NESTING = 64
_MAX_NODES = 100_000
_MAX_REPEATED_KEYS = 32
_MAX_TOKEN_COUNT = 10**12
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


class _Unreadable(ValueError):
    """The body is not one plain JSON object. Carries no text of it."""


class _JsonObject:
    """One decoded JSON object: its pairs in document order, every occurrence of
    a repeated key kept as written. Nothing is renamed, so a key the endpoint
    spells ``choices__dup1`` is only ever that key."""

    __slots__ = ("pairs", "_values")

    def __init__(self, pairs: Sequence[tuple[str, Any]]) -> None:
        self.pairs = tuple(pairs)
        values: dict[str, list[Any]] = {}
        for key, value in self.pairs:
            values.setdefault(key, []).append(value)
        self._values = values

    def __len__(self) -> int:
        return len(self.pairs)

    def all(self, key: str) -> Sequence[Any]:
        """Every value ``key`` has, in document order."""
        return self._values.get(key, ())

    @property
    def repeated(self) -> int:
        """How many pairs repeat a key that an earlier pair has."""
        return len(self.pairs) - len(self._values)


@dataclass(frozen=True)
class _Body:
    root: _JsonObject
    repeated: bool
    """Some object in the body, at any depth, repeats a key."""
    withheld: bool
    """Some key or string held the key under an escaping that could only be
    removed with the whole string, or some number held it, so part of the body
    was not read."""


@dataclass
class _Vetting:
    """One pass over a decoded body: the key to remove and what was found."""

    secret: _Secret
    nodes: int = 0
    withheld: bool = False

    def text(self, text: str) -> str:
        if _SURROGATE_RE.search(text):
            raise _Unreadable
        text = self.secret.replace(text)
        if not self.secret.within(text):
            return text
        self.withheld = True
        return _REDACTED

    def value(self, value: Any, depth: int = 0) -> Any:
        """``value`` within the structural limits, without the key."""
        self.nodes += 1
        if self.nodes > _MAX_NODES or depth > _MAX_NESTING:
            raise _Unreadable
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, list):
            return [self.value(item, depth + 1) for item in value]
        if isinstance(value, _JsonObject):
            return _JsonObject(
                [(self.text(key), self.value(item, depth + 1)) for key, item in value.pairs]
            )
        if type(value) in (int, float) and self.secret.in_number(value):
            # A token count, a code, a timestamp: wherever it would be written
            # out, the key would be. It is not read.
            self.withheld = True
            return None
        return value


def _parse_body(text: str, secret: _Secret | None = None) -> _Body | None:
    """``text`` as exactly one JSON object, or None.

    Strict: nothing but whitespace around the object (so no second document and
    no trailing text), no ``NaN`` or ``Infinity``, no unpaired surrogate, at
    most :data:`_MAX_NESTING` levels, :data:`_MAX_NODES` values and
    :data:`_MAX_REPEATED_KEYS` repeated keys. Linear in the length of ``text``,
    however many keys repeat.

    ``text`` must be the document as the endpoint sent it. Nothing may be
    removed from it first: taking a key out of serialized JSON can turn a
    broken document into a valid one. ``secret`` is removed afterwards, from
    every decoded key, string and number. No failure carries any of ``text``."""
    repeated = 0

    def keep(pairs: list[tuple[str, Any]]) -> _JsonObject:
        nonlocal repeated
        found = _JsonObject(pairs)
        repeated += found.repeated
        if repeated > _MAX_REPEATED_KEYS:
            raise _Unreadable
        return found

    def refuse(_constant: str) -> Any:
        raise _Unreadable

    vetting = _Vetting(secret or _Secret(""))
    try:
        root = json.loads(text, object_pairs_hook=keep, parse_constant=refuse)
        if not isinstance(root, _JsonObject):
            return None
        return _Body(vetting.value(root), repeated > 0, vetting.withheld)
    except (ValueError, RecursionError):  # e.g. an integer of too many digits
        return None


def _same(left: Any, right: Any) -> bool:
    """Exactly the same JSON value. ``1``, ``1.0`` and ``true`` are three values."""
    if type(left) is not type(right):
        return False
    if isinstance(left, _JsonObject):
        return len(left) == len(right) and all(
            key == other and _same(value, item)
            for (key, value), (other, item) in zip(left.pairs, right.pairs, strict=True)
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(map(_same, left, right))
    return left == right


def _one(holder: Any, key: str) -> Any:
    """The value of ``key``. None when it is absent, or repeated with values that
    are not exactly the same: an ambiguous field is not a usable one."""
    values = holder.all(key) if isinstance(holder, _JsonObject) else ()
    if not values or not all(_same(values[0], value) for value in values[1:]):
        return None
    return values[0]


# A delay, in prose (``Retry-After: 401``, ``retry after = 30 seconds``) and as
# the name of a field (``retry_after``, ``retry-after-ms``).
_DELAY_UNIT = r"(?:[-_ ]?(?:seconds|secs?|ms|s))?"
_DELAY_TEXT_RE = re.compile(
    rf"retry[-_ ]?after{_DELAY_UNIT}[ \t]*(?:[:=][ \t]*)?([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE
)
_DELAY_KEY_RE = re.compile(rf"\s*retry[-_ ]?after{_DELAY_UNIT}\s*", re.IGNORECASE)
_NUMBER_START_RE = re.compile(r"\s*[0-9]")
_DELAY = "Retry-After"


def _delays_marked(signals: str) -> str:
    """``signals`` with every delay it names written as ``Retry-After:<n>``.

    The classifier looks for status codes (401, 402, 403, 429, 503) as numbers
    that stand alone, and a number right after a colon does not. A delay of 401
    seconds must never be read as an HTTP 401.

    ``signals`` is the evidence as the classifier's decoder left it, one signal
    to a line, and not the body: a delay inside JSON inside a string is one only
    once that is decoded, and marking the body's own keys would make two
    different keys one. The decoder gives a delay field as ``<key>: <value>``,
    then (when it reads keys) the key, then the value on a line of its own;
    that last line is marked as well."""
    lines: list[str] = []
    value: str | None = None  # of the delay field read last, due again on its own line
    for line in signals.split("\n"):
        if value is not None and line == value:
            lines.append(f"{_DELAY}:{line.lstrip()}")
            value = None
            continue
        if value is not None and _DELAY_KEY_RE.fullmatch(line):
            lines.append(line)
            continue
        key, colon, rest = line.partition(": ")
        delay = bool(colon) and _DELAY_KEY_RE.fullmatch(key) and _NUMBER_START_RE.match(rest)
        value = rest if delay else None
        lines.append(_DELAY_TEXT_RE.sub(lambda match: f"{_DELAY}:{match[1]}", line))
    return "\n".join(lines)


def _plain(value: Any) -> Any:
    """``value`` as plain dicts and lists, for the classifier's decoder. Every
    key stays as it was sent. An object that repeats a key becomes a list of
    one-pair objects, so that every occurrence is still read."""
    if isinstance(value, _JsonObject):
        pairs = [(key, _plain(item)) for key, item in value.pairs]
        return [{key: item} for key, item in pairs] if value.repeated else dict(pairs)
    if isinstance(value, list):
        return [_plain(item) for item in value]
    return value


# ── what a body says ──────────────────────────────────────────────────────

_ERROR_KEYS = ("error", "errors")
_STATUS_KEYS = ("code", "status")
_TEXT_KEYS = ("message", "type", "reason")
_MODEL_KEYS = ("model", "model_version", "modelVersion")


def _stated_by(value: Any) -> list[str]:
    """What one error value states: itself when it is text, its fixed fields
    when it is an object, and the same of each item when it is a list."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, _JsonObject):
        return _stated(value)
    if isinstance(value, list):
        return [text for item in value for text in _stated_by(item)]
    return []


def _stated(body: _JsonObject) -> list[str]:
    """What ``body`` states as an error: only its fixed diagnostic fields, under
    exactly these names, at any depth of ``error`` / ``errors``. A ``message``
    beside an error field states nothing. No other field is evidence of a
    transient failure, whatever it says."""
    errors = [value for key in _ERROR_KEYS for value in body.all(key) if value]
    stated: list[str] = []
    for key in _STATUS_KEYS if errors else (*_STATUS_KEYS, *_TEXT_KEYS):
        for value in body.all(key):
            if isinstance(value, str):
                stated.append(value)
            elif type(value) in (int, float):
                stated.append(f"{key}: {value}")
    for error in errors:
        stated += _stated_by(error)
    for choice in _choices(body):
        for key in _ERROR_KEYS:
            for error in choice.all(key):
                stated += _stated_by(error)
    return stated


def _choices(body: _JsonObject) -> Iterator[_JsonObject]:
    for choices in body.all("choices"):
        for choice in choices if isinstance(choices, list) else ():
            if isinstance(choice, _JsonObject):
                yield choice


def _reports_error(body: _JsonObject) -> bool:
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


def _models(body: _JsonObject) -> Iterator[str]:
    """Every model the body names, every occurrence of a repeated key included.
    Reply text is never searched."""
    for key in _MODEL_KEYS:
        for value in body.all(key):
            if isinstance(value, str) and value.strip():
                yield value
    for key in ("message", "error"):
        for value in body.all(key):
            if isinstance(value, _JsonObject):
                yield from _models(value)


def _completion(body: _JsonObject) -> tuple[str, str]:
    """``(reply, "")``, or ``("", why this is no finished assistant reply)``.

    Every choice must say that it is an assistant message (``role`` is there
    and is ``assistant``) and that it is finished (``finish_reason`` is there
    and is ``stop``), with no refusal and no tool or function call, and all of
    them must carry the same non-empty text. A reply that leaves the role or
    the finish reason out, or gives ``null``, is not known to be complete."""
    choices = _one(body, "choices")
    if not isinstance(choices, list) or not choices:
        return "", _EMPTY_COMPLETION
    replies: list[str] = []
    for choice in choices:
        message = _one(choice, "message")
        if not isinstance(message, _JsonObject):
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


def _token_count(usage: Any, key: str) -> int:
    """A token count of the usage object. Missing, repeated with different
    values, or anything but a sane ``int`` (so not ``true``) is 0."""
    count = _one(usage, key)
    return count if type(count) is int and 0 <= count <= _MAX_TOKEN_COUNT else 0


# ── transport ─────────────────────────────────────────────────────────────

_COMPLETE = "complete"
_TRUNCATED = "truncated"  # longer than the byte limit
_TIMED_OUT = "timed_out"  # the deadline passed while the body was read
_BROKEN = "broken"  # the response was not framed, or did not arrive, as HTTP requires


@dataclass(frozen=True)
class _HttpReply:
    status: int
    body: bytes
    state: str
    """One of the four states above. Only a complete body is ever read."""
    retry_after: int | None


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


def _retry_after_seconds(values: Sequence[str] | None) -> int | None:
    """The ``Retry-After`` header as whole seconds from now. None when it is
    absent, unreadable or sent with different values."""
    distinct = {(value or "").strip() for value in values or ()}
    if len(distinct) != 1:
        return None
    text = distinct.pop()
    if _DELTA_SECONDS_RE.fullmatch(text):
        return int(text)
    try:
        when = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    return max(0, math.ceil((when - dt.datetime.now(dt.timezone.utc)).total_seconds()))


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
    """At most ``limit`` bytes of the body and the state it was read in. Never
    raises: by now the status is known, and it outlives a body that fails."""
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
    return b"".join(chunks)[:limit], state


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
        retry_after = _retry_after_seconds(response.headers.get_all("Retry-After"))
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
        secret = _Secret(api_key)
        # Before any connection is opened: a URL is logged by servers and proxies.
        problem = secret.url_problem(self.endpoint)
        if problem is not None:
            return self._failure(task, started, problem)
        # No subprocess here, so the spawn-boundary check is made directly.
        subprocess_runner.check_launch_baseline(task.cwd)
        try:
            # Every result of an exchange is sealed, whichever way it was built.
            result = secret.seal(self._exchange(task, started, api_key, secret))
            if result.success and _REDACTED in (
                result.summary.strip(),
                result.raw_response.strip(),
            ):
                # Nothing of the reply could be kept, so there is no audit in
                # it: a placeholder is not an assessment.
                return self._failure(
                    task,
                    started,
                    _WITHHELD_COMPLETION,
                    opaque=True,
                    models=tuple(result.reported_models),
                )
            return result
        except Exception:  # noqa: BLE001 — dispatch must not raise (BaseExecutor contract)
            # Whatever the endpoint sent that reading, redacting or sealing
            # could not take: nothing of it, and nothing of the exception
            # (which may quote it), is in this result.
            return self._failure(task, started, _UNUSABLE_RESPONSE, opaque=True)

    def _exchange(
        self, task: DispatchTask, started: dt.datetime, api_key: str, secret: _Secret
    ) -> DispatchResult:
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
                return self._failure(task, started, [ErrorPart([_UNREACHABLE_SIGNAL])])
            return self._failure(task, started, "request failed before a response was read")
        return self._read_reply(task, started, reply, secret)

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

    def _read_reply(
        self, task: DispatchTask, started: dt.datetime, reply: _HttpReply, secret: _Secret
    ) -> DispatchResult:
        env = task.child_env()
        # Everything below is derived from ``body`` (the document as it was
        # sent, parsed first and only then cleared of the key), or from
        # ``text`` when a complete body is not one JSON object. A body that was
        # cut short, timed out or broke its framing gives neither: a piece of a
        # reply can end in the middle of an escaped key, and what is left of
        # one is not found by looking for the whole. Only its status is read.
        body: _Body | None = None
        text = ""
        if reply.state == _COMPLETE:
            try:
                raw = reply.body.decode("utf-8")
            except UnicodeDecodeError:
                # Not text. It is searched for what rules a retry out, and no more.
                text = reply.body.decode("utf-8", errors="replace")
            else:
                body = _parse_body(raw, secret)
                text = "" if body is not None else raw
            text = redact_secrets(secret.scrub(text), env)
        # Read before any status branch.
        models: tuple[str, ...] = ()
        if body is not None:
            models = tuple(dict.fromkeys(redact_secrets(m, env) for m in _models(body.root)))
        status = reply.status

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
            said = [f"HTTP {status}"]
            if status in _STATUS_SIGNALS:
                said.append(_STATUS_SIGNALS[status])
            stated = list(said)
            if reply.retry_after is not None:
                # Stated only, and already as :func:`_delays_marked` writes a
                # delay, so that its number is never a status code.
                stated.append(f"{_DELAY}:{reply.retry_after}")
            if body is not None:
                stated += _stated(body.root)
            # The whole response is searched for what rules a retry out.
            everything: list[Any] = list(said)
            if body is not None:
                everything.append(_plain(body.root))
            elif text:
                everything.append(text)
            return self._failure(
                task,
                started,
                [ErrorPart(everything, stated=stated)],
                # Only a 429 may turn out to be transient, and only when its
                # body is one complete, unambiguous JSON object, all of it read.
                opaque=status != 429 or body is None or body.repeated or body.withheld,
                models=models,
            )
        if reply.state == _TIMED_OUT:
            return self._timeout(task, started)
        if reply.state == _TRUNCATED:
            return self._failure(
                task,
                started,
                f"response exceeded the {self.max_response_bytes}-byte limit",
                opaque=True,
            )
        if reply.state == _BROKEN:
            # The connection failed part-way. What arrived is a piece of a
            # reply, so it is not read at all.
            return self._failure(task, started, [ErrorPart([_UNREACHABLE_SIGNAL])])
        if body is None:
            # Malformed: unreadable, so never transient.
            return self._failure(task, started, [ErrorPart([text])], opaque=True)
        root = body.root
        if _reports_error(root):
            return self._failure(
                task,
                started,
                [ErrorPart(_plain(root), stated=_stated(root))],
                opaque=True,
                models=models,
            )

        summary, problem = _completion(root)
        if problem:
            # A body with no reply may explain itself in a bare ``message``.
            messages = [_plain(m) for m in root.all("message") if m]
            explained = problem == _EMPTY_COMPLETION and messages
            return self._failure(
                task,
                started,
                [ErrorPart(messages)] if explained else problem,
                opaque=True,
                models=models,
            )
        usage = _one(root, "usage")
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
        error: str | list[ErrorPart],
        *,
        opaque: bool = False,
        models: tuple[str, ...] = (),
    ) -> DispatchResult:
        """A string is our own message; parts are endpoint text, already scrubbed,
        which only the classifier reads. Once it is decoded for the classifier,
        its delays are marked (:func:`_delays_marked`) and it is classified
        again."""
        result = build_result(
            task,
            agent=self.agent_name,
            started=started,
            error=error,
            opaque=opaque,
            reported_models=models,
            model_version=models[0] if models else None,
        )
        read = (result.diagnostic_signals, result.diagnostic_stated)
        signals, stated = map(_delays_marked, read)
        if isinstance(error, str) or read == (signals, stated):
            return result
        return with_failure_line(
            dataclasses.replace(result, diagnostic_signals=signals, diagnostic_stated=stated)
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

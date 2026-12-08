"""The one decode-first reader and scrubber of provider text.

Order is fixed: DECODE (JSON, JSON nested in strings, JSON-escaped strings),
then scrub every decoded string, and only then may a caller truncate.

* :func:`normalize_diagnostic` is what classification, error building and every
  log, print and persistence path use for stderr, error items and diagnostics.
* :func:`sanitize_reply` is the same walk for an audit reply, which keeps its
  JSON shape because it is parsed afterwards.
* :func:`redact_reply` strips secrets only from a work-product reply.

What cannot be decoded safely (leftover escapes, broken JSON, duplicate keys,
too deep, too large) is replaced by a fixed message and a fingerprint, never by
a slice of the input.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dontpanic_orchestrate.codex_stream import strip_code_fence
from dontpanic_orchestrate.secret_patterns import SECRET_REGEXES

MAX_DEPTH = 6
"""Levels of JSON-inside-a-string that are decoded."""
MAX_CHARS = 4_000_000
MAX_NODES = 100_000
_MAX_NESTING = 64  # containers inside containers
FINGERPRINT_LENGTH = 16
UNREADABLE = "unreadable diagnostic dropped"

GEMINI_API_KEY_ENV = "GEMINI_API_KEY"

# ── secrets ───────────────────────────────────────────────────────────

_REDACTED = "[REDACTED]"
# Always secret, whatever the value looks like.
_PROVIDER_KEY_ENVS = frozenset(
    {
        GEMINI_API_KEY_ENV,
        "GOOGLE_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
    }
)
# Other names that suggest a credential; short values ("1", "true") are skipped.
_SECRET_NAME_RE = re.compile(
    r"(?:_KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|WEBHOOK_URL)S?$", re.IGNORECASE
)
_MIN_GUESSED_SECRET = 8
_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]*")
_KEY_ASSIGNMENT_RE = re.compile(
    rf"({GEMINI_API_KEY_ENV}[\"']?\s*[=:]\s*[\"']?)(?!\[REDACTED\])[^\s\"',}}\\]+"
)


def _secret_values(env: Mapping[str, str] | None) -> list[str]:
    """Literal credential values of the child and process environments, longest
    first. Used only for replacement; never log them."""
    found: set[str] = set()
    for source in (env or {}, os.environ):
        for name, raw in source.items():
            value = (raw or "").strip()
            if value and (
                name in _PROVIDER_KEY_ENVS
                or (len(value) >= _MIN_GUESSED_SECRET and _SECRET_NAME_RE.search(name))
            ):
                found.add(value)
    return sorted(found, key=len, reverse=True)


def redact_secrets(text: str, env: Mapping[str, str] | None = None) -> str:
    """Remove known credential values (see :func:`_secret_values`), the Gemini
    key shapes and every shared secret shape from ``text``."""
    if not text:
        return text
    out = text
    for value in _secret_values(env):
        out = out.replace(value, _REDACTED)
    out = _GOOGLE_KEY_RE.sub(_REDACTED, out)
    # A bare "GEMINI_API_KEY is not set; set GEMINI_API_KEY" has no = or :
    # and is left readable.
    out = _KEY_ASSIGNMENT_RE.sub(rf"\g<1>{_REDACTED}", out)
    for rx in SECRET_REGEXES:
        out = rx.sub(_REDACTED, out)
    return out


# ── local paths ───────────────────────────────────────────────────────

# Providers print the location of their local error reports; temp and home
# paths carry machine and user names.
# A quoted location ends at its quote; an unquoted one may contain spaces, so
# the rest of its line goes.
_REPORT_PATH_RE = re.compile(
    r"(report (?:is )?available at:?[ \t]*(?:\r?\n[ \t]*)?)"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|`[^`\r\n]*`|[^\r\n]+)",
    re.IGNORECASE,
)
_ROOTS = r"(?:(?:/private)?/(?:var/folders|var/tmp|tmp)|/Users|/home|/root)/"
_DRIVE = r"[A-Za-z]:[\\/]Users[\\/]"
_PATH_START = rf"(?:(?:file://)?{_ROOTS}|{_DRIVE})"
_QUOTED_PATH_RE = re.compile(
    "|".join(rf"(?<={q}){_PATH_START}[^{q}\r\n]*(?={q})" for q in ('"', "'", "`"))
)
_LOCAL_PATH_RE = re.compile(
    rf"(?:file://|(?<![\w./~-])){_ROOTS}[^\s\"'`<>|,;()\[\]{{}}]*"
    rf"|\b{_DRIVE}[^\s\"'<>|]*"
)
_LOCAL_PATH = "[local-path]"


def scrub_local_paths(text: str) -> str:
    """Replace local filesystem paths. Run on the complete text: an excerpt that
    starts inside a path no longer looks like one."""
    out = _REPORT_PATH_RE.sub(rf"\g<1>{_LOCAL_PATH}", text)
    out = _LOCAL_PATH_RE.sub(_LOCAL_PATH, _QUOTED_PATH_RE.sub(_LOCAL_PATH, out))
    # A home directory outside the usual roots, or glued to other text.
    home = os.path.expanduser("~").rstrip("/\\")
    if len(home) > 1:
        rest = r"(?![\w-])[^\s\"'`<>|,;()\[\]{}]*"
        out = re.sub(re.escape(home) + rest, _LOCAL_PATH, out)
    return out


def clean_text(text: str, env: Mapping[str, str] | None = None) -> str:
    """Redact secrets and local filesystem paths. Run on the complete text.
    Does NOT decode: provider text goes through :func:`normalize_diagnostic`."""
    if not text:
        return text
    return scrub_local_paths(redact_secrets(text, env))


# ── decoding ──────────────────────────────────────────────────────────

_STREAM_TYPES = frozenset(
    {
        "thread.started",
        "turn.started",
        "turn.completed",
        "turn.failed",
        "item.started",
        "item.updated",
        "item.completed",
        "result",
        "error",
    }
)
_JSON_DECODER = json.JSONDecoder()


def _json_value(text: str) -> Any:
    """``text`` as a JSON object, array or string; None for anything else."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict | list | str) else None


def decode_reply(text: str) -> list[tuple[bool, Any]] | None:
    """The decoded parts of a structured reply, as ``(is_json, value)``: one
    part for a bare or fenced JSON document, one per line for a JSON-lines
    stream (whose other lines stay text). None when ``text`` is not structured."""
    for candidate in (text.strip(), strip_code_fence(text)):
        value = _json_value(candidate)
        if value is not None:
            return [(True, value)]
    lines = [line for line in text.split("\n") if line.strip()]
    values = [_json_value(line) for line in lines]
    values = [None if isinstance(value, str) else value for value in values]
    stream = any(isinstance(v, dict) and str(v.get("type")) in _STREAM_TYPES for v in values)
    if not stream and (len(lines) < 2 or None in values):
        return None
    return [
        (False, line) if value is None else (True, value)
        for line, value in zip(lines, values, strict=True)
    ]


def encode_reply(parts: Sequence[tuple[bool, Any]]) -> str:
    return "\n".join(
        json.dumps(value, ensure_ascii=False) if is_json else value for is_json, value in parts
    )


def redact_reply(text: str, env: Mapping[str, str] | None = None) -> str:
    """:func:`redact_secrets` over a reply. A structured one is decoded first, so
    an escaped secret is seen as itself; it is re-serialized only when something
    was removed."""
    parts = decode_reply(text) if text else None
    if parts is None:
        return redact_secrets(text, env)

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return redact_reply(value, env)
        if isinstance(value, dict):
            return {redact_secrets(k, env): clean(v) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value

    cleaned = [
        (is_json, clean(value) if is_json else redact_secrets(value, env))
        for is_json, value in parts
    ]
    return text if cleaned == parts else encode_reply(cleaned)


# ── capture-time redaction (Plan 2026-06-12-001 F001; PR56 r3422558956) ────────
#
# Secret-NAMED keys: a JSON field with one of these names is redacted by key,
# whatever its value looks like (``"password": "synthetic-value"`` is not a
# credential SHAPE, but it is a credential FIELD).
_SECRET_KEY_NAMES = (
    r"(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|authorization|"  # noqa: S105
    r"access[_-]?key|client[_-]?secret|private[_-]?key|credentials?|session[_-]?id)"
)
SECRET_KEY_RE = re.compile(rf"^{_SECRET_KEY_NAMES}$", re.IGNORECASE)
REDACTED_FIELD = "[redacted-secret]"
# The same rule applied TEXTUALLY, for JSON that lives inside a string (a
# Codex stream's ``item.text`` carries the verdict JSON as one string value).
# Keeps ``"key": `` and replaces the whole scalar value.
_JSON_SECRET_KV_RE = re.compile(
    # Group 2 = optional backslash, i.e. the quoting level: plain JSON, or JSON
    # carried INSIDE a JSON string where quotes arrive as \" (a Codex stream's
    # item.text). Reused via \2 and in the replacement so the surrounding
    # document stays valid at either level.
    rf'((\\?)"{_SECRET_KEY_NAMES}\2"\s*:\s*)'
    r'(?:\2"(?:[^"\\]|\\[^"])*\2"|-?\d[\d.eE+-]*|true|false|null)',
    re.IGNORECASE,
)
# JSON-SAFE header pattern. The shared capabilities pattern is
# ``(Authorization\s*:\s*)[^\r\n]+`` — greedy to end-of-line, which inside a
# JSON string swallows the closing quote, bracket and brace and turned a valid
# auditor verdict into ``dispatch_response_malformed`` (review finding). This
# variant stops at quotes and backslashes so it can never cross a JSON string
# boundary; the shared list is reused minus that one greedy pattern.
_GREEDY_HEADER_PATTERN = r"(Authorization\s*:\s*)[^\r\n]+"
_BOUNDED_HEADER_RE = re.compile(r"(Authorization\s*:\s*)[^\r\n\"'\\]+", re.IGNORECASE)


def _safe_text_patterns() -> tuple[re.Pattern[str], ...]:
    from dontpanic_orchestrate.capabilities_setup_evidence import _SECRET_PATTERNS

    return (
        _BOUNDED_HEADER_RE,
        *(p for p in _SECRET_PATTERNS if p.pattern != _GREEDY_HEADER_PATTERN),
    )


def _redact_embedded_json_spans(text: str) -> str:
    """Find every JSON object/array embedded in ``text`` (prose may surround
    it), redact each structurally, and splice the compact re-serialization
    back. Structural handling is what defeats escaped quotes and secret-named
    containers that a key/value regex cannot see (review finding)."""
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch not in "[{":
            out.append(ch)
            i += 1
            continue
        try:
            parsed, end = _JSON_DECODER.raw_decode(text, i)
        except (json.JSONDecodeError, RecursionError):
            out.append(ch)
            i += 1
            continue
        if not isinstance(parsed, (dict, list)):
            out.append(ch)
            i += 1
            continue
        redacted = _redact_value(parsed)
        out.append(text[i:end] if redacted == parsed else json.dumps(redacted, ensure_ascii=False))
        i = end
    return "".join(out)


def _redact_text(text: str) -> str:
    """Embedded JSON structurally, then credential shapes + secret-named
    ``"key": value`` pairs textually. Every textual pattern is JSON-safe (none
    consumes a quote), so a document stays parseable."""
    from dontpanic_orchestrate.capabilities_setup_evidence import _redaction_marker

    text = _redact_embedded_json_spans(text)
    out = _JSON_SECRET_KV_RE.sub(
        lambda m: f'{m.group(1)}{m.group(2)}"{REDACTED_FIELD}{m.group(2)}"', text
    )
    for pattern in _safe_text_patterns():
        out = pattern.sub(_redaction_marker, out)
    return out


def _redact_value(value: Any, key: str | None = None) -> Any:
    """Structure-aware redaction over a parsed JSON value.

    Order matters (review finding): a secret-NAMED key is redacted as a whole
    BEFORE descending, so ``{"credentials": {"value": …}}`` and
    ``{"token": [ … ]}`` collapse to the marker instead of leaking through a
    container. A string that itself parses as a JSON object/array (the Codex
    ``item.text`` shape) is redacted structurally and re-serialized compactly,
    so escaped quotes inside embedded JSON cannot evade the textual pattern.
    """
    if key is not None and SECRET_KEY_RE.match(key) and value is not None:
        return REDACTED_FIELD
    if isinstance(value, dict):
        return {k: _redact_value(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _redact_json_document(text: str) -> str | None:
    """Redact ``text`` as one JSON document. Returns the original text when
    nothing changed (byte-for-byte, so clean captures keep their formatting and
    the sanitizer stays idempotent), a re-serialized document when something was
    redacted, or ``None`` when ``text`` is not a JSON document."""
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return None
    redacted = _redact_value(parsed)
    if redacted == parsed:
        return text
    return json.dumps(redacted, ensure_ascii=False, indent=2)


def _redact_structured(text: str) -> str:
    """Redact with awareness of the three shapes the audit parser accepts:
    a bare JSON document, a fenced one, or a Codex JSONL stream.
    Anything else is treated as prose under the JSON-safe text patterns."""
    whole = _redact_json_document(text)
    if whole is not None:
        return whole
    stripped = text.strip()
    if stripped.startswith("```"):
        inner = strip_code_fence(text)
        redacted_inner = _redact_json_document(inner)
        if redacted_inner is not None and inner in text:
            return text.replace(inner, redacted_inner, 1)
    lines = text.splitlines(keepends=True)
    if len(lines) > 1 and all(
        (not ln.strip()) or _redact_json_document(ln.strip()) is not None for ln in lines
    ):
        out: list[str] = []
        for ln in lines:
            core = ln.strip()
            if not core:
                out.append(ln)
                continue
            red = _redact_json_document(core)
            if red is None or red == core:
                out.append(ln)
            else:
                # One JSON value per line: keep the stream line-delimited.
                out.append(ln.replace(core, json.dumps(json.loads(red), ensure_ascii=False), 1))
        return "".join(out)
    return _redact_text(text)


def sanitize_capture(text: str) -> str:
    """Plan 2026-06-12-001 F001 — capture-time sanitizer for audit evidence.

    Pure + idempotent. Two layers, applied by the evidence writer BEFORE the
    first byte is persisted (committed envelopes are immutable, so the
    writer is the only correct fix point):

    1. Operator identity: the home directory becomes ``<home>``,
       ``user@host`` becomes ``<operator>@<host>``, remaining bare username
       tokens become ``<operator>``.
    2. Credentials, structure-aware (PR56 r3422558956 / PR49 r3408996302):
       when the capture is JSON — bare, fenced, or a Codex JSONL stream —
       it is parsed, secret-NAMED fields (``password``, ``token``,
       ``api_key``, ``authorization``, …) are redacted by key, credential
       SHAPES (bearer headers, prefixed API keys, ``token=`` pairs, JWTs,
       cloud key ids) are redacted inside string values, and the document
       is re-serialized, so the parser downstream still sees a valid
       verdict. Prose gets the same shapes through JSON-safe patterns (none
       consumes a quote). The key half of ``key=value`` is kept so the
       operator sees what was elided. Clean input is returned unchanged.

    Residual limitation (deliberate): sensitive PROSE that matches no
    credential shape or secret key name, and the full local-context
    transcript itself, are still persisted — the audit trail needs the
    verdict text. This function does not remove absolute paths; the transcript
    writers also pass its output through ``clean_text``, which does. Exported so
    the pre-impl sufficiency writer uses the same sanitizer."""
    home = str(Path.home())
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 — no resolvable user: nothing to scrub
        user = ""
    host = socket.gethostname()
    out = text.replace(home, "<home>")
    if user:
        out = out.replace(f"{user}@{host}", "<operator>@<host>")
        out = out.replace(user, "<operator>")
    return _redact_structured(out)


# ── the decode-first walk ─────────────────────────────────────────────

# The opening of an object or array that did not decode: where it ends, and so
# where a secret in it ends, is unknown.
_BROKEN_RE = re.compile(r'''[\[{]\s*"''')
# Escapes left over after decoding.
_ESCAPE_RE = re.compile(r"""\\(?:["'\\/bfnrt]|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})""")
# A credential assignment whose value holds a quote or backslash has no knowable end.
_OPEN_ENDED_SECRET_RE = re.compile(
    rf"""{_SECRET_KEY_NAMES}["']?\s*[=:]\s*[^\s]*["'\\]""", re.IGNORECASE
)
# Keys whose scalar value is also matched as "key: value" (numbers are matched
# only there, so a token count never reads as a status code).
_STATUS_KEY_RE = re.compile(r"status|code|retry|error|http", re.IGNORECASE)


def short_fingerprint(raw: Any) -> str:
    """Truncated SHA-256 of the raw input."""
    if isinstance(raw, bytes):
        data = raw
    else:
        text = raw if isinstance(raw, str) else json.dumps(raw, default=str)
        data = text.encode("utf-8", errors="surrogatepass")
    return hashlib.sha256(data).hexdigest()[:FINGERPRINT_LENGTH]


def _dropped_reply(text: str, env: Mapping[str, str] | None) -> str:
    """The marker an audit reply keeps where a piece of it was dropped."""
    data = clean_text(text, env).encode("utf-8", errors="surrogatepass")
    return f"unreadable text dropped: len={len(data)} sha256={hashlib.sha256(data).hexdigest()}"


def _loose(text: str) -> str:
    """Best-effort unescape of undecodable text. For signal matching only."""
    for _ in range(MAX_DEPTH):
        out = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), text)
        out = re.sub(r"\\[ntr]", " ", out.replace("\\\\", "\\")).replace('\\"', '"')
        if out == text:
            break
        text = out
    return text


class _OverLimit(Exception):
    pass


class _Walk:
    """One decode-then-scrub pass. ``reply`` keeps the JSON shape and drops only
    the unreadable pieces; otherwise the result is flat readable text."""

    def __init__(self, env: Mapping[str, str] | None, *, reply: bool) -> None:
        self.env = env
        self.reply = reply
        self.opaque = False
        self.nodes = 0
        self.signals: list[str] = []

    def _tick(self) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise _OverLimit

    def _scrub(self, text: str) -> str:
        if self.reply:
            return clean_text(sanitize_capture(redact_secrets(text, self.env)), self.env)
        return sanitize_capture(clean_text(text, self.env))

    def _signal(self, text: str) -> None:
        self.signals.append(redact_secrets(text, self.env))

    def _unreadable(self, raw: str) -> str:
        """Mark the walk opaque. The returned marker is what a reply keeps; a
        diagnostic is replaced whole by ``normalize_diagnostic``."""
        self.opaque = True
        self._signal(_loose(raw))
        return _dropped_reply(raw, self.env)

    def _check_duplicates(self, text: str) -> None:
        """A repeated key hides one of its values from the decoder."""

        def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
            if len({key for key, _ in items}) != len(items):
                self.opaque = True
                self._signal(_loose(text))
            return dict(items)

        try:
            json.loads(text.strip(), object_pairs_hook=pairs)
        except (ValueError, RecursionError):
            pass

    def string(self, text: str, level: int = 0, depth: int = 0) -> str:
        """Decode ``text`` as far as it goes, then scrub what is left."""
        self._tick()
        text = text.encode("utf-8", errors="replace").decode("utf-8")
        parts = decode_reply(text)
        if parts is not None:
            if level >= MAX_DEPTH:
                return self._unreadable(text)
            self._check_duplicates(text)
            decoded = [
                (is_json, self.value(value, level + 1, depth))
                if is_json
                else (False, self.string(value, level, depth))
                for is_json, value in parts
            ]
            if self.reply:
                return encode_reply(decoded)
            return "\n".join(self.render(value) for _, value in decoded)
        return self._embedded(text, level, depth)

    def _embedded(self, text: str, level: int, depth: int) -> str:
        """Prose, which may hold JSON objects or arrays."""
        pieces: list[tuple[bool, Any, str]] = []  # (is_json, value, source)
        done = 0
        for match in re.finditer(r"[\[{]", text):
            start = match.start()
            if start < done:
                continue
            self._tick()
            try:
                value, end = _JSON_DECODER.raw_decode(text, start)
            except ValueError:
                continue
            except RecursionError:
                return self._unreadable(text)
            pieces.append((False, text[done:start], text[done:start]))
            pieces.append((True, value, text[start:end]))
            done = end
        pieces.append((False, text[done:], text[done:]))

        judged: list[str] = []
        for is_json, _, source in pieces:
            if not is_json:
                self._signal(source)
                # Known values and paths go first: they are not "escapes".
                judged.append(clean_text(source, self.env))
        if any(_BROKEN_RE.search(part) for part in judged):
            return self._unreadable(text)

        out: list[str] = []
        prose = iter(judged)
        for is_json, value, source in pieces:
            if is_json:
                if level >= MAX_DEPTH:
                    out.append(self._unreadable(source))
                    continue
                self._check_duplicates(source)
                decoded = self.value(value, level + 1, depth)
                out.append(
                    json.dumps(decoded, ensure_ascii=False) if self.reply else self.render(decoded)
                )
                continue
            seen = next(prose)
            if _ESCAPE_RE.search(seen) or _OPEN_ENDED_SECRET_RE.search(seen):
                out.append(self._unreadable(source))
            else:
                # The reply form scrubs the source: capture rules run first there.
                out.append(self._scrub(source) if source else "")
        return "".join(out)

    def value(self, value: Any, level: int = 0, depth: int = 0) -> Any:
        """A decoded value with every string in it decoded and scrubbed."""
        self._tick()
        if depth > _MAX_NESTING:
            raise _OverLimit
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for key, item in value.items():
                key = str(key)
                self._status_signal(key, item)
                name = self.string(key, level, depth + 1)
                if SECRET_KEY_RE.match(key) and item is not None:
                    # Never shown, but still searched for signals.
                    before = self.opaque
                    self.value(item, level, depth + 1)
                    self.opaque = before
                    out[name] = REDACTED_FIELD
                else:
                    out[name] = self.value(item, level, depth + 1)
            return out
        if isinstance(value, list | tuple):
            return [self.value(item, level, depth + 1) for item in value]
        if isinstance(value, bytes):
            value = value.decode(errors="replace")
        if isinstance(value, str):
            return self.string(value, level, depth + 1)
        return value

    def _status_signal(self, key: str, item: Any) -> None:
        if _STATUS_KEY_RE.search(key) and isinstance(item, str | int | float):
            if not (isinstance(item, str) and decode_reply(item) is not None):
                self._signal(f"{key}: {item}")

    def render(self, value: Any) -> str:
        """A scrubbed value as flat text: no quoting, so nothing to escape and a
        cut anywhere leaves readable text."""
        if isinstance(value, dict):
            return "; ".join(f"{key}: {self.render(item)}" for key, item in value.items())
        if isinstance(value, list):
            return "; ".join(self.render(item) for item in value)
        return "" if value is None else str(value)


@dataclass(frozen=True)
class NormalizedDiagnostic:
    text: str
    """Decoded and scrubbed. Safe to print or persist; truncate only this."""
    opaque: bool
    """It could not be decoded safely; ``text`` is then the fixed message."""
    fingerprint: str
    strings: tuple[str, ...] = field(default=(), repr=False)
    """Every decoded string and status pair, secrets removed. For signal
    matching only: never print or persist these."""

    @property
    def signals(self) -> str:
        return "\n".join(self.strings)


def normalize_diagnostic(
    raw: Any, env: Mapping[str, str] | None = None, *, joiner: str = "\n"
) -> NormalizedDiagnostic:
    """Decode, then scrub, provider diagnostics. ``raw`` is text, bytes or an
    already parsed structure; a list is read item by item and joined with
    ``joiner``."""
    mark = short_fingerprint(raw)
    if raw is None or (isinstance(raw, str | bytes | list | tuple | dict) and not raw):
        return NormalizedDiagnostic("", False, mark)
    if isinstance(raw, bytes):
        raw = raw.decode(errors="replace")
    source = raw if isinstance(raw, str) else json.dumps(raw, default=str, ensure_ascii=False)
    walk = _Walk(env, reply=False)
    text = ""
    try:
        if len(source) > MAX_CHARS:
            raise _OverLimit
        if isinstance(raw, str):
            text = walk.string(raw)
        elif isinstance(raw, list | tuple):
            shown = [walk.render(walk.value(item)) for item in raw]
            text = joiner.join(part for part in shown if part)
        else:
            text = walk.render(walk.value(raw))
    except (_OverLimit, RecursionError):
        walk._unreadable(source)
    if walk.opaque:
        text = f"{UNREADABLE} (sha256={mark})"
    return NormalizedDiagnostic(text, walk.opaque, mark, tuple(walk.signals))


def diagnostic_text(raw: Any, env: Mapping[str, str] | None = None) -> str:
    """:func:`normalize_diagnostic`, text only."""
    return normalize_diagnostic(raw, env).text


def sanitize_reply(text: str, env: Mapping[str, str] | None = None) -> str:
    """The only form of an audit reply that is parsed or persisted. A structured
    reply is decoded, every decoded string scrubbed, and the result serialized
    again; the original serialized text is never kept."""
    if not text:
        return text
    if len(text) > MAX_CHARS:
        return _dropped_reply(text, env)
    try:
        return _Walk(env, reply=True).string(text)
    except (_OverLimit, RecursionError):
        return _dropped_reply(text, env)


__all__ = [
    "GEMINI_API_KEY_ENV",
    "MAX_CHARS",
    "MAX_DEPTH",
    "MAX_NODES",
    "NormalizedDiagnostic",
    "REDACTED_FIELD",
    "SECRET_KEY_RE",
    "UNREADABLE",
    "clean_text",
    "decode_reply",
    "diagnostic_text",
    "encode_reply",
    "normalize_diagnostic",
    "redact_reply",
    "redact_secrets",
    "sanitize_capture",
    "sanitize_reply",
    "scrub_local_paths",
    "short_fingerprint",
]

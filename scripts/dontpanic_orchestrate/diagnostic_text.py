"""The one decode-first reader of provider text, for CLASSIFICATION ONLY.

No provider or model text is ever printed or persisted, scrubbed or not. Failures
are described by :func:`failure_line` (enums, an exit code, a length and a
fingerprint); this module's decoder exists so that classification sees escaped
and nested text decoded. :func:`normalize_diagnostic` has no text output.

What cannot be decoded safely (leftover escapes, broken JSON, duplicate keys,
too deep, too large) is *opaque*, and an opaque diagnostic is never retried.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dontpanic_orchestrate.secret_patterns import SECRET_REGEXES

MAX_DEPTH = 6
"""Levels of JSON-inside-a-string that are decoded."""
MAX_CHARS = 4_000_000
MAX_NODES = 100_000
_MAX_NESTING = 64  # containers inside containers
FINGERPRINT_LENGTH = 16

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


_FENCE_OPENING_RE = re.compile(r"```[^\n\[{]*")


def _unfenced(text: str) -> str:
    """``text`` without the code fence around it. JSON on the opening line is kept:
    dropping it could hide a billing failure. Audit replies are read by the stricter
    ``codex_stream.strip_code_fence``, which never takes that line for content."""
    stripped = text.strip()
    if not stripped.startswith("```") or "\n" not in stripped:
        return stripped
    return _FENCE_OPENING_RE.sub("", stripped.removesuffix("```"), count=1).strip()


_Part = tuple[bool, Any, str]
"""``(is_json, value, source)``: ``source`` is the exact text ``value`` was
decoded from, or the text itself."""


def _documents(text: str, tick: Callable[[], None]) -> list[_Part]:
    """``text`` cut into its JSON objects and arrays, each whole however many lines
    it spans, and the text around them. Only blank text is dropped. ``tick`` is
    called for every attempt. RecursionError when a document is nested too deep."""
    parts: list[_Part] = []
    done = 0
    for match in re.finditer(r"[\[{]", text):
        start = match.start()
        if start < done:
            continue
        tick()
        try:
            value, end = _JSON_DECODER.raw_decode(text, start)
        except ValueError:
            continue
        parts.append((False, text[done:start], text[done:start]))
        parts.append((True, value, text[start:end]))
        done = end
    parts.append((False, text[done:], text[done:]))
    return [part for part in parts if part[0] or part[2].strip()]


def decode_reply(text: str, tick: Callable[[], None] = lambda: None) -> list[_Part] | None:
    """The decoded parts of a structured reply: a bare or fenced JSON document, or
    the :func:`_documents` of a JSON-lines stream, which may also hold documents
    that span lines. What surrounds a document, such as the opening line of its
    fence, stays text. None when ``text`` is not structured."""
    stripped = text.strip()
    for candidate in (stripped, _unfenced(text)):
        value = _json_value(candidate)
        if value is not None:
            opening = stripped.rpartition(candidate)[0]
            fence = [(False, opening, opening)] if opening else []
            return [*fence, (True, value, candidate)]
    lines = [line for line in text.split("\n") if line.strip()]
    values = [_json_value(line) for line in lines]
    values = [None if isinstance(value, str) else value for value in values]
    stream = any(isinstance(v, dict) and str(v.get("type")) in _STREAM_TYPES for v in values)
    if not stream and (len(lines) < 2 or None in values):
        return None
    try:
        return _documents(text, tick)
    except RecursionError:
        return None  # the caller reads it as prose, which fails the same way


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
        inner = _unfenced(text)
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

# JSON left in text that did not decode. Where it ends, and so where a secret in
# it ends, is unknown, and so is which of its values counts.
_BROKEN_RE = re.compile(
    r'''[\[{]\s*"'''  # the opening of an object or array
    r'''|(?:^|,)[ \t]*"(?:[^"\\\n]|\\.)*"\s*:'''  # a member that lost its object
    r"|```[ \t]*json\w*\b\s*[^\s`]",  # a JSON fence that starts with no document
    re.IGNORECASE | re.MULTILINE,
)
# An object with bare or single-quoted keys: a brace and a "key:" next to it.
_FENCE_RE = re.compile(r"```|~~~")
_LOOSE_OBJECT_RE = re.compile(r"\{[^{}:]*:|:[^{}:]*\}")
# Escapes left over after decoding.
_ESCAPE_RE = re.compile(r"""\\(?:["'\\/bfnrt]|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})""")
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
    """One decode pass that collects classification signals. Nothing it sees is
    ever returned as text: callers get only ``signals`` and ``opaque``."""

    def __init__(
        self, env: Mapping[str, str] | None, select: Callable[[dict], dict] | None = None
    ) -> None:
        self.env = env
        self.select = select
        self.opaque = False
        self.nodes = 0
        self.signals: list[str] = []

    def _tick(self) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise _OverLimit

    def _signal(self, text: str) -> None:
        self.signals.append(redact_secrets(text, self.env))

    def _unreadable(self, raw: str) -> None:
        """Mark the walk opaque; the best-effort unescaped text is still searched."""
        self.opaque = True
        self._signal(_loose(raw))

    def _check_duplicates(self, document: str) -> None:
        """A repeated key, at any depth, hides one of its values from the decoder.
        ``document`` is the source of exactly one decoded value: a code fence or a
        second line would end the check before it saw every object."""
        repeated = False

        def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
            nonlocal repeated
            found = dict(items)
            repeated = repeated or len(found) != len(items)
            return found

        try:
            json.loads(document, object_pairs_hook=pairs)
        except (ValueError, RecursionError):
            repeated = True  # it decoded before, so it was not checked: fail closed
        if repeated:
            self._unreadable(document)

    def _check_fenced(self, parts: list[_Part]) -> None:
        """A fence quotes documents, so an object left in the text of a fenced reply
        is one that did not decode, whatever the fence's language tag. Fences are not
        paired up: one left open would swap inside and outside. Without any fence
        ``{ code: 429 }`` is ordinary log text."""
        left = "\n".join(source for is_json, _, source in parts if not is_json)
        if _FENCE_RE.search(left) and _LOOSE_OBJECT_RE.search(left):
            self.opaque = True

    def string(self, text: str, level: int = 0, depth: int = 0) -> None:
        """Decode ``text`` as far as it goes, collecting signals."""
        self._tick()
        text = text.encode("utf-8", errors="replace").decode("utf-8")
        parts = decode_reply(text, self._tick)
        if parts is not None:
            if level >= MAX_DEPTH:
                return self._unreadable(text)
            self._check_fenced(parts)
            for is_json, value, source in parts:
                if is_json:
                    self._check_duplicates(source)
                    self.value(value, level + 1, depth)
                else:
                    self.string(value, level, depth)
            return None
        return self._embedded(text, level, depth)

    def _embedded(self, text: str, level: int, depth: int) -> None:
        """Prose, which may hold JSON objects or arrays."""
        try:
            pieces = _documents(text, self._tick)
        except RecursionError:
            return self._unreadable(text)
        self._check_fenced(pieces)

        judged: list[str] = []
        for is_json, _, source in pieces:
            if not is_json:
                self._signal(source)
                # Known values and paths go first: they are not "escapes".
                judged.append(clean_text(source, self.env))
        if any(_BROKEN_RE.search(part) for part in judged):
            return self._unreadable(text)

        prose = iter(judged)
        for is_json, value, source in pieces:
            if is_json:
                if level >= MAX_DEPTH:
                    self._unreadable(source)
                    continue
                self._check_duplicates(source)
                self.value(value, level + 1, depth)
                continue
            if _ESCAPE_RE.search(next(prose)):
                self._unreadable(source)
        return None

    def value(self, value: Any, level: int = 0, depth: int = 0) -> None:
        """Every key and string of a decoded value, decoded in turn."""
        self._tick()
        if depth > _MAX_NESTING:
            raise _OverLimit
        if isinstance(value, dict):
            for key, item in (self.select(value) if self.select else value).items():
                key = str(key)
                self._status_signal(key, item)
                if self.select is None:
                    self.string(key, level, depth + 1)
                self.value(item, level, depth + 1)
        elif isinstance(value, list | tuple):
            for item in value:
                self.value(item, level, depth + 1)
        elif isinstance(value, bytes):
            self.string(value.decode(errors="replace"), level, depth + 1)
        elif isinstance(value, str):
            self.string(value, level, depth + 1)
        elif value is not None and not isinstance(value, bool):
            self._signal(str(value))

    def _status_signal(self, key: str, item: Any) -> None:
        if _STATUS_KEY_RE.search(key) and isinstance(item, str | int | float):
            if not (isinstance(item, str) and decode_reply(item) is not None):
                self._signal(f"{key}: {item}")


@dataclass(frozen=True)
class NormalizedDiagnostic:
    """What classification may know about provider text. There is no text field
    by design: nothing here can be printed or persisted."""

    opaque: bool
    """It could not be decoded safely (limits, broken or ambiguous JSON, leftover
    escapes)."""
    fingerprint: str
    length: int = 0
    """Characters of the raw input."""
    strings: tuple[str, ...] = field(default=(), repr=False)
    """Every decoded string and status pair, secrets removed. For signal
    matching only: never print or persist these."""

    @property
    def signals(self) -> str:
        return "\n".join(self.strings)


def normalize_diagnostic(
    raw: Any,
    env: Mapping[str, str] | None = None,
    *,
    select: Callable[[dict], dict] | None = None,
) -> NormalizedDiagnostic:
    """Decode provider text for CLASSIFICATION ONLY. ``raw`` is text, bytes or an
    already parsed structure. Over any limit, or when anything cannot be decoded
    safely, the result is opaque. ``select`` picks the fields to read of every
    object, at any depth and inside JSON text too; without it all are read."""
    mark = short_fingerprint(raw)
    if raw is None or (isinstance(raw, str | bytes | list | tuple | dict) and not raw):
        return NormalizedDiagnostic(False, mark)
    undecodable = False
    if isinstance(raw, bytes):
        try:
            raw = raw.decode()
        except UnicodeDecodeError:
            # Read for signals, but whatever it hides makes the whole opaque.
            raw = raw.decode(errors="replace")
            undecodable = True
    source = raw if isinstance(raw, str) else json.dumps(raw, default=str, ensure_ascii=False)
    walk = _Walk(env, select)
    if undecodable:
        walk.opaque = True
    try:
        if len(source) > MAX_CHARS:
            raise _OverLimit
        if isinstance(raw, str):
            walk.string(raw)
        elif isinstance(raw, list | tuple):
            for item in raw:
                walk.value(item)
        else:
            walk.value(raw)
    except (_OverLimit, RecursionError):
        walk._unreadable(source)
    return NormalizedDiagnostic(walk.opaque, mark, len(source), tuple(walk.signals))


# ── the only text that may describe a provider failure ───────────────

KNOWN_HARNESSES = frozenset({"claude", "codex", "gemini", "ollama", "openrouter", "grok"})
UNRECOGNIZED = "unrecognized"


def harness_label(harness: object) -> str:
    """A harness as an enum: a known name, else ``unrecognized``."""
    return harness if isinstance(harness, str) and harness in KNOWN_HARNESSES else UNRECOGNIZED


def raw_digest(*chunks: Any) -> tuple[int, str]:
    """``(byte length, short sha256)`` of the full raw provider input."""
    digest = hashlib.sha256()
    total = 0
    for chunk in chunks:
        if chunk is None:
            continue
        if isinstance(chunk, bytes):
            data = chunk
        else:
            text = chunk if isinstance(chunk, str) else json.dumps(chunk, default=str)
            data = text.encode("utf-8", errors="surrogatepass")
        digest.update(data)
        total += len(data)
    return total, digest.hexdigest()[:FINGERPRINT_LENGTH]


def failure_line(harness: object, code: str, exit_code: int | None, length: int, fp: str) -> str:
    """THE failure text, for ``result.error`` and every terminal and log line:
    enums, numbers and a fingerprint, never provider text."""
    return (
        f"{harness_label(harness)} failed: class={code} exit={exit_code} "
        f"len={int(length)} sha256={fp}"
    )


__all__ = [
    "GEMINI_API_KEY_ENV",
    "KNOWN_HARNESSES",
    "MAX_CHARS",
    "MAX_DEPTH",
    "MAX_NODES",
    "NormalizedDiagnostic",
    "REDACTED_FIELD",
    "SECRET_KEY_RE",
    "UNRECOGNIZED",
    "clean_text",
    "decode_reply",
    "failure_line",
    "harness_label",
    "normalize_diagnostic",
    "raw_digest",
    "redact_secrets",
    "sanitize_capture",
    "scrub_local_paths",
    "short_fingerprint",
]

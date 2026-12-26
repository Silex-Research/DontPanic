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
import unicodedata
from bisect import bisect_left
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any, NamedTuple

from dontpanic_orchestrate.codex_stream import strip_code_fence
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

_JSON_DECODER = json.JSONDecoder()


def _json_value(text: str) -> Any:
    """``text`` as a JSON object, array or string; None for anything else."""
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict | list | str) else None


def decode_reply(text: str) -> list[tuple[Any, str]] | None:
    """The decoded values of a structured reply, each with the exact text it was
    decoded from: one for a bare or fenced JSON document, one per line when every line
    is an object or array. None for anything else, also for such lines among others:
    those may be parts of one document that spans lines, so only a search of the whole
    text finds what is JSON in it."""
    for candidate in (text.strip(), strip_code_fence(text)):
        value = _json_value(candidate)
        if value is not None:
            return [(value, candidate)]
    lines = [line for line in text.split("\n") if line.strip()]
    values = [_json_value(line) for line in lines]
    if len(lines) < 2 or any(value is None or isinstance(value, str) for value in values):
        return None
    return list(zip(values, lines, strict=True))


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
# Keys whose scalar value is also matched as "key: value" (numbers are matched
# only there, so a token count never reads as a status code).
_STATUS_KEY_RE = re.compile(r"status|code|retry|error|http", re.IGNORECASE)
# A field that holds a delay, also one that was repeated (``json_object`` marks it).
RETRY_AFTER_KEY_RE = re.compile(r"retry[-_]?after(?:__dup[0-9]+)*", re.ASCII | re.IGNORECASE)
# 12 digits keep a delay finite; 17 decimals are what a JSON float can need.
_SECONDS_RE = re.compile(
    r"(?P<number>[0-9]{1,12}(?:\.[0-9]{1,17})?)(?:[ \t]*(?:s|secs?|seconds?))?",
    re.ASCII | re.IGNORECASE,
)
_HTTP_PHRASES = "|".join(re.escape(status.phrase) for status in HTTPStatus)
# A symbolic name has no digits, so none can be read out of it as a code or a delay.
_CODE_RE = re.compile(
    rf"[1-5][0-9]{{2}}(?: (?:{_HTTP_PHRASES}))?|{_HTTP_PHRASES}|[a-z][a-z_.-]*",
    re.ASCII | re.IGNORECASE,
)


def parse_delay(value: Any) -> float | None:
    """THE reader of a delay, for a field, a header and text alike: ``value`` in
    seconds when it is a number of seconds and nothing else, or None. 0 is a delay."""
    if type(value) not in (str, int, float):
        return None
    if type(value) is not str and not 0 <= value < 10**12:
        return None  # also NaN, and an integer too long to print
    match = _SECONDS_RE.fullmatch(str(value).strip(" \t"))
    return None if match is None else float(match["number"])


def is_code(value: Any) -> bool:
    """``value`` is an HTTP status code (a standard phrase may follow or replace it)
    or one symbolic name, and nothing else."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return False
    return _CODE_RE.fullmatch(str(value).strip()) is not None


# ── whose number is it: delays in text ("Retry-After: 7", "retry after 7 seconds") ──
#
# A number behind the name of a delay belongs to that delay until something else is stated.
# So the whole line is cut into spans first, brackets and embedded JSON included, and only
# then is any of it a delay, a status or prose. Nothing in a value that is no delay is
# evidence, however deep it is nested. The passes over the spans are linear.

TIME_UNIT = (  # but "s" and "us", which can be the end or the whole of another word
    r"(?:[mhdwy]|[mn\u00b5\u03bc]s|[mun\u00b5\u03bc]?secs?|(?:milli|micro|nano)?seconds?|millis"
    r"|min(?:ute)?s?|h(?:ou)?rs?|days?|w(?:ee)?ks?|fortnights?|mo(?:nth)?s?|y(?:ea)?rs?)"
)
# A throttle by the minute.
PER_MINUTE_RE = re.compile(
    r"(?:requests?|tokens?)[ _-]?per[ _-]?minute|per[ _-]minute|PerMinute"
    r"|(?<![a-z])[RT]PM(?![a-z])",
    re.IGNORECASE,
)
RATE_LIMIT_RE = re.compile(r"rate[ _-]?limit", re.IGNORECASE)

_DELAY_NAME_RE = re.compile(
    r"""
    # The end of another name, such as "previous_retry_after" or "x-retry-after".
    (?: (?<![\w.\-\u2010\u2011]) | (?P<prefixed>) )
    retry[-_ ]?after
    # The start of one, such as "retry-after-ms" or "Retry-After (ms):".
    (?P<other> [-_][\w-]{1,40}
      | (?: \w{1,40} | [ \t]*[(\[][a-z \t]{1,40}[)\]] ) (?= ["'`]?[ \t]*[:=] ) )?
    ["'`]? (?: [ \t]*(?P<field>[:=])[ \t]* | [ \t]+ )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_JSON_MARK = "\ufffc"  # stands in a text for one JSON document that was cut out of it
_COUNT = r"[0-9]+(?:,[0-9]{3})*[ \t]+(?:(?:more|input|output)[ \t]+)?"
_TIME = rf"[0-9]+(?:[.,:][0-9]+)*[ \t]*(?:s|{TIME_UNIT})?(?!\w)"
_DOWN = r"""(?<![\w.-])[a-z][\w.-]*[ \t]+(?:is|are|was)[ \t]+(?:[a-z]+[ \t]+)?
    (?:down|busy|overloaded|unavailable|at[ ]capacity)"""
# Behind a labeled number: the end of its clause, and no other number that it may go on with.
_CLAUSE_END = r"""(?=[ \t]*(?:[,;.!?"'`()\]}<\ufffc\r\n]|$))(?![^\w\r\n]*\d)"""
_SEP = r"[ \t]*(?:[(:-][ \t]*)?"
_WORD_END = r"(?![a-z]|[\w.-]*\d)"
_STATUS_LINE = "|".join(
    f"{item.value}(?={_SEP}{re.escape(item.phrase)}{_WORD_END})" for item in HTTPStatus
)
_SPAN_RE = re.compile(
    rf"""
    (?P<json>{_JSON_MARK}) | (?P<open>[(\[{{]) | (?P<close>[)\]}}])
    # The end of a clause, unless it is inside of a bracket that opened in the clause.
    | (?P<stop> [;!?|\u2026\r\n] | [.,](?!\d) | <(?=/?[a-z]) )
    # Where something else can begin: not inside a number.
    | (?P<mark> [&<"'`\u2014] | (?<!\d)[.,:] | :(?!\d)
      | (?<=[ \t]) (?: [-\u2013]+(?=[ \t]) | (?=[a-z_][\w.-]*=)
        | (?: and[ \t]+(?:then|retry|try) | as | at | because | before | by | due | for | from
            | if | max | on | please | see | since | then | until | when | while )(?![\w-]) ) )
    # What can be a status: see _judge.
    | (?P<http> (?<![a-z])HTTP(?:/[0-9.]+)?(?:[ _-]?(?:status|code|error)){{0,2}}["'`]?
        [ \t]*(?:[:=-][ \t]*)?["'`]?[1-5][0-9]{{2}}(?!\w) )
    | (?P<status> (?<![a-z])(?:(?:status|error)[ _-]?)?(?:status|code|error|got|returned)["'`]?
        [ \t]*(?:[:=][ \t]*)?["'`]?[1-5][0-9]{{2}}{_CLAUSE_END}
      | (?<![\w+~/\-\u2010-\u2013\u2212\u00b1])(?: {_STATUS_LINE} | [1-5][0-9]{{2}}(?={_SEP}
          (?: (?:service|unavailable|overloaded|high[ ]demand|capacity|for[ ]model|errors?)
              {_WORD_END} | {_DOWN} )) ) )
    # Positively something else than a delay: an outage or a throttle; a count, a reset or a
    # labeled value, which say nothing about the failure.
    | (?P<stated> {_DOWN} | (?:{_COUNT})?(?:{PER_MINUTE_RE.pattern}|{RATE_LIMIT_RE.pattern}) )
    | (?P<label> {_COUNT}(?:requests?|tokens?)(?!\w)
      | (?<![\w.-])(?: resets?[ \t]+(?:in|at)(?!\w)(?:[ \t]+{_TIME})?
        | request[ _-]?id(?!\w)(?:["'`]?[ \t]*(?:[:=\#][ \t]*)?["'`]?[\w-]*\d[\w-]*)?
        | attempt(?:[ \t]*[:=\#][ \t]*|[ \t]+)[0-9]+(?:(?:/|[ \t]+of[ \t]+)[0-9]+)?(?!\w)
        | (?:key|request|limit|remaining|used|requested)
          [ \t]*(?:[:=\#][ \t]*)?[0-9]+{_CLAUSE_END} ) )
    # The same, but only beside the delay: the next key of an object, or a one-letter name.
    # Not a letter that can be a unit, "times" or an article.
    | (?P<key> (?<=["'`])[a-z_][\w.-]*["'`][ \t]*[:=] )
    | (?P<letter> (?<![\w.-])(?![admshwxy])[a-z][ \t]*(?:[:=\#][ \t]*)?[0-9]{{1,2}}{_CLAUSE_END} )
    # Enough in an error object ("overloaded_error"). In prose it is a word like any other.
    | (?P<outage> overloaded | unavailable | high[ ]demand | capacity )
    # An amount that states nothing, but that a statement may contain.
    | (?P<context> (?<![\w.-])(?: (?:after|again[ \t]+in|errors[ \t]+in)[ \t]+
          (?:{_TIME}|[0-9]+[ \t]+(?:retries|attempts|tries|times)(?!\w))
        | per[ \t]+{TIME_UNIT}(?!\w) | [0-9a-f]{{8}}(?:-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}(?!\w)
        | (?=[\w-]*\d)[^\W\d]\w*(?:-\w+|(?<=\d)\.\d\w*)*(?!\w)
          (?![ \t]*(?:s|us|{TIME_UNIT})(?!\w)) ) )
    # In any script and whatever it counts, a unit alone, or something added.
    | (?P<amount> \d+(?:[.,]\d+)*\w* | (?<![\w']){TIME_UNIT}(?!\w) )
    | (?P<added> [+\u00b1] | (?<!\w)(?:plus|minus)(?!\w) )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_BRACKET_RE = re.compile(r"""\\.|["'`()\[\]{}\r\n]""", re.DOTALL)
_OPENERS = {")": "(", "]": "[", "}": "{"}
_SKIP_RE = re.compile(rf"[^\w.,;!?\r\n{_JSON_MARK}]*")
_URL_RE = re.compile(
    rf"""https?://[^\s{_JSON_MARK}]*[^\s{_JSON_MARK}.,;:!?"'`()\[\]{{}}<>]""", re.IGNORECASE
)
# What makes one amount of two numbers: only marks between them, or a word for a range.
_JOINED_RE = re.compile(r"\W*(?:(?:(?:up[ \t]+)?to|or|and)\b\W*)?", re.IGNORECASE)
_SIGNED_RE = re.compile(r"[-~<>=\u2010-\u2015\u2212][ \t]*$")
_DIGITS_RE = re.compile(r"\d+")
_BARE_AMOUNTS = frozenset({"s", "us", "nan", "inf", "-inf"})
_NOT_ADDED = frozenset(["\u2212", *map(chr, range(0x2190, 0x2200))])  # a minus, and arrows


class _Shapes(dict):
    """For ``str.translate``, one character for one, so offsets stay: a number in any script
    counts as a digit, and any mathematical sign as something added."""

    def __missing__(self, code: int) -> str:
        char = chr(code)
        if char.isnumeric() and not char.isdecimal():
            char = "\u0660"
        elif code > 127 and unicodedata.category(char) == "Sm" and char not in _NOT_ADDED:
            char = "\u00b1"
        self[code] = char
        return char


_SHAPES = _Shapes()


class DiagnosticSpan(NamedTuple):
    """A piece of one text, by its offsets. ``kind`` is a group name of :data:`_SPAN_RE`.
    ``close`` is the end of the whole group, for a bracket that opens a balanced one."""

    start: int
    end: int
    kind: str
    close: int = 0


def _scan_brackets(shape: str, start: int, limit: int) -> tuple[dict[int, int], int]:
    """``({start: end} of every balanced group, end)`` of the line at ``start``. A quoted
    bracket is text, and one that does not close before ``limit`` holds nothing together. The
    line ends at the first break that is not inside of a group."""
    groups: dict[int, int] = {}
    opened: list[tuple[str, int]] = []
    quotes: dict[str, int] = {}  # where in ``opened`` a quote is
    breaks: list[int] = []
    eol = start
    for match in _BRACKET_RE.finditer(shape, start, limit):
        at, char = match.start(), match[0]
        if char in "\r\n":
            breaks.append(at)
            if not opened:
                break
        elif char in "([{":
            opened.append((char, at))
        elif char in quotes and quotes[char] == len(opened) - 1:
            opened.pop()
            del quotes[char]
        elif char in "\"'`":
            if char in quotes:  # a bracket opened behind it is still open, so it was no quote
                opened[quotes.pop(char)] = ("", at)
            if eol <= at:
                eol = shape.find("\n", at, limit)
                eol = limit if eol < 0 else eol
            # One that opens has no word before it, and another one behind it.
            if not shape[max(at - 1, 0)].isalnum() and shape.find(char, at + 1, eol) >= 0:
                quotes[char] = len(opened)
                opened.append((char, at))
        elif opened and opened[-1][0] == _OPENERS.get(char):
            groups[opened.pop()[1]] = at + 1
        while opened and not opened[-1][0]:
            opened.pop()
    inside = sorted(groups.items(), reverse=True)
    covered = start
    for at in breaks:
        while inside and inside[-1][0] < at:
            covered = max(covered, inside.pop()[1])
        if covered <= at:
            return groups, at
    return groups, limit


def _scan_spans(shape: str, start: int, limit: int) -> tuple[list[DiagnosticSpan], int]:
    """``(spans, end)`` of the line at ``start``."""
    groups, stop = _scan_brackets(shape, start, limit)
    return [
        DiagnosticSpan(*match.span(), match.lastgroup or "", groups.get(match.start(), 0))
        for match in _SPAN_RE.finditer(shape, start, stop)
    ], stop


@dataclass
class _Level:
    """One bracket level while :func:`_judge` reads it."""

    first: str = ""  # what its first span with a meaning is
    stated: bool = False
    amounts: bool = False  # it holds an amount that nothing explains
    dirty: bool = False  # ... in the clause that is being read, or in a group of it


def _judge(
    shape: str,
    spans: list[DiagnosticSpan],
    stop: int,
    weigh: Callable[[int], str] | None = None,
) -> tuple[list[str], str]:
    """``(verdicts, first)``: what each span is in its place, which is "stated", "amount"
    (also "context") or "" for neither, and the first of them that is not "". The bracket
    that opens a balanced group speaks for all of it. ``weigh`` does the same for the JSON at
    an offset. Without it the text is itself a string in JSON: that is one clause, and a mere
    label or identifier in it is neither.

    A status is one only if nothing in the rest of its clause is an amount that no statement
    explains, however long the clause is and whatever is nested in it. So this reads from the
    right. With "HTTP" before it, only an amount directly behind it counts."""
    verdicts = [""] * len(spans)
    closing = {span.close for span in spans if span.close}
    levels = [_Level()]
    near = added = False  # an amount comes next, with no word before it; one with a sign
    right = stop
    for index in range(len(spans) - 1, -1, -1):
        start, end, kind, close = spans[index]
        if near:
            gap = shape[start if kind == "mark" else end : right]
            near = _JOINED_RE.fullmatch(gap) is not None
            added = near and (added or _SIGNED_RE.search(gap) is not None)
        right = start
        level = levels[-1]
        verdict = ""
        if kind == "close":
            if end in closing:
                levels.append(_Level(dirty=level.dirty))
            continue
        if kind == "open":
            if not close:
                level.dirty = level.dirty or level.amounts  # it may reach to the end
                continue
            levels.pop()
            inner, level = level, levels[-1]
            level.amounts = level.amounts or inner.amounts
            level.dirty = level.dirty or inner.amounts
            near = near or inner.amounts
            if shape[start] == "(":
                verdict = inner.first
            else:  # data: one amount in it is enough
                verdict = "amount" if inner.amounts else "stated" if inner.stated else ""
        elif kind == "stop":
            if not added:
                near = False
                level.dirty = level.dirty and weigh is None
            continue
        elif kind == "mark":
            continue
        else:
            if kind == "json":
                verdict = weigh(start) if weigh else ""
            elif kind in ("key", "letter") and (weigh is None or len(levels) > 1):
                verdict = "amount" if kind == "letter" else ""
            elif kind in ("label", "context"):
                verdict = {"label": "stated", "context": "context"}[kind] if weigh else ""
            elif kind == "outage":
                verdict = "" if weigh else "stated"
            elif kind in ("amount", "added"):
                verdict = "amount"
            else:
                verdict = "stated"
            strict = kind == "status" or (kind == "http" and weigh is None)
            if (strict and level.dirty) or (kind in ("http", "json") and near):
                verdict = verdict and "amount"
            near = verdict == "amount"
            added = kind == "added"
            level.amounts = level.amounts or near
            level.dirty = level.dirty or near
        if verdict:
            level.first = "stated" if verdict == "stated" else "amount"
            level.stated = level.stated or verdict == "stated"
        verdicts[index] = verdict
    return verdicts, levels[0].first


def _consume_delay(
    text: str, shape: str, name: re.Match[str], limit: int, weigh: Callable[[int], str]
) -> tuple[list[tuple[int, int]], int, float | None]:
    """``(owned, end, seconds)`` of the line behind the name of a delay: the pieces that are
    no evidence (the value, and behind it the amounts that no statement explains), where the
    line ends, and the delay that the whole value is, if it is one.

    A mark is only a candidate for the end of the value. It is the end if a statement comes
    next, or nothing with an amount in it. A balanced group and a JSON document are taken as
    a whole: with an amount that nothing explains, they are a part of the value."""
    start = name.end()
    head = _SKIP_RE.match(shape, start, limit).end()
    spans, stop = _scan_spans(shape, head, limit)
    verdicts, _ = _judge(shape, spans, stop, weigh)
    # Without "=" or ":", words right here are a statement: "retry after the limit resets".
    end = start if name["field"] is None and shape[head:stop][:1].isalpha() else None
    committed = False
    owned: list[tuple[int, int]] = []
    done = start
    for span, verdict in zip(spans, verdicts, strict=True):
        if span.start < done:
            continue
        whole = span.close or span.end
        compound = span.kind == "json" or span.close > 0
        if verdict in ("amount", "context") or (span.kind == "json" and span.start == head):
            done = whole
            if committed:
                owned.append((span.start, whole))
            else:
                end = whole if compound else None
            continue
        if not committed and (compound or span.kind in ("mark", "stop", "open", "close")):
            end = span.start if end is None else end
            done = whole if compound and not verdict else done
        committed = committed or (verdict == "stated" and end is not None)
        if committed and span.kind in ("stated", "label"):  # its words count, not its numbers
            owned += [match.span() for match in _DIGITS_RE.finditer(shape, span.start, span.end)]
        elif committed and span.kind in ("http", "status"):
            owned.append((span.start, span.start))  # apart from the mark before it
    end = stop if end is None else end
    value = text[start:end]
    if value[:1] in ("'", '"', "`") and value[0] == text[end:stop][:1]:
        value = value[1:]
    return [(start, end), *owned], stop, parse_delay(value)


def _weigh_json(value: Any, key: str = "", depth: int = 0) -> str:
    """A JSON value beside a delay: "amount" if one scalar in it is an amount that nothing
    explains, "stated" if one is a statement, such as a validated code, or "". Each scalar is
    read as the text "key: value", so a Retry-After field is a delay of its own and says
    nothing about this one."""
    if depth > _MAX_NESTING:
        return "amount"  # too deep to read
    items: Iterable[tuple[Any, str]] = ()
    text = key
    if isinstance(value, dict):
        items = ((item, name) for name, item in value.items())
    elif isinstance(value, list):
        items = ((item, "") for item in value)
    elif isinstance(value, str) and (documents := decode_reply(value)):
        items = ((document, key) for document, _ in documents)
    elif isinstance(value, str | int | float) and not isinstance(value, bool):
        # A unit alone, NaN and infinity are amounts too.
        bare = str(value).strip().lower() in _BARE_AMOUNTS
        text = f"{key}: " * bool(key) + ("0" if bare else str(value))
    # A line break ends a clause, as ";" does.
    prose = split_delays(re.sub(rf"[\r\n{_JSON_MARK}]", ";", text))[0].translate(_SHAPES)
    found = {_judge(prose, *_scan_spans(prose, 0, len(prose)))[1]}
    found |= {_weigh_json(item, name, depth + 1) for item, name in items}
    return "amount" if "amount" in found else "stated" if "stated" in found else ""


def split_delays(text: str, values: Sequence[Any] = ()) -> tuple[str, float | None, frozenset[int]]:
    """``(prose, delay, owned)``: ``text`` without the value of any ``Retry-After`` in it, and
    the first value that is a delay. A value goes whether or not it is one, so nothing in it
    names a class either. What follows it on the line, and every other line, stays.

    ``values``: the JSON documents that :data:`_JSON_MARK` stands for in ``text``, in order.
    ``owned``: the indices of those that belong to a delay, so are no evidence themselves."""
    names = list(_DELAY_NAME_RE.finditer(text))
    if not names:
        return text, None, frozenset()
    shape = text.translate(_SHAPES)
    marks = [match.start() for match in re.finditer(_JSON_MARK, text)]
    order = {at: index for index, at in enumerate(marks[: len(values)])}

    def weigh(at: int) -> str:
        return _weigh_json(values[order[at]]) if at in order else ""

    prose: list[str] = []
    cut: list[int] = []
    delay, done = None, 0
    limits = [*(name.start() for name in names[1:]), len(text)]
    for name, limit in zip(names, limits, strict=True):
        owned, stop, seconds = _consume_delay(text, shape, name, limit, weigh)
        prose.append(text[done : name.start()])
        done = owned[0][0]
        for start, end in owned:
            prose.append(text[done:start])
            cut += marks[bisect_left(marks, start) : bisect_left(marks, end)]
            done = end
        if delay is None and name["prefixed"] is None and not name["other"]:
            delay = seconds
        prose.append(text[done:stop])
        done = stop
    prose.append(text[done:])
    return " ".join(prose), delay, frozenset(order[at] for at in cut if at in order)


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
    ever returned as text: callers get only ``signals``, ``delay`` and ``opaque``."""

    def __init__(
        self, env: Mapping[str, str] | None, select: Callable[[dict], dict] | None = None
    ) -> None:
        self.env = env
        self.select = select
        self.opaque = False
        self.nodes = 0
        self.signals: list[str] = []
        self.delay: float | None = None

    def _tick(self) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise _OverLimit

    def _signal(self, text: str) -> None:
        self.signals.append(redact_secrets(text, self.env))

    def _delay(self, seconds: float | None) -> None:
        """The first delay counts."""
        self.delay = seconds if self.delay is None else self.delay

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

    def string(self, text: str, level: int = 0, depth: int = 0) -> None:
        """Decode ``text`` as far as it goes, collecting signals."""
        self._tick()
        text = text.encode("utf-8", errors="replace").decode("utf-8")
        values = decode_reply(text)
        if values is not None:
            if level >= MAX_DEPTH:
                return self._unreadable(text)
            for value, source in values:
                self._check_duplicates(source)
                self.value(value, level + 1, depth)
            return None
        return self._embedded(text, level, depth)

    def _embedded(self, text: str, level: int, depth: int) -> None:
        """Prose, which may hold JSON objects or arrays. A line stays whole: a mark stands in it
        for each document, and a document is decoded on its own only if no delay owns it. All
        are checked. Only a ``select`` walk collects evidence, so only there delays matter."""
        prose: list[str] = []
        found: list[tuple[Any, str]] = []  # (value, source)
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
            prose.append(text[done:start])
            found.append((value, text[start:end]))
            done = end
        prose.append(text[done:])
        owned: frozenset[int] = frozenset()
        if self.select is None:
            self._signal(_JSON_MARK.join(prose))
        else:
            # Secrets go first, so that no part of one is read as a number.
            line = _JSON_MARK.join(
                redact_secrets(part, self.env).replace(_JSON_MARK, " ") for part in prose
            )
            line, seconds, owned = split_delays(
                _URL_RE.sub("<url>", line), [value for value, _ in found]
            )
            self._signal(line)
            self._delay(seconds)

        # Known values and paths go first: they are not "escapes".
        judged = [clean_text(part, self.env) for part in prose]
        if any(_BROKEN_RE.search(part) for part in judged):
            self._unreadable(text)  # and what did decode is still read, below
        for part, clean in zip(prose, judged, strict=True):
            if _ESCAPE_RE.search(clean):
                self._unreadable(part)
        for index, (value, source) in enumerate(found):
            if level >= MAX_DEPTH:
                self._unreadable(source)
                continue
            self._check_duplicates(source)
            if index not in owned:
                self.value(value, level + 1, depth)
        return None

    def value(self, value: Any, level: int = 0, depth: int = 0) -> None:
        """Every key and string of a decoded value, decoded in turn."""
        self._tick()
        if depth > _MAX_NESTING:
            raise _OverLimit
        if isinstance(value, dict):
            for key, item in (self.select(value) if self.select else value).items():
                key = str(key)
                if self._status_signal(key, item):
                    continue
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

    def _status_signal(self, key: str, item: Any) -> bool:
        """``item`` as "key: value". Its text is still undecoded here, so a ``select``
        walk takes only a delay, and never as text: the number would pass for a status
        code. True when that is all there is to read. :meth:`value` reads every other
        selected item, so ``select`` must drop what may not count."""
        if self.select is not None:
            if RETRY_AFTER_KEY_RE.fullmatch(key) is None:
                return False
            self._delay(parse_delay(item))
            return True
        if _STATUS_KEY_RE.search(key) and isinstance(item, str | int | float):
            if not isinstance(item, str) or decode_reply(item) is None:
                self._signal(f"{key}: {item}")
        return False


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
    delay: float | None = None
    """With ``select``: the first Retry-After that is a number of seconds. Neither it nor
    a rejected one is in ``strings`` then."""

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
    object, at any depth and inside JSON text too; without it all are read. Whatever
    it returns is read in full, so it is also what validates their values."""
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
    return NormalizedDiagnostic(walk.opaque, mark, len(source), tuple(walk.signals), walk.delay)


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
    "PER_MINUTE_RE",
    "RATE_LIMIT_RE",
    "REDACTED_FIELD",
    "RETRY_AFTER_KEY_RE",
    "SECRET_KEY_RE",
    "TIME_UNIT",
    "UNRECOGNIZED",
    "clean_text",
    "decode_reply",
    "failure_line",
    "harness_label",
    "is_code",
    "normalize_diagnostic",
    "parse_delay",
    "raw_digest",
    "redact_secrets",
    "sanitize_capture",
    "scrub_local_paths",
    "short_fingerprint",
    "split_delays",
]

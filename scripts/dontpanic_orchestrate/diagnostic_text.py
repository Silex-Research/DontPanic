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
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from itertools import accumulate, chain, pairwise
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


def _documents(text: str) -> Iterator[tuple[int, int, Any]]:
    """``(start, end, value)`` of every JSON object and array in ``text``, prose around them or
    not. Where one that begins does not decode, it ends at its start and the value is the error."""
    end = 0
    for match in re.finditer(r"[\[{]", text):
        if (start := match.start()) >= end:
            try:
                value, end = _JSON_DECODER.raw_decode(text, start)
            except (ValueError, RecursionError) as error:
                value, end = error, start
            yield start, end, value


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
    done = 0
    for start, end, parsed in _documents(text):
        redacted = _redact_value(parsed) if end > start else parsed
        if redacted != parsed:
            out += [text[done:start], json.dumps(redacted, ensure_ascii=False)]
            done = end
    return "".join([*out, text[done:]])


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
    if type(value) is not str and (type(value) not in (int, float) or not 0 <= value < 10**12):
        return None  # also NaN, and an integer too long to print
    match = _SECONDS_RE.fullmatch(str(value).strip(" \t"))
    return None if match is None else float(match["number"])


def is_code(value: Any) -> bool:
    """``value`` is an HTTP status code (a standard phrase may follow or replace it)
    or one symbolic name, and nothing else."""
    return type(value) in (str, int, float) and bool(_CODE_RE.fullmatch(str(value).strip()))


# ── whose number is it: delays in text ("Retry-After: 7", "retry after 7 seconds") ──
#
# THE rule: behind the name of a delay nothing is evidence before the whole of it was read. The
# whole is a clause; a bracket, a quoted text and a JSON document are one piece of it, read by the
# same rule. With one amount that nothing in front of it explains, all of it is the delay's.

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
    (?: (?<![\w.\-\u2010\u2011]) | (?P<prefixed> (?<![\w.\-\u2010\u2011])[^\W\d]\w*? | ) )
    retry[-_ ]?after
    # The start of one, such as "retry-after-ms" or "Retry-After (ms):".
    (?P<other> [-_][\w-]{1,40}
      | (?: \w{1,40} | [ \t]*[(\[][a-z \t]{1,40}[)\]] ) (?= ["'`]?[ \t]*[:=] ) )?
    ["'`]? (?: [ \t]*(?P<field>[:=])[ \t]* | [ \t]+ )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_JSON_MARK = "\ufffc"  # stands in a text for one JSON document that was cut out of it
_COUNT = r"(?<![\w-])(?<!\d[.,])[0-9]+(?:,[0-9]{3})*[ \t]+(?:(?:more|input|output)[ \t]+)?"
_TIME = rf"[0-9]+(?:[.,:][0-9]+)*[ \t]*(?:s|{TIME_UNIT})?(?![\w%])"
_WORDS = r"""(?:and|as|at|because|before|by|due|for|from|if|max|on|please|see|since|then|until|when
    |while)(?![\w-])"""
# The known names with a number in them. In any other word a number is an amount: "margin-4ms".
_ID = r"""(?<![\w.-])(?: (?:claude|codex|deepseek|gemini|gemma|gpt|grok|llama|mistral|org|proj|qwen
      |req)(?:[-_]|(?=\d)) | (?:af|ap|ca|eu|me|sa|us)-(?=[a-z]+-?\d) )
    (?=[\w.-]*\d)\w+(?:[.-]\w+)*(?!\w)(?<!\d[smhdwy])(?<!\d[mnu\u00b5\u03bc]s)"""
_DOWN = rf"""(?:{_ID}|(?<![\w.-])[a-z](?:[.-]|[^\W\d])*)[ \t]+(?:is|are|was)[ \t]+
    (?:[a-z]+[ \t]+)?(?:down|busy|overloaded|unavailable|at[ ]capacity)"""
# Behind a labeled number: the end of its clause, and no other number that it may go on with.
_CLAUSE_END = r"""(?=[ \t]*(?:[,;.!?"'`()\]}<\ufffc\r\n]|$))(?![^\w\r\n]*\d)"""
_IS = r"""["'`]?[ \t]*(?:[:=\#][ \t]*)?["'`]?"""
_SEP = r"[ \t]*(?:[(:-][ \t]*)?"
_WORD_END = r"(?![a-z]|[\w.-]*\d)"
_PHRASES = "|".join(f"{s.value}(?={_SEP}{re.escape(s.phrase)}{_WORD_END})" for s in HTTPStatus)
_ITEM_RE = re.compile(
    rf"""
    (?P<eol> [\r\n] )
    | (?P<open> [(\[{{] | (?<!\w)["'`](?=[\w(\[{{])(?![\w.-]*["'`][ \t]*[:=]) )
    # The end of a clause, unless a number or a piece behind a comma or something signed goes on.
    | (?P<stop>
        (?: [;!?|\u2026] | \.(?!\d) | ,(?![ \t]*[\d"'`(\[{{{_JSON_MARK}])
          | <(?=/?[a-z])(?:/?[a-z]+>)? )
        (?! [ \t"'`(\[{{]* (?: [+\u00b1] | (?:plus|minus)(?!\w)
          | [-~<>=\u2010-\u2015\u2212][ \t]*[.\d] ) ) )
    # Where something else can begin inside of a clause, but not inside of a number.
    | (?P<mark> [&<"'`\u2014)\]}}{_JSON_MARK}] | (?<!\d)[.,:] | [.,:](?!\d) | [ \t](?=[a-z_][\w.-]*=)
      | (?<=[ \t])(?: [-\u2013]+(?=[ \t]) | (?!and[ \t]+(?!then|retry|try)){_WORDS} ) )
    | (?P<status> (?<![a-z])HTTP(?:/[0-9.]+|-)?(?:[ _-]?(?:status|code|error)){{0,2}}{_IS}
        [1-5][0-9]{{2}}(?![\w%])
      | (?<![a-z])(?:(?:status|error)[ _-]?)?(?:status|code|error|got|returned){_IS}
        [1-5][0-9]{{2}}{_CLAUSE_END}
      | (?<![\w+~/\-\u2010-\u2013\u2212\u00b1])(?: {_PHRASES} | [1-5][0-9]{{2}}(?={_SEP}
          (?: (?:service|unavailable|overloaded|high[ ]demand|capacity|for[ ]model|errors?)
              {_WORD_END} | {_DOWN} )) ) )
    | (?P<stated> {_DOWN} | (?:{_COUNT})?(?:{PER_MINUTE_RE.pattern})
      | (?:429[ \t]+)?{RATE_LIMIT_RE.pattern}(?:[ ]of[ ][0-9]+[ ](?:reached|exceeded))? )
    # Something else that says nothing about the failure: the next key of an object, a labeled
    # number, another delay (only a valid one), or a clause of one letter that is no unit.
    | (?P<key> (?<=["'`])[a-z_][\w.-]*["'`][ \t]*[:=] )
    | (?P<label> {_COUNT}(?:requests?|tokens?)(?!\w|[ ]id)
      | (?<![\w.-])(?: resets?[ \t]+(?:in|at)[ \t]+{_TIME}
        | request[ _-]?id{_IS}(?=[\w-]*\d)[\w-]+
        | attempt{_IS}[0-9]+(?:(?:/|[ \t]+of[ \t]+)[0-9]+)?(?![\w%])
        | (?:key|request|limit|remaining|used|requested){_IS}[0-9]+{_CLAUSE_END} ) )
    | (?P<delay> (?:(?<![\w.-])\w{{1,40}}[-_])?retry[-_ ]?after[\w-]*{_IS}(?a:{_SECONDS_RE.pattern})
        (?=[ \t]*(?:[;,.!?|&<"'`)\]}}\r\n]|$|{_WORDS})) )
    | (?P<letter> (?<=[,;][ ])(?![admshwxy])[a-z][ ][0-9]{{1,2}}{_CLAUSE_END} )
    # Enough in an error object ("overloaded_error"). In prose it is a word like any other.
    | (?P<outage> overloaded | unavailable | high[ ]demand | capacity )
    # Amounts that only a statement explains: anywhere, in the same text, or in the same clause.
    | (?P<name> {_ID} | (?<![\w.])(?:[0-9]{{1,3}}\.){{3}}[0-9]{{1,3}}(?!\.?\w)
      | (?<![\w.-])[0-9a-f]{{8}}(?:-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}(?!\w) )
    | (?P<again> (?<!\w)try[ \t]+again[ \t]+in[ \t]+{_TIME} )
    | (?P<context> (?<![\w.-])(?: per[ \t]+{TIME_UNIT}(?!\w) | (?:after|errors[ \t]+in)[ \t]+
          (?:{_TIME}|[0-9]+[ \t]+(?:retries|attempts|tries|times)(?!\w)) ) )
    # In any script and whatever it counts, a unit alone, something added, or a bad delay.
    | (?P<amount> \d+(?:[.,]\d+)*\w* | (?<![\w']){TIME_UNIT}(?!\w)
      | [+\u00b1] | (?<!\w)(?:plus|minus)(?!\w) | retry[-_ ]?after[\w-]*["'`]?[ \t]*[:=]
      | (?:^|(?<=:[ ]))[ \t]*(?:s|us|nan|-?inf)[ \t]*$ )
    """,
    re.IGNORECASE | re.VERBOSE,
)
_CLOSERS = {"(": ")", "[": "]", "{": "}"}
# Brackets, quoted texts and line ends. What is quoted neither opens nor closes anything outside. A
# quote with a blank behind it opens a text only if there is a blank or a mark in front of it too.
_BRACKET_RE = re.compile(
    r"""\\. | (["'`])[ \t]*[()\[\]{}]+[ \t]*\1 | [()\[\]{}\r\n]
    | (?<!\w)(?P<quote>["'`])(?:(?=\S)|(?<![^\s(\[{,;:=].))
      (?P<key>(?=[^\W\d][\w.\u2010\u2011-]*(?P=quote)[ \t]*[:=]))?
      (?:\\.|(?<=\w)(?P=quote)(?=\w)|(?!(?P=quote))[^\\\r\n])*(?P=quote)(?!\w)""",
    re.DOTALL | re.VERBOSE,
)
_QUOTED_RE = re.compile(r"""^[ \t]*(["'`])(.*)\1[ \t]*$""")
_HEAD_RE = re.compile(rf"[\w.,;!?\r\n{_JSON_MARK}]|$")
_URL_RE = re.compile(
    rf"""https?://[^\s{_JSON_MARK}]*[^\s{_JSON_MARK}.,;:!?"'`()\[\]{{}}<>]""", re.IGNORECASE
)
_Pieces = dict[int, tuple[int, tuple[str, ...]]]  # {start: (end, what _read() says)}


def _plain(match: re.Match[str]) -> str:
    """One character for :data:`_ITEM_RE`: a bracket, quote or mathematical sign (but an arrow) of
    any script as the plain one, and a number that is no digit as a digit that is not ASCII, so
    that no pattern takes it for a valid value."""
    char = match[0]
    if char.isnumeric() and not char.isdecimal():
        return "\u0660"
    signs = {"Sm": "\u00b1", "Ps": "(", "Pe": ")", "Pi": '"', "Pf": '"'}
    return char if "\u2190" <= char <= "\u2212" else signs.get(unicodedata.category(char), char)


def _items(shape: str, pieces: _Pieces, at: int, end: int, data: bool, words: bool) -> Iterator:
    """``(kind, start, end)`` of each thing in a part of ``shape``. A piece is one thing. Only here
    is decided what explains a number, and it is always in front of it: a statement in the same
    clause, for "try again in" one in the same text, and a label if no other ``words`` are in front
    of it or of the piece that it is in: not in "jitter: limit 4", nor in "jitter (limit 4)"."""
    said = stated = False  # a failure: in this text, in this clause
    while item := _ITEM_RE.search(shape, at, end):
        words = words or re.search(r"\w", shape[at : item.start()]) is not None
        kind, (start, at) = str(item.lastgroup), item.span()
        explained = {"label": not words, "again": said and not words, "context": False}
        if start in pieces:
            at, kind = pieces[start][0], pieces[start][1][words and not stated]
            words = words or kind == "mark"  # it has a word in it, or could have
        elif kind == "status" or (kind == "outage" and data):
            kind = "stated"
        elif not (stated or explained.get(kind, True)):
            kind = "amount"
        yield kind, start, at
        said = said or kind == "stated"
        stated = kind == "stated" or (stated and kind not in ("stop", "eol", "key"))
        words = kind == "key" or (words and kind in ("mark", "open", "name", "delay"))


def _kind(kinds: Iterable[tuple], data: bool, words: bool) -> str:
    """What a piece is as a whole: "amount" if one thing in it is an amount that nothing explains,
    else "stated" if one states a failure, else what may explain it from outside. In an error
    object (``data``) "overloaded" states one, and a name is left for the rest."""
    found = {kind for kind, *_ in kinds}
    claimed = {"" if data else "name", "label" if words else ""}  # unless a failure is stated
    if found & {"amount", "letter"} or (found & claimed and "stated" not in found):
        return "amount"
    return next((kind for kind in ("stated", "name", "label") if kind in found), "mark")


def _read(shape: str, pieces: _Pieces, start: int, end: int, data: bool) -> tuple[str, ...]:
    """The :func:`_kind` of a part of ``shape`` with no word in front of it, and with one."""
    plain, behind = (_items(shape, pieces, start, end, data, words) for words in (False, True))
    return _kind(plain, data, False), _kind(behind, data, True)


def _pieces(text: str, data: bool, kinds: Iterable = (), at: int = 0) -> tuple[str, _Pieces]:
    """The plain ``text`` and its pieces: JSON documents, of these ``kinds``, and from ``at`` on
    quoted texts that are no key and brackets, the inner ones first. A bracket too many, as in
    quotes of an unknown kind, cuts no piece. One that does not close ("open") reaches to the
    last end on its line, and an end that nothing opened belongs to the first piece on the line."""
    shape = re.sub(r"[^\x00-\x7f]", _plain, text)
    marks = zip(re.finditer(_JSON_MARK, shape), kinds, strict=False)
    pieces = {mark.start(): (mark.end(), kind) for mark, kind in marks}

    def close(start: int, end: int, *more: str) -> None:
        # A quoted text behind a key is a field of an object that is no JSON.
        field = data or shape[start - 2 : start] == ": "
        inside = start + (start not in pieces)  # else it goes on behind its first end
        pieces[start] = end, (*_read(shape, pieces, inside, end - 1, field), *more)

    opened: list[tuple[int, int, int]] = []  # each with its line and the first piece on that
    ends: dict[int, int] = {}  # the last end on each line, which goes on behind a bracket
    line, first = at, -1
    for match in _BRACKET_RE.finditer(shape, at):
        start, end = match.span()
        if match["quote"] and match["key"] is None:
            close(start, end)
        elif match[0] in _CLOSERS:
            opened.append((start, line, start if first < 0 else first))
        elif match[0] in ("\r", "\n"):
            line, first = end, -1
        elif match[0] in (")", "]", "}"):
            if first >= 0 and not opened:
                opened.append((first, line, first))
            if opened and match[0] == _CLOSERS[shape[opened[-1][0]]]:
                start, line, first = opened.pop()
                close(start, end)
            ends[line] = end
    for start, line, _ in reversed(opened):
        if start < ends.get(line, 0):
            close(start, ends[line], "open")
    return shape, pieces


def _weigh(value: Any, key: str = "") -> tuple[str, ...]:
    """:func:`_read` of a JSON value, JSON inside of strings too. A key and its value are one text,
    so what another field states explains nothing in it but a name. An array and a JSON text have
    no key for their parts: what is in front of the whole is in front of each of them."""
    inside: list[tuple[str, ...]] = []
    if isinstance(value, str) and (documents := decode_reply(value)):
        value = [document for document, _ in documents]
    if isinstance(value, dict | list):
        items = value.items() if isinstance(value, dict) else (("", item) for item in value)
        parts = [_weigh(item, str(k).replace(_JSON_MARK, " ")) for k, item in items]
        inside = [tuple(_kind(((part[i],) for part in parts), True, i > 0) for i in (0, 1))]
        value = _JSON_MARK
    text = f"{key}: {value}" if key else str(value)
    text = key if value is None or isinstance(value, bool) else text
    shape, pieces = _pieces(text, True, inside)
    both = _read(shape, pieces, 0, len(shape), True)
    return both[:1] * 2 if re.search(r"\w", key) else both


def _evidence(item: re.Match[str]) -> str:
    """What is left of one thing that is no part of a delay: only a status keeps its number."""
    kept = item.lastgroup in ("status", "letter")  # and apart from the mark before it
    return f" {item[0]}" if kept else re.sub(r"\d+", " ", item[0])


def _read_line(shape: str, pieces: _Pieces, name: re.Match[str], limit: int) -> tuple[list, int]:
    """``(cuts, done)`` of the line behind the ``name`` of a delay, up to the next one at ``limit``:
    the parts that are no evidence, first of all the value of the delay, and where the line ends.
    ``end`` is where the open part can end: at the first mark behind its last amount. It does
    end there once a whole clause behind it states something and has no amount of its own."""
    begin, head = name.end(), _HEAD_RE.search(shape, name.end(), limit)
    # Without "=" or ":", words right here are a statement: "retry after the limit resets".
    end = begin if name["field"] is None and head[0].isalpha() else None
    cuts: list[tuple[int, int]] = []
    dirty, stated, held = True, False, False
    items = _items(shape, pieces, begin, limit, False, False)
    for kind, start, at in chain(items, [("eol", limit, limit)]):
        whole = start in pieces
        value = whole and start <= head.start() and end is None  # it begins with this piece
        held = held or kind == "open" or (whole and "open" in pieces[start][1])  # up to the end
        if start < head.start() and not whole:
            continue  # a quote and the like
        if value or kind == "amount" or (kind == "name" and not stated):
            dirty, stated, end = True, False, at if whole else None
            continue
        if end is None and (whole or kind in ("mark", "open", "stop", "eol")):
            end = start
        if kind in ("stated", "key", "letter") or (kind == "label" and not whole):
            stated = end is not None
        if kind == "eol":
            break
        if kind in ("stop", "key") and not held:
            if stated or cuts:
                cuts += [(begin, end)] * dirty
                begin, end, dirty = at, at, False
            stated = False
    return cuts + [(begin, end)] * dirty, start


def split_delays(text: str, values: Sequence[Any] = ()) -> tuple[str, float | None, frozenset[int]]:
    """``(prose, delay, owned)``: ``text`` without the value of any ``Retry-After`` in it, the first
    value that is a delay, and which of ``values`` belong to one, so are no evidence themselves:
    those are the JSON documents that :data:`_JSON_MARK` stands for in ``text``, in order. A value
    goes whether or not it is a delay. What follows it on the line, and every other line, stays."""
    names = list(_DELAY_NAME_RE.finditer(text))
    if not names:
        return text, None, frozenset()
    shape, pieces = _pieces(text, False, map(_weigh, values), names[0].end())
    # A name inside of a piece is read with the piece: some piece before it ends behind it.
    starts = sorted(pieces)
    ends = [0, *accumulate((pieces[start][0] for start in starts), max)]
    names = [name for name in names if ends[bisect_left(starts, name.start())] <= name.start()]
    marks = [mark.start() for mark in re.finditer(_JSON_MARK, text)]
    prose: list[str] = []
    owned: list[int] = []
    delay, done = None, 0
    for name, limit in zip(names, [*(name.start() for name in names[1:]), len(text)], strict=True):
        cuts, stop = _read_line(shape, pieces, name, limit)
        if delay is None and name["prefixed"] is None and not name["other"]:
            delay = parse_delay(_QUOTED_RE.sub(r"\2", text[slice(*cuts[0])]))
        prose.append(text[done : name.start()])
        for (start, end), (following, _) in pairwise([*cuts, (stop, stop)]):
            owned += range(bisect_left(marks, start), bisect_left(marks, end))
            prose.append(_ITEM_RE.sub(_evidence, text[end:following]))
        done = stop
    return " ".join([*prose, text[done:]]), delay, frozenset(owned)


def short_fingerprint(raw: Any) -> str:
    """Truncated SHA-256 of the raw input."""
    return raw_digest("null" if raw is None else raw)[1]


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

    def _unreadable(self, raw: str) -> None:
        """Mark the walk opaque; the best-effort unescaped text is still searched."""
        self.opaque = True
        self._signal(_loose(raw))

    def _check_duplicates(self, document: str) -> None:
        """A repeated key, at any depth, hides one of its values from the decoder.
        ``document`` is the source of exactly one decoded value: a code fence or a
        second line would end the check before it saw every object."""
        repeats: list[bool] = []
        try:
            json.loads(document, object_pairs_hook=lambda p: repeats.append(len(dict(p)) != len(p)))
        except (ValueError, RecursionError):
            repeats.append(True)  # it decoded before, so it was not checked: fail closed
        if any(repeats):
            self._unreadable(document)

    def string(self, text: str, level: int = 0, depth: int = 0) -> None:
        """Decode ``text`` as far as it goes, collecting signals. Every document in it is checked,
        and one that belongs to a delay is not decoded on its own."""
        self._tick()
        text = text.encode("utf-8", errors="replace").decode("utf-8")
        decoded = decode_reply(text)
        found, owned = self._prose(text) if decoded is None else (decoded, frozenset())
        for index, (value, source) in enumerate(found):
            if level >= MAX_DEPTH:
                self._unreadable(source)
                continue
            self._check_duplicates(source)
            if index not in owned:
                self.value(value, level + 1, depth)

    def _prose(self, text: str) -> tuple[list[tuple[Any, str]], frozenset[int]]:
        """The JSON objects and arrays in ``text`` as ``(value, source)``, and which of them a delay
        owns (:func:`split_delays`): only a ``select`` walk collects evidence, so only there does it
        matter. A line stays whole: a mark stands in it for each of them."""
        prose: list[str] = []
        found: list[tuple[Any, str]] = []
        owned: frozenset[int] = frozenset()
        done = 0
        for start, end, value in _documents(text):
            self._tick()
            if isinstance(value, RecursionError):
                self._unreadable(text)
                return [], owned
            if end > start:
                prose.append(text[done:start])
                found.append((value, text[start:end]))
                done = end
        prose.append(text[done:])
        if self.select is None:
            self._signal(_JSON_MARK.join(prose))
        else:
            # Secrets go first, so that no part of one is read as a number.
            parts = (redact_secrets(part, self.env).replace(_JSON_MARK, " ") for part in prose)
            line = _URL_RE.sub("<url>", _JSON_MARK.join(parts))
            line, seconds, owned = split_delays(line, [value for value, _ in found])
            self._signal(line)
            self.delay = seconds if self.delay is None else self.delay  # the first counts

        # Known values and paths go first: they are not "escapes".
        judged = [clean_text(part, self.env) for part in prose]
        if any(_BROKEN_RE.search(part) for part in judged):
            self._unreadable(text)  # and what did decode is still read
        for part, clean in zip(prose, judged, strict=True):
            if _ESCAPE_RE.search(clean):
                self._unreadable(part)
        return found, owned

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
            self.delay = parse_delay(item) if self.delay is None else self.delay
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
    walk = _Walk(env, select)
    if isinstance(raw, bytes):
        try:
            raw = raw.decode()
        except UnicodeDecodeError:
            # Read for signals, but whatever it hides makes the whole opaque.
            raw = raw.decode(errors="replace")
            walk.opaque = True
    source = raw if isinstance(raw, str) else json.dumps(raw, default=str, ensure_ascii=False)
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

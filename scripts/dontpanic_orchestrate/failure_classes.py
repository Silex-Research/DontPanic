"""Provider-agnostic executor failure classification (M1).

One classifier and one policy table for every harness. Exit-code
interpretation stays with the adapter that owns it (the gemini-only branches
below).

Fail closed: :func:`_billing_decision` and :func:`_limit_decision` decide what a
limit-style or unreadable failure is. It is a non-retryable ``spend_cap``
(or the more specific billing class) unless it positively matches a transient
rate-limit signature in readable diagnostics: an explicit throttle (a per-minute
/ RPM / TPM or "rate limit" message), stated as an error, with no billing, quota,
long-window or authentication wording anywhere. ``Retry-After`` lifts none of
that. A billing signal anywhere wins; then an explicit authentication failure;
only then may a retry be admitted. A structured provider error that names a
rejected model or a 503 / overload keeps that class; any other one is
``spend_cap``.

What rules a retry out is searched for in everything. What shows a failure to be
transient, and the delay it names, count only where an error is stated: the fixed
diagnostic fields of an error, and stderr. Never a reply or tool output.

Every diagnostic is read through
:func:`dontpanic_orchestrate.diagnostic_text.normalize_diagnostic` first, so
escaped and nested text is matched decoded.

Class codes are stable (audit envelopes depend on them). Mapping to the plan's
names: ``rate_limited`` = ``rate_limit``, ``outage`` = ``capacity``,
``auth_failed`` = ``auth_failure``, ``unknown`` = ``error``.

Only error fields, stderr and unparsed stdout are read, never a completed
assistant reply, and always in full, never the truncated ``error``. The protocol
reader is :mod:`dontpanic_orchestrate.executors.diagnostics`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from dontpanic_orchestrate.diagnostic_text import (
    normalize_diagnostic,
    parse_delay,
    redact_secrets,
)
from dontpanic_orchestrate.executors.base import DispatchResult
from dontpanic_orchestrate.executors.diagnostics import (
    StdoutReport,
    read_stdout,
    stated_signals,
)
from dontpanic_orchestrate.executors.gemini_cli import (
    API_KEY_ENV,
    AUTH_PREFLIGHT_ERROR_PREFIX,
    DEFAULT_MODEL,
    MISSING_BINARY_ERROR,
    MISSING_KEY_ERROR,
)
from dontpanic_orchestrate.model_family import stored_model

HARNESS_DEFAULT_LABEL = "(harness default)"

RETRY_DELAY_SECONDS = 1.5
MAX_RETRY_DELAY_SECONDS = 30.0
BACKOFF_FACTOR = 2
BACKOFF_JITTER = 0.25
"""Largest share a backoff wait may grow by; the maximum still bounds it."""


@dataclass(frozen=True)
class FailurePolicy:
    """What dispatch does for one class code."""

    eligible: bool  # may reroute to another family
    retries: int = 0  # default same-model retry budget
    backoff_retries: int | None = None  # without Retry-After; None = ``retries``
    lane_closed: bool = False
    operator_action_required: bool = False
    closed_until: str | None = None


CLASS_POLICY: dict[str, FailurePolicy] = {
    "spend_cap": FailurePolicy(True, lane_closed=True, operator_action_required=True),
    "credits_depleted": FailurePolicy(True, lane_closed=True, operator_action_required=True),
    "daily_quota": FailurePolicy(True, lane_closed=True, closed_until="quota_reset"),
    "rate_limit": FailurePolicy(True, retries=1, backoff_retries=3),
    "capacity": FailurePolicy(True),
    "auth_failure": FailurePolicy(False, lane_closed=True, operator_action_required=True),
    "auth_preflight_refused": FailurePolicy(False, lane_closed=True, operator_action_required=True),
    "missing_binary": FailurePolicy(True),
    "missing_key": FailurePolicy(True),
    "model_rejected": FailurePolicy(True),
    "timeout": FailurePolicy(True),
    "empty_output": FailurePolicy(True),
    "turn_limit": FailurePolicy(False),
    "bad_input": FailurePolicy(False),
    "unusable_response": FailurePolicy(False),
    "error": FailurePolicy(False),
}

AUTH_CODES: frozenset[str] = frozenset({"auth_failure", "auth_preflight_refused"})


@dataclass(frozen=True)
class Classification:
    code: str
    reason: str
    eligible: bool
    retry: bool = False
    lane_closed: bool = False
    operator_action_required: bool = False
    closed_until: str | None = None


def classification(code: str, reason: str) -> Classification:
    """Build a :class:`Classification` from the policy table."""
    policy = CLASS_POLICY[code]
    return Classification(
        code=code,
        reason=reason,
        eligible=policy.eligible,
        retry=policy.retries > 0,
        lane_closed=policy.lane_closed,
        operator_action_required=policy.operator_action_required,
        closed_until=policy.closed_until,
    )


_SPEND_CAP_RE = re.compile(
    # Also as part of a key or code name (``spending_cap_exceeded``).
    r"(?<![a-z])spend(?:ing)?[ _-]?(?:cap|limit)s?(?![a-z])"
    r"|\bbilling[ _-]?hard[ _-]?limit"
    r"|\b(?:monthly|billing)[ _]budget\b[^\n]{0,30}?(?:exceeded|exhausted|reached)"
    r"|\bbudget[ _-](?:cap|limit)\b[^\n]{0,30}?(?:exceeded|reached)",
    re.IGNORECASE,
)
_CREDITS_RE = re.compile(
    r"insufficient_quota"
    r"|insufficient[ _](?:funds|credits?|balance)"
    r"|credit balance is (?:too low|depleted|exhausted)"
    r"|\bcredits?\b[^\n]{0,20}?(?:depleted|exhausted)|out of (?:prepaid )?credits"
    r"|payment required|billing_not_active|(?<![\w:.])402(?![\w:])",
    re.IGNORECASE,
)
_DAILY_QUOTA_RE = re.compile(
    r"\b(?:daily|per[ _-]day)\b[^\n]{0,40}?\b(?:quota|limit)\b"
    r"[^\n]{0,40}?(?:exceeded|exhausted|reached)"
    r"|(?:exceeded|exhausted|reached)[^\n]{0,60}?\b(?:daily|per[ _-]day)\b"
    r"[^\n]{0,30}?\b(?:quota|limit)\b"
    r"|(?:Requests|Tokens)PerDay",
    re.IGNORECASE,
)
_AUTH_TEXT_RE = re.compile(
    r"authentication_error|invalid[ _-]?(?:api[ _-]?)?key|api[ _-]?key not valid"
    r"|(?<![a-z])unauthorized(?![a-z])|not logged in|(?<![\w:.])401(?![\w:])",
    re.IGNORECASE,
)
_MODEL_REJECTED_RE = re.compile(
    r"ModelNotFoundError|model_not_found|not_found_error\s+model:"
    r"|(?:unknown|invalid|unsupported) model"
    r"|\bmodels?\b[^\n]{0,80}?(?:not found|not supported|is invalid|does not exist)"
    r"|requested entity was not found",
    re.IGNORECASE,
)
_LONG_TIME_UNIT = (
    r"(?:[mn\u00b5\u03bc]s|[mun\u00b5\u03bc]?secs?|(?:milli|micro|nano)?seconds?|millis"
    r"|min(?:ute)?s?|h(?:ou)?rs?|days?|w(?:ee)?ks?|fortnights?|mo(?:nth)?s?|y(?:ea)?rs?)"
)
_TIME_UNIT = rf"(?:[smhdwy]|us(?!-[a-z])|{_LONG_TIME_UNIT})(?!\w)"  # after a number
# What makes an amount of time of the number before it, which may start a range or have
# decimals: "503 ms", "503-504 ms", "503 to 504 ms", with any kind of blank.
_AMOUNT_TAIL = (
    r"(?:[.,][0-9]+)?"
    r"(?:(?:[-~\u2010-\u2015\u2212]|[^\S\r\n]+(?:to|or)[^\S\r\n]+)[0-9]+(?:[.,][0-9]+)?)?"
    rf"[^\S\r\n]*{_TIME_UNIT}"
)
# The look-arounds keep `file.js:503:12` in a stack trace, a number that only
# contains 503 (-503, 503.5) and an amount of time (503 ms) from matching.
_CAPACITY_RE = re.compile(
    rf"(?<![\w:.])(?<!(?<!\w)[-\u2212])503(?![\w:]|\.\d|{_AMOUNT_TAIL})"
    r"|high demand|capacity|overloaded",
    re.IGNORECASE,
)
# Anything that smells of a limit. The look-arounds keep `file.js:429:12` out.
_LIMIT_STYLE_RE = re.compile(
    r"(?<![\w:.])429(?![\w:])|too[ _]many[ _]requests|quota|resource[ _]?(?:has been )?exhausted"
    r"|(?<![a-z])limit(?:s|ed)?(?![a-z])|rate[ _-]?limit"
    r"|(?<![a-z])cap(?:s|ped)?(?![a-z])|billing|spend|budget|(?<![a-z])credits?(?![a-z])",
    re.IGNORECASE,
)
# A throttle by the minute.
_PER_MINUTE_RE = re.compile(
    r"(?:requests?|tokens?)[ _-]?per[ _-]?minute|per[ _-]minute|PerMinute"
    r"|(?<![a-z])[RT]PM(?![a-z])",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(r"rate[ _-]?limit", re.IGNORECASE)
# Any of these, anywhere, disqualifies a failure from being transient, with or
# without Retry-After.
_NOT_TRANSIENT_RE = re.compile(
    # Money. Key names such as ``total_cost_usd`` say nothing.
    r"spend|billing|budget|credit|payment|insufficient|(?<![a-z])cap(?:s|ped)?(?![a-z])"
    r"|[$€£¥] ?\d|\d ?[$€£¥]|cost[ _-]?limit|unpaid|past due"
    r"|(?<![a-z_])(?:usd|eur|gbp|dollars?)(?![a-z_])|(?<![a-z])(?:balance|funds)(?![a-z])"
    r"|prepa(?:id|y)|top[ _-]?up(?![a-z])|recharge|overage|invoice"
    # An exhausted allowance that is not a rate.
    r"|quota|resource[ _]?(?:has been )?exhausted|usage[ _-]?limit|upgrade|subscription"
    r"|(?<![a-z])(?:hard|account|organi[sz]ation|workspace|project|team|plan)[ _-]?limit"
    # A window longer than minutes.
    r"|hour|daily|(?<![a-z])days?(?![a-z])|per[ _-]?day|(?<![a-z])[RT]PD(?![a-z])"
    r"|week|month|year|annual"
    # Access. ``permission_denials`` is a field of every Claude result.
    r"|auth(?:enticat|ori[sz]|(?![a-z]))|credential|forbidden|permission(?!_denials)|revoked"
    r"|denied|denial(?!s)|not (?:allowed|permitted|entitled|eligible)|disallowed"
    r"|(?:(?<![a-z])no|not have|longer have|cannot|can't|without|lost|lacks?|lacking) access"
    r"|suspend|disabled|deactivat|terminated|blocked|banned|restricted|expired"
    r"|(?<![a-z])account[^\n]{0,20}?(?:locked|closed)"
    r"|api[ _-]?key|log[ _-]?in(?![a-z])|sign[ _-]?in(?![a-z])|(?<![\w:.])403(?![\w:])",
    re.IGNORECASE,
)
_WEAK_CAPACITY_RE = re.compile(r"unavailable|try again later", re.IGNORECASE)

# ── a delay in the error's own text ("Retry-After: 7", "retry after 7 seconds") ──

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
_QUOTED_RE = re.compile(r"""(["'`])(?P<value>[^"'`]*)\1""")
_LEAD_RE = re.compile(r"[^\w.,;!?]*")
_WORD_FIRST_RE = re.compile(r"[\W_]*[^\W\d_]")
# Where a value can end: at punctuation or a closing mark, or at one of these words, which
# are no unit and do not go on with the number, as "7 or 8" does.
_DELAY_END_RE = re.compile(
    r"""
    ,(?=[\s"'`)\]}<]|$) | :(?=\s|$) | (?<=[a-z])[ \t]*[(\[]
    | (?<=[ \t])
      (?: and[ \t]+(?:then|retry|try) | as | at | because | before | by | due | for | from
        | if | max | on | please | see | since | then | until | when | while | with )
      (?![\w-])
    | (?<![.;!?])[.;!?]+(?=[\s,"'`)\]}<]|$)
    | ["'`)\]}](?![0-9]) | (?=<[/!a-z])
    | (?<=[a-z])[ \t]+[-\u2013\u2014|]+[ \t]+(?=[a-z])
    | (?<=[ \t])(?=[a-z_][\w.-]*=)
    """,
    re.ASCII | re.IGNORECASE | re.VERBOSE,
)
# It does end there unless the text goes on with the delay: see _more_delay. These words
# join two numbers, or are a number themselves ...
_JOINING_WORDS = frozenset(
    "and or to then through thru till until"
    " zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
    " fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy"
    " eighty ninety hundred thousand million half quarter third tenths hundredths"
    " thousandths millionths".split()
)
# ... and these can stand before an amount.
_LEADING_WORDS = _JOINING_WORDS | frozenset(
    "a about additional after almost an another approx approximately around as at before"
    " between by circa couple down even extra few fewer for from further in just least less"
    " many maybe more most much nearly next of only other over perhaps possibly roughly"
    " several some than the under up with within".split()
)
_ADDING = frozenset({"plus", "minus", "+", "\u00b1"})
_TOKEN_RE = re.compile(r"</?[a-z][^<>]*>|[+\u00b1]|[^\W_]+", re.IGNORECASE)
_TIME = rf"(?:[0-9]+{_AMOUNT_TAIL}|{_LONG_TIME_UNIT}(?!\w|-[a-z]))"
_MORE_TIME_RE = re.compile(  # "ms", "wee ms", "jitter 503-504 ms"; not "per minute"
    rf"(?:(?!per(?!\w))[a-z]\w*\s+)?{_TIME}", re.IGNORECASE
)
# A whole number that counts something: "429 requests per minute", "503 overloaded".
_COUNT_RE = re.compile(
    r"[0-9]+(?:,[0-9]{3})*\s+(?:(?:more|extra|additional|further|other)\s+)*"
    rf"(?!(?:{'|'.join(sorted(_JOINING_WORDS))})(?!\w)|{_TIME_UNIT})"
    rf"(?:per(?!\w)|[a-z]\w*(?!\w)(?!\s+{_TIME}))",
    re.IGNORECASE,
)
_LINE_RE = re.compile(r"[^\r\n]*")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)

_EXIT_AUTH_FAILURE = 41
_EXIT_BAD_INPUT = 42
_EXIT_TURN_LIMIT = 53

AUTH_FAILURE_ERROR = (
    "Gemini authentication failed (exit 41): the key was rejected or revoked; "
    f"fix {API_KEY_ENV}; not switching vendors silently"
)


def _report(result: DispatchResult) -> StdoutReport:
    proc = result.subprocess_result
    return StdoutReport() if proc is None else read_stdout(proc.stdout)


def _signals(result: DispatchResult, env: Mapping[str, str] | None = None) -> tuple[str, bool]:
    """``(decoded signal text, opaque)`` of a failed result: its error parts,
    stderr, every object that reports an error and unparsed stdout.

    ``env`` is the child environment: a credential supplied only there is
    redacted before any pattern is matched, so its value decides no class."""
    if result.diagnostic_signals or result.error_local:
        # Our own message is never provider text: its length or class is no signal.
        signals = redact_secrets(result.diagnostic_signals, env)
        parts, opaque = [signals], result.diagnostic_opaque
    else:
        found = normalize_diagnostic(result.error or "", env)
        parts, opaque = [found.signals], result.diagnostic_opaque or found.opaque
    proc = result.subprocess_result
    if proc is not None:
        report = _report(result)
        # An unsuccessful dispatch is read whole whatever the exit code, every
        # object with or without an error marker: a cap can sit in a plain
        # result object, or in an agent message before a failed turn. Only
        # unsuccessful results get here.
        sources = [proc.stderr, *report.objects]
        opaque = opaque or report.ambiguous
        if isinstance(proc.stdout, bytes):
            try:
                proc.stdout.decode()
            except UnicodeDecodeError:
                opaque = True
        sources.append(report.plain)
        for source in sources:
            found = normalize_diagnostic(source, env)
            parts.append(found.signals)
            opaque = opaque or found.opaque
    return "\n".join(parts), opaque


def _more_delay(line: str, start: int) -> int | None:
    """The end of the first thing after ``start`` that still belongs to the delay before
    it, or None when something else begins there. A number belongs to it unless it
    clearly counts something, so an unknown or malformed amount is never passed over."""
    for token in _TOKEN_RE.finditer(line, start):
        word = token[0].lower()
        if word in _ADDING:
            return token.end()
        if word in _LEADING_WORDS or word.startswith("<"):
            continue
        if word[0].isalpha():
            more = _MORE_TIME_RE.match(line, token.start())
            return more.end() if more else None
        return None if _COUNT_RE.match(line, token.start()) else token.end()
    return None


def _read_delay(line: str) -> tuple[str, str, float | None]:
    """``(value, rest, delay)`` of the text after the name of a delay. The value is
    isolated first, with all that goes on with it, and is a delay only as a whole,
    never for a part of it."""
    quoted = _QUOTED_RE.match(line)
    if quoted and parse_delay(quoted["value"]) is not None:
        line, quoted = f"{quoted['value']} {line[quoted.end() :]}", None
    at = quoted.end() if quoted else _LEAD_RE.match(line).end()
    cut = len(line)
    while end := _DELAY_END_RE.search(line, at):
        more = _more_delay(line, end.end())
        if more is None:
            cut = end.start()
            break
        at = more
    return line[:cut], line[cut:], parse_delay(line[:cut])


def split_retry_after(text: str) -> tuple[str, float | None]:
    """``(prose, delay)``: ``text`` without the value of any ``Retry-After`` in it, and
    the first of them that is a delay. A value goes whether or not it is one, so it
    names no class either; what follows it on the line, and every other line, stays."""
    prose: list[str] = []
    delay = None
    done = 0
    names = list(_DELAY_NAME_RE.finditer(text))
    stops = [*(name.start() for name in names[1:]), len(text)]
    for name, stop in zip(names, stops, strict=False):
        line = _LINE_RE.match(text, name.end(), stop)
        value, rest, seconds = _read_delay(line[0])
        prose += [text[done : name.start()], rest]
        if not name["field"] and _WORD_FIRST_RE.match(value):
            # "retry after the rate limit resets": words, but a number is at most a delay.
            prose.insert(-1, re.sub(r"\d+", " ", value))
        if delay is None and name["prefixed"] is None and not name["other"]:
            delay = seconds
        done = line.end()
    return " ".join([*prose, text[done:]]), delay


def _stated(
    result: DispatchResult, env: Mapping[str, str] | None = None
) -> tuple[str, float | None]:
    """Only what was stated as an error, as :func:`split_retry_after` gives it: stderr
    and the terminal errors, of which only the fixed diagnostic fields count. ``env`` as
    in :func:`_signals`. A URL is neither prose nor a delay."""
    proc = result.subprocess_result
    sources = [] if proc is None else [proc.stderr, list(_report(result).errors)]
    if not result.error_local:
        sources.append(result.error or "")
    found = [stated_signals(source, env) for source in sources]
    text = "\n".join([redact_secrets(result.diagnostic_stated, env), *found])
    return split_retry_after(_URL_RE.sub("<url>", text))


def _billing_decision(plain: str) -> tuple[str, str] | None:
    """A billing signal anywhere decides the class, whatever else is there."""
    if _SPEND_CAP_RE.search(plain):
        return "spend_cap", "spending cap reached"
    if _CREDITS_RE.search(plain):
        return "credits_depleted", "credits depleted"
    if _DAILY_QUOTA_RE.search(plain):
        return "daily_quota", "daily quota exhausted"
    return None


def _is_throttle(plain: str, stated: str) -> bool:
    """An explicit transient throttle, ``stated`` as an error. Anything that
    rules it out counts wherever it is."""
    if _NOT_TRANSIENT_RE.search(plain):
        return False
    return bool(_PER_MINUTE_RE.search(stated) or _RATE_LIMIT_RE.search(stated))


def _limit_decision(
    plain: str, stated: str, *, unreadable: bool, opaque: bool
) -> tuple[str, str] | None:
    """THE decision for other limit-style and unreadable failures:
    ``(code, reason)``, or None when the failure is neither.

    ``unreadable``: stdout was not fully recognized or a diagnostic did not
    decode. ``opaque``: the adapter could not vouch for the output, so it is
    never transient.
    """
    if not unreadable and not opaque and _is_throttle(plain, stated):
        return "rate_limit", "429 / transient per-minute rate limit"
    if unreadable or _LIMIT_STYLE_RE.search(plain) or _PER_MINUTE_RE.search(plain):
        return "spend_cap", "limit or unreadable failure not shown to be transient"
    return None


def classify(
    result: DispatchResult,
    *,
    model: str | None = None,
    harness: str | None = None,
    subprocess_env: Mapping[str, str] | None = None,
) -> Classification | None:
    """Classify a result. None means it succeeded.

    ``subprocess_env`` is the task's child environment: a key supplied only
    there (not in ``os.environ``) is redacted from every diagnostic before it is
    matched, and from the returned reason too.
    """
    if result.success:
        return None
    harness = harness or result.agent
    gemini = harness == "gemini"
    model = (
        model
        or result.requested_model
        or result.model_version
        or (DEFAULT_MODEL if gemini else HARNESS_DEFAULT_LABEL)
    )
    # Reasons are persisted, and the model may be provider-reported or
    # operator-supplied free text: secrets go first, then only a trusted id
    # (or "unrecognized") is kept.
    if model != HARNESS_DEFAULT_LABEL:
        model = stored_model(
            redact_secrets(model, subprocess_env) if isinstance(model, str) else model
        )
    who = f"{harness}, model {model!r}"
    error = result.error or ""
    proc = result.subprocess_result

    if gemini:
        if error == MISSING_BINARY_ERROR:
            return classification("missing_binary", MISSING_BINARY_ERROR)
        if error == MISSING_KEY_ERROR:
            return classification("missing_key", MISSING_KEY_ERROR)
        if error.startswith(AUTH_PREFLIGHT_ERROR_PREFIX):
            # The suffix can echo settings or env content; it reaches
            # fallback_reason and [fallback] logs through this reason.
            suffix = redact_secrets(error[len(AUTH_PREFLIGHT_ERROR_PREFIX) :], subprocess_env)
            return classification("auth_preflight_refused", suffix.strip() or "refused")

    exit_code = proc.exit_code if proc is not None else None
    stdout = proc.stdout if proc is not None else b""
    timed_out = proc is not None and proc.timed_out

    if gemini and exit_code == _EXIT_AUTH_FAILURE:
        return classification("auth_failure", AUTH_FAILURE_ERROR)

    report = _report(result)
    # The provider reported an error. That is readable: it may name its class.
    reported = report.reported or result.opaque
    # The model ran: stderr noise from the CLI's own retries must not turn a
    # finished run into a vendor switch.
    if exit_code == 0 and not timed_out and stdout.strip() and report.parsed and not reported:
        return classification("unusable_response", f"primary ran but gave no usable reply ({who})")
    if gemini and exit_code == _EXIT_TURN_LIMIT:
        return classification("turn_limit", f"turn limit exceeded ({who})")

    text, undecoded = _signals(result, subprocess_env)
    # Unreadable output stays unreadable after a timeout too.
    unreadable = undecoded or not report.parsed
    # A docs URL or anchor must not decide a class.
    plain = _URL_RE.sub(" ", text)
    # A timeout is not a stated throttle: stderr may only be the CLI's own retries.
    stated = "" if timed_out else _stated(result, subprocess_env)[0]
    limit = _billing_decision(plain)
    # A rejected credential stops everything, which is stricter than a reroute,
    # and no per-minute or Retry-After text overrides it.
    if limit is None and _AUTH_TEXT_RE.search(plain):
        return classification(
            "auth_failure",
            f"{harness} authentication failed: the credential was rejected; fix the "
            f"{harness} login or key; not switching vendors silently",
        )
    limit = limit or _limit_decision(plain, stated, unreadable=unreadable, opaque=result.opaque)
    if limit is not None:
        return classification(limit[0], f"{limit[1]} ({who})")
    if timed_out:
        return classification("timeout", f"timeout after {proc.timeout_seconds}s ({who})")
    if _MODEL_REJECTED_RE.search(stated):
        return classification("model_rejected", f"{harness} rejected model {model!r}")
    if _CAPACITY_RE.search(stated):
        return classification("capacity", f"503 / capacity ({who})")
    if reported:
        # A reported error that names no class could be anything: fail closed.
        return classification("spend_cap", f"unrecognized provider error ({who})")
    if _WEAK_CAPACITY_RE.search(stated):
        return classification("capacity", f"service unavailable ({who})")
    if gemini and exit_code == _EXIT_BAD_INPUT:
        # Our argv is wrong; switching vendors would hide an adapter bug.
        return classification("bad_input", f"{harness} rejected the input (exit 42)")
    if exit_code == 0 and not stdout.strip():
        return classification("empty_output", f"exit 0 with empty output ({who})")
    if proc is None:
        return classification("error", f"dispatch failed before the CLI ran ({who})")
    return classification("error", f"CLI error (exit={exit_code}; {who})")


def retry_after_seconds(
    result: DispatchResult, subprocess_env: Mapping[str, str] | None = None
) -> float | None:
    """The delay the provider stated with its error, uncapped, or None."""
    return _stated(result, subprocess_env)[1]


def retry_delay(
    result: DispatchResult,
    cap: float,
    *,
    attempt: int = 0,
    jitter: float = 0.0,
    default: float = RETRY_DELAY_SECONDS,
    maximum: float = MAX_RETRY_DELAY_SECONDS,
    subprocess_env: Mapping[str, str] | None = None,
) -> float:
    """Seconds to wait before retrying: ``Retry-After`` capped at ``cap`` and
    ``maximum``, else an exponential backoff from ``default`` for the zero-based
    retry ``attempt``, grown by ``jitter`` (0 to 1) and never above ``maximum``."""
    named = retry_after_seconds(result, subprocess_env)
    if named is not None:
        return min(named, cap, maximum)
    # The exponent is bounded only so that a large attempt cannot overflow.
    wait = default * BACKOFF_FACTOR ** min(attempt, 16)
    return min(wait * (1 + BACKOFF_JITTER * jitter), maximum)


__all__ = [
    "AUTH_CODES",
    "AUTH_FAILURE_ERROR",
    "CLASS_POLICY",
    "Classification",
    "FailurePolicy",
    "HARNESS_DEFAULT_LABEL",
    "MAX_RETRY_DELAY_SECONDS",
    "RETRY_DELAY_SECONDS",
    "classification",
    "classify",
    "retry_after_seconds",
    "retry_delay",
    "split_retry_after",
]

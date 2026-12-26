"""M1 decode-first: provider text is decoded before it is classified, scrubbed,
cut, printed or persisted. Fakes only; every credential here is synthetic."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from dontpanic_orchestrate import (
    audit_writer,
    diagnostic_text,
    executor_fallback,
    inbox,
)
from dontpanic_orchestrate.diagnostic_text import (
    MAX_CHARS,
    MAX_DEPTH,
    normalize_diagnostic,
)
from dontpanic_orchestrate.executor_fallback import FallbackExecutor
from dontpanic_orchestrate.executors import claude_cli, codex_cli, gemini_cli, ollama_cli
from dontpanic_orchestrate.failure_classes import classify

from ._m1_fakes import FakeExecutor, proc, task

_CAP = "monthly spending cap reached"
_PREVIOUS = "429 requests per minute. Retry-After: 1"
_PASSWORD = 'FAKE-pass"wörd-NOT-REAL'  # noqa: S105 -- synthetic fixture
_AUDITOR = {"auditor_agent": "openrouter", "auditor_model": "grok-9"}
_MODULES = {
    "claude": (claude_cli, claude_cli.ClaudeCLIExecutor),
    "codex": (codex_cli, codex_cli.CodexCLIExecutor),
    "gemini": (gemini_cli, gemini_cli.GeminiCLIExecutor),
    "ollama": (ollama_cli, ollama_cli.OllamaCLIExecutor),
}
_AGENTS = ["claude", "codex", "gemini"]


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(executor_fallback, "_sleep", recorded.append)
    return recorded


def _adapter(monkeypatch, agent: str, *, stderr="", stdout="", exit_code=1):
    """A real adapter over a fake subprocess."""
    module, cls = _MODULES[agent]
    calls: list[int] = []

    def run(*_a, **_k):
        calls.append(1)
        return proc(exit_code, stderr, stdout)

    monkeypatch.setattr(module, "run_subprocess", run)
    if agent == "gemini":
        monkeypatch.setattr(gemini_cli.shutil, "which", lambda *_a, **_k: "gemini")
        ok = SimpleNamespace(ok=True, reason="")
        monkeypatch.setattr(gemini_cli, "check_gemini_auth", lambda *_a: ok)
    adapter = cls()
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    return adapter, calls


def _task(tmp_path, agent):
    chat_only = agent == "ollama"
    return task(
        tmp_path,
        agent_role="auditor" if chat_only else "implementer",
        model="llama3" if chat_only else None,
        subprocess_env={"PATH": "", "GEMINI_API_KEY": "x"},
    )


def _error(message: str, **extra) -> str:
    return json.dumps({"error": {"message": message}, **extra})


def _nested(message: str) -> str:
    """JSON inside a string inside a field inside an item list."""
    inner = json.dumps({"detail": {"message": message}})
    return json.dumps({"error": {"items": [{"body": inner}]}})


_ENCODINGS = {
    "raw": lambda message: message,
    "json_escaped": _error,
    "double_escaped": lambda message: json.dumps(_error(message)),
    "nested": _nested,
    "prefixed": lambda message: f"request failed: {_error(message)}",
    "unicode_escaped": lambda message: json.dumps(
        {"error": {"message": "".join(f"\\u{ord(c):04x}" for c in message)}}
    ).replace("\\\\u", "\\u"),
}


def _over_depth(message: str) -> str:
    text = message
    for _ in range(MAX_DEPTH + 2):
        text = json.dumps({"e": text})
    return text


_AMBIGUOUS = {
    "over_depth": _over_depth,
    "truncated_json": lambda message: _error(message)[:-3],
    "stray_escapes": lambda message: f"error was {json.dumps(message)[1:-1]}\\n at x",
    "duplicate_keys": lambda message: f'{{"m": {json.dumps(message)}, "m": "ok"}}',
}


def _forms(secret: str) -> set[str]:
    """The secret as written at up to three levels of JSON quoting, plus the
    pieces that survive a partial cut."""
    found = {secret, "NOT-REAL", "FAKE-pass", "wörd", "w\\u00f6rd", "w\\xf6rd"}
    for ensure_ascii in (True, False):
        text = secret
        for _ in range(3):
            text = json.dumps(text, ensure_ascii=ensure_ascii)[1:-1]
            found.add(text)
    return found


def _leaked(text: str) -> list[str]:
    return [form for form in _forms(_PASSWORD) if form in text]


def _dispatch(tmp_path, monkeypatch, agent, **streams):
    adapter, calls = _adapter(monkeypatch, agent, **streams)
    chain = FallbackExecutor(adapter, None, **_AUDITOR)
    return chain.dispatch(_task(tmp_path, agent)), calls


def _terminal(outcome) -> str:
    """What supervisor.py prints for a failed volley round."""
    return f"[volley] {outcome.agent} (implementer) failed: {outcome.error or '(no error string)'}"


def _persisted(tmp_path, outcome) -> str:
    """Every artifact the supervisor writes about a failed round."""
    inbox.append_event(
        tmp_path,
        event="error",
        plan_id="p",
        body=f"failure: {audit_writer.failure_record(outcome)}",
    )
    audit = audit_writer.build_audit(
        SimpleNamespace(plan_id="p", plan_dir=tmp_path), outcome, "F001", []
    )
    markers = executor_fallback.audit_markers(outcome.fallback) if outcome.fallback else []
    written = [path.read_text(errors="replace") for path in tmp_path.rglob("*") if path.is_file()]
    record = json.dumps(outcome.fallback, ensure_ascii=False, default=str)
    return "\n".join([json.dumps(audit, ensure_ascii=False), record, *markers, *written])


# ── R12-4: an escaped cap is a cap ────────────────────────────────────


@pytest.mark.parametrize("agent", _AGENTS)
def test_r12_escaped_cap_beats_a_previous_transient(tmp_path, monkeypatch, sleeps, agent):
    message = "".join(f"\\u{ord(c):04x}" if c == " " else c for c in "spending cap reached")
    stderr = f'{{"error": {{"message": "{message}"}}, "previous_attempt": "{_PREVIOUS}"}}'
    assert "spending cap" not in stderr and json.loads(stderr)  # valid, and escaped

    outcome, calls = _dispatch(tmp_path, monkeypatch, agent, stderr=stderr)

    assert (len(calls), sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert outcome.fallback["primary_attempts"] == 1


@pytest.mark.parametrize("agent", [*_AGENTS, "ollama"])
@pytest.mark.parametrize("encoding", sorted({**_ENCODINGS, **_AMBIGUOUS}))
def test_cap_in_any_encoding_is_spend_cap_with_no_retry(
    tmp_path, monkeypatch, sleeps, encoding, agent
):
    encode = {**_ENCODINGS, **_AMBIGUOUS}[encoding]
    stderr = f"{_PREVIOUS}\n{encode(_CAP)}"
    if encoding not in ("raw", "prefixed", "stray_escapes"):
        stderr = encode(_CAP)

    outcome, calls = _dispatch(tmp_path, monkeypatch, agent, stderr=stderr)

    assert (len(calls), sleeps) == (1, [])
    assert classify(outcome, harness=agent).code == "spend_cap"
    if outcome.fallback is not None:
        assert outcome.fallback["primary_reason"] == "spend_cap"


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": 429}, "previous_attempt": {"note": _error(_CAP)}},
        {"error": {"code": 429, "spending_cap_exceeded": True}},
        {"error": {"code": 429}, "history": [[{"token": {"why": _CAP}}]]},
    ],
    ids=["previous_attempt", "key_name", "under_a_secret_key"],
)
@pytest.mark.parametrize("where", ["stderr", "stdout"])
def test_cap_anywhere_in_the_tree_counts(tmp_path, monkeypatch, sleeps, body, where):
    streams = {"stderr": _PREVIOUS}
    streams[where] = json.dumps(body)
    outcome, calls = _dispatch(tmp_path, monkeypatch, "claude", **streams)
    assert (len(calls), sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] == "spend_cap"


def test_opaque_diagnostics_never_admit_a_retry(tmp_path, monkeypatch, sleeps):
    stderr = f'{_PREVIOUS}\n{{"error": {{"message": "cut'
    outcome, calls = _dispatch(tmp_path, monkeypatch, "gemini", stderr=stderr)
    assert (len(calls), sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] == "spend_cap"


@pytest.mark.parametrize("agent", _AGENTS)
# Not "nested": arbitrary fields inside an error are no evidence of a transient.
@pytest.mark.parametrize("encoding", ["raw", "json_escaped", "prefixed"])
def test_a_readable_transient_is_still_retried_once(tmp_path, monkeypatch, sleeps, agent, encoding):
    stderr = _ENCODINGS[encoding]("429 requests per minute. Retry-After: 9999")
    outcome, calls = _dispatch(tmp_path, monkeypatch, agent, stderr=stderr)
    assert (len(calls), sleeps) == (2, [30.0])
    assert outcome.fallback["primary_reason"] == "rate_limit"


# ── #114: a repeated key in a fence or a JSON line hides no cap ───────

# Raw text: json.dumps cannot write a repeated key. The decoder keeps the last
# value, so each of these reads as a plain throttle once the cap is dropped.
_CLEAN = _error(_PREVIOUS)
_HIDING = {
    "message": f'{{"error": {{"message": "{_CAP}", "message": "{_PREVIOUS}"}}}}',
    "object": f'{{"error": {{"message": "{_CAP}"}}, "error": {{"message": "{_PREVIOUS}"}}}}',
    "in_a_list": f'{{"error": [{{"message": "{_CAP}", "message": "{_PREVIOUS}"}}]}}',
    "escaped_key": f'{{"error": {{"m\\u0065ssage": "{_CAP}", "message": "{_PREVIOUS}"}}}}',
}
_EVENT = json.dumps({"type": "error", "message": _PREVIOUS})
_CONTAINERS = {
    "fenced": lambda doc: f"```json\n{doc}\n```",
    "fenced_no_language": lambda doc: f"```\r\n{doc}\r\n```",
    "fenced_in_prose": lambda doc: f"request failed:\n```json\n{doc}\n```\nsee above",
    "jsonl_first": lambda doc: f"{doc}\n{_CLEAN}",
    "jsonl_last": lambda doc: f"{_CLEAN}\n{doc}",
    "stream": lambda doc: f"{_EVENT}\nretrying\n{doc}",
    "fenced_stream": lambda doc: f"```\n{_EVENT}\n{doc}\n```",
    "fenced_in_a_string": lambda doc: _error(f"```json\n{doc}\n```"),
    "jsonl_in_a_string": lambda doc: _error(f"{_CLEAN}\n{doc}"),
}


@pytest.mark.parametrize("container", sorted(_CONTAINERS))
@pytest.mark.parametrize("hiding", sorted(_HIDING))
def test_repeated_key_in_any_container_is_opaque_and_searched(container, hiding):
    found = normalize_diagnostic(_CONTAINERS[container](_HIDING[hiding]))
    assert found.opaque
    assert _CAP in found.signals


@pytest.mark.parametrize("container", sorted(_CONTAINERS))
def test_repeated_key_cannot_turn_a_cap_into_a_retry(tmp_path, monkeypatch, sleeps, container):
    stderr = _CONTAINERS[container](_HIDING["message"])
    outcome, calls = _dispatch(tmp_path, monkeypatch, "claude", stderr=stderr)
    assert (len(calls), sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] == "spend_cap"


@pytest.mark.parametrize("container", sorted(_CONTAINERS))
def test_a_key_shared_by_separate_objects_is_no_repeat(tmp_path, monkeypatch, sleeps, container):
    stderr = _CONTAINERS[container](_CLEAN)
    assert not normalize_diagnostic(stderr).opaque
    outcome, calls = _dispatch(tmp_path, monkeypatch, "claude", stderr=stderr)
    assert (len(calls), sleeps) == (2, [1.0])
    assert outcome.fallback["primary_reason"] == "rate_limit"


def test_a_document_with_many_repeats_is_searched_once():
    document = f"[{', '.join([_HIDING['message']] * 50)}]"
    found = normalize_diagnostic(f"```json\n{document}\n```")
    assert found.opaque
    assert found.strings.count(document) == 1


# A document stays whole beside a stream event, and on the opening line of a fence.
_REPEATS = {
    "code_402_first": ("code", 402, 429),
    "code_402_last": ("code", 429, 402),
    "cap_first": ("message", json.dumps(_CAP), json.dumps(_PREVIOUS)),
    "cap_last": ("message", json.dumps(_PREVIOUS), json.dumps(_CAP)),
}
_MULTILINE = {
    "members": '{{\n"{key}":{a},\n"{key}":{b}\n}}',
    "crlf": '{{\r\n  "{key}": {a},\r\n  "{key}": {b}\r\n}}',
    "objects_on_own_lines": '{{\n"error":\n{{"{key}":{a}}},\n"error":\n{{"{key}":{b}}}\n}}',
}
_MALFORMED = {
    "no_closing_brace": '{{\n"{key}":{a},\n"{key}":{b}\n',
    "no_opening_brace": '"{key}":{a},\n"{key}":{b}\n}}',
    "early_closing_brace": '{{\n"{key}":{b}\n}},\n"{key}":{a}\n}}',
    "trailing_comma": '{{\n"{key}":{a},\n"{key}":{b},\n}}',
    "no_comma": '{{\n"{key}":{a}\n"{key}":{b}\n}}',
    "unquoted_keys": "{{\n{key}:{a},\n{key}:{b}\n}}",
    "unquoted_keys_one_line": "{{{key}:{a},{key}:{b}}}",
    "unquoted_no_closing_brace": "{{\n{key}:{a},\n{key}:{b}\n",
    "unquoted_no_opening_brace": "{key}:{a},\n{key}:{b}\n}}",
    "unquoted_around_documents": '{{\nerror:{{"{key}":{a}}},\nerror:{{"{key}":{b}}}\n}}',
    "single_quoted_keys": "{{\n'{key}':{a},\n'{key}':{b}\n}}",
    "array": "[{key}:{a},{key}:{b}]",
    "array_no_closing_bracket": "[\n{key}:{a},\n{key}:{b}\n",
    "array_no_opening_bracket": "{key}:{a},\n{key}:{b}\n]",
    "array_ending_in_a_time": "{key}:{a},\n{key}:{b},\nat:10:00\n]",
    "array_single_quoted_keys": "['{key}':{a},'{key}':{b}]",
    "array_around_documents": '[error:{{"{key}":{a}}},error:{{"{key}":{b}}}]',
}
_BLOCKS = {
    "fenced": lambda doc: f"```json\n{doc}\n```",
    "fence_not_closed": lambda doc: f"```json\n{doc}",
    "inline_fence": lambda doc: f"```json {doc}\n```",
    "untagged_fence": lambda doc: f"```\n{doc}\n```",
    "untagged_fence_crlf": lambda doc: f"```\r\n{doc}\r\n```",
    "untagged_fence_not_closed": lambda doc: f"```\n{doc}",
    "untagged_inline_fence": lambda doc: f"``` {doc}\n```",
    "untagged_tilde_fence": lambda doc: f"~~~\n{doc}\n~~~",
    "other_tag": lambda doc: f"```text\n{doc}\n```",
    "between_documents": lambda doc: f"```\n{_CLEAN}\n{doc}\n{_CLEAN}\n```",
}


def _repeat(template: str, repeat: str) -> str:
    key, a, b = _REPEATS[repeat]
    return template.format(key=key, a=a, b=b)


def _beside_an_event(block: str, order: str) -> str:
    blocks = [f"```json\n{_EVENT}\n```", block]
    return "\n".join(blocks if order == "event_first" else reversed(blocks))


def _assert_never_retried(tmp_path, monkeypatch, sleeps, stderr):
    assert normalize_diagnostic(stderr).opaque
    outcome, calls = _dispatch(tmp_path, monkeypatch, "claude", stderr=stderr)
    assert (len(calls), sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] in ("spend_cap", "credits_depleted")


@pytest.mark.parametrize("order", ["event_first", "event_last"])
@pytest.mark.parametrize("repeat", sorted(_REPEATS))
@pytest.mark.parametrize("block", sorted(_BLOCKS))
@pytest.mark.parametrize("shape", sorted({**_MULTILINE, **_MALFORMED}))
def test_multiline_document_beside_a_stream_event_hides_no_cap(
    tmp_path, monkeypatch, sleeps, shape, block, repeat, order
):
    document = _repeat({**_MULTILINE, **_MALFORMED}[shape], repeat)
    stderr = _beside_an_event(_BLOCKS[block](document), order)
    _assert_never_retried(tmp_path, monkeypatch, sleeps, stderr)


# The document around it decodes, so only the fence says that the string quotes one.
_IN_A_STRING = {
    "error": lambda doc: json.dumps({"error": doc}),
    "message": lambda doc: json.dumps({"message": doc}),
    "object_in_an_object": lambda doc: json.dumps({"error": {"message": doc}}),
    "list": lambda doc: json.dumps({"error": [doc]}),
    "json_in_json": lambda doc: json.dumps({"error": json.dumps({"message": doc})}),
    "key": lambda doc: json.dumps({doc: 1}),
}


@pytest.mark.parametrize("order", ["event_first", "event_last"])
@pytest.mark.parametrize("repeat", sorted(_REPEATS))
@pytest.mark.parametrize("block", ["fenced", "untagged_fence"])
@pytest.mark.parametrize("where", sorted(_IN_A_STRING))
@pytest.mark.parametrize(
    "shape",
    [
        "unquoted_keys",
        "unquoted_no_closing_brace",
        "unquoted_no_opening_brace",
        "array",
        "array_no_closing_bracket",
        "array_no_opening_bracket",
    ],
)
def test_malformed_document_in_a_string_of_a_fenced_one_hides_no_cap(
    tmp_path, monkeypatch, sleeps, shape, where, block, repeat, order
):
    document = _IN_A_STRING[where](_repeat(_MALFORMED[shape], repeat))
    assert json.loads(document)
    stderr = _beside_an_event(_BLOCKS[block](document), order)
    _assert_never_retried(tmp_path, monkeypatch, sleeps, stderr)


def test_a_fence_covers_all_it_quotes_and_nothing_else():
    dump = "{ code: 429 }"
    fenced = f"```\n{_CLEAN}\n```"
    assert normalize_diagnostic(f"```\n{json.dumps([_CLEAN, {'note': dump}])}\n```").opaque
    assert not normalize_diagnostic([fenced, dump]).opaque
    assert not normalize_diagnostic({"first": fenced, "then": dump}).opaque
    assert not normalize_diagnostic(json.dumps({"first": fenced, "then": dump})).opaque


@pytest.mark.parametrize("order", ["event_first", "event_last"])
@pytest.mark.parametrize("repeat", sorted(_REPEATS))
@pytest.mark.parametrize("shape", sorted(_MULTILINE))
def test_unfenced_multiline_document_beside_a_stream_event_hides_no_cap(
    tmp_path, monkeypatch, sleeps, shape, repeat, order
):
    blocks = [_EVENT, _repeat(_MULTILINE[shape], repeat)]
    stderr = "\n".join(blocks if order == "event_first" else reversed(blocks))
    _assert_never_retried(tmp_path, monkeypatch, sleeps, stderr)


@pytest.mark.parametrize("repeat", sorted(_REPEATS))
@pytest.mark.parametrize("shape", ["one_line", *sorted(_MULTILINE)])
@pytest.mark.parametrize("opening", ["```json ", "```json", "```", "``` "])
def test_document_on_the_opening_line_of_a_fence_hides_no_cap(
    tmp_path, monkeypatch, sleeps, opening, shape, repeat
):
    document = _repeat({"one_line": '{{"{key}":{a},"{key}":{b}}}', **_MULTILINE}[shape], repeat)
    stderr = f"{opening}{document}\n{_CLEAN}\n```"
    _assert_never_retried(tmp_path, monkeypatch, sleeps, stderr)


@pytest.mark.parametrize("opening", [f"```text {_CAP}", f"```json {json.dumps(_CAP)}"])
def test_text_on_the_opening_line_of_a_fence_is_searched(tmp_path, monkeypatch, sleeps, opening):
    stderr = f"{opening}\n{_CLEAN}\n```"
    assert _CAP in normalize_diagnostic(stderr).signals
    outcome, calls = _dispatch(tmp_path, monkeypatch, "claude", stderr=stderr)
    assert (len(calls), sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] == "spend_cap"


_PRETTY = json.dumps(json.loads(_CLEAN), indent=2)


@pytest.mark.parametrize(
    "stderr",
    [
        _beside_an_event(f"```json\n{_PRETTY}\n```", "event_first"),
        _beside_an_event(f"```json\n{_PRETTY}\n```", "event_last"),
        f"{_EVENT}\nretrying\n{_PRETTY}",
        f"```json {_CLEAN}\n{_CLEAN}\n```",
        f"```json {_PRETTY}\n```",
        _beside_an_event(f"```\n{_PRETTY}\n```", "event_first"),
        _beside_an_event("```\n[warn] attempt 2: retrying {x}\n```", "event_last"),
        _beside_an_event("```\n[10:00:01] [2026-12-25T10:00:02Z] retry: 1\n```", "event_last"),
        _beside_an_event("```\n[127.0.0.1:443] see [https://x.test/a]: [1, 2\n```", "event_last"),
        _beside_an_event(f"```\n{_error(_CLEAN)}\n```", "event_first"),
        _beside_an_event(f"```json\n{json.dumps({'message': _PRETTY})}\n```", "event_last"),
        f"{_EVENT}\n{{\n  code: 429,\n  attempt: 2\n}}",
        f"{_EVENT}\n{_error('{ code: 429, attempt: 2 }')}",
    ],
    ids=[
        "event_first",
        "event_last",
        "unfenced",
        "inline_fence",
        "inline_multiline",
        "untagged_fence",
        "log_text_in_a_fence",
        "times_in_a_fence",
        "addresses_in_a_fence",
        "json_in_an_error_in_a_fence",
        "json_in_a_message_in_a_fence",
        "object_dump_without_a_fence",
        "object_dump_in_a_string_without_a_fence",
    ],
)
def test_clean_multiline_and_inline_documents_are_still_retried(
    tmp_path, monkeypatch, sleeps, stderr
):
    assert not normalize_diagnostic(stderr).opaque
    outcome, calls = _dispatch(tmp_path, monkeypatch, "claude", stderr=stderr)
    assert (len(calls), sleeps) == (2, [1.0])
    assert outcome.fallback["primary_reason"] == "rate_limit"


def test_a_diagnostic_keeps_json_on_the_opening_line_of_a_fence():
    unfenced = diagnostic_text._unfenced
    assert unfenced('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert unfenced('```json {"a": 1}\n```') == '{"a": 1}'
    assert unfenced('```json {\n"a": 1\n}\n```') == '{\n"a": 1\n}'
    assert unfenced('```json {"a": 1}\n{"b": 2}\n```') == '{"a": 1}\n{"b": 2}'


def test_a_secret_on_the_opening_line_of_a_fence_is_not_captured():
    fenced = '```json {"password": "synthetic-value"}\n{"a": 1}\n```'
    assert "synthetic-value" not in diagnostic_text.sanitize_capture(fenced)


# ── R12-6: authentication beats a transient ───────────────────────────


@pytest.mark.parametrize("agent", _AGENTS)
@pytest.mark.parametrize(
    "stderr",
    [
        json.dumps({"error": {"code": 401, "message": "bad"}, "previous_attempt": _PREVIOUS}),
        _error("401 invalid-key", previous_attempt=_PREVIOUS),
        json.dumps({"previous": _PREVIOUS, "now": _error("Unauthorized")}),
        f"{_PREVIOUS}\nAPI key not valid",
    ],
    ids=["numeric_status", "invalid_key", "nested_unauthorized", "plain"],
)
def test_r12_auth_beats_a_transient(tmp_path, monkeypatch, sleeps, agent, stderr):
    primary, calls = _adapter(monkeypatch, agent, stderr=stderr)
    backup = FakeExecutor("ollama" if agent == "codex" else "codex")
    chain = FallbackExecutor(primary, backup, **_AUDITOR)

    outcome = chain.dispatch(_task(tmp_path, agent))

    assert (len(calls), backup.calls, sleeps) == (1, 0, [])
    assert outcome.fallback["primary_reason"] == "auth_failure"
    assert outcome.fallback["fallback_refused_reason"] == "auth_failure"


# ── R12-5: no encoded credential is returned, printed or persisted ────


def _assert_no_password(tmp_path, capsys, outcome):
    terminal = _terminal(outcome)
    print(terminal)
    shown = capsys.readouterr().out
    assert terminal in shown
    for name, text in (
        ("error", outcome.error or ""),
        ("terminal", shown),
        ("persisted", _persisted(tmp_path, outcome)),
    ):
        assert not _leaked(text), name


@pytest.mark.parametrize("agent", [*_AGENTS, "ollama"])
@pytest.mark.parametrize("ensure_ascii", [True, False], ids=["ascii", "unicode"])
def test_r12_adapter_json_stderr_holds_no_password(
    tmp_path, monkeypatch, capsys, sleeps, agent, ensure_ascii
):
    monkeypatch.setenv("FAKE_SERVICE_PASSWORD", _PASSWORD)
    stderr = json.dumps(
        {"error": {"message": f"login with {_PASSWORD} failed"}}, ensure_ascii=ensure_ascii
    )
    outcome, _ = _dispatch(tmp_path, monkeypatch, agent, stderr=stderr)
    _assert_no_password(tmp_path, capsys, outcome)
    assert outcome.error.startswith(f"{agent} failed: class=")


@pytest.mark.parametrize("agent", _AGENTS)
@pytest.mark.parametrize("known", [True, False], ids=["env_value", "secret_key_only"])
@pytest.mark.parametrize("encoding", sorted({**_ENCODINGS, **_AMBIGUOUS}))
def test_password_in_any_encoding_never_surfaces(
    tmp_path, monkeypatch, capsys, sleeps, encoding, known, agent
):
    if known:
        monkeypatch.setenv("FAKE_SERVICE_PASSWORD", _PASSWORD)
        message = f"saw {_PASSWORD} here"
    else:
        # Only the field name marks it as a secret.
        message = json.dumps({"password": _PASSWORD})
    encode = {**_ENCODINGS, **_AMBIGUOUS}[encoding]

    outcome, _ = _dispatch(tmp_path, monkeypatch, agent, stderr=encode(message))

    _assert_no_password(tmp_path, capsys, outcome)
    if encoding in _AMBIGUOUS:
        assert outcome.diagnostic_opaque
        assert outcome.error.startswith(f"{agent} failed: class=")


@pytest.mark.parametrize(
    ("agent", "stdout"),
    [
        ("claude", json.dumps({"is_error": True, "result": _error(_PASSWORD)})),
        ("claude", json.dumps({"error": {"password": _PASSWORD}})),
        ("codex", json.dumps({"type": "turn.failed", "error": {"message": _nested(_PASSWORD)}})),
        ("gemini", json.dumps({"error": [{"password": _PASSWORD}]})),
        ("gemini", json.dumps({"error": {"message": _error(_PASSWORD)}})),
    ],
    ids=["claude_result", "claude_secret_key", "codex_nested", "gemini_list", "gemini_message"],
)
def test_structured_stdout_errors_hold_no_password(
    tmp_path, monkeypatch, capsys, sleeps, agent, stdout
):
    if "password" not in stdout:
        monkeypatch.setenv("FAKE_SERVICE_PASSWORD", _PASSWORD)
    outcome, _ = _dispatch(tmp_path, monkeypatch, agent, stdout=stdout, exit_code=0)
    assert outcome.success is False
    _assert_no_password(tmp_path, capsys, outcome)


@pytest.mark.parametrize("encoding", ["json_escaped", "double_escaped", "nested"])
def test_raised_adapter_text_is_decoded_before_it_is_logged(
    tmp_path, monkeypatch, capsys, encoding
):
    monkeypatch.setenv("FAKE_SERVICE_PASSWORD", _PASSWORD)
    raised = RuntimeError(_ENCODINGS[encoding](f"boom {_PASSWORD}"))
    chain = FallbackExecutor(FakeExecutor("gemini", raised), None, **_AUDITOR)
    run_task = task(tmp_path)
    observed = iter([False])  # unchanged at launch, changed after the raise
    monkeypatch.setattr(chain, "_observed", lambda _task: next(observed, True))

    outcome = chain.dispatch(run_task)

    assert outcome.fallback["fallback_refused_reason"] == "primary_adapter_raised"
    _assert_no_password(tmp_path, capsys, outcome)


# ── the normalizer ────────────────────────────────────────────────────


def _wrapped(levels: int) -> str:
    text = "bottom"
    for _ in range(levels):
        text = json.dumps({"e": text})
    return text


def test_depth_limit():
    within = normalize_diagnostic(_wrapped(MAX_DEPTH))
    assert not within.opaque and "bottom" in within.signals
    beyond = normalize_diagnostic(_wrapped(MAX_DEPTH + 1))
    assert beyond.opaque
    assert "bottom" in beyond.signals  # still searched, never shown


@pytest.mark.parametrize(
    "raw",
    [
        "x" * (MAX_CHARS + 1),
        json.dumps(list(range(diagnostic_text.MAX_NODES + 1))),
        "[" * 5000 + "]" * 5000,
    ],
    ids=["characters", "nodes", "nesting"],
)
def test_size_limits(raw):
    found = normalize_diagnostic(raw)
    assert found.opaque


@pytest.mark.parametrize("kind", sorted(_AMBIGUOUS))
def test_ambiguous_input_is_opaque_and_has_no_text_output(kind):
    raw = _AMBIGUOUS[kind](f"secretish words {_PASSWORD}")
    found = normalize_diagnostic(raw)
    assert found.opaque
    assert not hasattr(found, "text")
    assert "secretish" not in repr(found)


def test_long_stderr_is_never_cut_into_the_error(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_SERVICE_PASSWORD", _PASSWORD)
    stderr = json.dumps({"error": {"message": "y" * 265 + _PASSWORD}})
    adapter, _ = _adapter(monkeypatch, "claude", stderr=stderr)
    outcome = adapter.dispatch(_task(tmp_path, "claude"))
    assert outcome.error.startswith("claude failed: class=")
    assert "yyy" not in outcome.error and not _leaked(outcome.error)


def test_fingerprint_is_the_raw_input_and_stable():
    raw = _error("hello")
    expected = hashlib.sha256(raw.encode()).hexdigest()[: diagnostic_text.FINGERPRINT_LENGTH]
    assert normalize_diagnostic(raw).fingerprint == expected
    assert normalize_diagnostic(raw.encode()).fingerprint == expected
    assert normalize_diagnostic(raw + " ").fingerprint != expected


@pytest.mark.parametrize("encoding", sorted(_ENCODINGS))
def test_normalizing_again_changes_nothing(encoding):
    first = normalize_diagnostic(_ENCODINGS[encoding](_CAP))
    assert _CAP in first.signals and not first.opaque
    assert normalize_diagnostic(first.signals).opaque is False

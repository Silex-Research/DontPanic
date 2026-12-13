"""M1 fail-closed redesign: no raw provider or model text is persisted or
echoed, and retry is allowed only for one narrow, fully readable signature.
Fakes only; every credential below is synthetic."""

# ruff: noqa: F811 -- imported pytest fixtures are requested by name

from __future__ import annotations

import dataclasses
import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from dontpanic_orchestrate import audit_writer, executor_fallback, producers
from dontpanic_orchestrate.executors import openrouter_api, result_builder

from ._m1_fakes import FakeExecutor, result, task
from .test_executor_fallback import bin_dir, sleeps  # noqa: F401 -- fixtures
from .test_gemini_cli_executor import clean_gemini_home  # noqa: F401 -- autouse
from .test_m1_audit_fixes import (
    _adapter_task,
    _chain,
    _cli_adapter,
    _events,
    _persisted,
    _volley,
)

_CAP = "monthly spending cap reached"
_TRANSIENT = "429 rate limit: requests per minute. Retry-After: 1"
_CANARY = 'zq"canary-é-7f3a91'
_CORE = "7f3a91"
_TARGET = {"env": "dev", "project": None}


@pytest.fixture(autouse=True)
def _fixed_repo(monkeypatch):
    # The stubbed PATH has no git; the prelude only needs a repo name.
    monkeypatch.setattr(audit_writer, "resolve_repo", lambda _tc: "synthetic-repo")


def _forms(text: str) -> list[str]:
    return [
        text,
        json.dumps(text)[1:-1],
        json.dumps(json.dumps(text)[1:-1])[1:-1],
        json.dumps(text, ensure_ascii=True)[1:-1],
        "".join(f"\\u{ord(c):04x}" for c in text),
    ]


def _assert_absent(canary: str, *texts: str) -> None:
    for text in texts:
        for form in _forms(canary):
            assert form not in text
        assert _CORE not in text.replace("\\u0037", "7") or canary != _CANARY


def _everything(outcome) -> str:
    """Every string a result can hand to a persist or print site."""
    record = outcome.fallback or {}
    parts = [
        outcome.error or "",
        # A successful reply (summary/raw_response) lives in memory only; the
        # writers persist its decision record, which the file sweep covers. A
        # failed run's output is reduced by persistable_response.
        "" if outcome.success else result_builder.persistable_response(outcome),
        repr(outcome.model_version),
        json.dumps(record, default=str),
        "\n".join(executor_fallback.audit_markers(record)) if record else "",
        audit_writer.failure_record(outcome) if not outcome.success else "",
    ]
    return "\n".join(parts)


# ── R13-4: a cap inside a valid result object, nonzero exit, RPM diagnostic ──


def test_r13_4_cap_in_result_object_beats_the_rpm_diagnostic(tmp_path, monkeypatch, sleeps):
    stdout = json.dumps({"type": "result", "subtype": "success", "result": _CAP})
    adapter, calls = _cli_adapter(monkeypatch, "claude", stdout=stdout, stderr=_TRANSIENT)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "claude"))
    assert len(calls) == 1 and sleeps == []
    record = outcome.fallback
    assert record["primary_reason"] == "spend_cap"
    assert (record["lane_closed"], record["primary_attempts"]) == (True, 1)
    assert outcome.error.startswith("claude failed: class=spend_cap exit=1 len=")
    assert _CAP not in _everything(outcome)


# ── R14-9: the two remaining spend-cap retry paths ───────────────────────


def test_r14_9a_cap_message_before_a_failed_turn_with_a_zero_exit(tmp_path, monkeypatch, sleeps):
    stdout = _events(
        {"type": "item.completed", "item": {"type": "agent_message", "text": _CAP}},
        {"type": "turn.failed", "error": {"message": _TRANSIENT}},
    )
    adapter, calls = _cli_adapter(monkeypatch, "codex", stdout=stdout, exit_code=0)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "codex"))
    assert len(calls) == 1 and sleeps == []
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert _CAP not in _everything(outcome)


def test_r14_9b_duplicate_json_keys_keep_the_cap(tmp_path, monkeypatch, sleeps):
    stdout = '{"result": "monthly spending cap", "result": "other"}'
    adapter, calls = _cli_adapter(monkeypatch, "claude", stdout=stdout, stderr=_TRANSIENT)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "claude"))
    assert len(calls) == 1 and sleeps == []
    assert outcome.fallback["primary_reason"] == "spend_cap"


def test_r14_9_genuine_rpm_throttle_still_retries_once_with_a_capped_delay(
    tmp_path, monkeypatch, sleeps
):
    stderr = "429 rate limit: requests per minute. Retry-After: 120"
    adapter, calls = _cli_adapter(monkeypatch, "claude", stdout="", stderr=stderr)
    _chain(adapter).dispatch(_adapter_task(tmp_path, "claude"))
    assert len(calls) == 2 and sleeps == [30.0]


# ── R13-5: a credential array after an unquoted label ────────────────────


_ELEMENTS = ("FAKE-ELEM-ONE-NOT-REAL", "FAKE-ELEM-TWO-NOT-REAL")


def test_r13_5_credential_array_reaches_no_output(tmp_path, monkeypatch, capsys):
    stderr = f'503 overloaded password: ["{_ELEMENTS[0]}", "{_ELEMENTS[1]}"]'
    fakes = {name: FakeExecutor(name) for name in ("claude", "codex")}
    fakes["gemini"] = FakeExecutor("gemini", result("gemini", stderr=stderr))
    plan_dir, volley = _volley(tmp_path, monkeypatch, **fakes)
    seen = [capsys.readouterr().out, _persisted(plan_dir)]
    run = _chain(FakeExecutor("gemini", result("gemini", stderr=stderr))).dispatch(
        task(tmp_path / "x" if (tmp_path / "x").mkdir() is None else tmp_path)
    )
    seen.append(_everything(run))
    for element in _ELEMENTS:
        _assert_absent(element, *seen)
    assert volley.audit_paths  # the run did write something to sweep


# ── R13-6: a successful audit's prose never reaches the envelope ─────────


def test_r13_6_summary_prose_and_escaped_credential_are_not_persisted(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_SERVICE_PASSWORD", "FAKE-pass-wörd-NOT-REAL")
    secret = "FAKE-pass-wörd-NOT-REAL"  # noqa: S105 -- synthetic
    escaped = json.dumps({"password": secret})  # ö form inside the prose
    run = result("claude", success=True)
    run.agent_role = "auditor"
    run.summary = (
        f"The config was {escaped}. FINDING (high, correctness): shipped it. VERDICT: pass"
    )
    audit = audit_writer.build_audit(
        SimpleNamespace(plan_id="p", plan_dir=tmp_path),
        run,
        "F001",
        [],
        target_context=_TARGET,
    )
    path = audit_writer.write(audit, tmp_path, feature_id="F001")
    envelope = path.read_text()
    files = "\n".join(p.read_text() for p in tmp_path.rglob("*") if p.is_file())
    for text in (envelope, files):
        _assert_absent(secret, text)
        assert "shipped it" not in text and "The config was" not in text
    summary = json.loads(envelope)["summary"]
    assert "reply: status=" in summary and "sha256=" in summary


# ── the sweep: every adapter, failure and success ────────────────────────

_CLI_SUCCESS = {
    "claude": json.dumps({"result": _CANARY, "modelUsage": {"claude-sonnet-5": {}}}),
    "codex": _events(
        {"type": "item.completed", "item": {"type": "agent_message", "text": _CANARY}}
    ),
    "gemini": json.dumps({"response": _CANARY}),
    "ollama": _CANARY,
}


def _persist_and_sweep(tmp_path, outcome, capsys) -> None:
    plan = tmp_path / "plan"
    plan.mkdir()
    # The envelope schema only admits the CLI agents it knows; the harness
    # name is irrelevant to what is being swept.
    writable = dataclasses.replace(outcome, agent="codex")
    audit = audit_writer.build_audit(
        SimpleNamespace(plan_id="p", plan_dir=plan),
        writable,
        "F001",
        [],
        target_context=_TARGET,
    )
    audit_writer.write(audit, plan, feature_id="F001")
    out = capsys.readouterr()
    swept = "\n".join(p.read_text(errors="replace") for p in tmp_path.rglob("*") if p.is_file())
    _assert_absent(_CANARY, swept, out.out, out.err, _everything(outcome))


@pytest.mark.parametrize("agent", ["claude", "codex", "gemini", "ollama"])
@pytest.mark.parametrize("success", [True, False])
def test_cli_adapters_never_persist_or_echo_provider_text(
    tmp_path, monkeypatch, capsys, agent, success
):
    if success:
        adapter, _ = _cli_adapter(monkeypatch, agent, stdout=_CLI_SUCCESS[agent], exit_code=0)
    else:
        adapter, _ = _cli_adapter(monkeypatch, agent, stderr=f"503 {_CANARY}", exit_code=1)
    outcome = adapter.dispatch(_adapter_task(tmp_path, agent))
    assert outcome.success is success
    if not success:
        assert outcome.error.startswith(f"{agent} failed: class=")
    _persist_and_sweep(tmp_path, outcome, capsys)


@pytest.mark.parametrize("success", [True, False])
def test_openrouter_never_persists_or_echoes_provider_text(tmp_path, monkeypatch, capsys, success):
    def post(*_args):
        if success:
            return {"choices": [{"message": {"content": _CANARY}}]}
        body = io.BytesIO(json.dumps({"error": {"code": 503, "message": _CANARY}}).encode())
        raise urllib.error.HTTPError("u", 503, "Unavailable", None, body)

    monkeypatch.setattr(openrouter_api, "_post_chat", post)
    adapter = openrouter_api.OpenRouterAPIExecutor()
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    outcome = adapter.dispatch(_adapter_task(tmp_path, "openrouter"))
    assert outcome.success is success
    if not success:
        assert outcome.error.startswith("openrouter failed: class=")
    _persist_and_sweep(tmp_path, outcome, capsys)


def test_failure_line_is_the_fixed_template(tmp_path, monkeypatch):
    adapter, _ = _cli_adapter(monkeypatch, "claude", stderr="boom words", exit_code=3)
    outcome = adapter.dispatch(_adapter_task(tmp_path, "claude"))
    import re

    assert re.fullmatch(
        r"claude failed: class=[a-z_]+ exit=3 len=\d+ sha256=[0-9a-f]{16}", outcome.error
    )


# ── the stricter retry table ─────────────────────────────────────────────


def _classify(stdout: str = "", stderr: str = "", exit_code: int = 1, monkeypatch=None, tmp=None):
    adapter, _ = _cli_adapter(
        monkeypatch, "claude", stdout=stdout, stderr=stderr, exit_code=exit_code
    )
    outcome = adapter.dispatch(_adapter_task(tmp, "claude"))
    return outcome, executor_fallback.classify(outcome, harness="claude")


_RETRY_TABLE = [
    # (id, stdout, stderr, expected class, retries)
    ("readable_transient", "", _TRANSIENT, "rate_limit", True),
    ("rpm_without_retry_after", "", "429 rate limit: requests per minute", "spend_cap", False),
    ("cap_in_stderr", "", f"{_TRANSIENT} {_CAP}", "spend_cap", False),
    ("cap_in_plain_stdout", _CAP, _TRANSIENT, "spend_cap", False),
    (
        "cap_in_nested_stdout",
        json.dumps({"a": {"b": [{"msg": _CAP}]}}),
        _TRANSIENT,
        "spend_cap",
        False,
    ),
    (
        "cap_json_escaped",
        json.dumps({"m": "monthly spending \\u0063ap reached"}),
        _TRANSIENT,
        "spend_cap",
        False,
    ),
    ("cap_escaped_in_stderr", "", "monthly spending c\\u0061p reached", "spend_cap", False),
    ("auth_with_rpm", "", f"{_TRANSIENT} 401 invalid api key", "auth_failure", False),
    ("opaque_broken_json", '{"result": ', _TRANSIENT, "spend_cap", False),
    ("opaque_oversized", "x" * 5_000_000, _TRANSIENT, "spend_cap", False),
    ("unknown_message", "", "something odd happened", None, False),
    ("empty", "", "", None, False),
]


@pytest.mark.parametrize(
    ("case", "stdout", "stderr", "expected", "retries"),
    _RETRY_TABLE,
    ids=[row[0] for row in _RETRY_TABLE],
)
def test_retry_table(tmp_path, monkeypatch, sleeps, case, stdout, stderr, expected, retries):
    adapter, calls = _cli_adapter(monkeypatch, "claude", stdout=stdout, stderr=stderr)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "claude"))
    record = outcome.fallback or {}
    if expected is not None:
        assert record["primary_reason"] == expected
    else:
        # Unknown or empty output is never the transient signature; it keeps
        # its own non-retrying class (see the report for the spend_cap note).
        reason = record.get("primary_reason")
        assert reason not in ("rate_limit", "transient")
    if retries:
        assert record["primary_attempts"] == 2 and len(sleeps) == 1
        assert 0 < sleeps[0] <= 60
    else:
        assert record.get("primary_attempts", 1) == 1 and sleeps == []
        assert len(calls) == 1


def test_undecodable_stderr_is_opaque_and_never_retried(tmp_path, monkeypatch, sleeps):
    from dontpanic_orchestrate.executors import claude_cli

    from ._m1_fakes import proc

    calls = []
    bad = dataclasses.replace(proc(1), stderr=b"\xff\xfe" + _TRANSIENT.encode())

    def run(argv, **_kwargs):
        calls.append(argv)
        return bad

    monkeypatch.setattr(claude_cli, "run_subprocess", run)
    adapter, _ = _cli_adapter(monkeypatch, "claude")
    monkeypatch.setattr(claude_cli, "run_subprocess", run)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "claude"))
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert len(calls) == 1 and sleeps == []


def test_a_genuine_transient_recovers_after_one_retry(tmp_path, monkeypatch, sleeps):
    sequence = iter([_TRANSIENT, None])

    adapter, calls = _cli_adapter(monkeypatch, "claude", stderr=_TRANSIENT)
    from dontpanic_orchestrate.executors import claude_cli

    ok = json.dumps({"result": "fine", "modelUsage": {"claude-sonnet-5": {}}})

    def run(argv, **_kwargs):
        from ._m1_fakes import proc

        calls.append(argv)
        return proc(1, next(sequence)) if len(calls) == 1 else proc(0, "", ok)

    monkeypatch.setattr(claude_cli, "run_subprocess", run)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "claude"))
    assert outcome.success and len(calls) == 2 and len(sleeps) == 1


# ── C: guard, identity, usage view (post-backoff original baseline) ──────


def test_guard_after_backoff_compares_with_the_original_baseline(tmp_path, monkeypatch):
    run_task = task(tmp_path)
    monkeypatch.setattr(
        executor_fallback, "_sleep", lambda _d: (run_task.cwd / "late.txt").write_text("x")
    )
    primary = FakeExecutor("gemini", result("gemini", stderr=_TRANSIENT))
    backup = FakeExecutor("codex")
    outcome = executor_fallback.FallbackExecutor(
        primary, backup, auditor_agent="openrouter", auditor_model="x-ai/grok-9"
    ).dispatch(run_task)
    assert (primary.calls, backup.calls) == (1, 0)
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_changed"


def test_backup_without_identity_evidence_is_excluded(tmp_path):
    primary = FakeExecutor("gemini", result("gemini", stderr="503 overloaded"))
    backup = FakeExecutor("codex", result("codex", success=True, model_version=None))
    outcome = executor_fallback.FallbackExecutor(
        primary, backup, auditor_agent="openrouter", auditor_model="x-ai/grok-9"
    ).dispatch(task(tmp_path))
    rows = producers.build_records(
        outcome,
        harness="codex",
        requested_model=None,
        plan_id="p",
        feature_id="F001",
        families={},
    )
    assert not any(row.family for row in rows if row.harness == "codex" and row.landed)

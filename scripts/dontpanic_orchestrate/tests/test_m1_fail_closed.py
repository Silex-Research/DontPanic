"""M1 fail-closed defaults: each audit class is closed by construction. Fakes only."""

from __future__ import annotations

import datetime as dt
import io
import json
import re
import urllib.error
from email.message import Message
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate import (
    completion_dispatch,
    executor_fallback,
    external_goal_audit,
    producers,
    subprocess_runner,
    sufficiency_auditor,
    supervisor,
)
from dontpanic_orchestrate.diagnostic_text import (
    MAX_DEPTH,
    normalize_diagnostic,
    parse_delay,
    split_delays,
)
from dontpanic_orchestrate.effective_policy import resolve_effective_policy
from dontpanic_orchestrate.executor_fallback import FallbackExecutor, Hop
from dontpanic_orchestrate.executors import (
    claude_cli,
    codex_cli,
    gemini_cli,
    ollama_cli,
    openrouter_api,
    result_builder,
)
from dontpanic_orchestrate.executors.diagnostics import (
    error_fields,
    stated_evidence,
    stated_fields,
    stated_signals,
)
from dontpanic_orchestrate.failure_classes import (
    classify,
    retry_after_seconds,
    split_retry_after,
)
from dontpanic_orchestrate.model_family import TRUSTED_MODELS, resolve_family, stored_model

from ._m1_fakes import FakeExecutor, proc, result, task

_CAP = "monthly spending cap reached"
_TRANSIENT = "429 requests per minute. Retry-After: 1"
# A third family, so it never decides which backup is skipped.
_AUDITOR = {"auditor_agent": "openrouter", "auditor_model": "grok-9"}
_MODULES = {
    "claude": (claude_cli, claude_cli.ClaudeCLIExecutor),
    "codex": (codex_cli, codex_cli.CodexCLIExecutor),
    "gemini": (gemini_cli, gemini_cli.GeminiCLIExecutor),
    "ollama": (ollama_cli, ollama_cli.OllamaCLIExecutor),
}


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
        ok = type("Ok", (), {"ok": True, "reason": ""})()
        monkeypatch.setattr(gemini_cli, "check_gemini_auth", lambda *_a: ok)
    adapter = cls()
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    return adapter, calls


def _task(tmp_path, agent, key="x"):
    """``key`` is redacted from all text, so text under test must not contain it."""
    chat_only = agent in ("ollama", "openrouter")
    return task(
        tmp_path,
        agent_role="auditor" if chat_only else "implementer",
        model="llama3" if chat_only else None,
        subprocess_env={"PATH": "", "GEMINI_API_KEY": key, "OPENROUTER_API_KEY": key},
    )


def _single(primary) -> FallbackExecutor:
    return FallbackExecutor(primary, None, **_AUDITOR)


def _assert_spend_cap_no_retry(outcome, calls, sleeps):
    assert outcome.success is False
    assert (len(calls), sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert outcome.fallback["primary_attempts"] == 1
    assert outcome.fallback["lane_closed"] is True


# ── 1: spend cap by default ───────────────────────────────────────────

_TRUNCATED = '{"error": {"code": 429, "message": "requests per minute. Retry-After: 1'
_VARIANTS = {
    "r6_gemini_long_structured_error": (
        "gemini",
        {"stderr": "HTTP 429", "stdout": json.dumps({"error": {"message": "x" * 900 + _CAP}})},
    ),
    "r7_ollama_stdout": ("ollama", {"stderr": "HTTP 429", "stdout": _CAP}),
    "r8_ollama_brace_line": ("ollama", {"stderr": "HTTP 429", "stdout": "{" + _CAP}),
    "r8_brace_line_without_cap_words": (
        "ollama",
        {"stderr": _TRANSIENT, "stdout": "{something unreadable"},
    ),
    "r7_claude_error_without_is_error": (
        "claude",
        {"stdout": json.dumps({"result": "done", "error": {"message": _CAP}}), "exit_code": 0},
    ),
    "r8_claude_errors_is_error_false": (
        "claude",
        {
            "stdout": json.dumps({"result": "done", "is_error": False, "errors": ["boom"]}),
            "exit_code": 0,
        },
    ),
    "r7_codex_outer_masks_nested": (
        "codex",
        {"stdout": json.dumps({"type": "error", "message": "429", "error": {"message": _CAP}})},
    ),
    "r7_codex_turn_failed_nested": (
        "codex",
        {"stdout": json.dumps({"type": "turn.failed", "error": {"message": "429"}})},
    ),
    "codex_reply_then_turn_failed_on_exit_zero": (
        "codex",
        {
            "stdout": json.dumps(
                {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}}
            )
            + "\n"
            + json.dumps({"type": "turn.failed", "error": {"message": "429"}}),
            "exit_code": 0,
        },
    ),
    "truncated_json": ("gemini", {"stdout": _TRUNCATED}),
    "unknown_shape": ("claude", {"stdout": json.dumps({"surprise": 1})}),
    "non_json_on_exit_zero": ("claude", {"stdout": "oops", "exit_code": 0}),
    "bare_429": ("claude", {"stderr": "HTTP 429 Too Many Requests"}),
    "quota": ("codex", {"stderr": "You exceeded your current quota"}),
    "billing": ("claude", {"stderr": "billing issue on this account"}),
}


@pytest.mark.parametrize("case", sorted(_VARIANTS))
def test_variant_is_spend_cap_with_no_retry(tmp_path, monkeypatch, sleeps, case):
    agent, streams = _VARIANTS[case]
    adapter, calls = _adapter(monkeypatch, agent, **streams)
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    _assert_spend_cap_no_retry(outcome, calls, sleeps)


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": 429, "message": _CAP}},
        {"errors": [{"code": 429, "message": "slow down"}]},
        {"choices": [{"finish_reason": "error", "message": {"content": "half"}}]},
        {"unexpected": True},
        ["not", "an", "object"],
    ],
)
def test_openrouter_body_is_spend_cap_with_no_retry(tmp_path, monkeypatch, sleeps, body):
    calls: list[int] = []
    monkeypatch.setattr(openrouter_api, "_post_chat", lambda *_a: calls.append(1) or body)
    adapter = openrouter_api.OpenRouterAPIExecutor()
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    outcome = _single(adapter).dispatch(_task(tmp_path, "openrouter"))
    _assert_spend_cap_no_retry(outcome, calls, sleeps)


@pytest.mark.parametrize(
    "stdout",
    ["", json.dumps({"error": {"message": _TRANSIENT}})],
    ids=["stderr", "structured"],
)
def test_only_the_transient_signature_is_retried(tmp_path, monkeypatch, sleeps, stdout):
    adapter, calls = _adapter(
        monkeypatch, "claude", stderr="" if stdout else _TRANSIENT, stdout=stdout
    )
    outcome = _single(adapter).dispatch(_task(tmp_path, "claude"))
    assert (len(calls), sleeps) == (2, [1.0])
    assert outcome.fallback["primary_reason"] == "rate_limit"


@pytest.mark.parametrize("stderr", ["429", "429 rate limit: requests per minute"])
def test_timeout_with_a_limit_message_closes_the_lane(stderr):
    run = result("claude", stderr=stderr)
    run.subprocess_result = proc(1, stderr)
    object.__setattr__(run.subprocess_result, "timed_out", True)
    assert classify(run).code == "spend_cap"


# ── 2: persist less ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model",
    sorted(TRUSTED_MODELS),
)
def test_known_model_ids_are_stored(model):
    assert stored_model(model) == model


@pytest.mark.parametrize("suffix", ["-20260115", "-2026-01-15", "-preview", "-latest"])
@pytest.mark.parametrize("base", sorted(TRUSTED_MODELS))
def test_dated_and_variant_ids_of_trusted_models_are_stored_verbatim(base, suffix):
    run = result("codex", success=True, model_version=base + suffix)
    (row,) = producers.build_records(
        run, harness="openrouter", requested_model=base, plan_id="p", feature_id="F001"
    )
    assert stored_model(base + suffix) == row.model == base + suffix
    assert row.family == resolve_family("openrouter", base) is not None


def test_the_allowlist_holds_the_ids_this_repo_defaults_to():
    assert gemini_cli.DEFAULT_MODEL in TRUSTED_MODELS
    assert {"claude-opus-5", "claude-sonnet-5", "gpt-5.2-codex"} <= TRUSTED_MODELS


@pytest.mark.parametrize(
    "model",
    [
        "mystery-1",
        "gemini says: pay us",
        "claude-" + "a1B2" * 8,
        "gpt-5\nextra",
        "/tmp/x",
        5,
        # Name-shaped, but not on the allowlist.
        "gpt-private-canary",
        "claude-sonnet-5-5-20251001",
        "gpt-5",
        "o3",
        "llama3.2:latest",
        # Near misses of a dated or variant id.
        "claude-opus-5-private-canary",
        "claude-opus-5-20260101-canary",
        "claude-opus-5-20260101-20260102",
        "claude-opus-5-preview-latest",
        "claude-opus-5-20261301",
        "claude-opus-5-20260132",
        "claude-opus-5-2026-0101",
        "claude-opus-5-12345678",
        "claude-opus-5-2026010",
        "claude-opus-5-latest\n",
        "claude-opus-5-20260101\n",
        "claude-opus-5\n-latest",
        " claude-opus-5-latest",
        "x-claude-opus-5-latest",
        "Claude-Opus-5-Latest",
        # Fullwidth digits and a non-ASCII hyphen.
        "claude-opus-5-\uff12\uff10\uff12\uff160101",
        "claude-opus-5\u2011latest",
        "claude-opus-5-latest" + "x" * 5000,
        "claude-opus-5-" + "20260101" * 500,
    ],
)
def test_other_model_strings_are_unrecognized(model):
    assert stored_model(model) == "unrecognized"


def test_failed_run_text_is_only_fingerprinted(tmp_path):
    from dontpanic_orchestrate import audit_writer

    run = result("claude", stderr="the provider wrote this sentence")
    record = audit_writer.failure_record(run)
    assert record.startswith("class=") and "exit=1" in record and "sha256=" in record
    assert "provider wrote" not in record
    markers = executor_fallback.audit_markers(
        FallbackExecutor(
            FakeExecutor("gemini", result("gemini", stderr="503 provider sentence")),
            FakeExecutor("codex"),
            **_AUDITOR,
        )
        .dispatch(task(tmp_path))
        .fallback
    )
    assert "provider sentence" not in "\n".join(markers)


def test_failed_goal_audit_output_is_not_passed_on():
    run = result("claude", stderr="x")
    run.raw_response = "provider failure prose"
    shown = result_builder.persistable_response(run)
    assert "prose" not in shown and "sha256=" in shown and "len=" in shown


def test_goal_audit_transcript_loses_paths_of_other_users(tmp_path, monkeypatch):
    other = "/".join(("", "home", "synthetic-person", "notes.txt"))
    for name, value in (
        ("_resolve_auditor_or_translate_same_vendor", "claude"),
        ("_load_objective_contract", None),
        ("_load_features", []),
        ("_build_evidence_manifest", None),
        ("_build_audit_prompt", "prompt"),
    ):
        monkeypatch.setattr(completion_dispatch, name, lambda *_a, _v=value, **_k: _v)

    completion_dispatch.dispatch_completion_audit(
        tmp_path, findings=[], dispatch=lambda *_a: f"see {other}"
    )

    written = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert written
    assert not any("synthetic-person" in path.read_text() for path in written)


def test_success_reply_is_scrubbed_before_it_is_cut(tmp_path):
    from types import SimpleNamespace

    from dontpanic_orchestrate import audit_writer

    path = "/".join(("", "Users", "synthetic-person", "secret.txt"))
    run = result("claude", success=True)
    run.agent_role = "auditor"
    run.summary = "x" * 1480 + f" {path} FINDING (low, style): see {path} for details"
    audit = audit_writer.build_audit(
        SimpleNamespace(plan_id="p", plan_dir=tmp_path), run, "F001", []
    )
    stored = audit_writer._persistable(audit)
    persisted = json.dumps(stored)
    assert "synthetic" not in persisted and "FINDING" not in persisted
    assert stored["findings"][0]["issue"].startswith("text withheld: len=")
    assert audit["_reply"].count(path) == 2  # the in-memory reply is untouched


# ── 3: worktree guard immediately before each launch ──────────────────


def _writes(tree):
    (tree / "late.txt").write_text("x")


def test_change_during_backoff_blocks_the_retry_and_the_backup(tmp_path, monkeypatch):
    run_task = task(tmp_path)
    monkeypatch.setattr(executor_fallback, "_sleep", lambda _d: _writes(run_task.cwd))
    primary = FakeExecutor("gemini", result("gemini", stderr=_TRANSIENT))
    codex = FakeExecutor("codex")
    outcome = FallbackExecutor(primary, codex, **_AUDITOR).dispatch(run_task)
    assert (primary.calls, codex.calls) == (1, 0)
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_changed"


def test_change_before_a_backup_launch_is_compared_with_the_original(tmp_path):
    run_task = task(tmp_path)
    primary = FakeExecutor("gemini", result("gemini", stderr="503 overloaded"))
    codex = FakeExecutor("codex")
    chain = FallbackExecutor(
        primary,
        codex,
        **_AUDITOR,
        before_fallback=lambda _h: _writes(run_task.cwd),
    )
    outcome = chain.dispatch(run_task)
    assert (primary.calls, codex.calls) == (1, 0)
    assert outcome.fallback["fallback_refused_reason"] == "fallback_worktree_changed"


def test_unknown_tree_refuses_the_primary_launch(tmp_path, monkeypatch):
    monkeypatch.setattr(subprocess_runner, "_snapshot_worktree", lambda _cwd: None)
    primary = FakeExecutor("gemini")
    outcome = FallbackExecutor(primary, FakeExecutor("codex")).dispatch(task(tmp_path))
    assert primary.calls == 0 and outcome.success is False
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_unknown"
    assert producers.unattributed_mutation(outcome)


# ── 4: backup identity ────────────────────────────────────────────────


def _backup_outcome(tmp_path, backup):
    chain = FallbackExecutor(
        FakeExecutor("codex", result("codex", stderr=_CAP)),
        Hop(backup.agent_name, executor=backup),
        **_AUDITOR,
    )
    return chain.dispatch(task(tmp_path))


@pytest.mark.parametrize("agent", ["claude", "gemini"])
@pytest.mark.parametrize("success", [True, False])
def test_backup_without_identity_evidence_is_refused(tmp_path, sleeps, agent, success):
    run = result(agent, success=success, stderr=_TRANSIENT, model_version=None)
    backup = FakeExecutor(agent, run)
    outcome = _backup_outcome(tmp_path, backup)
    assert outcome.success is False and backup.calls == 1 and sleeps == []
    assert outcome.fallback["hops"][0]["reason"] == "reported_identity_missing"


@pytest.mark.parametrize(
    ("agent", "streams"),
    [
        (
            "claude",
            {"stderr": _TRANSIENT, "stdout": json.dumps({"modelUsage": {"gpt-5": {}}})},
        ),
        (
            "claude",
            {
                "stdout": json.dumps(
                    {"result": "ok", "modelUsage": {"claude-sonnet-5": {}, "gpt-5": {}}}
                ),
                "exit_code": 0,
            },
        ),
        (
            "gemini",
            {
                "stdout": json.dumps(
                    {"response": "ok", "stats": {"models": {"gemini-4-neon": {}, "gpt-5": {}}}}
                ),
                "exit_code": 0,
            },
        ),
        ("gemini", {"stderr": "503 overloaded"}),
    ],
    ids=["claude_failed_429", "claude_two_families", "gemini_two_families", "gemini_early"],
)
def test_every_reported_model_is_read_before_the_status(
    tmp_path, monkeypatch, sleeps, agent, streams
):
    backup, calls = _adapter(monkeypatch, agent, **streams)
    primary = FakeExecutor("codex", result("codex", stderr=_CAP))
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(_task(tmp_path, agent))
    assert (len(calls), sleeps) == (1, [])
    assert outcome.success is False
    assert outcome.fallback["fallback_refused_reason"] == "fallback_identity_conflict"


def test_every_reported_family_lands_in_the_ledger():
    run = result("claude", success=True)
    run.reported_models = ("claude-sonnet-5", "gpt-5")
    rows = producers.build_records(
        run, harness="claude", requested_model=None, plan_id="p", feature_id="F001"
    )
    assert {row.family for row in rows} == {"anthropic", "openai"}


# ── R9-1: sibling diagnostics; only fully readable ones may retry ─────

_SIBLING_CAP = {"error": {"code": 429}, "message": "project exceeded its spending cap"}


@pytest.mark.parametrize(
    ("agent", "body"),
    [
        ("claude", _SIBLING_CAP),
        ("gemini", _SIBLING_CAP),
        ("codex", {"type": "error", **_SIBLING_CAP}),
        ("claude", {"error": {"code": 429}, "detail": {"note": _CAP}}),
        (
            "codex",
            {"type": "item.completed", "item": {"type": "error", "code": 429, "detail": _CAP}},
        ),
    ],
    ids=["claude", "gemini", "codex", "nested_sibling", "codex_error_item"],
)
def test_sibling_cap_message_beats_transient_stderr(tmp_path, monkeypatch, sleeps, agent, body):
    adapter, calls = _adapter(monkeypatch, agent, stderr=_TRANSIENT, stdout=json.dumps(body))
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    _assert_spend_cap_no_retry(outcome, calls, sleeps)


def test_opaque_result_is_never_retried(tmp_path, sleeps):
    run = result("claude", stderr=_TRANSIENT)
    run.opaque = True
    primary = FakeExecutor("claude", run)
    outcome = _single(primary).dispatch(task(tmp_path))
    _assert_spend_cap_no_retry(outcome, primary.tasks, sleeps)


@pytest.mark.parametrize("stdout", [_TRUNCATED, "half a line", '{"surprise": 1}'])
def test_timeout_with_malformed_output_is_never_retried(tmp_path, sleeps, stdout):
    run = result("claude", stderr=_TRANSIENT, stdout=stdout)
    object.__setattr__(run.subprocess_result, "timed_out", True)
    primary = FakeExecutor("claude", run)
    outcome = _single(primary).dispatch(task(tmp_path))
    _assert_spend_cap_no_retry(outcome, primary.tasks, sleeps)


# ── R9-2: a Codex backup needs model evidence too ─────────────────────

_THREAD = "0199aaaa-bbbb-7ccc-8ddd-eeeeffff0000"


def _codex_backup(tmp_path, monkeypatch, session_model: str | None):
    home = tmp_path / "codex_home"
    if session_model:
        folder = home / "sessions" / "2026" / "01" / "01"
        folder.mkdir(parents=True)
        entry = {"type": "turn_context", "payload": {"model": session_model}}
        (folder / f"rollout-2026-01-01T00-00-00-{_THREAD}.jsonl").write_text(json.dumps(entry))
    events = [
        {"type": "thread.started", "thread_id": _THREAD},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "usage": {}},
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    backup, calls = _adapter(monkeypatch, "codex", stdout=stdout, exit_code=0)
    primary = FakeExecutor("gemini", result("gemini", stderr=_CAP))
    run_task = task(tmp_path, subprocess_env={"PATH": "", "CODEX_HOME": str(home)})
    return FallbackExecutor(primary, backup, **_AUDITOR).dispatch(run_task), calls


def test_codex_backup_with_no_identity_is_refused(tmp_path, monkeypatch, sleeps):
    outcome, calls = _codex_backup(tmp_path, monkeypatch, None)
    assert outcome.success is False and len(calls) == 1 and sleeps == []
    assert outcome.fallback["hops"][0]["reason"] == "reported_identity_missing"
    assert outcome.fallback["fallback_refused_reason"] == "fallback_identity_conflict"
    assert producers.unattributed_mutation(outcome)
    rows = producers.build_records(
        outcome, harness="codex", requested_model=None, plan_id="p", feature_id="F001"
    )
    assert {row.family for row in rows} == {None}


def test_codex_backup_identity_comes_from_the_session_record(tmp_path, monkeypatch, sleeps):
    outcome, calls = _codex_backup(tmp_path, monkeypatch, "gpt-5.2-codex")
    assert (outcome.success, outcome.model_version, len(calls)) == (True, "gpt-5.2-codex", 1)


def test_codex_session_record_of_another_family_is_refused(tmp_path, monkeypatch, sleeps):
    outcome, _ = _codex_backup(tmp_path, monkeypatch, "claude-sonnet-5")
    assert outcome.success is False
    assert outcome.fallback["fallback_refused_reason"] == "fallback_identity_conflict"


# ── R9-4: the original baseline holds at the spawn boundary ───────────


def _guarded_adapter(monkeypatch, agent: str, during_setup):
    """A real adapter and the real runner; ``during_setup`` runs between the
    pre-call guard and the launch. Returns the adapter and its launches."""
    launches: list[int] = []
    real_popen = subprocess_runner.subprocess.Popen

    def popen(argv, *args, **kwargs):
        if argv[0] == "git":
            return real_popen(argv, *args, **kwargs)
        launches.append(1)
        raise OSError("no launch in tests")

    monkeypatch.setattr(subprocess_runner.subprocess, "Popen", popen)
    if agent == "openrouter":
        monkeypatch.setattr(openrouter_api, "_post_chat", lambda *_a: launches.append(1) or {})
        adapter = openrouter_api.OpenRouterAPIExecutor()
        monkeypatch.setattr(adapter, "_build_prompt", lambda _t: during_setup() or "p")
    else:
        module, cls = _MODULES[agent]
        adapter = cls()
        if agent == "gemini":
            monkeypatch.setattr(gemini_cli.shutil, "which", lambda *_a, **_k: "gemini")
            ok = type("Ok", (), {"ok": True, "reason": ""})()
            monkeypatch.setattr(gemini_cli, "check_gemini_auth", lambda *_a: during_setup() or ok)
        else:
            monkeypatch.setattr(module, "check_forbidden_flags", lambda _argv: during_setup())
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    return adapter, launches


@pytest.mark.parametrize("agent", ["claude", "codex", "gemini", "ollama", "openrouter"])
def test_change_during_adapter_setup_launches_nothing(tmp_path, monkeypatch, agent):
    run_task = _task(tmp_path, agent)
    adapter, launches = _guarded_adapter(monkeypatch, agent, lambda: _writes(run_task.cwd))
    outcome = _single(adapter).dispatch(run_task)
    assert launches == [] and outcome.success is False
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_changed"


def test_change_during_gemini_backup_preflight_launches_nothing(tmp_path, monkeypatch):
    run_task = _task(tmp_path, "gemini")
    backup, launches = _guarded_adapter(monkeypatch, "gemini", lambda: _writes(run_task.cwd))
    primary = FakeExecutor("codex", result("codex", stderr=_CAP))
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(run_task)
    assert launches == [] and outcome.success is False
    assert outcome.fallback["fallback_refused_reason"] == "fallback_worktree_changed"


def test_tree_unreadable_at_the_spawn_boundary_launches_nothing(tmp_path, monkeypatch):
    def unreadable():
        monkeypatch.setattr(subprocess_runner, "_snapshot_worktree", lambda _cwd: None)

    adapter, launches = _guarded_adapter(monkeypatch, "gemini", unreadable)
    outcome = _single(adapter).dispatch(_task(tmp_path, "gemini"))
    assert launches == []
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_unknown"


def test_unchanged_tree_reaches_the_launch(tmp_path, monkeypatch):
    adapter, launches = _guarded_adapter(monkeypatch, "gemini", lambda: None)
    _single(adapter).dispatch(_task(tmp_path, "gemini"))
    assert launches == [1]


# ── R10-1: nested error fields of an error item ───────────────────────


@pytest.mark.parametrize(
    "item",
    [
        {"type": "error", "error": {"message": _CAP}},
        {"type": "error", "message": "429", "error": _CAP},
        {"type": "error", "errors": [{"detail": {"message": _CAP}}]},
        {"type": "error", "detail": {"error": {"message": _CAP}}},
        {"type": "mcp_tool_call", "status": "failed", "error": {"message": _CAP}},
    ],
    ids=["item_error", "error_beside_message", "errors_list", "detail", "failed_tool_item"],
)
def test_codex_item_error_cap_beats_transient_stderr(tmp_path, monkeypatch, sleeps, item):
    stdout = json.dumps({"type": "item.completed", "item": item})
    stderr = "429 requests per minute. Retry-After: 30"
    adapter, calls = _adapter(monkeypatch, "codex", stderr=stderr, stdout=stdout)
    outcome = _single(adapter).dispatch(_task(tmp_path, "codex"))
    _assert_spend_cap_no_retry(outcome, calls, sleeps)


# ── R10-2: a change no producer made stays unattributed ───────────────


def _recorded(tmp_path, run_task, outcome) -> list[dict]:
    """Record the result as the supervisor does; return the ledger rows."""
    supervisor._record_producer(
        SimpleNamespace(plan_id=tmp_path.name, plan_dir=tmp_path),
        outcome,
        harness=outcome.agent,
        requested_model=None,
        feature_id=run_task.feature_id,
        families=None,
    )
    ledger = producers.ledger_path(tmp_path, run_task.feature_id)
    return [json.loads(line) for line in ledger.read_text().splitlines()]


def _assert_goal_audit_refused(tmp_path, rows):
    unattributed = [row for row in rows if row["harness"] == producers.UNATTRIBUTED]
    assert unattributed and all(row["landed"] for row in unattributed)
    # No attempt is credited with the change.
    assert not any(row["landed"] for row in rows if row not in unattributed)
    dispatched: list[tuple] = []
    with pytest.raises(completion_dispatch.SameVendorRefused, match="incomplete"):
        completion_dispatch.dispatch_completion_audit(
            tmp_path, findings=[], dispatch=lambda *a: dispatched.append(a) or "[]"
        )
    assert dispatched == []


@pytest.mark.parametrize("changed", [True, None], ids=["changed", "unknown"])
def test_change_before_the_first_launch_blocks_the_goal_audit(tmp_path, monkeypatch, changed):
    run_task = task(tmp_path)
    primary = FakeExecutor("gemini")

    def after_baseline(*_a):  # runs after the baseline, before the launch guard
        if changed:
            _writes(run_task.cwd)
        else:
            monkeypatch.setattr(subprocess_runner, "_snapshot_worktree", lambda _cwd: None)

    chain = _single(primary)
    monkeypatch.setattr(chain, "_swap_deprioritized", after_baseline)
    outcome = chain.dispatch(run_task)

    assert primary.calls == 0
    assert outcome.tree_state == ("changed" if changed else "unknown")
    _assert_goal_audit_refused(tmp_path, _recorded(tmp_path, run_task, outcome))


@pytest.mark.parametrize("backup_retries", [False, True], ids=["primary", "backup"])
@pytest.mark.parametrize("paused", [False, True], ids=["retrying", "paused"])
def test_change_during_backoff_is_unattributed(tmp_path, monkeypatch, backup_retries, paused):
    run_task = task(tmp_path)
    slept: list[float] = []

    def sleep(delay):
        slept.append(delay)
        _writes(run_task.cwd)

    monkeypatch.setattr(executor_fallback, "_sleep", sleep)
    monkeypatch.setattr(
        executor_fallback.usage_routing,
        "blocked_level",
        lambda *_a: "paused" if paused and slept else None,
    )
    name = "codex" if backup_retries else "gemini"
    flaky = FakeExecutor(name, result(name, stderr=_TRANSIENT))
    if backup_retries:
        primary = FakeExecutor("gemini", result("gemini", stderr=_CAP))
        chain = FallbackExecutor(primary, flaky, **_AUDITOR)
    else:
        chain = _single(flaky)
    outcome = chain.dispatch(run_task)

    assert (flaky.calls, len(slept)) == (1, 1)
    expected = "fallback" if backup_retries else "primary"
    assert outcome.fallback["fallback_refused_reason"] == f"{expected}_worktree_changed"
    assert outcome.tree_state == "unchanged"  # the attempt itself wrote nothing
    _assert_goal_audit_refused(tmp_path, _recorded(tmp_path, run_task, outcome))


# ── R10-3: decode first, then scrub; never persist the original ───────

_FAKE_PASSWORD = 'FAKE-pass"wörd-NOT-REAL'  # noqa: S105 -- synthetic fixture
_NESTED = json.dumps({"password": _FAKE_PASSWORD})


def _graded(comment: str, **dumps) -> str:
    disposition = {
        "finding_id": "auditor-overlay-001",
        "agree": True,
        "severity_disposition": "agree",
        "comment": comment,
    }
    return json.dumps([disposition], **dumps)


_REPLIES = {
    "bare_ascii_escapes": _graded(f"saw {_FAKE_PASSWORD}"),
    "bare_raw_unicode": _graded(f"saw {_FAKE_PASSWORD}", ensure_ascii=False),
    "secret_named_key": _NESTED,
    "fenced": f"```json\n{_graded(_FAKE_PASSWORD)}\n```",
    "codex_stream": "\n".join(
        json.dumps(event)
        for event in (
            {"type": "thread.started"},
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": _graded(_FAKE_PASSWORD)},
            },
        )
    ),
    "nested_in_comment": _graded(f"config was {_NESTED}"),
    "assignment_in_comment": _graded(f"password={_FAKE_PASSWORD}"),
    "plain_prose": f"the value is {_FAKE_PASSWORD}",
    "prose_with_json": f"result: {_NESTED} done",
    "truncated_json": _NESTED[:-1],
}
# Nothing but the known environment value marks these as secret.
_NEEDS_ENV = {"bare_ascii_escapes", "bare_raw_unicode", "fenced", "codex_stream", "plain_prose"}
_CASES = [
    (case, known)
    for case in sorted(_REPLIES)
    for known in (True, False)
    if known or case not in _NEEDS_ENV
]


def _leaks(text: str) -> bool:
    """The password or its tail, raw or escaped at any depth."""
    for _ in range(4):
        if _FAKE_PASSWORD in text or "NOT-REAL" in text:
            return True
        text = text.replace("\\\\", "\\").replace('\\"', '"').replace("\\u00f6", "ö")
    return False


@pytest.mark.parametrize(("case", "known"), _CASES)
def test_goal_audit_persists_no_escaped_credential(tmp_path, monkeypatch, case, known):
    if known:
        monkeypatch.setenv("FAKE_SERVICE_PASSWORD", _FAKE_PASSWORD)
    for name, value in (
        ("_resolve_auditor_or_translate_same_vendor", "claude"),
        ("_load_objective_contract", None),
        ("_load_features", []),
        ("_build_evidence_manifest", None),
        ("_build_audit_prompt", "prompt"),
    ):
        monkeypatch.setattr(completion_dispatch, name, lambda *_a, _v=value, **_k: _v)
    # Through result_builder, as a real executor reply arrives.
    run = result_builder.build_result(
        task(tmp_path),
        agent="claude",
        started=dt.datetime.now(dt.timezone.utc),
        success=True,
        raw=_REPLIES[case],
    )
    reply = result_builder.persistable_response(run)

    transcript = completion_dispatch.dispatch_completion_audit(
        tmp_path, findings=[], dispatch=lambda *_a: reply
    )

    written = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert len(written) >= 2
    for path in written:
        assert not _leaks(path.read_text()), path.name
    assert not _leaks(transcript.model_dump_json())
    if case in ("bare_ascii_escapes", "fenced", "codex_stream"):
        assert transcript.status == "agree"


# ── R11-1: every backup that may have written needs verified identity ──

_AUTH = "401 Unauthorized: invalid API key"


@pytest.mark.parametrize("changed", [True, None], ids=["changed", "unknown"])
@pytest.mark.parametrize("stderr", ["503 overloaded", _AUTH], ids=["error", "auth"])
def test_failed_codex_backup_with_no_model_is_unattributed(tmp_path, sleeps, changed, stderr):
    run_task = task(tmp_path)
    run = result("codex", stderr=stderr, changed=changed, model_version=None)
    backup = FakeExecutor("codex", run)
    primary = FakeExecutor("gemini", result("gemini", stderr=_CAP))
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(run_task)

    assert outcome.success is False and backup.calls == 1
    assert outcome.fallback["unattributed_mutation"] is True
    rows = _recorded(tmp_path, run_task, outcome)
    assert not any(row["landed"] and row["family"] for row in rows)
    unattributed = [row for row in rows if row["harness"] == producers.UNATTRIBUTED]
    assert unattributed and all(row["landed"] for row in unattributed)
    with pytest.raises(completion_dispatch.SameVendorRefused, match="incomplete"):
        completion_dispatch.dispatch_completion_audit(
            tmp_path, findings=[], dispatch=lambda *_a: "[]"
        )


def test_contradicting_backup_gets_no_family_from_the_request(tmp_path, sleeps):
    run_task = task(tmp_path)
    run = result("codex", stderr="503", changed=True, model_version="claude-sonnet-5")
    primary = FakeExecutor("gemini", result("gemini", stderr=_CAP))
    chain = FallbackExecutor(primary, FakeExecutor("codex", run), **_AUDITOR)
    outcome = chain.dispatch(run_task)

    rows = _recorded(tmp_path, run_task, outcome)
    assert "openai" not in {row["family"] for row in rows}
    assert any(row["harness"] == producers.UNATTRIBUTED for row in rows)


# ── R11-2: sufficiency evidence holds no escaped credential ───────────


def _sufficiency_reply(text: str, **dumps) -> str:
    finding = {
        "severity": "high",
        "journey_id": "journey",
        "gap_class": "coverage_gap",
        "description": f"A sufficiently long description of the gap. {text}",
    }
    quarantined = {"severity": "high", "note": text}
    return json.dumps([finding, quarantined], **dumps)


_SUFFICIENCY_REPLIES = {
    "escaped_nested": _sufficiency_reply(f"config was {_NESTED}"),
    "assignment": _sufficiency_reply(f"password={_FAKE_PASSWORD}", ensure_ascii=False),
    "known_value": _sufficiency_reply(_FAKE_PASSWORD),
    "known_value_raw_unicode": _sufficiency_reply(_FAKE_PASSWORD, ensure_ascii=False),
}


# The parser accepts prose after the array and refuses prose before it.
@pytest.mark.parametrize("leading", [False, True], ids=["parsed", "refused"])
@pytest.mark.parametrize("case", sorted(_SUFFICIENCY_REPLIES))
def test_sufficiency_evidence_persists_no_escaped_credential(tmp_path, monkeypatch, case, leading):
    monkeypatch.setenv("FAKE_SERVICE_PASSWORD", _FAKE_PASSWORD)
    for name, value in (
        ("_load_objective_contract", None),
        ("_load_features", []),
        ("_resolve_goal_auditor_agent", "codex"),
        ("_build_sufficiency_prompt", "prompt"),
        ("compute_input_fingerprint", "fp"),
    ):
        monkeypatch.setattr(sufficiency_auditor, name, lambda *_a, _v=value, **_k: _v)

    reply = _SUFFICIENCY_REPLIES[case]
    prose = f"the config {_NESTED} was read"
    reply = f"{prose}\n{reply}" if leading else f"{reply}\n{prose}"
    expected = {sufficiency_auditor.SUFFICIENCY_RAW_RESPONSE_ARTIFACT}

    def run():
        return sufficiency_auditor.run_sufficiency_audit(tmp_path, dispatch=lambda *_a: reply)

    if leading:
        with pytest.raises(sufficiency_auditor.SufficiencyAuditError) as raised:
            run()
        assert not _leaks(str(raised.value))
    else:
        findings = run()
        # The returned findings are in-memory only; what reaches disk is checked below.
        assert len(findings) == 1
        expected.add(sufficiency_auditor.PRE_IMPL_FINDINGS_ARTIFACT)

    written = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert expected <= {path.name for path in written}
    for path in written:
        assert not _leaks(path.read_text()), path.name


# ── R11-3: attach refusals never echo supplied values ─────────────────


@pytest.mark.parametrize("field", ["source_fingerprint", "finding_id", "vendor", "kind"])
def test_external_attach_refusal_does_not_echo_input(tmp_path, monkeypatch, field):
    fakes = {
        "_validate_vendor": "someone",
        "_effective_implementer": "claude",
        "_check_producer_independence": True,
        "_findings_for_kind": [],
        "external_audit_fingerprint": "expected",
    }
    if field == "vendor":  # the real validator is under test
        del fakes["_validate_vendor"]
    for name, value in fakes.items():
        monkeypatch.setattr(external_goal_audit, name, lambda *_a, _v=value, **_k: _v)
    disposition = {
        "finding_id": _FAKE_PASSWORD if field == "finding_id" else "auditor-overlay-001",
        "agree": True,
        "severity_disposition": "agree",
        "comment": "c",
    }
    body = {
        "source_fingerprint": _FAKE_PASSWORD if field == "source_fingerprint" else "expected",
        "dispositions": [disposition],
    }

    with pytest.raises(external_goal_audit.ExternalGoalAuditError) as raised:
        external_goal_audit.attach_external_goal_audit(
            tmp_path,
            vendor=_FAKE_PASSWORD if field == "vendor" else "someone",
            kind=_FAKE_PASSWORD if field == "kind" else "goal",
            response_text=json.dumps(body),
        )

    assert not _leaks(str(raised.value))
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


# ── R14-10: a provider cannot claim the reserved finding id ───────────

_RESERVED_COMMENT = "synthetic-raw-comment-r14-10"


def _reserved_reply() -> str:
    return json.dumps(
        [
            {
                "finding_id": "dispatch_response_malformed",
                "agree": True,
                "severity_disposition": "agree",
                "comment": _RESERVED_COMMENT,
            }
        ]
    )


def test_reserved_finding_id_from_the_provider_keeps_no_comment(tmp_path, monkeypatch):
    for name, value in (
        ("_resolve_auditor_or_translate_same_vendor", "claude"),
        ("_load_objective_contract", None),
        ("_load_features", []),
        ("_build_evidence_manifest", None),
        ("_build_audit_prompt", "prompt"),
    ):
        monkeypatch.setattr(completion_dispatch, name, lambda *_a, _v=value, **_k: _v)

    transcript = completion_dispatch.dispatch_completion_audit(
        tmp_path, findings=[], dispatch=lambda *_a: _reserved_reply()
    )

    assert transcript.status == "dispatch_response_malformed"
    written = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert written
    for text in [transcript.model_dump_json(), *(p.read_text() for p in written)]:
        assert _RESERVED_COMMENT not in text


def test_structured_dispositions_trust_the_reserved_id_only_with_the_local_status():
    disp = completion_dispatch.FindingDisposition(
        finding_id="dispatch_response_malformed",
        agree=True,
        severity_disposition="agree",
        comment=_RESERVED_COMMENT,
    )
    (kept,) = completion_dispatch.structured_dispositions([disp], [], status="agree")
    assert _RESERVED_COMMENT not in kept.model_dump_json()
    assert kept.finding_id == "unrecognized"


# ── R14-12 / R14-13: the model allowlist and the refusal text ─────────

_CANARY_MODEL = "gpt-private-canary"


def test_name_shaped_model_is_unrecognized_in_ledger_and_envelope(tmp_path):
    from dontpanic_orchestrate import audit_writer

    assert stored_model(_CANARY_MODEL) == "unrecognized"
    run = result("codex", success=True, model_version=_CANARY_MODEL)
    rows = producers.build_records(
        run, harness="codex", requested_model=None, plan_id="p", feature_id="F001"
    )
    # The family is resolved in memory from the original; only the id is hidden.
    assert [(row.model, row.family) for row in rows] == [("unrecognized", "openai")]
    assert _CANARY_MODEL not in "".join(row.model_dump_json() for row in rows)

    scrubbed = audit_writer._scrub_models(
        {"model_version": _CANARY_MODEL, "producer": {"model": _CANARY_MODEL}}
    )
    assert _CANARY_MODEL not in json.dumps(scrubbed)


def test_unknown_model_never_reaches_the_independence_refusal(tmp_path, monkeypatch):
    marker = "synthetic-unknown-model-r14-13"
    prov = producers.Provenance("complete", frozenset({"anthropic"}))
    problem = producers.independence_problem(prov, "codex", marker)
    assert problem is not None and marker not in problem and "sha256=" in problem

    # Through the goal-audit dispatch that raises it, and so the CLI that prints it.
    from dontpanic_orchestrate import usage_routing, worker_profiles

    worker = SimpleNamespace(harness="codex", model="gpt-5.2-codex")
    monkeypatch.setattr(worker_profiles, "resolve_goal_audit_worker", lambda *_a: worker)
    monkeypatch.setattr(usage_routing, "require_goal_audit_allowed", lambda *_a: None)
    fake = FakeExecutor("codex", result("codex", success=True, model_version=marker))
    monkeypatch.setattr(completion_dispatch, "get_executor", lambda _name: fake)
    monkeypatch.setattr(producers, "load_provenance", lambda *_a, **_k: prov)
    with pytest.raises(completion_dispatch.SameVendorRefused) as raised:
        completion_dispatch._dispatch_via_executor("codex", "prompt", plan_dir=tmp_path)
    assert marker not in str(raised.value)


def test_external_attach_rejects_the_reserved_id_and_writes_nothing(tmp_path, monkeypatch):
    for name, value in (
        ("_validate_vendor", "someone"),
        ("_effective_implementer", "claude"),
        ("_check_producer_independence", True),
        ("_findings_for_kind", []),
        ("external_audit_fingerprint", "expected"),
    ):
        monkeypatch.setattr(external_goal_audit, name, lambda *_a, _v=value, **_k: _v)
    body = {"source_fingerprint": "expected", "dispositions": json.loads(_reserved_reply())}

    with pytest.raises(external_goal_audit.ExternalGoalAuditError) as raised:
        external_goal_audit.attach_external_goal_audit(
            tmp_path, vendor="someone", kind="goal", response_text=json.dumps(body)
        )

    assert _RESERVED_COMMENT not in str(raised.value)
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


# ── R14-7: every launched backup needs model evidence before any retry ─


@pytest.mark.parametrize("agent", ["codex", "claude", "gemini"])
def test_identity_less_failed_backup_is_never_retried(tmp_path, sleeps, agent):
    # Retry-eligible failure, tree unchanged, and no model reported.
    run = result(agent, stderr=_TRANSIENT, model_version=None)
    backup = FakeExecutor(agent, run)
    primary_agent = "gemini" if agent != "gemini" else "claude"
    primary = FakeExecutor(primary_agent, result(primary_agent, stderr=_CAP))
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(task(tmp_path))

    assert backup.calls == 1 and sleeps == []
    assert outcome.success is False
    assert outcome.fallback["hops"][0]["reason"] == "reported_identity_missing"
    assert outcome.fallback["fallback_refused_reason"] == "fallback_identity_conflict"


# ── R15-1: a repeated identity key hides no model ─────────────────────

_OK_ITEM = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}})
_TWO_MODELS = '"model": "gpt-5.2", "model": "claude-opus-5"'
# Raw text: json.dumps cannot write a repeated key.
_DUPLICATE_IDENTITIES = {
    "codex_model": ("codex", f'{{"type": "thread.started", {_TWO_MODELS}}}\n{_OK_ITEM}'),
    "codex_nested_object": (
        "codex",
        '{"type": "turn.started", "turn": {"model": "gpt-5.2"}, "turn": {"model": "claude-opus-5"}}'
        f"\n{_OK_ITEM}",
    ),
    "claude_model_usage": (
        "claude",
        '{"result": "ok", "modelUsage": {"claude-opus-5": {}}, "modelUsage": {"gpt-5.2": {}}}',
    ),
    "gemini_stats": (
        "gemini",
        '{"response": "ok", "stats": {"models": {"gemini-4-neon": {}}}, '
        '"stats": {"models": {"gpt-5.2": {}}}}',
    ),
}


@pytest.mark.parametrize("case", sorted(_DUPLICATE_IDENTITIES))
def test_duplicate_identity_keys_of_two_families_are_refused(tmp_path, monkeypatch, sleeps, case):
    agent, stdout = _DUPLICATE_IDENTITIES[case]
    backup, calls = _adapter(monkeypatch, agent, stdout=stdout, exit_code=0)
    primary_agent = "claude" if agent == "gemini" else "gemini"
    primary = FakeExecutor(primary_agent, result(primary_agent, stderr=_CAP))
    run_task = _task(tmp_path, agent)
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(run_task)

    assert (len(calls), sleeps, outcome.success) == (1, [], False)
    assert outcome.fallback["fallback_refused_reason"] == "fallback_identity_conflict"
    # Every family it named is a recorded contributor.
    own = resolve_family(agent, None)
    other = "anthropic" if agent == "codex" else "openai"
    families = {row["family"] for row in _recorded(tmp_path, run_task, outcome)}
    assert {own, other} <= families


def test_duplicate_models_in_the_codex_session_record_are_all_read(tmp_path):
    folder = tmp_path / "sessions" / "2026" / "01" / "01"
    folder.mkdir(parents=True)
    (folder / f"rollout-2026-01-01T00-00-00-{_THREAD}.jsonl").write_text(
        f'{{"type": "turn_context", "payload": {{{_TWO_MODELS}}}}}'
    )
    stream = json.dumps({"type": "thread.started", "thread_id": _THREAD}).encode()
    assert codex_cli.session_models(stream, {"CODEX_HOME": str(tmp_path)}) == (
        "gpt-5.2",
        "claude-opus-5",
    )


@pytest.mark.parametrize("error", [False, True], ids=["reply", "error_after_null"])
def test_openrouter_body_keeps_repeated_keys(tmp_path, monkeypatch, error):
    tail = f', "error": null, "error": {{"message": "{_CAP}"}}' if error else ""
    body = f'{{{_TWO_MODELS}, "choices": [{{"message": {{"content": "ok"}}}}]{tail}}}'
    monkeypatch.setattr(
        openrouter_api.urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(body.encode())
    )
    outcome = openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter"))
    assert set(outcome.identity_models) == {"gpt-5.2", "claude-opus-5"}
    assert outcome.success is not error


# ── R15-2: an unrecovered nested error fails an exit-zero Codex run ───


def _codex_run(tmp_path, monkeypatch, *events):
    stdout = "\n".join([_OK_ITEM, *(json.dumps(event) for event in events)])
    adapter, calls = _adapter(monkeypatch, "codex", stdout=stdout, exit_code=0)
    return _single(adapter).dispatch(_task(tmp_path, "codex")), calls


def test_nested_cap_after_a_reply_on_exit_zero_is_spend_cap(tmp_path, monkeypatch, sleeps):
    item = {"type": "item.completed", "item": {"type": "error", "message": _CAP}}
    outcome, calls = _codex_run(tmp_path, monkeypatch, item)
    _assert_spend_cap_no_retry(outcome, calls, sleeps)


@pytest.mark.parametrize(
    "events",
    [
        # The turn completed after the error, so the run recovered from it.
        (
            {"type": "item.completed", "item": {"type": "error", "message": "odd"}},
            {"type": "turn.completed", "usage": {}},
        ),
        # A failed tool call is part of the work, not the end of the run.
        ({"type": "item.completed", "item": {"type": "mcp_tool_call", "error": {"message": "x"}}},),
    ],
    ids=["recovered", "tool_item"],
)
def test_a_codex_item_that_did_not_end_the_run_keeps_its_success(tmp_path, monkeypatch, events):
    outcome, calls = _codex_run(tmp_path, monkeypatch, *events)
    assert outcome.success is True and len(calls) == 1


# ── R15-4: structured 503 and model rejection through the real adapters ─


@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ({"code": 503, "message": "overloaded"}, "capacity"),
        ({"code": 404, "message": "model x not found"}, "model_rejected"),
    ],
)
def test_structured_class_reroutes_without_closing_the_lane(
    tmp_path, monkeypatch, sleeps, agent, exit_code, error, reason
):
    body = {"error": error, **({"type": "turn.failed"} if agent == "codex" else {})}
    primary, calls = _adapter(monkeypatch, agent, stdout=json.dumps(body), exit_code=exit_code)
    backup = FakeExecutor("claude" if agent != "claude" else "codex")
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(_task(tmp_path, agent))
    assert (len(calls), sleeps, backup.calls, outcome.success) == (1, [], 1, True)
    assert outcome.fallback["primary_reason"] == reason
    assert outcome.fallback["lane_closed"] is False


@pytest.mark.parametrize("shape", ["http_error", "body"])
def test_openrouter_structured_503_is_capacity(tmp_path, monkeypatch, shape):
    body = {"error": {"code": 503, "message": "overloaded"}}

    def post(*_a):
        if shape == "body":
            return body
        raw = io.BytesIO(json.dumps(body).encode())
        raise urllib.error.HTTPError("u", 503, "Service Unavailable", None, raw)

    monkeypatch.setattr(openrouter_api, "_post_chat", post)
    outcome = openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter"))
    assert outcome.error.startswith("openrouter failed: class=capacity ")


# ── R15-3: a throttle with no Retry-After backs off, then reroutes ────

_THROTTLED = "429 rate limit: requests per minute limit reached"


@pytest.fixture
def jitter(monkeypatch) -> list[float]:
    """The jitter source, at its largest."""
    drawn: list[float] = []
    monkeypatch.setattr(executor_fallback, "_jitter", lambda: drawn.append(1.0) or 1.0)
    return drawn


def _throttled(name: str, *stderrs: str) -> FakeExecutor:
    return FakeExecutor(name, *(result(name, stderr=text) for text in stderrs or (_THROTTLED,)))


def test_throttle_gets_exactly_three_retries_then_another_family(tmp_path, sleeps, jitter):
    # Claude audits, so only codex (another family) may take over.
    primary, claude, codex = _throttled("gemini"), FakeExecutor("claude"), FakeExecutor("codex")
    outcome = FallbackExecutor(
        primary, claude, more=[Hop("codex", executor=codex)], auditor_agent="claude"
    ).dispatch(task(tmp_path))

    assert (primary.calls, claude.calls, codex.calls) == (4, 0, 1)
    assert sleeps == [1.875, 3.75, 7.5] and len(jitter) == 3
    assert (outcome.success, outcome.agent) == (True, "codex")
    record = outcome.fallback
    assert (record["primary_reason"], record["primary_attempts"]) == ("rate_limit", 4)
    assert (record["lane_closed"], record["operator_action_required"]) == (False, False)
    assert [(h["harness"], h["reason"]) for h in record["hops"]] == [
        ("claude", "same_vendor_as_auditor"),
        ("codex", None),
    ]


def test_throttle_never_reroutes_to_a_contributor(tmp_path, sleeps, jitter):
    run_task = task(tmp_path)
    work = result("claude", success=True)
    producers.append(
        tmp_path,
        producers.build_records(
            work, harness="claude", requested_model=None, plan_id=tmp_path.name, feature_id="F001"
        ),
    )
    primary, claude, codex = _throttled("gemini"), FakeExecutor("claude"), FakeExecutor("codex")
    outcome = FallbackExecutor(
        primary, claude, more=[Hop("codex", executor=codex)], **_AUDITOR
    ).dispatch(run_task)
    assert (claude.calls, codex.calls) == (0, 1)
    assert outcome.fallback["hops"][0]["reason"] == "contributor_family"


def test_throttle_with_no_eligible_family_fails_closed(tmp_path, sleeps, jitter):
    primary, codex = _throttled("gemini"), FakeExecutor("codex", available=False)
    outcome = FallbackExecutor(primary, codex, **_AUDITOR).dispatch(task(tmp_path))
    assert (primary.calls, codex.calls, outcome.success) == (4, 0, False)
    assert outcome.fallback["fallback_refused_reason"] == "chain_exhausted"
    assert outcome.fallback["primary_reason"] == "rate_limit"


def test_a_throttled_backup_backs_off_and_the_walk_goes_on(tmp_path, sleeps, jitter):
    primary = FakeExecutor("gemini", result("gemini", stderr=_CAP))
    claude, codex = _throttled("claude"), FakeExecutor("codex")
    outcome = FallbackExecutor(
        primary, claude, more=[Hop("codex", executor=codex)], **_AUDITOR
    ).dispatch(task(tmp_path))
    assert (primary.calls, claude.calls, codex.calls) == (1, 4, 1)
    assert len(sleeps) == 3 and outcome.agent == "codex"


def test_named_delay_keeps_its_single_retry_and_its_cap(tmp_path, sleeps, jitter):
    primary = _throttled("claude", f"{_THROTTLED}. Retry-After: 120")
    outcome = _single(primary).dispatch(task(tmp_path))
    assert (primary.calls, sleeps) == (2, [30.0])
    assert outcome.fallback["primary_reason"] == "rate_limit"


def test_a_delay_named_midway_neither_adds_to_nor_cuts_the_budget(tmp_path, sleeps, jitter):
    primary = _throttled("claude", _THROTTLED, f"{_THROTTLED}. Retry-After: 2", _THROTTLED)
    _single(primary).dispatch(task(tmp_path))
    assert (primary.calls, sleeps) == (4, [1.875, 2.0, 7.5])


@pytest.mark.parametrize(
    "stderr",
    [
        _CAP,
        f"{_THROTTLED}: {_CAP}",
        f"{_THROTTLED}. Check your billing",
        "429 rate limit: quota exhausted",
        "429 rate limit: credential revoked",
        _THROTTLED + ' {"detail": "cut',
    ],
    ids=["cap", "throttle_and_cap", "billing", "quota", "credential", "unreadable"],
)
def test_a_cap_or_ambiguous_throttle_is_never_retried(tmp_path, sleeps, jitter, stderr):
    primary = _throttled("claude", stderr)
    _assert_spend_cap_no_retry(_single(primary).dispatch(task(tmp_path)), primary.tasks, sleeps)


def test_a_cap_found_on_a_retry_stops_the_backoff(tmp_path, sleeps, jitter):
    primary = _throttled("claude", _THROTTLED, _CAP)
    outcome = _single(primary).dispatch(task(tmp_path))
    assert (primary.calls, len(sleeps)) == (2, 1)
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert outcome.fallback["lane_closed"] is True


@pytest.mark.parametrize(("configured", "calls"), [(0, 1), (2, 3), (5, 4)])
def test_config_lowers_the_backoff_budget_but_never_raises_it(
    tmp_path, sleeps, jitter, configured, calls
):
    policy = resolve_effective_policy(
        None, per_call={"default_limits": {"retry": {"rate_limit": configured}}}
    )
    primary = _throttled("claude")
    FallbackExecutor(primary, None, policy=policy, **_AUDITOR).dispatch(task(tmp_path))
    assert (primary.calls, len(sleeps)) == (calls, calls - 1)


# ── R16-1: Retry-After lifts no long-window, billing or access wording ─


@pytest.mark.parametrize(
    "wording",
    [
        "Requests per month limit reached",
        "Requests-per-month limit reached",
        "Monthly limit reached",
        "weekly limit reached",
        "per week limit reached",
        "yearly limit reached",
        "annual limit reached",
        "RPD limit reached",
        "resets in 3 days",
        "try again in 5 hours",
        "limit for this billing cycle",
        "quota exhausted",
        "credential revoked",
        "authentication required",
        "403 forbidden",
    ],
)
@pytest.mark.parametrize("retry_after", ["", "Retry-After: 5. "])
def test_mixed_transient_and_long_window_is_never_retried(
    tmp_path, sleeps, jitter, wording, retry_after
):
    primary = _throttled("claude", f"429 RPM exceeded. {retry_after}{wording}")
    _assert_spend_cap_no_retry(_single(primary).dispatch(task(tmp_path)), primary.tasks, sleeps)


@pytest.mark.parametrize("agent", ["claude", "gemini"])
def test_a_long_window_in_the_reply_beside_a_throttle_rules_out_a_retry(
    tmp_path, monkeypatch, sleeps, agent
):
    key = "result" if agent == "claude" else "response"
    body = {"error": {"message": _TRANSIENT}, key: "Requests per month limit reached"}
    adapter, calls = _adapter(monkeypatch, agent, stdout=json.dumps(body))
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


# ── R16-2: reply prose is no evidence of a transient failure ──────────

_BOOM = {"code": 500, "message": "boom"}
_PROSE = [
    "Implemented rate limiting",
    "Set 60 requests per minute and Retry-After: 1",
    "Handled 503 overloaded",
    "The model was not found",
]


@pytest.mark.parametrize("prose", _PROSE)
@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_reply_prose_never_classifies_an_ambiguous_error(
    tmp_path, monkeypatch, sleeps, agent, exit_code, prose
):
    if agent == "codex":
        body = {
            "type": "turn.failed",
            "error": _BOOM,
            "item": {"type": "agent_message", "text": prose},
            "response": prose,
        }
    else:
        body = {"error": _BOOM, "response": prose, "result": prose, "detail": prose}
    adapter, calls = _adapter(monkeypatch, agent, stdout=json.dumps(body), exit_code=exit_code)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize("prose", _PROSE)
def test_openrouter_reply_prose_never_classifies_an_ambiguous_error(tmp_path, monkeypatch, prose):
    choice = {"error": _BOOM, "finish_reason": "error", "message": {"content": prose}}
    body = {"error": _BOOM, "choices": [choice]}
    monkeypatch.setattr(openrouter_api, "_post_chat", lambda *_a: body)
    outcome = openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter"))
    assert outcome.error.startswith("openrouter failed: class=spend_cap ")


def test_openrouter_cap_beside_the_error_still_closes_the_lane(tmp_path, monkeypatch):
    body = {"error": {"code": 503, "message": "overloaded"}, "detail": _CAP}
    monkeypatch.setattr(openrouter_api, "_post_chat", lambda *_a: body)
    outcome = openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter"))
    assert outcome.error.startswith("openrouter failed: class=spend_cap ")


def test_prose_of_an_exit_one_run_without_an_error_is_not_capacity(tmp_path, monkeypatch, sleeps):
    stdout = json.dumps({"response": "Handled 503 overloaded"})
    adapter, _ = _adapter(monkeypatch, "gemini", stdout=stdout, stderr="crashed")
    outcome = _single(adapter).dispatch(_task(tmp_path, "gemini"))
    assert (outcome.fallback or {}).get("primary_reason") != "capacity"
    assert classify(outcome).code == "error" and sleeps == []


@pytest.mark.parametrize(
    ("agent", "body"),
    [
        ("claude", {"type": "result", "is_error": True, "result": _THROTTLED}),
        ("gemini", {"error": {"message": _THROTTLED}}),
        ("codex", {"type": "error", "message": _THROTTLED}),
    ],
)
def test_a_throttle_the_provider_states_is_still_retried(
    tmp_path, monkeypatch, sleeps, jitter, agent, body
):
    adapter, calls = _adapter(monkeypatch, agent, stdout=json.dumps(body))
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    assert (len(calls), len(sleeps)) == (4, 3)
    assert outcome.fallback["primary_reason"] == "rate_limit"


# ── R16-3: a repeated protocol field hides no terminal error ──────────

# Raw text: json.dumps cannot write a repeated key.
_CAP_FIRST = f'"error": {{"message": "{_CAP}"}}, "error": null'
_CAP_LAST = f'"error": null, "error": {{"message": "{_CAP}"}}'
_REPLY_ITEM = '{"type": "agent_message", "text": "ok"}'
_ERROR_ITEM = f'{{"type": "error", "message": "{_CAP}"}}'
_TURN_DONE = '{"type": "turn.completed", "usage": {}}'
_DUPLICATE_ERRORS = {
    "claude_first": ("claude", f'{{"type": "result", "result": "ok", {_CAP_FIRST}}}'),
    "claude_last": ("claude", f'{{"type": "result", "result": "ok", {_CAP_LAST}}}'),
    "claude_is_error": (
        "claude",
        f'{{"is_error": true, "is_error": false, "result": "{_CAP}"}}',
    ),
    "gemini_first": ("gemini", f'{{"response": "ok", {_CAP_FIRST}}}'),
    "gemini_last": ("gemini", f'{{"response": "ok", {_CAP_LAST}}}'),
    "codex_item_last": (
        "codex",
        f'{{"type": "item.completed", "item": {_REPLY_ITEM}, "item": {_ERROR_ITEM}}}',
    ),
    "codex_item_first_then_completed": (
        "codex",
        f'{{"type": "item.completed", "item": {_ERROR_ITEM}, "item": {_REPLY_ITEM}}}'
        f"\n{_OK_ITEM}\n{_TURN_DONE}",
    ),
    "codex_type": (
        "codex",
        f'{_OK_ITEM}\n{{"type": "turn.completed", "type": "turn.failed", "detail": "{_CAP}"}}',
    ),
}


@pytest.mark.parametrize("case", sorted(_DUPLICATE_ERRORS))
def test_a_repeated_field_never_hides_a_terminal_error(tmp_path, monkeypatch, sleeps, case):
    agent, stdout = _DUPLICATE_ERRORS[case]
    adapter, calls = _adapter(monkeypatch, agent, stdout=stdout, exit_code=0)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize(
    ("agent", "stdout"),
    [
        ("claude", '{"result": "signed off", "result": "needs changes"}'),
        ("gemini", '{"response": "signed off", "response": "needs changes"}'),
        (
            "codex",
            f"{_OK_ITEM}\n"
            '{"type": "item.completed", "item": '
            '{"type": "agent_message", "text": "signed off", "text": "needs changes"}}',
        ),
    ],
)
def test_conflicting_replies_are_no_reply(tmp_path, monkeypatch, agent, stdout):
    adapter, _ = _adapter(monkeypatch, agent, stdout=stdout, exit_code=0)
    outcome = adapter.dispatch(_task(tmp_path, agent))
    assert (outcome.success, outcome.summary) == (False, "")


# ── R16-4: malformed usage numbers ────────────────────────────────────

_CANARY = "SYNTHETIC-CANARY-usage-text"
_BAD_COUNTS = [_CANARY, "12", True, -1, 10**30, 1.5, float("nan"), float("inf"), [_CANARY], None]


def _usage_body(agent, count):
    if agent == "claude":
        usage = {"input_tokens": count, "cache_read_input_tokens": 3, "output_tokens": count}
        numbers = {"total_cost_usd": _CANARY, "duration_ms": _CANARY}
        return json.dumps({"result": "ok", "usage": usage, **numbers})
    if agent == "gemini":
        tokens = {"prompt": count, "candidates": count}
        extra = {"tokens": {"prompt": 3}}
        models = {"gemini-4-neon": {"tokens": tokens}, "other": extra}
        return json.dumps({"response": "ok", "stats": {"models": models}})
    usage = {"input_tokens": count, "cached_input_tokens": 3, "output_tokens": count}
    return f"{_OK_ITEM}\n" + json.dumps({"type": "turn.completed", "usage": usage})


@pytest.mark.parametrize("count", _BAD_COUNTS, ids=lambda value: str(value)[:12])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_a_malformed_token_count_is_zero(tmp_path, monkeypatch, agent, count):
    stdout = _usage_body(agent, count)
    adapter, _ = _adapter(monkeypatch, agent, stdout=stdout, exit_code=0)
    outcome = adapter.dispatch(_task(tmp_path, agent))
    assert outcome.success is True
    quota = outcome.quota_consumed
    assert (quota["tokens_in"], quota["tokens_out"]) == (3, 0)
    assert _CANARY not in repr(quota)


@pytest.mark.parametrize("usage", [_CANARY, [_CANARY], {"prompt_tokens": _CANARY}])
def test_openrouter_malformed_usage_is_zero(tmp_path, monkeypatch, usage):
    body = {"choices": [{"message": {"content": "ok"}}], "usage": usage}
    monkeypatch.setattr(openrouter_api, "_post_chat", lambda *_a: body)
    outcome = openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter"))
    assert outcome.success is True
    assert outcome.quota_consumed == {"tokens_in": 0, "tokens_out": 0}


# ── R17-1: access denial and monetary limits rule a retry out ─────────


@pytest.mark.parametrize(
    "wording",
    [
        "Account access denied",
        "Permission denied",
        "Your organization does not have access",
        "You no longer have access",
        "You are not allowed to use this model",
        "Forbidden",
        "Bad credentials",
        "credential rejected",
        "Account suspended",
        "Your account has been disabled",
        "Token expired",
        "Please sign in again",
        "$100 hard limit reached",
        "$ 100 limit reached",
        "100 USD limit reached",
        "100€ limit reached",
        "Hard limit reached",
        "hard_limit_reached",
        "Cost limit reached",
        "Account limit reached",
        "Organization limit reached",
        "Budget exceeded",
        "Not enough funds",
        "Your balance is too low",
        "Payment past due",
    ],
)
@pytest.mark.parametrize("retry_after", ["", "Retry-After: 5. "])
def test_access_or_money_wording_is_never_retried(tmp_path, sleeps, jitter, wording, retry_after):
    primary = _throttled("claude", f"429 RPM exceeded. {retry_after}{wording}")
    _assert_spend_cap_no_retry(_single(primary).dispatch(task(tmp_path)), primary.tasks, sleeps)


@pytest.mark.parametrize("retry_after", ["", "Retry-After: 5. "])
def test_insufficient_funds_beside_a_throttle_are_depleted_credits(
    tmp_path, sleeps, jitter, retry_after
):
    primary = _throttled("claude", f"429 RPM exceeded. {retry_after}Insufficient funds")
    outcome = _single(primary).dispatch(task(tmp_path))
    assert (primary.calls, sleeps) == (1, [])
    assert outcome.fallback["primary_reason"] == "credits_depleted"


def test_the_usual_fields_of_a_claude_result_do_not_rule_out_a_retry(
    tmp_path, monkeypatch, sleeps, jitter
):
    body = {
        "type": "result",
        "subtype": "success",
        "is_error": True,
        "api_error_status": 429,
        "result": _THROTTLED,
        "total_cost_usd": 0,
        "usage": {"input_tokens": 0, "service_tier": "standard"},
        "modelUsage": {"claude-opus-5": {"costUSD": 0}},
        "permission_denials": [],
    }
    adapter, calls = _adapter(monkeypatch, "claude", stdout=json.dumps(body))
    outcome = _single(adapter).dispatch(_task(tmp_path, "claude"))
    assert (len(calls), outcome.fallback["primary_reason"]) == (4, "rate_limit")


# ── R17-2: only fixed diagnostic fields are evidence ──────────────────

_REPLY_KEYS = ["response", "content", "text", "output", "result", "reply", "tool_output", "stdout"]


def _error_bodies(key, prose):
    """Every place inside an error where a reply may be nested."""
    inner = {**_BOOM, key: prose}
    return {
        "in_error": {"error": inner},
        "deeper": {"error": {**_BOOM, "details": [{key: prose, "message": prose}]}},
        "in_errors": {"errors": [inner]},
        "under_message": {"error": {"code": 500, "message": {key: prose}}},
        "json_in_message": {"error": {"code": 500, "message": json.dumps({"error": inner})}},
        "prefixed_json": {"error": {"code": 500, "message": f"failed: {json.dumps(inner)}"}},
    }


@pytest.mark.parametrize("where", sorted(_error_bodies("", "")))
@pytest.mark.parametrize("key", _REPLY_KEYS)
@pytest.mark.parametrize("prose", _PROSE)
def test_prose_nested_in_an_error_is_no_evidence(where, key, prose):
    body = _error_bodies(key, prose)[where]
    for harness, stream in [("claude", "stdout"), ("gemini", "stdout"), ("claude", "stderr")]:
        run = result(harness, **{stream: json.dumps(body)})
        run.error = "exit=1"  # the fake copies stderr's tail, cut, into ``error``
        assert classify(run).code == "spend_cap" or (
            # Without any limit wording, stderr is an unclassified crash: no retry either.
            stream == "stderr" and classify(run).code == "error"
        )
    event = {"type": "turn.failed", **body}
    assert classify(result("codex", stdout=json.dumps(event))).code == "spend_cap"


@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_prose_nested_in_an_error_gets_one_dispatch(
    tmp_path, monkeypatch, sleeps, agent, exit_code
):
    body = {"error": {**_BOOM, "response": "Implemented rate limiting"}}
    if agent == "codex":
        body["type"] = "turn.failed"
    adapter, calls = _adapter(monkeypatch, agent, stdout=json.dumps(body), exit_code=exit_code)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize("message", [_THROTTLED, _TRANSIENT, "503 overloaded"])
@pytest.mark.parametrize("kind", ["mcp_tool_call", "command_execution"])
@pytest.mark.parametrize("own_event", [False, True], ids=["own_event", "in_turn_failed"])
def test_a_codex_tool_error_is_no_evidence(tmp_path, monkeypatch, sleeps, message, kind, own_event):
    item = {"type": kind, "error": {"message": message}, "message": message}
    if own_event:
        events = [{"type": "turn.failed", "error": _BOOM, "item": item}]
    else:
        events = [
            {"type": "item.completed", "item": item},
            {"type": "turn.failed", "error": _BOOM},
        ]
    stdout = "\n".join(json.dumps(event) for event in events)
    adapter, calls = _adapter(monkeypatch, "codex", stdout=stdout, stderr="exited")
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, "codex")), calls, sleeps)


def test_a_recovered_throttle_is_no_evidence_about_a_later_failure(tmp_path, monkeypatch, sleeps):
    events = [
        {"type": "error", "message": _THROTTLED},
        {"type": "turn.completed", "usage": {}},
        {"type": "turn.failed", "error": _BOOM},
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    adapter, calls = _adapter(monkeypatch, "codex", stdout=stdout)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, "codex")), calls, sleeps)


@pytest.mark.parametrize(
    "error",
    [
        {"code": 429, "message": "slow down", "type": "rate_limit_error"},
        {"status": "RATE_LIMITED", "reason": "rateLimitExceeded"},
        {"code": 500, "error": {"code": "rate_limit_exceeded"}},
        {"message": json.dumps({"error": {"message": _THROTTLED}})},
    ],
    ids=["type", "reason", "nested_code", "json_message"],
)
def test_the_fixed_fields_still_state_a_throttle(error):
    assert classify(result("gemini", stdout=json.dumps({"error": error}))).code == "rate_limit"


# ── R17-3: an item that is both an error and a reply is fatal ─────────


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize(
    "item",
    [
        f'"type": "error", "type": "agent_message", "message": "{_CAP}", "text": "ok"',
        f'"type": "agent_message", "type": "error", "message": "{_CAP}", "text": "ok"',
        f'"type": "error", "type": "error", "message": "{_CAP}"',
        f'"type": "agent_message", "text": "ok", "error": {{"message": "{_CAP}"}}',
        f'"type": "agent_message", "text": "ok", "is_error": true, "message": "{_CAP}"',
        '"type": "mcp_tool_call", "type": "agent_message", "text": "ok", '
        f'"error": {{"message": "{_CAP}"}}',
    ],
    ids=["error_first", "error_last", "repeated", "reply_error", "reply_is_error", "tool_or_reply"],
)
def test_an_ambiguous_codex_error_item_is_fatal(tmp_path, monkeypatch, sleeps, item, completed):
    lines = [_OK_ITEM, f'{{"type": "item.completed", "item": {{{item}}}}}']
    lines += [_OK_ITEM, _TURN_DONE] if completed else []
    adapter, calls = _adapter(monkeypatch, "codex", stdout="\n".join(lines), exit_code=0)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, "codex")), calls, sleeps)


def test_a_reply_of_ambiguous_type_is_no_reply(tmp_path, monkeypatch):
    item = '{"type": "reasoning", "type": "agent_message", "text": "ok"}'
    stdout = f'{_OK_ITEM}\n{{"type": "item.completed", "item": {item}}}\n{_TURN_DONE}'
    adapter, _ = _adapter(monkeypatch, "codex", stdout=stdout, exit_code=0)
    outcome = adapter.dispatch(_task(tmp_path, "codex"))
    assert (outcome.success, outcome.summary) == (False, "")


def test_a_repeated_key_in_a_failure_is_never_transient(tmp_path, monkeypatch, sleeps):
    stdout = f'{{"error": {{"message": "{_THROTTLED}", "message": "boom"}}}}'
    adapter, calls = _adapter(monkeypatch, "gemini", stdout=stdout)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, "gemini")), calls, sleeps)


# ── R17-4: conflicting OpenRouter replies ─────────────────────────────

_YES, _NO = '"content": "signed off"', '"content": "needs changes"'


@pytest.mark.parametrize(
    "choices",
    [
        f'"choices": [{{"message": {{{_YES}, {_NO}}}}}]',
        f'"choices": [{{"message": {{{_NO}, {_YES}}}}}]',
        f'"choices": [{{"message": {{{_YES}}}, "message": {{{_NO}}}}}]',
        f'"choices": [{{"message": {{{_YES}}}}}], "choices": [{{"message": {{{_NO}}}}}]',
        f'"choices": [{{"message": {{{_YES}}}}}, {{"message": {{{_NO}}}}}]',
        f'"choices": [{{"message": {{{_YES}, "content": null}}}}]',
    ],
    ids=["content", "content_reversed", "message", "choices", "two_choices", "null"],
)
def test_conflicting_openrouter_replies_are_a_failure(tmp_path, monkeypatch, sleeps, choices):
    posts: list[int] = []

    def urlopen(*_a, **_k):
        posts.append(1)
        return io.BytesIO(f"{{{choices}}}".encode())

    monkeypatch.setattr(openrouter_api.urllib.request, "urlopen", urlopen)
    adapter = openrouter_api.OpenRouterAPIExecutor()
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    outcome = _single(adapter).dispatch(_task(tmp_path, "openrouter"))
    _assert_spend_cap_no_retry(outcome, posts, sleeps)
    assert (outcome.summary, outcome.raw_response) == ("", "")


def test_identical_repeated_openrouter_content_is_one_reply(tmp_path, monkeypatch):
    body = f'{{"choices": [{{"message": {{{_YES}, {_YES}}}}}]}}'
    monkeypatch.setattr(
        openrouter_api.urllib.request, "urlopen", lambda *_a, **_k: io.BytesIO(body.encode())
    )
    outcome = openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter"))
    assert (outcome.success, outcome.summary) == (True, "signed off")


# ── R17-5: reply prose sets neither the retry budget nor the delay ────

_DELAY_PROSE = "Implemented Retry-After: 0"
_DELAY_BODIES = {
    "claude_result": ("claude", {"error": {"message": _THROTTLED}, "result": _DELAY_PROSE}),
    "gemini_response": ("gemini", {"error": {"message": _THROTTLED}, "response": _DELAY_PROSE}),
    "gemini_nested": ("gemini", {"error": {"message": _THROTTLED, "response": _DELAY_PROSE}}),
    "codex_event": (
        "codex",
        {"type": "turn.failed", "error": {"message": _THROTTLED}, "response": _DELAY_PROSE},
    ),
    "codex_reply": (
        "codex",
        {"type": "item.completed", "item": {"type": "agent_message", "text": _DELAY_PROSE}},
        {"type": "turn.failed", "error": {"message": _THROTTLED}},
    ),
    "codex_tool": (
        "codex",
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "error": {"message": _DELAY_PROSE}},
        },
        {"type": "turn.failed", "error": {"message": _THROTTLED}},
    ),
}


@pytest.mark.parametrize("case", sorted(_DELAY_BODIES))
def test_reply_prose_never_sets_the_retry_delay(tmp_path, monkeypatch, sleeps, jitter, case):
    agent, *bodies = _DELAY_BODIES[case]
    stdout = "\n".join(json.dumps(body) for body in bodies)
    primary, calls = _adapter(monkeypatch, agent, stdout=stdout)
    backup = FakeExecutor("claude" if agent != "claude" else "codex")
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(_task(tmp_path, agent))
    assert (len(calls), sleeps) == (4, [1.875, 3.75, 7.5])
    assert (backup.calls, outcome.success, outcome.agent) == (1, True, backup.agent_name)
    assert outcome.fallback["primary_reason"] == "rate_limit"


@pytest.mark.parametrize(
    "error",
    [
        {"message": f"{_THROTTLED}. Retry-After: 7"},
        {"message": _THROTTLED, "retry_after": 7},
        {"message": _THROTTLED, "retryAfter": "7"},
        {"message": _THROTTLED, "headers": {"Retry-After": "7"}},
    ],
    ids=["message", "field", "camel_case", "header"],
)
def test_a_delay_the_error_states_is_used(tmp_path, monkeypatch, sleeps, jitter, error):
    body = {"error": error, "response": _DELAY_PROSE}
    primary, calls = _adapter(monkeypatch, "gemini", stdout=json.dumps(body))
    _single(primary).dispatch(_task(tmp_path, "gemini"))
    assert (len(calls), sleeps) == (2, [7.0])


# ── #115: JSON inside a scalar error string passes the field filter ───

_REPLY = json.dumps({"response": "Implemented rate limiting"})
_DELAY_REPLY = json.dumps({"response": _DELAY_PROSE})
# Every field whose scalar value was read as "key: value" with the JSON in it.
_SCALAR_ERRORS = {
    "error": lambda text: {"error": text},
    **{
        key: (lambda text, key=key: {"error": {**_BOOM, key: text}})
        for key in ("status", "code", "api_error_status", "retry_after")
    },
    "header": lambda text: {"error": {**_BOOM, "headers": {"Retry-After": text}}},
}
_EMBEDDINGS = {
    "after_text": "failed: {}",
    "before_text": "{} was the reply",
    "on_its_own_line": "failed\n{}",
    "in_a_list": "failed: [{}]",
    "alone": "{}",
}


def _event(agent, body):
    return json.dumps({"type": "turn.failed", **body} if agent == "codex" else body)


@pytest.mark.parametrize("prose", _PROSE)
@pytest.mark.parametrize("embedding", sorted(_EMBEDDINGS))
@pytest.mark.parametrize("field", sorted(_SCALAR_ERRORS))
def test_a_reply_inside_a_scalar_error_is_no_evidence(field, embedding, prose):
    text = _EMBEDDINGS[embedding].replace("{}", json.dumps({"response": prose}))
    nested = f"outer: {json.dumps({'error': text})}"
    for body in (_SCALAR_ERRORS[field](text), _SCALAR_ERRORS[field](nested)):
        for agent, stream in [("claude", "stdout"), ("codex", "stdout"), ("gemini", "stderr")]:
            run = result(agent, **{stream: _event(agent, body)})
            run.error = "exit=1"  # the fake copies stderr's tail, cut, into ``error``
            assert classify(run).code == "spend_cap" or (
                # Without any limit wording, stderr is an unclassified crash: no retry either.
                stream == "stderr" and classify(run).code == "error"
            )
            assert retry_after_seconds(run) is None


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_a_reply_inside_a_scalar_error_gets_one_dispatch(
    tmp_path, monkeypatch, sleeps, agent, stream
):
    streams = {stream: _event(agent, {"error": f"failed: {_REPLY}"})}
    adapter, calls = _adapter(monkeypatch, agent, **streams)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize(
    "error",
    [
        f"{_THROTTLED} {_DELAY_REPLY}",
        {"message": _THROTTLED, "status": f"failed: {_DELAY_REPLY}"},
        {"message": _THROTTLED, "retry_after": f"soon {_DELAY_REPLY}"},
        {"message": _THROTTLED, "retry_after": f"0 {_DELAY_REPLY}"},
        # What is left around the JSON, or stands in the next field, is no delay either.
        f"{_THROTTLED}, do not retry after {_REPLY} 0 files changed",
        f"{_THROTTLED}, do not retry after {json.dumps({'error': '0 files changed'})}",
        {"message": f"{_THROTTLED}, do not retry after", "code": "0x1"},
    ],
    ids=["error", "status", "retry_after", "number_first", "around", "inside", "next_field"],
)
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_a_reply_inside_a_scalar_error_sets_no_delay(
    tmp_path, monkeypatch, sleeps, jitter, agent, error
):
    adapter, calls = _adapter(monkeypatch, agent, stdout=_event(agent, {"error": error}))
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    # The throttle itself is stated, so it backs off as if no delay was named.
    assert (len(calls), sleeps) == (4, [1.875, 3.75, 7.5])
    assert outcome.fallback["primary_reason"] == "rate_limit"


@pytest.mark.parametrize(
    ("value", "delay"),
    [
        *[(7, 7.0), (7.5, 7.5), (0, 0.0), ("7", 7.0), (" 7 ", 7.0)],
        *[("7s", 7.0), ("7.5 sec", 7.5), ("7 Seconds", 7.0)],
        *[(-7, None), (1e-07, None), (True, None), ("7ms", None), ("1m", None), ("soon", None)],
        *[("7 files changed", None), ("", None)],
    ],
)
@pytest.mark.parametrize("where", ["field", "header", "scalar_error"])
def test_only_a_number_of_seconds_is_a_delay_field(where, value, delay):
    error = {"message": _THROTTLED, "retry_after": value}
    if where == "header":
        error = {"message": _THROTTLED, "headers": {"Retry-After": value}}
    elif where == "scalar_error":
        error = f"failed: {json.dumps({'error': error})}"
    run = result("gemini", stdout=json.dumps({"error": error}))
    assert classify(run).code == "rate_limit"
    assert retry_after_seconds(run) == delay


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (_THROTTLED, "rate_limit"),
        (f"failed: {json.dumps({'error': {'message': _THROTTLED}})}", "rate_limit"),
        (f"failed: {json.dumps({'code': 'rate_limit_exceeded'})}", "rate_limit"),
        ("503", "capacity"),
        ({"code": 503}, "capacity"),
        ({"status": "503"}, "capacity"),
        (f"failed: {json.dumps({'status': 503})}", "capacity"),
        # A bare 429 names no throttle: it could be a cap.
        (f"failed: {json.dumps({'status': 429})}", "spend_cap"),
    ],
)
def test_what_a_scalar_error_states_still_decides_the_class(error, code):
    assert classify(result("gemini", stdout=json.dumps({"error": error}))).code == code


@pytest.mark.parametrize(
    "embedded",
    [
        json.dumps({"response": _CAP}),
        json.dumps({"response": {"note": "quota"}}),
        '{"message": "slow down", "message": "ok"}',
        '{"message": "slow down',
        json.dumps({"message": "slow down"}).replace('"', '\\"'),
    ],
    ids=["cap", "quota", "duplicate_keys", "truncated", "stray_escapes"],
)
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_json_inside_a_scalar_error_can_still_rule_a_retry_out(
    tmp_path, monkeypatch, sleeps, agent, embedded
):
    body = _event(agent, {"error": f"{_THROTTLED}. Retry-After: 7 {embedded}"})
    adapter, calls = _adapter(monkeypatch, agent, stdout=body)
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


def test_an_error_too_deep_to_filter_states_nothing(tmp_path, monkeypatch, sleeps):
    """The read for evidence goes one level deeper than the read of the whole
    object, so for one depth only it gives up, on text that is still unfiltered."""
    only_evidence_gave_up = 0
    for depth in range(50, 70):
        error = {"message": "boom", "response": f"{_PROSE[0]}. {_DELAY_PROSE}"}
        for _ in range(depth):
            error = {"error": error}
        body = {"type": "result", "is_error": True, "result": json.dumps(error)}
        errors = error_fields(body)
        gave_up = normalize_diagnostic(errors, select=stated_fields).opaque
        only_evidence_gave_up += gave_up and not normalize_diagnostic(body).opaque
        assert "Implemented" not in stated_signals(errors)
        adapter, calls = _adapter(monkeypatch, "claude", stdout=json.dumps(body))
        outcome = _single(adapter).dispatch(_task(tmp_path, "claude"))
        _assert_spend_cap_no_retry(outcome, calls, sleeps)
    assert only_evidence_gave_up == 1


# ── #115 round 2: a rejected code or delay is not read as prose instead ─

_REJECTED = "Implemented rate limiting. Retry-After: 0"
_FIXED_FORM_FIELDS = {
    **{
        key: (lambda value, key=key: {key: value})
        for key in (
            *("status", "code", "api_error_status", "subtype", "type"),
            *("retry_after", "retryAfter", "Retry-After", "headers"),
        )
    },
    "header": lambda value: {"headers": {"Retry-After": value}},
    "other_header": lambda value: {"headers": {"message": value}},
}
_SHAPES = {
    "text": lambda prose: prose,
    "list": lambda prose: [prose],
    "object": lambda prose: {"message": prose},
    "json_text": lambda prose: json.dumps({"message": prose}),
}


def _embedded(**fields):
    return f"failed: {json.dumps(fields)}"


@pytest.mark.parametrize("prose", [*_PROSE, _REJECTED])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("field", sorted(_FIXED_FORM_FIELDS))
def test_prose_in_a_code_or_delay_field_is_no_evidence(field, shape, prose):
    fields = _FIXED_FORM_FIELDS[field](_SHAPES[shape](prose))
    for error in (_embedded(**fields), {**_BOOM, **fields}, {"message": _embedded(**fields)}):
        body = {"error": error}
        for agent, stream in [("claude", "stdout"), ("codex", "stdout"), ("gemini", "stderr")]:
            run = result(agent, **{stream: _event(agent, body)})
            run.error = "exit=1"  # the fake copies stderr's tail, cut, into ``error``
            assert classify(run).code == "spend_cap" or (
                # Without any limit wording, stderr is an unclassified crash: no retry either.
                stream == "stderr" and classify(run).code == "error"
            )
            assert retry_after_seconds(run) is None


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("field", ["retry_after", "header", "status", "code"])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_prose_in_an_embedded_code_or_delay_gets_one_dispatch(
    tmp_path, monkeypatch, sleeps, agent, field, stream
):
    error = _embedded(**_FIXED_FORM_FIELDS[field](_REJECTED))
    adapter, calls = _adapter(monkeypatch, agent, **{stream: _event(agent, {"error": error})})
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize("value", ["Retry-After: -7ms", "Retry-After: 0", "retry after 7s", "-7ms"])
@pytest.mark.parametrize("field", ["retry_after", "header"])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_a_rejected_delay_field_sets_no_delay(
    tmp_path, monkeypatch, sleeps, jitter, agent, field, value
):
    error = {"message": _THROTTLED, **_FIXED_FORM_FIELDS[field](value)}
    adapter, calls = _adapter(monkeypatch, agent, stdout=_event(agent, {"error": error}))
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    # The throttle itself is stated, so it backs off as if no delay was named.
    assert (len(calls), sleeps) == (4, [1.875, 3.75, 7.5])
    assert outcome.fallback["primary_reason"] == "rate_limit"


@pytest.mark.parametrize(
    ("text", "delay"),
    [
        *[("7", 7.0), ("7s", 7.0), ("7.5 seconds", 7.5), ("7. Bye", 7.0), ("7 max", 7.0)],
        *[("-7", None), ("-7ms", None), ("7ms", None), ("17 ms", None), ("7.5ms", None)],
        *[("7m", None), ("7 minutes", None), ("7 h", None), ("1e5", None), ("0x1", None)],
    ],
)
def test_a_delay_in_the_error_text_is_a_whole_number_of_seconds(text, delay):
    for error in (f"{_THROTTLED}. Retry-After: {text}", _embedded(message=f"retry after {text}")):
        run = result("gemini", stdout=json.dumps({"error": error}))
        assert retry_after_seconds(run) == delay


@pytest.mark.parametrize(
    "value", ["503.5", 503.5, "-503", -503, "503 files", "503 seconds", "503s"]
)
@pytest.mark.parametrize("field", ["status", "code", "api_error_status"])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_a_number_that_is_no_status_code_names_no_class(
    tmp_path, monkeypatch, sleeps, agent, field, value
):
    for error in ({field: value}, _embedded(**{field: value})):
        assert classify(result(agent, stdout=_event(agent, {"error": error}))).code == "spend_cap"
    adapter, calls = _adapter(monkeypatch, agent, stdout=_event(agent, {"error": {field: value}}))
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        *[("503", "capacity"), ("503.", "capacity"), ("HTTP-503", "capacity")],
        *[("503.5", "spend_cap"), ("-503", "spend_cap"), ("took 503.5 ms", "spend_cap")],
    ],
)
def test_a_status_in_the_error_text_is_a_whole_number(text, code):
    assert classify(result("gemini", stdout=json.dumps({"error": text}))).code == code


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        *[({"status": value}, "capacity") for value in (503, " 503 ", "503 Service Unavailable")],
        ({"code": 503, "status": "Service Unavailable"}, "capacity"),
        ({"type": "overloaded_error"}, "capacity"),
        ({"code": "rate_limit_exceeded"}, "rate_limit"),
        ({"status": "RATE_LIMITED"}, "rate_limit"),
        ({"code": "model_not_found"}, "model_rejected"),
    ],
)
def test_a_valid_code_still_names_its_class(fields, code):
    for error in (fields, _embedded(**fields)):
        assert classify(result("gemini", stdout=json.dumps({"error": error}))).code == code


@pytest.mark.parametrize("wording", [_CAP, "check your quota", "resets in 3 hours", "key revoked"])
@pytest.mark.parametrize("shape", sorted(_SHAPES))
@pytest.mark.parametrize("field", sorted(_FIXED_FORM_FIELDS))
def test_a_rejected_code_or_delay_still_rules_a_retry_out(field, shape, wording):
    fields = _FIXED_FORM_FIELDS[field](_SHAPES[shape](wording))
    for error in (
        {"message": f"{_THROTTLED}. Retry-After: 7", **fields},
        f"{_THROTTLED}. Retry-After: 7 {json.dumps(fields)}",
    ):
        for agent in ("claude", "codex", "gemini"):
            for stream in ("stdout", "stderr"):
                run = result(agent, **{stream: _event(agent, {"error": error})})
                assert classify(run).code == "spend_cap"


@pytest.mark.parametrize("field", ["retry_after", "header", "status", "code"])
@pytest.mark.parametrize("agent", ["claude", "gemini", "codex"])
def test_a_cap_in_a_rejected_code_or_delay_gets_one_dispatch(
    tmp_path, monkeypatch, sleeps, agent, field
):
    error = {"message": f"{_THROTTLED}. Retry-After: 7", **_FIXED_FORM_FIELDS[field](_CAP)}
    adapter, calls = _adapter(monkeypatch, agent, stdout=_event(agent, {"error": error}))
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


# ── #115 round 3: four more ways for rejected text to become evidence ─

_CLI_AGENTS = ["claude", "gemini", "codex"]
_EVENT_LINE = '{"type":"result"}'


def _openrouter(monkeypatch, tmp_path, *, body=None, header=None, status=500, raw=b"", key="x"):
    """The real adapter over a parsed 200 ``body``, or over an HTTP error with ``header``."""

    def post(*_a):
        if body is not None:
            return body
        headers = Message()
        if header is not None:
            headers["retry-after"] = header  # any case, like a real response
        raise urllib.error.HTTPError("u", status, "Server Error", headers, io.BytesIO(raw))

    monkeypatch.setattr(openrouter_api, "_post_chat", post)
    return openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter", key))


def _class(outcome) -> str:
    return outcome.error.split()[2].removeprefix("class=")


# 1: JSON over several lines, beside a JSON event or around one.
_LAYOUTS = {
    "event_after": f"failed: {{}}\n{_EVENT_LINE}",
    "event_before": f"{_EVENT_LINE}\nfailed: {{}}",
    "between_events": f"{_EVENT_LINE}\n{{}}\n{_EVENT_LINE}",
    "fenced": f"failed:\n```json\n{{}}\n```\n{_EVENT_LINE}",
    "event_inside": '{\n"events": [\n' + _EVENT_LINE + '\n],\n"response": {}\n}',
}


def _multiline(layout: str, fields: dict, newline: str = "\n") -> str:
    text = _LAYOUTS[layout].replace("{}", json.dumps(fields, indent=2))
    return text.replace("\n", newline)


@pytest.mark.parametrize("prose", [*_PROSE, _REJECTED])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("key", ["retry_after", "response", "status", "text"])
@pytest.mark.parametrize("layout", sorted(_LAYOUTS))
def test_json_over_several_lines_is_filtered_beside_an_event(layout, key, newline, prose):
    text = _multiline(layout, {key: prose}, newline)
    assert prose not in stated_signals(text)
    for agent in _CLI_AGENTS:
        run = result(agent, stdout=_event(agent, {"error": text}))
        assert classify(run).code == "spend_cap"
        assert retry_after_seconds(run) is None


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("key", ["retry_after", "response"])
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_json_over_several_lines_beside_an_event_gets_one_dispatch(
    tmp_path, monkeypatch, sleeps, agent, key, stream
):
    error = _multiline("event_after", {key: _REJECTED})
    adapter, calls = _adapter(monkeypatch, agent, **{stream: _event(agent, {"error": error})})
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize("key", ["retry_after", "response"])
@pytest.mark.parametrize("layout", sorted(_LAYOUTS))
def test_openrouter_json_over_several_lines_names_no_class(tmp_path, monkeypatch, layout, key):
    text = _multiline(layout, {key: "503 overloaded. Retry-After: 7"})
    for reply in ({"body": {"error": text}}, {"raw": json.dumps({"error": text}).encode()}):
        outcome = _openrouter(monkeypatch, tmp_path, **reply)
        assert _class(outcome) == "spend_cap"
        assert retry_after_seconds(outcome) is None


@pytest.mark.parametrize("layout", sorted(set(_LAYOUTS) - {"event_inside"}))
@pytest.mark.parametrize(
    ("fields", "code", "delay"),
    [
        ({"message": _THROTTLED, "retry_after": 7}, "rate_limit", 7.0),
        ({"error": {"message": f"{_THROTTLED}. Retry-After: 7"}}, "rate_limit", 7.0),
        ({"code": "rate_limit_exceeded"}, "rate_limit", None),
        ({"status": 503}, "capacity", None),
        ({"code": "model_not_found"}, "model_rejected", None),
        ({"message": _THROTTLED, "response": _CAP}, "spend_cap", None),
        ({"message": _THROTTLED, "retry_after": "resets in 3 hours"}, "spend_cap", None),
    ],
)
def test_json_over_several_lines_still_decides_the_class(layout, fields, code, delay):
    """The same as when it stands on one line."""
    for text in (_multiline(layout, fields), _LAYOUTS[layout].replace("{}", json.dumps(fields))):
        run = result("gemini", stdout=json.dumps({"error": text}))
        assert classify(run).code == code
        assert retry_after_seconds(run) == delay


@pytest.mark.parametrize(
    ("line", "code"), [('{"code":402}', "credits_depleted"), ('{"status":401}', "auth_failure")]
)
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_a_broken_line_hides_no_other_line(agent, line, code):
    run = result(agent, stderr=f'{_EVENT_LINE}\n{{"message": "cut\n{line}')
    run.error = "exit=1"
    assert classify(run).code == code


# 2: a subtype that is no code lets no other text count.
_BAD_SUBTYPES = ["error detail", "error: see below", "error 7", "error-7", "error\nx"]


@pytest.mark.parametrize("prose", [*_PROSE, _REJECTED])
@pytest.mark.parametrize("subtype", _BAD_SUBTYPES)
def test_an_invalid_subtype_makes_no_sibling_evidence(subtype, prose):
    fields = {"error": "boom", "subtype": subtype, "message": prose}
    for error in (_embedded(**fields), fields, {"error": fields}, _multiline("fenced", fields)):
        for agent in _CLI_AGENTS:
            run = result(agent, stdout=_event(agent, {"error": error}))
            assert classify(run).code == "spend_cap"
            assert retry_after_seconds(run) is None


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("subtype", _BAD_SUBTYPES[:2])
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_an_invalid_subtype_gets_one_dispatch(
    tmp_path, monkeypatch, sleeps, agent, subtype, stream
):
    error = _embedded(error="boom", subtype=subtype, message=_REJECTED)
    adapter, calls = _adapter(monkeypatch, agent, **{stream: _event(agent, {"error": error})})
    _assert_spend_cap_no_retry(_single(adapter).dispatch(_task(tmp_path, agent)), calls, sleeps)


@pytest.mark.parametrize("key", ["result", "message", "reason"])
@pytest.mark.parametrize("subtype", _BAD_SUBTYPES)
@pytest.mark.parametrize("agent", ["claude", "gemini"])
def test_a_result_with_only_an_invalid_subtype_fails_and_states_nothing(
    tmp_path, monkeypatch, sleeps, agent, subtype, key
):
    """It still reports an error, also on exit 0 and beside a reply."""
    body = {"type": "result", "subtype": subtype, "response": "done", key: _REJECTED}
    assert error_fields(body) == [{}]
    for exit_code in (0, 1):
        adapter, calls = _adapter(monkeypatch, agent, stdout=json.dumps(body), exit_code=exit_code)
        outcome = _single(adapter).dispatch(_task(tmp_path, agent))
        _assert_spend_cap_no_retry(outcome, calls, sleeps)


@pytest.mark.parametrize("subtype", _BAD_SUBTYPES)
def test_openrouter_invalid_subtype_names_no_class(tmp_path, monkeypatch, subtype):
    fields = {"error": "boom", "subtype": subtype, "message": "503 overloaded. Retry-After: 7"}
    for body in ({"error": _embedded(**fields)}, {"error": fields}, fields):
        for reply in ({"body": body}, {"raw": json.dumps(body).encode()}):
            outcome = _openrouter(monkeypatch, tmp_path, **reply)
            assert _class(outcome) == "spend_cap"
            assert retry_after_seconds(outcome) is None


@pytest.mark.parametrize("subtype", ["error", "error_during_execution", "error_max_turns"])
def test_a_valid_error_subtype_still_lets_the_message_count(subtype):
    fields = {"error": "boom", "subtype": subtype, "message": f"{_THROTTLED}. Retry-After: 7"}
    for body in ({"error": _embedded(**fields)}, {"error": fields}, fields):
        run = result("claude", stdout=json.dumps(body))
        assert (classify(run).code, retry_after_seconds(run)) == ("rate_limit", 7.0)
    run = result("claude", stdout=json.dumps({"subtype": subtype, "result": fields["message"]}))
    assert (classify(run).code, retry_after_seconds(run)) == ("rate_limit", 7.0)


# 3: a delay in the error's own text is one of the known forms, or none.
_BAD_DELAYS = [
    *("-.7", ".7", "- 7", "-7", "+7", "~7", "<7", "(7", '"7', "", "\n7"),
    *("\u22127", "\u2212.7", "\u20137", "\u20107", "\u0667", "\uff17", "7\u0667", "7 \u017f"),
    *(
        "7 us",
        "7us",
        "7 \u00b5s",
        "7\u00b5s",
        "7 \u03bcs",
        "7 ns",
        "7 ms",
        "7\u00a0ms",
        "7\u2009ms",
    ),
    *("7 d", "7 w", "7 min", "7 mo", "7 yr", "7 weeks", "7 nanoseconds", "7 fortnights", "7 x"),
    *("7 or 8 minutes", "7 to 10 minutes", "7 and a half minutes", '"7" minutes', "'7 us'"),
    *("7 maxima", "7 forints", "7 sek", "7 m for x", "7 files changed", "7 s 500 ms", "7s500ms"),
    *(
        "7,5",
        "7,500",
        "7 500",
        "7.5.1",
        "7:30",
        "7-10",
        "7/60",
        "7%",
        "7e3",
        "0x7",
        "7_000",
        "7 s/m",
    ),
    *("2026-12-26", "Fri, 26 Dec 2026"),
    *("7s + 500ms", "7 seconds and 500 ms", "7s - 10s", "7 in milliseconds", '"7s'),
    *("503 ms", "503 us", "503 \u017f", "9" * 320, "0" * 320),
]
_GOOD_DELAYS = [
    *("7", " 7", "7 ", "7s", "7 s", "7 S", "7 sec", "7 secs.", "7 second", "7 seconds", "7.0"),
    *("7. Bye", "7, bye", "7; bye", "7!", "7...", "7)", "7.)", '"7"', "'7',", "'7' }", "7\r\n"),
    *("7 max", "7 for key 1", "7 then retry", "7 before the next call", "7 at most", '"7" for x'),
    *("7s: slow down", "7 seconds and then", "7 seconds (maximum)", "7 seconds</p>", "7\n500 ms"),
]


@pytest.mark.parametrize("text", _BAD_DELAYS)
def test_a_malformed_delay_in_the_error_text_is_no_delay(text):
    for error in (f"{_THROTTLED}. Retry-After: {text}", _embedded(message=f"retry after {text}")):
        for agent in _CLI_AGENTS:
            run = result(agent, stdout=_event(agent, {"error": error}))
            assert retry_after_seconds(run) is None
            run = result(agent, stderr=f"{_THROTTLED}\nretry-after={text}")
            assert retry_after_seconds(run) is None


@pytest.mark.parametrize(
    "name", ["retry_after_ms", "Retry-After-Ms", "retry_after__dup1", "Retry-Afters"]
)
def test_another_field_name_is_no_delay(name):
    run = result("gemini", stderr=f"{_THROTTLED}\n{name}: 7")
    assert retry_after_seconds(run) is None


@pytest.mark.parametrize(
    "text",
    [
        *("-.7", "\u22127", "7 us"),
        *("7s + 500ms", "7 seconds and 500 ms", "7s - 10s", "7 in milliseconds", '"7s'),
    ],
)
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_a_malformed_delay_backs_off_as_if_none_was_named(
    tmp_path, monkeypatch, sleeps, jitter, agent, text
):
    body = _event(agent, {"error": f"{_THROTTLED}. Retry-After: {text}"})
    adapter, calls = _adapter(monkeypatch, agent, stdout=body)
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    assert (len(calls), sleeps) == (4, [1.875, 3.75, 7.5])
    assert outcome.fallback["primary_reason"] == "rate_limit"


@pytest.mark.parametrize("text", ["-.7", "\u22127", "7 us", "7"])
def test_openrouter_delay_in_the_error_text(tmp_path, monkeypatch, text):
    body = {"error": {"message": f"slow down. Retry-After: {text}"}}
    for reply in ({"body": body}, {"raw": json.dumps(body).encode()}):
        outcome = _openrouter(monkeypatch, tmp_path, **reply)
        assert retry_after_seconds(outcome) == (7.0 if text == "7" else None)


@pytest.mark.parametrize("text", _GOOD_DELAYS)
def test_a_well_formed_delay_in_the_error_text_counts(text):
    for name in (
        "Retry-After: ",
        "retry after ",
        "retry_after=",
        "'retry-after': ",
        "retryAfter : ",
    ):
        run = result("gemini", stdout=json.dumps({"error": f"{_THROTTLED}. {name}{text}"}))
        assert retry_after_seconds(run) == 7.0
    # The quote may close more than the number.
    run = result("gemini", stdout=json.dumps({"error": f'"{_THROTTLED}. Retry-After: 7" was sent'}))
    assert retry_after_seconds(run) == 7.0


def test_minus_503_with_a_unicode_sign_is_no_status():
    assert classify(result("gemini", stdout='{"error": "got \\u2212503"}')).code == "spend_cap"


# 4: an HTTP Retry-After header is a delay field, not prose.
_BAD_HEADERS = [
    *("503 overloaded", "Retry-After: 7", "high demand", "model not found", "-7", "-.7", "\u22127"),
    *(
        "7 us",
        "7ms",
        "7, 503",
        "503 Service Unavailable",
        "Fri, 26 Dec 2026 07:28:00 GMT",
        _REJECTED,
    ),
    *('{"retry_after": 7}', '{"message": "503 overloaded. Retry-After: 7"}', "7\n503 overloaded"),
    *("503 \u017f", "9" * 320, "0" * 320, "NaN", "inf", "1e309", "7s + 500ms", "7s, 10s", "503 ms"),
]


@pytest.mark.parametrize("raw", [b"", b'{"error": "boom"}', b"boom"], ids=["empty", "json", "text"])
@pytest.mark.parametrize("header", _BAD_HEADERS)
def test_an_invalid_openrouter_header_is_no_evidence(tmp_path, monkeypatch, header, raw):
    if "\n" in header or not header.isascii():
        # Not possible in a real response object, so given as the plain mapping other fakes use.
        error = urllib.error.HTTPError("u", 500, "x", {"Retry-After": header}, io.BytesIO(raw))
        monkeypatch.setattr(openrouter_api, "_post_chat", Mock(side_effect=error))
        outcome = openrouter_api.OpenRouterAPIExecutor().dispatch(_task(tmp_path, "openrouter"))
    else:
        outcome = _openrouter(monkeypatch, tmp_path, header=header, raw=raw)
    assert _class(outcome) == "spend_cap"
    assert retry_after_seconds(outcome) is None


@pytest.mark.parametrize(
    ("header", "delay"), [("7", 7.0), (" 7 ", 7.0), ("7.5", 7.5), ("0", 0.0), ("503", 503.0)]
)
def test_a_valid_openrouter_header_is_a_delay_and_names_no_class(
    tmp_path, monkeypatch, header, delay
):
    outcome = _openrouter(monkeypatch, tmp_path, header=header)
    assert (_class(outcome), retry_after_seconds(outcome)) == ("spend_cap", delay)


@pytest.mark.parametrize("header", [None, "7", "503 overloaded", "-7"])
def test_an_openrouter_header_hides_nothing_in_the_body(tmp_path, monkeypatch, header):
    raw = b'{"error": {"code": 503, "message": "overloaded"}}'
    assert _class(_openrouter(monkeypatch, tmp_path, header=header, raw=raw)) == "capacity"


@pytest.mark.parametrize(
    ("header", "code"), [("insufficient credits", "credits_depleted"), (_CAP, "spend_cap")]
)
def test_an_invalid_openrouter_header_can_still_close_the_lane(tmp_path, monkeypatch, header, code):
    raw = b'{"error": {"code": 503}}'
    assert _class(_openrouter(monkeypatch, tmp_path, header=header, raw=raw)) == code


@pytest.mark.parametrize("agent", _CLI_AGENTS)
@pytest.mark.parametrize("value", [503, "503", "503s"])
def test_a_delay_of_503_seconds_is_no_status(agent, value):
    for error in (
        {**_BOOM, "retry_after": value},
        {**_BOOM, "headers": {"Retry-After": value}},
        _embedded(message="boom", retry_after=value),
        f"boom. Retry-After: {value}",
    ):
        run = result(agent, stdout=_event(agent, {"error": error}))
        assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", 503.0)


# ── #115 round 4: one admission gate and one delay grammar ────────────

_NOT_SUBTYPES = [None, 7, True, [], ["error"], {"message": "error"}, "", "bad thing"]
_FLAGS = [{}, {"is_error": True}, {"type": "error"}, {"type": "turn.failed"}]


@pytest.mark.parametrize("key", ["message", "reason", "result"])
@pytest.mark.parametrize("subtype", _BAD_SUBTYPES)
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_invalid_subtype_without_error_field_is_no_evidence(
    tmp_path, monkeypatch, sleeps, agent, subtype, key
):
    fields = {"type": "result", "subtype": subtype, key: _REJECTED}
    for body in (fields, {"error": fields}, {"error": _embedded(**fields)}, {"errors": [fields]}):
        for streams in ({"stdout": _event(agent, body)}, {"stderr": json.dumps(body)}):
            adapter, calls = _adapter(monkeypatch, agent, **streams)
            outcome = _single(adapter).dispatch(_task(tmp_path, agent))
            _assert_spend_cap_no_retry(outcome, calls, sleeps)
            run = result(agent, **streams)
            run.error = "exit=1"  # the fake copies stderr's tail, cut, into ``error``
            assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", None)


@pytest.mark.parametrize("error", [{}, {"error": "boom"}, {"error": {"message": _REJECTED}}])
@pytest.mark.parametrize("flag", _FLAGS)
@pytest.mark.parametrize("subtype", [*_BAD_SUBTYPES, *_NOT_SUBTYPES], ids=repr)
def test_invalid_subtype_overrides_positive_flags(subtype, flag, error):
    fields = {**error, **flag, "message": _REJECTED, "retry_after": 7, "code": 503}
    assert stated_fields(fields)
    fields["subtype"] = subtype
    assert stated_fields(fields) == {}
    assert error_fields(fields) in ([], [{}])
    assert bool(error_fields(fields)) or not (error or flag)
    for text in (json.dumps(fields), _embedded(**fields), json.dumps([{"reason": fields}])):
        assert "limiting" not in stated_signals(text)
        for agent in _CLI_AGENTS:
            for streams in ({"stdout": _event(agent, {"error": text})}, {"stderr": text}):
                run = result(agent, **streams)
                run.error = "exit=1"
                assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", None)


def test_a_repeated_subtype_must_be_valid_every_time():
    for subtypes in (["success", "error detail"], ["error detail", "success"]):
        body = {"is_error": True, "result": _REJECTED}
        body |= {"subtype": subtypes[0], "subtype__dup1": subtypes[1]}
        assert (error_fields(body), stated_fields(body)) == ([{}], {})


def test_a_result_is_error_text_only_in_a_protocol_object():
    fields = {"is_error": True, "result": _THROTTLED}
    assert classify(result("claude", stdout=json.dumps(fields))).code == "rate_limit"
    for streams in ({"stdout": json.dumps({"error": fields})}, {"stderr": json.dumps(fields)}):
        run = result("claude", **streams)
        run.error = "exit=1"
        assert classify(run).code == "spend_cap"


def test_an_invalid_envelope_admits_nothing_it_carries():
    """Its item and its choices report an error, but state nothing."""
    item = {"type": "error", "message": _THROTTLED}
    choice = {"finish_reason": "error", "error": {"message": _THROTTLED}}
    for body in ({"item": item}, {"choices": [choice]}):
        assert any(error_fields(body))
        found = error_fields({**body, "subtype": "error detail"})
        assert found and not any(found)
    assert not any(error_fields({"choices": [{**choice, "subtype": "error detail"}]}))


@pytest.mark.parametrize("subtype", [*_BAD_SUBTYPES, "bad thing"])
def test_openrouter_invalid_subtype_without_error_field(tmp_path, monkeypatch, subtype):
    """Also when nothing else says that the body is an error."""
    body = {"type": "result", "subtype": subtype, "message": "503 overloaded. Retry-After: 7"}
    for reply in ({"body": body}, {"raw": json.dumps(body).encode()}):
        outcome = _openrouter(monkeypatch, tmp_path, **reply)
        assert (_class(outcome), retry_after_seconds(outcome)) == ("spend_cap", None)


def test_openrouter_bare_message_still_names_a_class_or_rules_a_retry_out(tmp_path, monkeypatch):
    for subtype, message, code in (
        ("done", "503 overloaded", "capacity"),
        ("bad thing", "503 overloaded", "spend_cap"),
        ("bad thing", "insufficient credits", "credits_depleted"),
    ):
        body = {"subtype": subtype, "message": message}
        assert _class(_openrouter(monkeypatch, tmp_path, body=body)) == code


@pytest.mark.parametrize("extra", [{}, {"response": _CAP}, {"response": "key revoked"}])
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_an_invalid_subtype_hides_nothing_that_rules_a_retry_out(agent, extra):
    fields = {"error": "boom", "subtype": "error detail", **extra}
    run = result(agent, stdout=_event(agent, {"error": fields}), stderr=_THROTTLED)
    run.error = "exit=1"
    # What stderr states itself still counts, unless the ignored object rules it out.
    assert classify(run).code == ("spend_cap" if extra else "rate_limit")


@pytest.mark.parametrize(
    ("value", "delay"),
    [
        *[(0, 0.0), ("0", 0.0), (7, 7.0), (7.5, 7.5), ("7.5", 7.5), ("503", 503.0), (9999, 9999.0)],
        *[("7 SEC", 7.0), ("7s", 7.0), ("7\tseconds", 7.0), (" 7 ", 7.0), ("007", 7.0)],
        # What a computed JSON number looks like, and the longest numbers.
        *[(0.1 + 0.2, 0.1 + 0.2), (1.2339999675750732, 1.2339999675750732)],
        *[("9" * 12, 10.0**12 - 1), (10**12 - 1, 10.0**12 - 1), ("7." + "0" * 17, 7.0)],
        *[("9" * 13, None), (10**12, None), ("7." + "0" * 18, None), ("0" * 320, None)],
        *[(True, None), (False, None), (None, None), ([7], None), (b"7", None), ("", None)],
        *[(float("nan"), None), (float("inf"), None), (-float("inf"), None), (1e309, None)],
        *[("NaN", None), ("inf", None), ("1e309", None), ("1e3", None), (1e-07, None)],
        *[
            (10**5000, None),
            ("9" * 320, None),
            (-7, None),
            (-0.0, None),
            ("+7", None),
            (".7", None),
        ],
        *[
            ("\u0667", None),
            ("\uff17", None),
            ("7 \u017f", None),
            ("7\u00a0s", None),
            ("7\n", None),
        ],
        *[('"7"', None), ('"7', None), ("7 ms", None), ("7, 10", None), ("7s 7s", None)],
    ],
    ids=lambda value: repr(value)[:24] if not isinstance(value, int) or value < 10**12 else "big",
)
def test_parse_delay_contract(value, delay):
    assert parse_delay(value) == delay
    # Fields, headers and text use the same reader.
    if isinstance(value, str) and value:
        for error in ({"retry_after": value}, {"headers": {"Retry-After": value}}):
            run = result("gemini", stdout=json.dumps({"error": {**_BOOM, **error}}))
            assert retry_after_seconds(run) == delay


@pytest.mark.parametrize(
    "text",
    [
        *("503 ms", "503 us", "503 \u017f", "503s + 1ms", "503 overloaded", "503, 10", "7, 503"),
        *("7, 503 ms", "7s, plus 503 ms", "7 seconds; 503 ms", '"503 ms"', "'503 overloaded'"),
        *("~503", "\uff15\uff10\uff13 overloaded", "-503 high demand", "503 for 503"),
    ],
)
def test_invalid_delay_never_becomes_capacity(tmp_path, monkeypatch, text):
    prose = f"boom. Retry-After: {text}"
    for error in (
        *(prose, f"boom, retry after {text}", _embedded(message=prose), {"message": prose}),
        *({**_BOOM, "retry_after": text}, {**_BOOM, "headers": {"Retry-After": text}}),
    ):
        for agent in _CLI_AGENTS:
            run = result(agent, stdout=_event(agent, {"error": error}))
            assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", None)
        outcome = _openrouter(monkeypatch, tmp_path, body={"error": error})
        assert (_class(outcome), retry_after_seconds(outcome)) == ("spend_cap", None)


@pytest.mark.parametrize(
    "text",
    [
        *(
            "retry-after-ms: 503",
            "retry_after_ms=503",
            "retry-after-ms 503",
            "Retry-After (ms): 503",
        ),
        *(
            "retryAfterMs: 503",
            "retry after about 503 ms",
            "retry after about 503",
            "retry in 503 ms",
        ),
        "Retry-After: about 503",
    ],
)
def test_an_amount_of_time_under_another_name_is_no_status(text):
    run = result("gemini", stdout=json.dumps({"error": f"boom. {text}"}))
    assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", None)


_DELAYS = ["7", "7s", "7 seconds", '"7"', "503"]
_JOINERS = [
    *(" + ", " - ", "-", ", ", ",", "; ", ". ", ": ", " and ", ", and ", ", plus ", " or ", " to "),
    *(" (", " (or ", " [", ") ", '" ', " then ", " and then ", " for ", " at most ", " with ", "/"),
    *(" up to ", ", in ", " \u2013 ", "\u2014", "\u00a0", "\u2026", "\t", " "),
]


@pytest.mark.parametrize("joiner", _JOINERS)
def test_a_delay_that_goes_on_with_more_time_is_none(joiner):
    for start in _DELAYS:
        for more in ("500 ms", "503ms", "503 ms", "10s", "3 minutes", "milliseconds", "ten ms"):
            for name in ("Retry-After: ", "retry after "):
                error = f"boom. {name}{start}{joiner}{more}"
                run = result("gemini", stdout=json.dumps({"error": error}))
                assert (error, classify(run).code) == (error, "spend_cap")
                assert (error, retry_after_seconds(run)) == (error, None)


@pytest.mark.parametrize(
    "text",
    [
        *("7: slow down", "7 seconds - slow down", "7 seconds until it resets", "7s and retry"),
        *("7. Resets in 3 minutes", "7, resets in 3 minutes", "7, 60 requests per minute"),
        *("7 status=429", "7', 'window': '60 s'", "7 seconds [request 1]", "7 </p>", "7., bye"),
    ],
)
def test_a_delay_ends_where_something_else_begins(text):
    run = result("gemini", stdout=json.dumps({"error": f"{_THROTTLED}. Retry-After: {text}"}))
    assert (classify(run).code, retry_after_seconds(run)) == ("rate_limit", 7.0)


@pytest.mark.parametrize(
    ("error", "code", "delay"),
    [
        # Evidence beside a delay, valid or not, in its own field or clause.
        ({"message": "Retry-After: 503 ms", "code": 503}, "capacity", None),
        ({"message": "boom", "retry_after": "503 ms", "code": 503}, "capacity", None),
        ({"message": "Retry-After: 7", "code": 503}, "capacity", 7.0),
        ("Retry-After: 7; HTTP 503", "capacity", 7.0),
        ("Retry-After: 7 us, HTTP 503", "capacity", None),
        ("Retry-After: 7 us\n503 overloaded", "capacity", None),
        ("retry_after=7 status=503", "capacity", 7.0),
        ("HTTP 503. Retry-After: 7s + 500ms", "capacity", None),
        ("503 us-east-1 is down", "capacity", None),
        (f"{_THROTTLED}. Retry-After: 7s + 500ms", "rate_limit", None),
        (f"Retry-After: 7s + 500ms; {_THROTTLED}", "rate_limit", None),
        (f"Retry-After: 7 us, {_THROTTLED}", "rate_limit", None),
        (f"Retry-After: 7, {_THROTTLED}", "rate_limit", 7.0),
        # Without a number the words after "retry after" are a statement.
        ("please retry after the rate limit resets", "rate_limit", None),
        # The first value that is a delay counts, not a part of one that is none.
        (f"{_THROTTLED}. Retry-After: 9 us. Retry-After: 7", "rate_limit", 7.0),
        # Not evidence at all: a value of the header itself, and a URL.
        ("Retry-After: Implemented rate limiting", "spend_cap", None),
        (f"{_THROTTLED}, see https://example.invalid/?retry_after=7", "rate_limit", None),
        # What rules a retry out still wins, also from inside a rejected value.
        (f"{_THROTTLED}. Retry-After: 7s + 500ms. {_CAP}", "spend_cap", None),
        (f"{_THROTTLED}. Retry-After: unauthorized", "auth_failure", None),
        (f"{_THROTTLED}. Retry-After: insufficient credits", "credits_depleted", None),
    ],
)
def test_delay_consumption_preserves_independent_evidence(error, code, delay):
    for agent in _CLI_AGENTS:
        run = result(agent, stdout=_event(agent, {"error": error}))
        assert (classify(run).code, retry_after_seconds(run)) == (code, delay)


def test_split_retry_after_takes_out_only_the_value():
    assert split_retry_after("no delay\nhere") == ("no delay\nhere", None)
    prose, delay = split_retry_after("a 1. Retry-After: 7 s, b 2\nretry after 503 ms; c 3\nd 4")
    assert (prose.split(), delay) == (["a", "1.", ",", "b", "2", ";", "c", "3", "d", "4"], 7.0)


# ── #115 round 5: every document is checked, and a delay ends only at something else ──

_DUP_EVENT = (
    '{"type":"result","subtype":"error detail","subtype":"error",'
    '"message":"Implemented rate limiting. Retry-After: 0"}'
)
_ONE_EVENT = _DUP_EVENT.replace('"subtype":"error detail",', "")
# Every way in which a string is decoded into one or more documents.
_DOCUMENTS = {
    "audited": lambda doc: f"{_EVENT_LINE}\n{doc}",
    "first_line": lambda doc: f"{doc}\n{_EVENT_LINE}",
    "between": lambda doc: f"{_EVENT_LINE}\n\n{doc}\n{_EVENT_LINE}\n",
    "crlf": lambda doc: f"{_EVENT_LINE}\r\n{doc}\r\n",
    "nested_in_a_line": lambda doc: f'{_EVENT_LINE}\n{{"error":{doc}}}',
    "array_line": lambda doc: f"{_EVENT_LINE}\n[{doc}]",
    "beside_text": lambda doc: f"{_EVENT_LINE}\nfailed: {doc}",
    "fenced": lambda doc: f"```json\n{doc}\n```",
    "json_string": lambda doc: json.dumps(f"{_EVENT_LINE}\n{doc}"),
    "lines_in_a_line": lambda doc: (
        f"{_EVENT_LINE}\n" + json.dumps({"error": f"{_EVENT_LINE}\n{doc}"})
    ),
}
_STREAMS = {
    "stderr": lambda agent, text: {"stderr": text},
    "scalar_error_on_stdout": lambda agent, text: {"stdout": _event(agent, {"error": text})},
    "scalar_error_on_stderr": lambda agent, text: {"stderr": _event(agent, {"error": text})},
}


@pytest.mark.parametrize("stream", sorted(_STREAMS))
@pytest.mark.parametrize("layout", sorted(_DOCUMENTS))
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_a_repeated_subtype_in_json_lines_gets_one_dispatch(
    tmp_path, monkeypatch, sleeps, agent, layout, stream
):
    """Through the real decoding path: the text is never a dict that a test decoded."""
    streams = _STREAMS[stream](agent, _DOCUMENTS[layout](_DUP_EVENT))
    adapter, calls = _adapter(monkeypatch, agent, **streams)
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    _assert_spend_cap_no_retry(outcome, calls, sleeps)
    assert retry_after_seconds(outcome) is None
    run = result(agent, **streams)
    run.error = "exit=1"  # the fake copies stderr's tail, cut, into ``error``
    assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", None)


@pytest.mark.parametrize("stream", sorted(_STREAMS))
@pytest.mark.parametrize("layout", sorted(_DOCUMENTS))
def test_the_same_json_lines_without_the_repeat_are_evidence(layout, stream):
    """So the repeated key alone decides the test above."""
    for agent in _CLI_AGENTS:
        run = result(agent, **_STREAMS[stream](agent, _DOCUMENTS[layout](_ONE_EVENT)))
        run.error = "exit=1"
        assert (classify(run).code, retry_after_seconds(run)) == ("rate_limit", 0.0)


@pytest.mark.parametrize("layout", sorted(_DOCUMENTS))
def test_a_repeated_key_makes_any_document_opaque_and_hides_nothing(layout):
    for doc in ('{"a":1,"a":1}', '{"b":[{"a":1,"a":2}]}'):
        assert normalize_diagnostic(_DOCUMENTS[layout](doc)).opaque
    assert not normalize_diagnostic(_DOCUMENTS[layout]('{"a":1,"b":{"a":1}}')).opaque
    text = _DOCUMENTS[layout](f'{{"message":"{_CAP}","message":"{_THROTTLED}"}}')
    assert _CAP in normalize_diagnostic(text).signals


_AUDITED_COMPOUNDS = [
    "7s, plus 503-504 ms",
    "7s, plus 503 to 504 ms",
    "7s, plus 500\u00a0ms",
    "7 seconds, plus .5s",
    # Round 5 audit.
    "7s with jitter 503 - 504 ms",
    "7s, 503 plus or minus 5 ms",
    "7s, 503 up to 504 ms",
    "7s, jitter 503/504 ms",
    # The same with other words and marks.
    "7s; variance 503 \u00b1 4 ms",
    "7s, drift 503\u00b14 ms",
    "7s, noise 503 / 504 ms",
    "7s, jitter 503\u00a0\u2013\u00a0504 ms",
    "7s, unknown adjustment 503 jiffies",
    "7s, 503, 504, 505 ms",
    '"7s", jitter 503/504 ms',
    "7s; 503 ms; 504 ms",
    "7s, with jitter, 503/504 ms",
    "7s, code 503/504 ms",
    # Round 6 audit: an array, and an error that is a margin.
    "7s, jitter [503, 504] ms",
    "7s, jitter 503 (error \u00b1 4 ms)",
    '7s, jitter ["503", "504"] ms',
    "7s [[503], [504.5]]",
    "7s, 503 (error up to 4 ms)",
    "7s;503 error, \u00b1 4 ms",
    "7s,503 (service \u00b1 4 ms)",
]


@pytest.mark.parametrize("stream", ["stderr_text", *sorted(_STREAMS)[:2]])
@pytest.mark.parametrize("delay", [f"Retry-After: {text}" for text in _AUDITED_COMPOUNDS])
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_a_compound_delay_is_none_and_names_no_class(
    tmp_path, monkeypatch, sleeps, jitter, agent, delay, stream
):
    for text, dispatches, waits in (
        (f"boom. {delay}", 1, []),
        (f"{_THROTTLED}. {delay}", 4, [1.875, 3.75, 7.5]),
        (f"{delay}; {_THROTTLED}", 4, [1.875, 3.75, 7.5]),
    ):
        streams = _STREAMS.get(stream, _STREAMS["stderr"])(agent, text)
        sleeps.clear()
        adapter, calls = _adapter(monkeypatch, agent, **streams)
        outcome = _single(adapter).dispatch(_task(tmp_path, agent))
        assert (text, len(calls), sleeps) == (text, dispatches, waits)
        assert retry_after_seconds(outcome) is None
        # Without a throttle, a crash that says nothing else on stderr is no reported error.
        run = classify(result(agent, **streams))
        if dispatches > 1:
            assert run.code == outcome.fallback["primary_reason"] == "rate_limit"
        else:
            assert run.code == ("spend_cap" if "stdout" in streams else "error")


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_another_name_that_ends_in_retry_after_backs_off_as_if_none_was_named(
    tmp_path, monkeypatch, sleeps, jitter, agent, stream
):
    text = f"{_THROTTLED}\nprevious_retry_after: 7"
    streams = {"stderr": text} if stream == "stderr" else {"stdout": _event(agent, {"error": text})}
    adapter, calls = _adapter(monkeypatch, agent, **streams)
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    assert (len(calls), sleeps) == (4, [1.875, 3.75, 7.5])
    assert outcome.fallback["primary_reason"] == "rate_limit"
    assert retry_after_seconds(outcome) is None


@pytest.mark.parametrize(
    "name",
    [
        *("previous_retry_after", "previous-retry-after", "previousRetryAfter", "x-retry-after"),
        *(
            "last.retry_after",
            "noretry_after",
            "_retry_after",
            "v2retry_after",
            "\u00e9retry_after",
        ),
        "previous\u2011retry-after",
    ],
)
def test_a_prefixed_name_is_no_delay_and_its_number_no_status(name):
    for line in (f"{name}: 7", f"{name}=7", f'"{name}": "7"', f"{name} 7 seconds"):
        assert split_retry_after(f"{_THROTTLED}\n{line}")[1] is None
        # The delay itself still counts, before or after it.
        assert split_retry_after(f"{line}\nRetry-After: 9")[1] == 9.0
        assert split_retry_after(f"Retry-After: 9; {line}")[1] == 9.0
    for error in (f"boom, {name}: 503", {**_BOOM, name: 503}):
        run = result("gemini", stdout=json.dumps({"error": error}))
        assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", None)


@pytest.mark.parametrize(
    "before", ["", " ", "\n", "(", "[", '"', "'", ",", ";", ":", "=", "<", "|"]
)
def test_a_name_that_starts_after_a_mark_is_the_name_itself(before):
    assert split_retry_after(f"slow down{before or ' '}Retry-After: 7")[1] == 7.0


_AMOUNTS = [
    *("503 ms", "503\u00a0ms", "503\u2009ms", "503\u202fms", ".503 s", "503.5 ms", "503,5 ms"),
    *("503-504 ms", "503\u2013504 ms", "503 - 504 ms", "503~504 ms", "503/504 ms", "502-503 ms"),
    *("503 to 504 ms", "503 or 504 ms", "503 and 504 ms", "503 ms-504 ms", "503 ms to 504 ms"),
    *("503 more ms", "503 additional milliseconds", "503 thousandths of a second", "503 wee ms"),
    *("5e2 ms", "0x1f7 ms", "\u00bd s", "\u0665 s", "\u0665\u0660\u0663 ms", "503 \u043c\u0441"),
    *("five hundred ms", "eighty ms", "half a second", "a few more ms", "as much as 503 ms"),
    *("503", "503.", "503)", "503-504", "503 to 504", "503, 504", "503 fortnights"),
    *("7.5 RATE_LIMITED", "503.5 overloaded", "503,5 overloaded"),  # no count and no status
]


@pytest.mark.parametrize("amount", _AMOUNTS)
def test_any_amount_that_goes_on_from_a_delay_belongs_to_it(amount):
    for start in ("7", "7s", "7 seconds", '"7"'):
        for joiner in (
            *(", ", "; ", ". ", ": ", ", plus ", "; plus ", ", + ", ", minus ", ", and ", ", or "),
            *(", to ", ", about ", ", for ", ", then ", " for ", " then ", ", and then another "),
            *(" (plus ", ", (", "</b> ", "</p>\u00a0<p>", ", \u00a0", ", +/- "),
        ):
            text = f"boom. Retry-After: {start}{joiner}{amount}"
            run = result("gemini", stdout=json.dumps({"error": text}))
            assert (text, classify(run).code) == (text, "spend_cap")
            assert (text, retry_after_seconds(run)) == (text, None)


@pytest.mark.parametrize("more", ["plus jitter", "plus HTTP 503", "+ jitter", "plus 503 jiffies"])
def test_a_delay_with_something_added_is_none(more):
    for text in (f"7s, {more}", f"7 seconds ({more})", f"7. {more}"):
        run = result("gemini", stdout=json.dumps({"error": f"boom. Retry-After: {text}"}))
        assert (classify(run).code, retry_after_seconds(run)) == ("spend_cap", None)


@pytest.mark.parametrize(
    ("clause", "code"),
    [
        *[("503 overloaded", "capacity"), ("503 Service Unavailable", "capacity")],
        *[("HTTP 503", "capacity"), ("status 503", "capacity"), ("code=503", "capacity")],
        *[("503 us-east-1 is down", "capacity"), ("503 for model a", "capacity")],
        *[("503 errors in 10 s", "capacity"), ("then HTTP 503", "capacity")],
        *[(_THROTTLED, "rate_limit"), ("60,000 tokens per minute", "rate_limit")],
        *[("0 more requests per minute", "rate_limit"), ("60 per minute", "rate_limit")],
        *[("resets in 3 minutes", "spend_cap"), ("limit 60, remaining 0", "spend_cap")],
        *[("or contact us", "spend_cap"), ("one moment please", "spend_cap")],
    ],
)
def test_what_is_no_part_of_a_delay_leaves_it_valid_and_still_counts(clause, code):
    for text in (f"7, {clause}", f"7 seconds; {clause}", f"7. {clause}", f"7</p> <p>{clause}"):
        for agent in _CLI_AGENTS:
            run = result(agent, stdout=_event(agent, {"error": f"boom. Retry-After: {text}"}))
            assert (text, classify(run).code) == (text, code)
            assert (text, retry_after_seconds(run)) == (text, 7.0)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        *[(f"wait {amount}", "spend_cap") for amount in _AMOUNTS[:4]],
        *[("wait 503-504 ms", "spend_cap"), ("wait 503\u2013504 ms", "spend_cap")],
        *[("wait 503 to 504 ms", "spend_cap"), ("wait 503 ms-504 ms", "spend_cap")],
        *[("wait 503,5 ms", "spend_cap"), ("wait 502-503 ms", "spend_cap")],
        *[("HTTP 503 - 30s elapsed", "capacity"), ("HTTP 503, 30 s elapsed", "capacity")],
        *[("503 to 504 errors", "capacity"), ("HTTP 503", "capacity")],
        ("503 us-east-1", "capacity"),
    ],
)
def test_an_amount_of_time_is_no_status_anywhere(text, code):
    assert classify(result("gemini", stdout=json.dumps({"error": f"boom. {text}"}))).code == code


# ── #115 round 6: a line is the delay's until something else is positively stated ──

# Invented words, so that no list of known ones can help.
_UNKNOWN_COMPOUNDS = [
    f"{start}{mark}{amount}"
    for start in ("7", "7s", "7 seconds", '"7s"', "503")
    for mark in (", ", "; ", ". ", " ", " (", "/", " | ", " \u2013 ", ", blorp, ", " <", "\u2028")
    for amount in (
        *("blorp 503/504 zorks", "503 zorks", "blorp 503", "blorp: 503 zorks", "blorp=503"),
        *("503..504", "blorp of 503, 504 and 505", "pocode 503", "error 503, 504 zorks"),
        "blorp \u0665 zorks",
    )
]


@pytest.mark.parametrize(
    "name", ["Retry-After: ", "retry after ", "retry_after=", "x-retry-after: "]
)
def test_rejected_delay_consumes_entire_value(name):
    for text in (*_AUDITED_COMPOUNDS, *_UNKNOWN_COMPOUNDS):
        prose, delay = split_retry_after(f"boom. {name}{text}\nnext 1")
        assert (text, delay) == (text, None)
        assert (text, re.findall(r"\d+", prose)) == (text, ["1"])


@pytest.mark.parametrize("stream", sorted(_STREAMS))
@pytest.mark.parametrize(
    ("suffix", "code", "delay"),
    [
        ("; HTTP 503", "capacity", None),
        ("; 503 overloaded", "capacity", None),
        ("; the model is overloaded", "capacity", None),
        ("; 429 requests per minute", "rate_limit", None),
        ("\nRetry-After: 0", None, 0.0),
        ("; Retry-After: 9", None, 9.0),
        ("\nunauthorized", "auth_failure", None),
        ("\ninsufficient credits", "credits_depleted", None),
    ],
)
def test_rejected_delay_preserves_independent_clause(suffix, code, delay, stream):
    code = code or ("spend_cap" if stream == "scalar_error_on_stdout" else "error")
    for text in (*_AUDITED_COMPOUNDS, *_UNKNOWN_COMPOUNDS[::20]):
        for agent in _CLI_AGENTS:
            error = f"boom. Retry-After: {text}{suffix}"
            run = result(agent, **_STREAMS[stream](agent, error))
            assert (error, classify(run).code) == (error, code)
            assert (error, retry_after_seconds(run)) == (error, delay)


@pytest.mark.parametrize(
    ("clause", "code"),
    [
        *[("HTTP/1.1 503 Service Unavailable", "capacity"), ("503 UNAVAILABLE", "capacity")],
        *[("503 Service Temporarily Unavailable", "capacity"), ("error code: 503", "capacity")],
        *[("upstream returned 503", "capacity"), ("statusCode: 503, bye", "capacity")],
        *[("gemini-2.5-pro is overloaded", "capacity"), ("slow down; HTTP 503", "capacity")],
        *[("60 RPM", "rate_limit"), ("rate limit reached for org-12", "rate_limit")],
        *[("Request ID: req_0123", "spend_cap"), ("attempt 2/10", "spend_cap")],
        # Behind another clause too, a 503 is a status only where it is stated as one.
        *[("HTTP 500, blorp 503/504 zorks", "spend_cap"), ("key 1, zorks 503", "spend_cap")],
    ],
)
def test_a_statement_behind_a_delay_leaves_it_valid(clause, code):
    for text in (f"7, {clause}", f"7 seconds; {clause}", f"7s ({clause})"):
        error = f"boom. Retry-After: {text}"
        run = result("gemini", stdout=json.dumps({"error": error}))
        # A bracket is one piece: an amount in it makes it the delay's, whatever else it states.
        delay = None if "(" in text and "zorks" in text else 7.0
        assert (error, classify(run).code) == (error, code)
        assert (error, retry_after_seconds(run)) == (error, delay)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("please retry after the rate limit resets in 30 seconds", "rate_limit"),
        ("please retry after a while, 503 overloaded", "capacity"),
        ("please retry after blorp 503/504 ms", "spend_cap"),
        ("please retry after about 503 zorks", "spend_cap"),
    ],
)
def test_words_after_the_name_are_a_statement_unless_an_amount_follows(text, code):
    run = result("gemini", stdout=json.dumps({"error": text}))
    assert (classify(run).code, retry_after_seconds(run)) == (code, None)


# ── #115 round 7: a line is read whole, and a clause needs no blank before it ──


@pytest.mark.parametrize("stream", sorted(_STREAMS))
@pytest.mark.parametrize("blank", ["", " "])
@pytest.mark.parametrize(
    ("delay", "clause", "code", "waits"),
    [
        ("7s", "HTTP 503", "capacity", []),
        ("7s", "429 requests per minute", "rate_limit", [7.0]),
        ("7s, jitter 503/504 ms", "HTTP 503", "capacity", []),
        ("7s, jitter 503/504 ms", "429 requests per minute", "rate_limit", [1.875, 3.75, 7.5]),
        ("7s, jitter [503, 504] ms", "429 requests per minute", "rate_limit", [1.875, 3.75, 7.5]),
    ],
)
@pytest.mark.parametrize("agent", _CLI_AGENTS)
def test_a_clause_is_dispatched_alike_with_and_without_a_blank(
    tmp_path, monkeypatch, sleeps, jitter, agent, delay, clause, code, waits, blank, stream
):
    streams = _STREAMS[stream](agent, f"boom. Retry-After: {delay};{blank}{clause}")
    adapter, calls = _adapter(monkeypatch, agent, **streams)
    outcome = _single(adapter).dispatch(_task(tmp_path, agent))
    assert (len(calls), sleeps) == (len(waits) + 1, waits)
    assert outcome.fallback["primary_reason"] == classify(result(agent, **streams)).code == code
    assert retry_after_seconds(outcome) == (7.0 if delay == "7s" else None)


@pytest.mark.parametrize("mark", [*";,.:!?|&<([{)]}\"'`", "\u2014", "\u2026", "...", ")."])
def test_any_mark_starts_a_clause_with_or_without_a_blank(mark):
    for delay, seconds in (("7s", 7.0), ("7 seconds", 7.0), ("7s, jitter 503/504 ms", None)):
        for clause, code in (
            *(("HTTP 503", "capacity"), ("503 Service Unavailable", "capacity")),
            *(("503 overloaded", "capacity"), ("status 503", "capacity")),
            *(("429 requests per minute", "rate_limit"), ("slow down", "spend_cap")),
            ("503 ms", "spend_cap"),
        ):
            for blank in ("", " "):
                text = f"boom. Retry-After: {delay}{mark}{blank}{clause}"
                run = result("gemini", stdout=json.dumps({"error": text}))
                expected = None if clause == "503 ms" else seconds
                assert (text, classify(run).code) == (text, code)
                assert (text, retry_after_seconds(run)) == (text, expected)


@pytest.mark.parametrize("text", ["7,503 overloaded", "7.503 overloaded", "7:503 overloaded"])
def test_a_mark_inside_a_number_starts_no_clause(text):
    run = result("gemini", stdout=json.dumps({"error": f"boom. Retry-After: {text}"}))
    assert retry_after_seconds(run) != 7.0
    assert split_retry_after(f"Retry-After: {text}")[0].split() == []


@pytest.mark.parametrize("stream", sorted(_STREAMS))
@pytest.mark.parametrize(
    ("text", "code", "delay"),
    [
        ('7s, jitter {"low": 503, "high": 504} ms', None, None),
        ('7s, jitter [{"low": 503}, {"high": 504}] ms', None, None),
        ('7s, {"low": 1} 503 ms', None, None),
        ('7s, jitter [503, 504] ms {"code": 503}', "capacity", None),
        ('7 {"code": 503}', "capacity", 7.0),
        ('7 {"message": "HTTP 503"}, slow down', "capacity", 7.0),
        ('7 ["slow down"]', None, 7.0),
    ],
)
def test_json_in_a_line_does_not_cut_it(text, code, delay, stream):
    code = code or ("spend_cap" if stream == "scalar_error_on_stdout" else "error")
    for agent in _CLI_AGENTS:
        run = result(agent, **_STREAMS[stream](agent, f"boom. Retry-After: {text}"))
        assert (classify(run).code, retry_after_seconds(run)) == (code, delay)


def test_the_decoder_keeps_a_line_whole():
    """Each document is decoded on its own, and the line around it is still one text."""
    found = normalize_diagnostic('a ["b", [1]] c {"d": "e"} f\n["g\\nh"] i')
    assert not found.opaque
    assert found.strings[0].count("\n") == 1
    assert [line.split()[::2] for line in found.strings[0].splitlines()] == [
        ["a", "c", "f"],
        ["\ufffc"],
    ]
    assert {"b", "1", "e", "g\nh"} <= set(found.strings)


@pytest.mark.parametrize(
    ("clause", "code"),
    [
        *[("503 error", "capacity"), ("503 (error)", "capacity")],
        *[("got a 503 error from gemini-2.5-pro", "capacity")],
        *[("503 error. Try again in 10 s", "capacity"), ("503 error; 4 ms", "capacity")],
        *[(f"503 {word}: 4 ms", None) for word in ("error", "(error", "- error")],
        *[(f"503 error {word} 4 ms", None) for word in ("of", "at most", "plus or minus")],
        # Nor is a number with the phrase of another status.
        *[("jitter 503 processing", None), ("503 OK", None), ("500 Internal Server Error", "")],
        *[("503 (error) \u00b1 4", None), ("503 (\u00b1 4 ms error)", None)],
        *[(f"{status} \u00b1 4 ms", None) for status in ("HTTP 503", "503 (capacity", "code 503")],
    ],
)
def test_an_error_with_an_amount_is_a_margin_and_no_status(clause, code):
    for text in (f"7s, {clause}", f"7s;{clause}"):
        run = result("gemini", stdout=json.dumps({"error": f"boom. Retry-After: {text}"}))
        assert (text, classify(run).code) == (text, code or "spend_cap")
        assert (text, retry_after_seconds(run)) == (text, None if code is None else 7.0)


# ── #115 round 8: the whole value is read before any of it is evidence ──

_MARGIN = "error margin of measurement under normal conditions"
# Each is one value that is no delay, whatever is nested in it.
_OWNED_VALUES = [
    # Round 7 audit, blocker 1: JSON.
    '7s, jitter [503, {"max":504}] ms',
    '7s, jitter [503,504,{"unit":"ms"}]',
    '7s, jitter {"min":503,"max":504,"unit":"ms"}',
    # Blocker 2: the annotation of what looks like a status.
    "7s, jitter 503 (error -4 ms)",
    "7s, jitter 503 (error .4 ms)",
    "7s, jitter 503 (error = \u00bd ms)",
    f"7s, jitter 503 ({_MARGIN} \u00b1 4 ms)",
    # Round 8 audit, blocker 1: a word in JSON text that names a class, before the amount.
    '7s, jitter {"message":"rate limit [503, 504] ms"}',
    '7s, jitter {"message":"rate limit: [503, {\\"max\\":504}] ms"}',
    '7s, jitter {"message":"overloaded, jitter [503, 504] ms"}',
    # Blocker 2: an amount glued to a word, a delay inside of the bracket, a class in it.
    "7s, jitter 503 (error margin-4ms)",
    "7s, jitter 503 (error (margin-4ms))",
    "7s, jitter 503 (error (\u03944ms))",
    "7s, jitter 503 (error margin (Retry-After: 3s): -4 ms)",
    "7s, jitter 503 (error \u00b1 4 ms (Retry-After: 3s))",
    "7s, jitter 503 (error margin under rate limit \u00b1 4 ms)",
    # Round 9 audit, blocker 1: a number that only looks valid once it is rewritten, and an
    # amount that another field of the object seems to explain.
    '7s, jitter {"message":"rate limit (Retry-After: \\u00bd)"}',
    '7s, jitter {"message":"overloaded (Retry-After: \\u00bd)"}',
    '7s, jitter {"message":"rate limit","jitter":"again in 4 ms"}',
    '7s, jitter {"message":"overloaded","jitter":"again in 4 ms"}',
    # Blocker 2: a value that begins with a bracket, and a bracket in quotes.
    "(7s, jitter 503 (error \u00b1 4 ms); Retry-After: 3s)",
    "7s, jitter 503 (error margin (Retry-After: \u00bd))",
    '7s, jitter 503 (error margin-4ms, "(", HTTP 503)',
    '7s, jitter 503 (error margin-4ms, "(", rate limit)',
    # Round 10 audit, blocker 1: a statement behind the amount, and a field whose name is lost
    # in an array or in quotes.
    '7s, jitter {"message":"(try again in 4 ms; rate limit)"}',
    '7s, jitter {"message":"(try again in 4 ms; overloaded)"}',
    '7s, jitter {"message":"\\"try again in 4 ms; rate limit\\""}',
    '7s, jitter {"message":"rate limit","jitter":["resets in 4 ms"]}',
    '7s, jitter {"message":"overloaded","jitter":"\\"resets in 4 ms\\""}',
    # Blocker 2: a blank behind the opening quote.
    '(7s; " text )"; Retry-After: 3s)',
    '7s, jitter 503 (error margin-4ms, " here (", HTTP 503)',
    '7s, jitter 503 (error margin-4ms, " here (", rate limit)',
    '7s, jitter 503 (error " here )", rate limit; 4 ms)',
]
_MORE_OWNED_VALUES = [
    # Other JSON: nested, escaped, over several lines, as text in JSON.
    '7s, jitter [503, 504, "ms\\n"]',
    '7s, jitter [{"min":503},{"max":504}]',
    '7s, jitter [[503, {"a": [{"b": 504}]}], {"c": {"d": [505]}}] ms',
    '7s, jitter {"m\\u0069n":503,"max":504}',
    '7s, jitter {"note":"{\\"min\\":503}"}',
    '7s, jitter {\n  "min": 503,\n  "max": 504\n}',
    '7s, jitter {"value":503}, about',
    '7s, jitter {"spread":1e999}',
    # A code or a message beside an amount, or with one attached.
    '7s, jitter {"code":503,"max":504}',
    '7s, jitter {"code":503,"unit":"s"}',
    '7s, jitter [503, {"code":503}]',
    '7s, jitter {"code":503} ms',
    '7s, jitter {"code":503} \u00b1 4 ms',
    '7s, jitter {"message":"503 (error -4 ms)"}',
    '7s, jitter {"message":"attempt 2, jitter 503/504 ms"}',
    '7s, jitter {"message":"HTTP 500, jitter 503/504 ms"}',
    # The value itself is an object.
    '{"code":503}',
    '["503 overloaded"]',
    # Brackets that are no JSON.
    "7s, jitter {503,504} ms",
    "7s, jitter {'min': 503, 'max': 504, 'unit': 'ms'}",
    "7s, jitter {low: 503, high: 504}",
    "7s, jitter [HTTP 503, 504] ms",
    "7s, jitter (503 \u00b1 4) ms",
    "7s, jitter (503 ms, at capacity)",
    # Annotations: other signs, numbers of other scripts, nested, quoted, on another line.
    *(
        f"7s, jitter 503 (error {margin})"
        for margin in (
            *(
                "\u22124 ms",
                "~4ms",
                "\u2248 0.4 ms",
                "-4/+5 ms",
                "+/- 4ms",
                "[\u22124, +4] ms",
                "4%",
            ),
            *(
                "\u2074 ms",
                "\u2463 ms",
                "\u56db ms",
                "four ms",
                "\u03c3=4",
                "\u00b1 \u03c3",
                "\u2213 little",
            ),
            *(
                "; \u00b1 4 ms",
                ". 4 ms",
                ", 4 ms",
                '")" \u00b1 4 ms',
                "\n\u00b1 4 ms",
                "(so (far)), 4 ms",
            ),
            *(
                "(nested (deep [\u00b1 4 ms]))",
                "interval at a level of 95%, \u00b1 4 ms",
                "x" * 5000 + " 4",
            ),
        )
    ),
    "7s, jitter 503 (error [so, 4 ms",
    '7s, jitter 503 (error ")", 4 ms)',
    # A number of another script alone, without a unit or a sign.
    *(f"7s, jitter 503 (error {number})" for number in "\u00bd\u2074\u2463\u2163\u56db\u0664"),
    "7s, jitter 503 (error-4)",
    "7s, jitter 503 (mean) \u00b1 5 ms",
    "7s, jitter 503(estimated) 504 ms",
    "7s, jitter 503 error margin 4 ms",
    "7s, jitter 503 error, -4 ms",
    "7s, jitter 503 overloaded by 4 ms",
    "7s, jitter HTTP 503 (error -4 ms)",
    "7s, jitter HTTP 503/504 ms",
    "7s, jitter HTTP 503 to 504 ms",
    "7s, jitter status 503 (error -4 ms)",
    "7s, jitter n=503",
    # Round 9. JSON text with a class before, behind or beside the amount, at any level.
    '7s, jitter {"message":"HTTP 503, margin-4ms"}',
    '7s, jitter {"message":"[503, 504] ms, rate limit"}',
    '7s, jitter {"error":{"type":"overloaded_error","message":"spread 503/504 ms"}}',
    '7s, jitter {"message":"429 requests per minute","spread":"4 ms"}',
    '7s, jitter ["rate limit", ["HTTP 503", ["\\u00bd"]]]',
    '7s, jitter {"message":"{\\"error\\":\\"rate limit [503, 504] ms\\"}"}',
    '7s, jitter {"message":"failed: {\\"error\\":\\"overloaded \\\\u00b1 4 ms\\"}"}',
    '7s, jitter {"message":"rate limit \\u005b503, 504\\u005d ms"}',
    '7s, jitter {"message":"rate limit\\n4 ms"}',
    '7s, jitter {"message":"overloaded (Retry-After: 3s) \\u00b1 4 ms"}',
    '7s, jitter {"message":"overloaded. Retry-After: 3 ms"}',
    '7s, jitter {"code":503}, 4 ms',
    # A bracket with a class or a delay in it, before or behind the amount.
    *(
        f"7s, jitter 503 ({inside})"
        for inside in (
            *(
                "error margin4ms",
                "error tol.4ms",
                "error drift_4",
                "error \u03b44",
                "error org-4ms",
            ),
            *(
                "error, margin-4 (so far)",
                "rate limit, 4 ms",
                "\u00b1 4 ms, HTTP 503",
                "error, b 2",
            ),
            *(
                "error (Retry-After: 3s) 4 ms",
                "error Retry-After: 3s \u00b1 4 ms",
                "error x4 tokens",
            ),
            *("error [Retry-After: 3s, 4 ms]", "error (Retry-After: 3 ms)", "Retry-After: soon"),
            *("error {retry_after=3} [(x-retry-after: 3)] \u22124 ms", "error again in 4 ms"),
        )
    ),
    "7s, jitter (HTTP 500, blorp 503/504 zorks)",
    "7s (Retry-After: 3s), jitter 503/504 ms",
    "7s, jitter under rate limit \u00b1 4 ms",
    "7s, jitter 503 error, 4 ms",
    "7s, jitter 503 error, (\u00b1 4 ms)",
    "7s, 503 margin-4ms is down",
    '7s, jitter 503 (error "x)", 4 ms)',
    # Each of these is refused by one rule only.
    "7s, jitter HTTP 503 (rate limit, org-4ms)",
    "7s, jitter HTTP 503 (rate limit, margin-4)",
    "7s, jitter 503 (error, Retry-After: rate limited)",
    "7s, jitter 503 (error [so; 4 ms",
    '7s, jitter 503 (error ")"; 4 ms)',
    "7s, again in 4 ms",
    # Round 10. The value is a piece from its first character on.
    *(f"{a}7s, jitter 503/504 ms; Retry-After: 3s{b}" for a, b in ("[]", "{}", '""', "''", "``")),
    *(f"{before}(7s; Retry-After: 3s)" for before in ("(", "~", "about ", "\u2248")[1:]),
    "((7s, jitter 503 (error \u00b1 4 ms)); Retry-After: 3s)",
    "\uff087s, jitter 503 (error \u00b1 4 ms); Retry-After: 3s, please\uff09",
    "7s, jitter 503 \u3010error margin-4ms, HTTP 503\u3011",
    "(7s; HTTP 503)",
    '"7s; rate limit"',
    # Quotes hide a bracket that opens as well as one that closes.
    *(
        f"7s, jitter 503 (error margin-4ms, {quoted}, {stated})"
        for quoted in ("'('", "`(`", '"(("', '" ( "', '"a (b"', '")", "("', "\u201c(\u201d", "[")
        for stated in ("HTTP 503", "rate limit")
    ),
    '7s, jitter 503 (error margin-4ms"(", HTTP 503)',
    *(f"7s, jitter 503 (error {quoted}; 4 ms)" for quoted in ("')'", 'x")"', "\u201c)\u201d")),
    # A quoted text and an object that is no JSON are read like a bracket and like JSON.
    '7s, jitter "rate limit; 4 ms"',
    "7s, jitter 'HTTP 503; margin-4ms'",
    "7s, jitter {'message': 'rate limit', 'jitter': 'again in 4 ms'}",
    "7s, jitter {'message': 'rate limit', 'jitter': 'limit 4'}",
    # Only a statement in front of it, in its own clause, explains an amount of time, and a
    # label only the number of a clause that it begins.
    *(
        f'7s, jitter {{"message":"rate limit","jitter":"{amount}"}}'
        for amount in (
            *("try again in 4 ms", "resets in 4 ms", "after 4 ms", "after 4 retries", "limit 4"),
            *("attempt 4", "4 tokens", "\\u00bd", "rate \\u2163"),
        )
    ),
    '7s, jitter {"message":"overloaded, jitter after 4 ms"}',
    '7s, jitter {"message":"HTTP 503. Jitter: try again in 4 ms"}',
    '7s, jitter {"message":"overloaded","used":"\\u00bd"}',
    '7s, jitter {"message":"failed: {\\"error\\":\\"rate limit\\",\\"x\\":\\"after 4 ms\\"}"}',
    "7s, jitter 503 (error limit 4)",
    "7s, jitter limit 4",
    "7s (try again in 4 ms)",
    "7s, jitter (x4 requests per minute)",
    "7s, jitter (margin-4 requests per minute)",
    "7s, jitter (limit 4)",
    "7s, jitter org-12",
    # An amount in a bracket or in JSON directly behind a comma goes on, like one without.
    "7s, jitter 503 error, (4 ms)",
    "7s, jitter 503 error, [4]",
    "7s, jitter HTTP 503%",
    # Round 11. No wrap takes an amount away from the word in front of it, nor does a statement
    # behind it, at any level: a bracket, quotes, an array, JSON text, a key that says nothing.
    *(
        f"7s, jitter {{0}}{amount}; {stated}{{1}}".format(*pair)
        for amount in ("resets in 4 ms", "try again in 4 ms", "limit 4", "after 4 ms")
        for stated in ("rate limit", "HTTP 503")
        for pair in ("()", "[]", '""', ["([", "])"])
    ),
    *(
        f'7s, jitter {{"message":"rate limit","jitter":{field}}}'
        for field in (
            *('[["resets in 4 ms"]]', '["busy","try again in 4 ms"]', '{"":"resets in 4 ms"}'),
            *('{"\ufffc":["limit 4"]}', '{"limit":4}', '{"resets in 4 ms":null}', '["\\u00bd"]'),
            *('"[\\"limit 4\\"]"', '"\\"\\\\\\"limit 4\\\\\\"\\""', '"(limit 4; HTTP 503)"'),
            # Nor does an identifier or a valid delay between them.
            *('"gpt-4o resets in 4 ms"', '"retry after 3 s for limit 4"'),
        )
    ),
    '7s, jitter ["rate limit","resets in 4 ms"]',
    '7s, jitter {"message":"rate limit","\ufffc spread":["limit 4"]}',
    '7s, jitter {"message":"Try again in 4 ms. The model is overloaded."}',
    # A bracket too many extends a piece and never cuts it, in whatever quotes it is.
    *(
        f"(7s; {left}{text}){right}; Retry-After: 3s)"
        for left, right in (
            '""',
            "''",
            "``",
            "\u201c\u201d",
            ["''", "''"],
            ["&quot;"] * 2,
            ['x"', '"'],
        )
        for text in ("text ", " text ", " it is a) ")
    ),
    '(7s; " a )", " ( b"; Retry-After: 3s)',
    "(7s; a) first; Retry-After: 3s)",
    "[7s; ' text ]'; Retry-After: 3s]",
    *(
        f"7s, jitter 503 (error margin-4ms, {opened}, {stated})"
        for opened in (
            "' here ('",
            'x" here ("',
            "\uff02 (\uff02",
            '" , "("',
            "[x",
            '" a (", " b ("',
        )
        for stated in ("HTTP 503", "rate limit", "Retry-After: 3s, HTTP 503")
    ),
    '7s, jitter 503 (error x" here )", rate limit; 4 ms)',
    '7s, jitter {"message":"503 (error \\" here )\\", rate limit; 4 ms)"}',
    '7s, jitter 503 (error " here\n)", rate limit; 4 ms)',
    '(7s")", "("; HTTP 503)',
    "(7s; \u201c)\u201d, \u201c(\u201d; HTTP 503)",
    # A closing quote with a blank behind it opens no text that could hide a bracket.
    '7s, jitter 4 ms." {503 "(" \n503 zorks}',
    # One that never closes holds the rest of its line, also behind one inside of it that does.
    # The line goes on behind a bracket that ends on the next one.
    "7s, jitter {4 ms, (x\n), Retry-After: 3s (y)",
    "7s, jitter ((a (b)\n) 503 zorks",
    # A word is in front of a number also when it is wrapped itself.
    *(
        f"7s, {word} {amount}"
        for word in ('"jitter"', "(jitter)", '{"jitter":null}', '["jitter"]')
        for amount in ("limit 4", "(resets in 4 ms)", '["limit 4"]')
    ),
    '7s ["rate limit","(jitter) resets in 4 ms"]',
    "7s, jitter 503 (error (so far), rate limit; 4 ms",
    "7s, jitter {503 (error ± 4 ms\n), margin-4ms",
]
_NO_SECONDS = [
    *("\u00bd", "\u2074", "\u2463", "\u2163", "\u56db", "\u0664", "\uff14", "3\u00bd", "3 \u017f"),
    *(
        "3%",
        "3\u00b0",
        "3 ms",
        "-3",
        "\u22123",
        "+3",
        ".5",
        "3/4",
        "3-4",
        "3,5",
        "1e3",
        "~3",
        "soon",
    ),
]
_CLASS_WORDS = ("rate limit", "overloaded", "HTTP 503")
_ALL_AGENTS = [*_CLI_AGENTS, "ollama"]
_PER_MINUTE = "429 requests per minute"
_KEY = "fake-key-0"
_LIMIT_WORDS = re.compile(r"limit|429|per minute")


def _without_throttle(value, code, on_stdout):
    """The class beside a rejected value with no independent throttle. A limit in the value is
    no evidence of a throttle, but it still closes the lane, as any limit anywhere does. A
    crash that says nothing else on stderr is no reported error."""
    if _LIMIT_WORDS.search(value):
        return "spend_cap"
    return code or ("spend_cap" if on_stdout else "error")


@pytest.mark.parametrize("stream", sorted(_STREAMS))
@pytest.mark.parametrize("value", [*_OWNED_VALUES, "7s, jitter 503/504 ms"])
@pytest.mark.parametrize("agent", _ALL_AGENTS)
def test_nothing_in_a_rejected_value_is_evidence(
    tmp_path, monkeypatch, sleeps, jitter, agent, value, stream
):
    for text, code, waits in (
        (f"boom. Retry-After: {value}", None, []),
        (f"{_PER_MINUTE}. Retry-After: {value}", "rate_limit", [1.875, 3.75, 7.5]),
        (f"boom. Retry-After: {value}; {_PER_MINUTE}", "rate_limit", [1.875, 3.75, 7.5]),
        (f"boom. Retry-After: {value};{_PER_MINUTE}", "rate_limit", [1.875, 3.75, 7.5]),
        (f"boom. Retry-After: {value};HTTP 503", "capacity", []),
    ):
        sleeps.clear()
        streams = _STREAMS[stream](agent, text)
        adapter, calls = _adapter(monkeypatch, agent, **streams)
        outcome = _single(adapter).dispatch(_task(tmp_path, agent, _KEY))
        assert (text, len(calls), sleeps) == (text, len(waits) + 1, waits)
        assert (text, retry_after_seconds(outcome)) == (text, None)
        if not waits:
            code = _without_throttle(value, code, "stdout" in streams)
        assert (text, classify(outcome).code) == (text, code)


@pytest.mark.parametrize("value", _MORE_OWNED_VALUES, ids=lambda value: ascii(value)[1:60])
def test_a_value_is_owned_however_it_is_written(value):
    for name in ("Retry-After: ", "retry_after=", "x-retry-after: ", "retry-after-ms: "):
        for suffix, code in (
            ("", None),
            (f"; {_PER_MINUTE}", "rate_limit"),
            ("\nHTTP 503", "capacity"),
        ):
            text = f"boom. {name}{value}{suffix}"
            for stream in _STREAMS:
                run = result("gemini", **_STREAMS[stream]("gemini", text))
                run.error = "exit=1"
                expected = code
                if code != "rate_limit":
                    expected = _without_throttle(value, code, stream == "scalar_error_on_stdout")
                assert (text, classify(run).code) == (text, expected)
                assert (text, retry_after_seconds(run)) == (text, None)


@pytest.mark.parametrize("stated", _CLASS_WORDS)
@pytest.mark.parametrize("amount", ["try again in 4 ms", "resets in 4 ms", "limit 4", "after 4 ms"])
def test_only_what_is_in_front_explains_a_number(amount, stated):
    """The same words in both orders: behind the statement the amount is explained, in front of
    it never. And a field of its own is judged alike however its value is wrapped."""
    explained = f"{stated}, {amount}" if amount[0] in "tl" else f"{stated} {amount}"
    for text, delay in ((explained, 7.0), (f"{amount}; {stated}", None)):
        for value in ({"message": text}, {"message": json.dumps(text)}, [{"error": [text]}]):
            prose, seconds = stated_evidence(f"boom. Retry-After: 7s {json.dumps(value)}")
            assert (value, seconds, stated in prose) == (value, delay, delay is not None)
    for value in (amount, [amount], [[amount], None], json.dumps(amount), json.dumps([amount])):
        text = "7s " + json.dumps({"message": stated, "jitter": value})
        prose, seconds = stated_evidence(f"boom. Retry-After: {text}")
        assert (text, seconds, stated in prose) == (text, None, False)


@pytest.mark.parametrize("number", _NO_SECONDS)
def test_a_nested_delay_is_judged_by_what_was_written(number):
    """The number itself has to be a delay, not what is left of it after a rewrite."""
    assert parse_delay(number) is None
    for name in ("Retry-After: ", "retry_after=", "x-retry-after: "):
        nested = f"{name}{number}"
        for value in (
            *(f"7s, jitter 503 (error {nested})", f"7s; HTTP 503 (margin ({nested}))"),
            *("7s " + json.dumps({"message": f"{word} ({nested})"}) for word in _CLASS_WORDS),
            *("7s " + json.dumps({"message": word, "x": [nested]}) for word in _CLASS_WORDS),
            "7s " + json.dumps({"code": 503, "retry_after": number}, ensure_ascii=False),
        ):
            prose, delay = stated_evidence(f"boom. Retry-After: {value}")
            assert (value, delay) == (value, None)
            assert (value, re.findall(r"[0-9]|rate|over", prose)) == (value, [])
    # A valid one, in the same places, takes nothing from what is stated there.
    for value in ("7s; HTTP 503 (Retry-After: 3 s)", '7s {"message":"HTTP 503 (retry_after=3)"}'):
        prose, delay = stated_evidence(f"boom. Retry-After: {value}")
        assert (value, delay, "HTTP 503" in prose) == (value, 7.0, True)


@pytest.mark.parametrize("value", [*_OWNED_VALUES, *_MORE_OWNED_VALUES[:18]])
def test_openrouter_owns_the_whole_value_too(tmp_path, monkeypatch, value):
    """A parsed body, and the body of an HTTP error as JSON and as text. This harness has no
    process output to vouch for it, so a throttle is never retried."""
    for prefix, suffix, code in (
        *(("boom. ", "", "spend_cap"), (f"{_PER_MINUTE}. ", "", "spend_cap")),
        *(("boom. ", f"; {_PER_MINUTE}", "spend_cap"), ("boom. ", ";HTTP 503", "capacity")),
    ):
        body = {"error": {"message": f"{prefix}Retry-After: {value}{suffix}"}}
        text = body["error"]["message"].encode()
        for reply in ({"body": body}, {"raw": json.dumps(body).encode()}, {"raw": text}):
            outcome = _openrouter(monkeypatch, tmp_path, key=_KEY, **reply)
            expected = _without_throttle(value, code, True)
            assert (value, _class(outcome)) == (value, expected)
            assert retry_after_seconds(outcome) is None


@pytest.mark.parametrize("stream", sorted(_STREAMS))
@pytest.mark.parametrize(
    ("text", "code", "delay"),
    [
        ('7 {"code":503}', "capacity", 7.0),
        ('7;{"code":503}; 4 files', "capacity", 7.0),
        ('7 {"code":503,"message":"busy","request_id":"req_0123"}', "capacity", 7.0),
        ('7 {"type":"error","error":{"type":"overloaded_error"}}; 4 files', "capacity", 7.0),
        ('7 {"message":"gemini-2.5-pro is overloaded. Try again in 10 s"}', "capacity", 7.0),
        ('7 {"message":"{\\"error\\":{\\"code\\":503}}"}', "capacity", 7.0),
        # JSON text in JSON text: the code is found below two levels of quoting.
        ("7 " + json.dumps({"message": json.dumps({"error": '{"code":503}'})}), "capacity", 7.0),
        ("7 {'code': 503, 'message': 'busy'}", "capacity", 7.0),
        ('7s, jitter [503, 504] ms {"code":503}', "capacity", None),
        # The usual bodies of two providers, with counts, limits and identifiers in them.
        (
            '2 {"error":{"message":"Rate limit reached for gpt-4o in organization org-a1 on tokens '
            "per min (TPM): Limit 30000, Used 29000, Requested 2000. Please try again in 2s."
            '","code":"rate_limit_exceeded"}}',
            "rate_limit",
            2.0,
        ),
        (
            '2 {"error":{"type":"rate_limit_error","message":"This request would exceed the rate '
            "limit for your workspace (00000000-0000-4000-8000-000000000000) of 40,000 input "
            'tokens per minute."}}',
            "rate_limit",
            2.0,
        ),
        # Neither a statement nor an amount: the delay counts, and the object states nothing.
        ('7 ["slow down"]', None, 7.0),
        ('7 {"detail":"503 overloaded"}', None, 7.0),
        ('7 {"subtype":"error detail","code":503}', None, 7.0),
        ('7 {"retry_after":9}', None, 7.0),
        # Statuses that contain an amount which something explains.
        ("7s; HTTP 503 after 3 retries", "capacity", 7.0),
        ("7s; 503 error after 3 retries", "capacity", 7.0),
        ("7s; 503 errors in 10 s", "capacity", 7.0),
        ("7s; HTTP 503 (Retry-After: 9)", "capacity", 7.0),
        ("7s; HTTP 503 (rate limit reached for org-12, Retry-After: 9)", "rate_limit", 7.0),
        ('7 {"message":"overloaded. Please retry after 9 seconds."}', "capacity", 7.0),
        ('7 {"code":503,"model":"gpt-4o","retry_after":9}', "capacity", 7.0),
        ("7s; HTTP 503 from upstream 10.0.0.1", "capacity", 7.0),
        ("7s; rate limit of 60 reached", "rate_limit", 7.0),
        ("7 {'code': 503}; 4 files", "capacity", 7.0),
        # A delay inside of a bracket is not the delay of the line, also not if that is none.
        ("7s, jitter 503/504 ms; HTTP 503 (Retry-After: 9)", "capacity", None),
        ("7s (Retry-After: 9)", None, 7.0),
        ("7s; HTTP 500 (Retry-After: 503)", None, 7.0),
        ("0; HTTP 503", "capacity", 0.0),
        # Behind a delay, a number that is only labeled is no status, nor is one in a margin.
        ("7s, attempt 503", None, 7.0),
        ('7s; HTTP 500, jitter [503, {"max":504}] ms', None, 7.0),
        ("7s; HTTP 500; jitter 503 (overloaded, margin-4ms)", None, 7.0),
        ("7s; HTTP 500, jitter 503 (error -4 ms)", None, 7.0),
        # Quoted values and texts, and an object that is no JSON.
        ('"7"; HTTP 503', "capacity", 7.0),
        ('"7": HTTP 503', "capacity", 7.0),
        ("'7 seconds', message: \"503 Service Unavailable\"", "capacity", 7.0),
        ("7s. It's the server's fault: HTTP 503", "capacity", 7.0),
        ('7s; HTTP 503 "upstream (eu)" closed (busy)', "capacity", 7.0),
        ('7 {"message":"Retry-After: 7. 503 overloaded"}', "capacity", 7.0),
        ('7 {"error":{"message":"Overloaded, please try again in 10 s"}}', "capacity", 7.0),
        ("7 {'code': 500, 'message': 'Overloaded, please try again in 10 s'}", "capacity", 7.0),
        # A label begins its clause behind any mark.
        *(
            (f"7{mark}limit 60, remaining 0", "spend_cap", 7.0)
            for mark in (" - ", ": ", " because ")
        ),
        ("7s (attempt 2 of 5); HTTP 503", "capacity", 7.0),
        # Round 11. A field that states something, or that has no value, claims no other number.
        ('7 {"error":{"code":503},"rate_limit":{"limit":60}}', "spend_cap", 7.0),
        ('7 {"code":503,"retry_after":null}', "capacity", 7.0),
        ('7 {"errors":[{"code":503,"attempt":2}]}', "capacity", 7.0),
        ('7 {"error":["HTTP 503 (Service Unavailable)"],"request_id":"req_01"}', "capacity", 7.0),
        ('7s. API Error: {"error":{"code":503},"request_id":"req_0123"}', "capacity", 7.0),
        ('7 {"message":"Request failed. Attempt 2 of 5. HTTP 503"}', "capacity", 7.0),
        ("7s; upstream returned 503 (attempt 2 of 5)", "capacity", 7.0),
        # Nor does a word behind the statement, or a bracket that was cut off.
        ("7s; HTTP 503 from upstream (attempt 2 of 5)", "capacity", 7.0),
        ('7 {"message":"503 error from gemini-2.5-pro (request id: req_01)"}', "capacity", 7.0),
        ("7s; HTTP 503 (busy) (attempt 2 of 5)", "capacity", 7.0),
        ("7s. The model is overloaded (after 3 retries", "capacity", 7.0),
        # Quoted brackets, odd ones and a bracket that never closes, all without an amount.
        ('7s; HTTP 503 (busy, " here )", closed); slow down', "capacity", 7.0),
        ('7s; HTTP 503 (busy, " here (", closed); 4 files', "capacity", 7.0),
        ("7s; HTTP 503 (busy (eu); slow down", "capacity", 7.0),
        ("7s; HTTP 503 (a) first, b) next", "capacity", 7.0),
        ("7 (maximum)\n1) HTTP 503", "capacity", 7.0),
        ('7s." HTTP 503 (busy)', "capacity", 7.0),
    ],
)
def test_what_states_something_beside_a_delay_still_counts(text, code, delay, stream):
    code = code or ("spend_cap" if stream == "scalar_error_on_stdout" else "error")
    for agent in _ALL_AGENTS:
        run = result(agent, **_STREAMS[stream](agent, f"boom. Retry-After: {text}"))
        run.error = "exit=1"
        assert (classify(run).code, retry_after_seconds(run)) == (code, delay)


@pytest.mark.parametrize(
    ("value", "code"),
    [
        (f'7s, jitter [503, {{"note":"{_CAP}"}}] ms', "spend_cap"),
        ('7s, jitter {"min":503,"note":"insufficient credits"}', "credits_depleted"),
        ('7s, jitter {"min":503,"note":"unauthorized"}', "auth_failure"),
        ('7s, jitter {"min":503,"note":"check your quota"}', "spend_cap"),
        # A repeated key hides a value, so nothing in the text can be trusted.
        ('7s, jitter {"min":503,"min":504}', "spend_cap"),
        ('7s, jitter [503, {"a":{"min":503,"min":504}}]', "spend_cap"),
        # A document that is not JSON, and one that is nested too deep.
        ('7s, jitter {"min":503, "max', "spend_cap"),
        ("7s, jitter " + '{"a":' * 80 + "503" + "}" * 80, "spend_cap"),
    ],
    ids=["cap", "credits", "auth", "quota", "repeated", "repeated_inside", "broken", "deep"],
)
def test_a_rejected_value_can_still_rule_a_retry_out(value, code):
    for agent in _ALL_AGENTS:
        for stream in _STREAMS:
            text = f"{_PER_MINUTE}. Retry-After: {value}"
            assert classify(result(agent, **_STREAMS[stream](agent, text))).code == code


@pytest.mark.parametrize(
    "value", [*_OWNED_VALUES, *_MORE_OWNED_VALUES], ids=lambda value: ascii(value)[1:60]
)
def test_a_rejected_value_states_nothing_at_all(value):
    """Apart from any class: not one word that names a class, and no number, gets through."""
    for suffix, stated in (("", ""), ("\nHTTP 503", "503"), (f"\n{_PER_MINUTE}", "per minute")):
        prose, delay = stated_evidence(f"boom. Retry-After: {value}{suffix}")
        found = re.findall(r"[0-9]+|rate limit|per minute|overloaded|capacity|is down", prose)
        assert (delay, [word for word in found if word != "429"]) == (None, [stated] * bool(stated))


def test_an_owned_document_is_never_walked_for_evidence():
    """``owned`` names documents by their order in the text, over several delays and lines."""
    text = "\ufffc a. Retry-After: 7, b \ufffc ms \ufffc; HTTP 503 \ufffc\n\ufffc Retry-After: \ufffc\n\ufffc"
    values = [
        {"code": 503},
        [503],
        {"code": 503},
        {"message": "busy"},
        {"n": 1},
        {"code": 503},
        [7],
    ]
    prose, delay, owned = split_delays(text, values)
    assert (delay, sorted(owned)) == (None, [1, 5])
    assert prose.count("\ufffc") == len(values) - len(owned)
    assert "HTTP 503" in " ".join(prose.split())


@pytest.mark.parametrize("depth", [1, MAX_DEPTH - 2])
def test_ownership_holds_at_every_level_of_json_text(depth):
    for value, delay in ((_OWNED_VALUES[0], None), ('7 {"detail":"x"}', 7.0)):
        text = f"boom. Retry-After: {value}"
        for _ in range(depth):
            text = json.dumps({"error": text})
        prose, seconds = stated_evidence(text)
        assert seconds == delay
        assert not re.search(r"\d", prose)


def test_a_delay_travels_beside_the_text_and_not_in_it(tmp_path, monkeypatch):
    for text, delay in (("503 overloaded. Retry-After: 7.5", 7.5), ("Retry-After: 0", 0.0)):
        adapter, _ = _adapter(monkeypatch, "claude", stderr=text)
        for outcome in (
            adapter.dispatch(_task(tmp_path, "claude", _KEY)),
            _openrouter(monkeypatch, tmp_path, body={"error": {"message": text}}, key=_KEY),
        ):
            assert outcome.diagnostic_delay == retry_after_seconds(outcome) == delay
            assert "etry" not in outcome.diagnostic_stated + outcome.error
            assert "diagnostic_delay" not in repr(outcome)


def test_a_secret_beside_a_delay_is_no_amount():
    """It is redacted first, so its digits decide nothing."""
    env = {"SERVICE_TOKEN": "fake-503-token-503"}
    for text in ("7, token fake-503-token-503", '7 {"detail":"x"}, token fake-503-token-503'):
        assert stated_evidence(f"boom. Retry-After: {text}", env)[1] == 7.0
        assert stated_evidence(f"boom. Retry-After: {text}")[1] is None

"""M1 fail-closed defaults: each audit class is closed by construction. Fakes only."""

from __future__ import annotations

import hashlib
import json

import pytest

from dontpanic_orchestrate import (
    completion_dispatch,
    executor_fallback,
    producers,
    subprocess_runner,
)
from dontpanic_orchestrate.executor_fallback import FallbackExecutor, Hop
from dontpanic_orchestrate.executors import (
    claude_cli,
    codex_cli,
    gemini_cli,
    ollama_cli,
    openrouter_api,
    result_builder,
)
from dontpanic_orchestrate.failure_classes import classify
from dontpanic_orchestrate.model_family import stored_model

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


def _task(tmp_path, agent):
    chat_only = agent in ("ollama", "openrouter")
    return task(
        tmp_path,
        agent_role="auditor" if chat_only else "implementer",
        model="llama3" if chat_only else None,
        subprocess_env={"PATH": "", "GEMINI_API_KEY": "x", "OPENROUTER_API_KEY": "x"},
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
        {
            "stdout": json.dumps(
                {"type": "error", "message": "429", "error": {"message": _CAP}}
            )
        },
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


def test_timeout_with_a_limit_message_closes_the_lane():
    run = result("claude", stderr="429")
    run.subprocess_result = proc(1, "429")
    object.__setattr__(run.subprocess_result, "timed_out", True)
    assert classify(run).code == "spend_cap"


# ── 2: persist less ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "model",
    [
        "gemini-4-neon",
        "claude-sonnet-5-5-20251001",
        "claude-opus-5[1m]",
        "gpt-5",
        "o3",
        "openai/gpt-5.2",
        "llama3.2:latest",
    ],
)
def test_known_model_ids_are_stored(model):
    assert stored_model(model) == model


@pytest.mark.parametrize(
    "model",
    ["mystery-1", "gemini says: pay us", "claude-" + "a1B2" * 8, "gpt-5\nextra", "/tmp/x", 5],
)
def test_other_model_strings_are_unrecognized(model):
    assert stored_model(model) == "unrecognized"


def test_failed_run_text_is_only_fingerprinted(tmp_path):
    from dontpanic_orchestrate import audit_writer

    run = result("claude", stderr="the provider wrote this sentence")
    record = audit_writer.failure_record(run)
    digest = hashlib.sha256(result_builder.clean_text(run.error).encode()).hexdigest()
    assert record == f"class=error exit=1 len={len(run.error)} sha256={digest}"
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
    assert "prose" not in shown and "sha256=" in shown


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
    assert "synthetic" not in json.dumps(audit)
    assert "[local-path]" in audit["findings"][0]["issue"]
    assert run.summary.count(path) == 2  # the in-memory reply is untouched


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
    assert not producers.unattributed_mutation(outcome)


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
    outcome = FallbackExecutor(primary, backup, **_AUDITOR).dispatch(
        _task(tmp_path, agent)
    )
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

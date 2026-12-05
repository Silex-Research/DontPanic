"""Issue #109 — gemini -> claude implementer fallback. Fake binaries only."""

from __future__ import annotations

import json

import pytest

from dontpanic_orchestrate import audit_writer, executor_fallback, supervisor
from dontpanic_orchestrate.executors import ClaudeCLIExecutor, GeminiCLIExecutor

from . import test_gemini_cli_executor as fakes
from .test_gemini_cli_executor import (
    FAKE_KEY,
    OK_PAYLOAD,
    calls_of,
    install_fake_cli,
    make_task,
)

# Shared fixture: PATH holds only the fake bin dir.
bin_dir = fakes.bin_dir

CLAUDE_OK = {"stdout": json.dumps({"result": "claude did it @KEY@", "usage": {}})}


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(executor_fallback, "_sleep", recorded.append)
    return recorded


def _chain(**kwargs):
    return executor_fallback.FallbackExecutor(GeminiCLIExecutor(), ClaudeCLIExecutor(), **kwargs)


def _run(tmp_path, bin_dir, gemini_runs, claude_runs=(CLAUDE_OK,), **task_overrides):
    install_fake_cli(bin_dir, "gemini", list(gemini_runs))
    install_fake_cli(bin_dir, "claude", list(claude_runs))
    return _chain().dispatch(make_task(tmp_path, **task_overrides))


def _counts(bin_dir):
    return len(calls_of(bin_dir, "gemini")), len(calls_of(bin_dir, "claude"))


def test_happy_path_does_not_fall_back(tmp_path, bin_dir, sleeps):
    result = _run(tmp_path, bin_dir, [{"stdout": json.dumps(OK_PAYLOAD)}])
    assert (result.agent, result.success, result.fallback) == ("gemini", True, None)
    assert _counts(bin_dir) == (1, 0)


def test_429_retries_once_then_falls_back(tmp_path, bin_dir, sleeps, capsys):
    run = {"exit": 1, "stderr": "HTTP 429 resource exhausted for @KEY@"}
    result = _run(tmp_path, bin_dir, [run], model="gemini-4-neon")

    assert _counts(bin_dir) == (2, 1)
    assert sleeps == [executor_fallback.RETRY_DELAY_SECONDS]
    assert (result.agent, result.success) == ("claude", True)
    assert result.fallback["fallback_used"] is True
    assert result.fallback["primary_agent"] == "gemini"
    assert result.fallback["fallback_reason"].startswith("rate_limit")
    assert result.fallback["primary_attempts"] == 2
    claude_call = calls_of(bin_dir, "claude")[0]
    assert "--model" not in claude_call["argv"], "claude must use its own default model"
    assert claude_call["has_key"] is False
    assert FAKE_KEY not in repr(result) + capsys.readouterr().out


def test_429_then_success_stays_on_gemini(tmp_path, bin_dir, sleeps):
    runs = [
        {"exit": 1, "stderr": "429 rate limit. Retry-After: 4"},
        {"stdout": json.dumps(OK_PAYLOAD)},
    ]
    result = _run(tmp_path, bin_dir, runs)
    assert (result.agent, result.success) == ("gemini", True)
    assert sleeps == [4.0]
    assert _counts(bin_dir) == (2, 0)


@pytest.mark.parametrize(
    ("run", "code"),
    [
        ({"exit": 1, "stderr": "503 UNAVAILABLE: high demand"}, "capacity"),
        ({"exit": 1, "stderr": "model is overloaded"}, "capacity"),
        ({"exit": 1, "stderr": "429 No capacity available"}, "capacity"),
        ({"exit": 1, "stderr": "service unavailable"}, "capacity"),
        ({"exit": 1, "stderr": "something broke"}, "error"),
        ({"exit": 41, "stderr": "oauth token invalid"}, "error"),
        ({"stdout": ""}, "empty_output"),
        ({"stdout": json.dumps({"error": {"code": 503, "message": "x"}})}, "capacity"),
        ({"exit": 1, "stderr": "ModelNotFoundError: gemini-4-neon"}, "model_rejected"),
        ({"exit": 42, "stderr": "invalid model: gemini-4-neon"}, "model_rejected"),
        (
            {"exit": 1, "stderr": "models/gemini-4-neon is not found for API version v1"},
            "model_rejected",
        ),
    ],
)
def test_immediate_fallback(tmp_path, bin_dir, sleeps, run, code):
    result = _run(tmp_path, bin_dir, [run])
    assert _counts(bin_dir) == (1, 1)
    assert sleeps == []
    assert (result.agent, result.success) == ("claude", True)
    assert result.fallback["fallback_reason"].startswith(code)
    if code == "model_rejected":
        assert "gemini-4-neon" in result.fallback["fallback_reason"]


@pytest.mark.parametrize(
    "run",
    [
        {"stdout": json.dumps({"response": "I could not finish the feature. 503 capacity"})},
        {"stdout": json.dumps({"response": ""}), "stderr": "retrying after 429"},
        {"stdout": "not json at all"},
        {"exit": 42, "stderr": "bad argument"},
        {"exit": 53, "stderr": "turn limit"},
    ],
)
def test_no_fallback_when_primary_ran_or_adapter_is_wrong(tmp_path, bin_dir, sleeps, run):
    result = _run(tmp_path, bin_dir, [run])
    assert _counts(bin_dir) == (1, 0)
    assert result.agent == "gemini"
    assert result.fallback is None


def test_missing_key_falls_back(tmp_path, bin_dir, sleeps, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY")
    result = _run(tmp_path, bin_dir, [{"stdout": json.dumps(OK_PAYLOAD)}])
    assert _counts(bin_dir) == (0, 1)
    assert result.agent == "claude"
    assert "set GEMINI_API_KEY" in result.fallback["fallback_reason"]


def test_missing_binary_falls_back(tmp_path, bin_dir, sleeps):
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    result = _chain().dispatch(make_task(tmp_path))
    assert (result.agent, result.success) == ("claude", True)
    assert result.fallback["fallback_reason"].startswith("missing_binary")


def test_timeout_falls_back(tmp_path):
    from dontpanic_orchestrate.executors import DispatchResult
    from dontpanic_orchestrate.subprocess_runner import SubprocessResult

    proc = SubprocessResult(-15, b"", b"", True, 600, True, 0, 0, None, 1)
    failed = DispatchResult(
        "gemini",
        "implementer",
        0,
        "s",
        "c",
        False,
        "",
        error="timeout after 600s",
        subprocess_result=proc,
    )
    verdict = executor_fallback.classify(failed)
    assert (verdict.code, verdict.eligible, verdict.retry) == ("timeout", True, False)


def test_both_fail_closed_and_redacted(tmp_path, bin_dir, sleeps, capsys):
    result = _run(
        tmp_path,
        bin_dir,
        [{"exit": 1, "stderr": "503 @KEY@"}],
        [{"exit": 1, "stderr": "overloaded " + FAKE_KEY}],
    )
    assert result.success is False
    assert _counts(bin_dir) == (1, 1)
    assert "gemini failed" in result.error and "claude failed" in result.error
    assert FAKE_KEY not in repr(result) + capsys.readouterr().out


def test_unavailable_fallback_keeps_primary_failure(tmp_path, bin_dir, sleeps):
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    result = _chain().dispatch(make_task(tmp_path))
    assert (result.agent, result.success) == ("gemini", False)
    assert result.fallback["fallback_used"] is False
    assert "not run" in result.error


def test_fallback_respects_its_quota_gate(tmp_path, bin_dir, sleeps):
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    def refuse(agent):
        raise supervisor.QuotaExceeded(f"{agent} over cap")

    result = _chain(before_fallback=refuse).dispatch(make_task(tmp_path))
    assert result.success is False
    assert "claude over cap" in result.error
    assert calls_of(bin_dir, "claude") == []


def test_only_gemini_implementer_gets_a_chain(bin_dir):
    assert executor_fallback.fallback_harness_for("gemini", "implementer") == "claude"
    for agent, role in [("gemini", "auditor"), ("claude", "implementer"), ("codex", "implementer")]:
        assert executor_fallback.fallback_harness_for(agent, role) is None


def test_supervisor_resolves_chain_when_gemini_is_unavailable(bin_dir):
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    executor = supervisor._resolve_role_executor("gemini", "implementer")
    assert isinstance(executor, executor_fallback.FallbackExecutor)
    with pytest.raises(RuntimeError, match="not available"):
        supervisor._resolve_role_executor("gemini", "auditor")


def test_supervisor_fails_when_neither_harness_can_run(bin_dir):
    with pytest.raises(RuntimeError, match="not available"):
        supervisor._resolve_role_executor("gemini", "implementer")


def test_audit_envelope_records_the_fallback(tmp_path, bin_dir, sleeps):
    from types import SimpleNamespace

    result = _run(tmp_path, bin_dir, [{"exit": 1, "stderr": "503 @KEY@"}])
    loaded = SimpleNamespace(plan_id="2026-01-01-001-feat-x", plan_dir=tmp_path)
    audit = audit_writer.build_audit(loaded, result, "F001", ["base"])

    assert audit["agent"] == "claude"
    assert "[fallback gemini -> claude: capacity" in audit["summary"]
    joined = "\n".join(audit["validation_performed"])
    assert "primary_agent=gemini fallback_agent=claude fallback_used=yes" in joined
    assert "fallback_reason=capacity" in joined
    assert "primary_error=" in joined
    assert FAKE_KEY not in json.dumps(audit)

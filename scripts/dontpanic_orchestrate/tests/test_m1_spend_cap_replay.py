"""M1 done-test: replay the redacted Dec 5 Gemini spend-cap 429. Fakes only."""

from __future__ import annotations

import pytest

from dontpanic_orchestrate import executor_fallback

from ._m1_fakes import SPEND_CAP_FIXTURE, FakeExecutor, result, task

NEON = "gemini-4-neon"
GOAL_AUDITOR_CLAUDE = ("claude", None)


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(executor_fallback, "_sleep", recorded.append)
    return recorded


def _capped_gemini(changed: bool | None = False) -> FakeExecutor:
    stderr = SPEND_CAP_FIXTURE.read_text()
    return FakeExecutor("gemini", result("gemini", stderr=stderr, changed=changed))


def _default_route(primary, claude, codex) -> executor_fallback.FallbackExecutor:
    """The default chain (claude, codex) with the default claude auditors."""
    return executor_fallback.FallbackExecutor(
        primary,
        executor_fallback.Hop("claude", executor=claude),
        more=[executor_fallback.Hop("codex", executor=codex)],
        auditor_agent="claude",
        goal_auditor=GOAL_AUDITOR_CLAUDE,
    )


def test_dec5_spend_cap_429_is_not_retried(tmp_path, sleeps):
    primary = _capped_gemini()
    backup = FakeExecutor("claude")
    chain = executor_fallback.FallbackExecutor(primary, backup, auditor_agent="codex")

    verdict = executor_fallback.classify(primary.runs[0], model=NEON)
    outcome = chain.dispatch(task(tmp_path, model=NEON))

    assert verdict.code == "spend_cap"
    assert primary.calls == 1
    assert sleeps == []
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert outcome.fallback["primary_attempts"] == 1
    assert outcome.fallback["lane_closed"] is True
    assert outcome.fallback["operator_action_required"] is True
    assert NEON in outcome.fallback["fallback_reason"]
    assert "lane_closed=true operator_action_required=true" in (
        executor_fallback.audit_markers(outcome.fallback)
    )


def test_dec5_default_route_skips_claude_and_dispatches_codex(tmp_path, sleeps, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-real-key")
    primary, claude, codex = _capped_gemini(), FakeExecutor("claude"), FakeExecutor("codex")

    outcome = _default_route(primary, claude, codex).dispatch(
        task(tmp_path, model=NEON, subprocess_env={"GEMINI_API_KEY": "not-a-real-key"})
    )

    assert (primary.calls, claude.calls, codex.calls) == (1, 0, 1)
    assert sleeps == []
    assert (outcome.agent, outcome.success) == ("codex", True)
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert outcome.fallback["lane_closed"] is True
    assert outcome.fallback["fallback_agent"] == "codex"
    assert "GEMINI_API_KEY" not in codex.tasks[0].subprocess_env
    assert codex.tasks[0].model is None


@pytest.mark.parametrize("changed", [True, None])
def test_dec5_dirty_or_unknown_tree_refuses_and_still_records_closure(tmp_path, sleeps, changed):
    primary = _capped_gemini(changed)
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")

    outcome = _default_route(primary, claude, codex).dispatch(task(tmp_path, model=NEON))

    assert (primary.calls, claude.calls, codex.calls) == (1, 0, 0)
    assert sleeps == []
    assert outcome.success is False
    assert outcome.fallback["fallback_refused_reason"] == (
        "primary_worktree_changed" if changed else "primary_worktree_unknown"
    )
    assert outcome.fallback["lane_closed"] is True
    assert outcome.fallback["operator_action_required"] is True


def test_fixture_holds_no_local_paths_or_keys():
    text = SPEND_CAP_FIXTURE.read_text()
    assert "<tmp>/[redacted]" in text
    for forbidden in ("/var/", "/Users/", "/home/", "AIza", "@"):
        assert forbidden not in text

"""M1 — walking the configured implementer chain. Fakes only."""

from __future__ import annotations

import pytest

from dontpanic_orchestrate import executor_fallback
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate.effective_policy import resolve_effective_policy
from dontpanic_orchestrate.executor_fallback import FallbackExecutor, Hop
from dontpanic_orchestrate.executors.base import PreLaunchError

from ._m1_fakes import FakeExecutor, result, task

CAPPED = "429 monthly spending cap exceeded"


@pytest.fixture(autouse=True)
def sleeps(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(executor_fallback, "_sleep", recorded.append)
    return recorded


def _failing(name: str, stderr: str = CAPPED, **kwargs) -> FakeExecutor:
    return FakeExecutor(name, result(name, stderr=stderr, **kwargs))


def _chain(primary, *backups, **kwargs) -> FallbackExecutor:
    hops = [Hop(fake.agent_name, executor=fake) for fake in backups]
    kwargs.setdefault("auditor_agent", "openrouter")
    kwargs.setdefault("auditor_model", "x-ai/grok-9")
    return FallbackExecutor(primary, hops[0], more=hops[1:], **kwargs)


def _reasons(outcome) -> list[tuple]:
    return [(h["harness"], h["outcome"], h["reason"]) for h in outcome.fallback["hops"]]


def test_ordered_skips_for_availability_and_quota(tmp_path):
    claude = FakeExecutor("claude", available=False)
    codex = FakeExecutor("codex")

    def quota(agent):
        raise RuntimeError(f"{agent} over cap")

    outcome = _chain(_failing("gemini"), claude, codex, before_fallback=quota).dispatch(
        task(tmp_path)
    )

    assert (claude.calls, codex.calls) == (0, 0)
    assert _reasons(outcome) == [
        ("claude", "skipped", "unavailable"),
        ("codex", "skipped", "quota"),
    ]
    assert outcome.agent == "gemini"
    assert outcome.fallback["fallback_refused_reason"] == "chain_exhausted"
    assert "fallback claude not run" in outcome.error
    assert "codex over cap" in outcome.error
    assert "spending cap" in outcome.error  # primary cause preserved


def test_capability_unmapped_and_same_family_skips(tmp_path):
    ollama = FakeExecutor("ollama")
    codex = FakeExecutor("codex")
    chain = FallbackExecutor(
        _failing("gemini"),
        Hop("ollama", model="gpt-oss:20b", executor=ollama),
        more=[
            Hop("claude", model="mystery-model", executor=FakeExecutor("claude")),
            Hop("gemini", model="gemini-other", executor=FakeExecutor("gemini")),
            Hop("codex", executor=codex),
        ],
        auditor_agent="claude",
    )
    outcome = chain.dispatch(task(tmp_path))
    assert _reasons(outcome) == [
        ("ollama", "skipped", "capability"),
        ("claude", "skipped", "unmapped_family"),
        ("gemini", "skipped", "same_family_as_primary"),
        ("codex", "dispatched", None),
    ]
    assert (ollama.calls, codex.calls, outcome.agent) == (0, 1, "codex")


def test_goal_auditor_codex_exhausts_with_neither_backup(tmp_path):
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")
    outcome = _chain(
        _failing("gemini"),
        claude,
        codex,
        auditor_agent="claude",
        auditor_model=None,
        goal_auditor=("codex", None),
    ).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (0, 0)
    assert outcome.fallback["fallback_refused_reason"] == "same_vendor_as_auditor"
    assert "fallback to claude refused" in outcome.error
    assert "fallback to codex refused" in outcome.error


def test_env_override_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, "1")
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")
    outcome = _chain(
        _failing("gemini"), claude, codex, auditor_agent="claude", auditor_model=None
    ).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls, outcome.agent) == (0, 1, "codex")


def test_second_hop_failures_keep_the_primary_cause(tmp_path):
    claude = _failing("claude", "503 overloaded")
    codex = _failing("codex", "503 overloaded")
    outcome = _chain(_failing("gemini"), claude, codex).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (1, 1)
    assert outcome.success is False
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert outcome.fallback["fallback_agent"] == "codex"
    assert [h["failure_class"] for h in outcome.fallback["hops"]] == ["capacity", "capacity"]
    assert "gemini failed" in outcome.error
    assert "claude failed" in outcome.error and "codex failed" in outcome.error


@pytest.mark.parametrize(
    ("stderr", "kwargs"),
    [
        ("503 overloaded", {"changed": True}),
        ("503 overloaded", {"changed": None}),
        ("401 invalid api key", {}),
        ("something broke", {}),
    ],
)
def test_mutation_auth_or_unclassified_on_a_hop_stops_the_walk(tmp_path, stderr, kwargs):
    claude = _failing("claude", stderr, **kwargs)
    codex = FakeExecutor("codex")
    outcome = _chain(_failing("gemini"), claude, codex).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (1, 0)
    assert outcome.agent == "claude"


def test_hop_gets_its_own_retry_budget(tmp_path, sleeps):
    claude = _failing("claude", "429 requests per minute. Retry-After: 1")
    codex = FakeExecutor("codex")
    outcome = _chain(_failing("gemini"), claude, codex).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (2, 1)
    assert len(sleeps) == 1
    assert outcome.success is True


def test_hop_that_cannot_start_is_recorded_and_walk_continues(tmp_path):
    claude = FakeExecutor("claude", PreLaunchError("exec format error"))
    codex = FakeExecutor("codex")
    outcome = _chain(_failing("gemini"), claude, codex).dispatch(task(tmp_path, cwd=tmp_path))
    assert _reasons(outcome)[0] == ("claude", "not_started", None)
    assert (codex.calls, outcome.agent) == (1, "codex")


def test_gemini_key_only_reaches_a_gemini_hop(tmp_path):
    env = {"GEMINI_API_KEY": "not-a-real-key"}
    claude = _failing("claude", "503 overloaded")
    gemini = FakeExecutor("gemini")
    _chain(_failing("codex"), claude, gemini).dispatch(task(tmp_path, subprocess_env=env))
    assert "GEMINI_API_KEY" not in claude.tasks[0].subprocess_env
    assert gemini.tasks[0].subprocess_env["GEMINI_API_KEY"] == "not-a-real-key"


def test_unavailable_non_gemini_primary_is_not_dispatched(tmp_path):
    primary = FakeExecutor("claude", available=False)
    codex = FakeExecutor("codex")
    outcome = _chain(primary, codex).dispatch(task(tmp_path))
    assert (primary.calls, codex.calls) == (0, 1)
    assert outcome.fallback["primary_reason"] == "missing_binary"
    assert outcome.fallback["primary_attempts"] == 0


def test_configured_retry_budget_and_never_for_spend_cap(tmp_path, sleeps):
    gc.save_config(
        gc.GlobalConfig(
            executor_policy={
                "default_limits": {"retry": {"capacity": 2, "rate_limit": 5, "spend_cap": 0}}
            }
        )
    )
    policy = resolve_effective_policy(tmp_path)
    capacity = _failing("gemini", "503 overloaded")
    _chain(capacity, FakeExecutor("codex"), policy=policy).dispatch(task(tmp_path))
    assert (capacity.calls, len(sleeps)) == (3, 2)

    sleeps.clear()
    capped = _failing("gemini")
    _chain(capped, FakeExecutor("codex"), policy=policy).dispatch(task(tmp_path))
    assert (capped.calls, sleeps) == (1, [])


def test_with_fallback_follows_configured_chain(tmp_path):
    gc.save_config(
        gc.GlobalConfig(
            executor_policy={
                "chains": {"gemini": [{"name": "codex", "model": "gpt-9"}], "claude": []}
            }
        )
    )
    policy = resolve_effective_policy(tmp_path)
    primary = FakeExecutor("gemini")
    chain = executor_fallback.with_fallback(
        "gemini", "implementer", policy=policy, primary=primary, plan_dir=tmp_path
    )
    assert [(h.harness_name, h.model) for h in chain.hops] == [("codex", "gpt-9")]
    # An explicit [] has no chain; the supervisor adds the primary-only wrapper.
    empty = executor_fallback.with_fallback(
        "claude", "implementer", policy=policy, primary=FakeExecutor("claude")
    )
    assert empty is None

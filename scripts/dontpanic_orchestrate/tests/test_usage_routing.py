"""M1 — swap rules, routing evaluation, the local gate and the chain walk.
Fakes and fixtures only."""

from __future__ import annotations

import pytest

from dontpanic_orchestrate import completion_dispatch, usage_routing
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate.effective_policy import default_policy
from dontpanic_orchestrate.executor_fallback import FallbackExecutor, Hop
from dontpanic_orchestrate.executors import AGENT_REGISTRY
from dontpanic_orchestrate.usage_routing import (
    LocalModelRefused,
    evaluate_role,
    level_for,
    require_local_allowed,
)
from dontpanic_orchestrate.usage_status import ProviderUsage, read_usage

from ._m1_fakes import FakeExecutor, result, task
from ._usage_fixtures import NOW, policy_for, use_fixture, write_usage

IMPLEMENTER = (("gemini", "google"), ("claude", "anthropic"), ("codex", "openai"))
STRICT_LOCAL = {"gate_profile": "strict", "providers": {"local": {"kind": "ollama"}}}


def _route(policy, role="implementer", **kwargs):
    kwargs.setdefault("configured", IMPLEMENTER)
    now = kwargs.pop("now", NOW)
    candidates = evaluate_role(policy, read_usage(policy, now=now), role, **kwargs)
    return [(c.family, c.eligible, c.reason) for c in candidates]


@pytest.mark.parametrize(
    ("percent", "level"),
    [
        (0, "normal"),
        (69.9, "normal"),
        (70, "prefer_next"),
        (84.9, "prefer_next"),
        (85, "no_new_work"),
        (89.9, "no_new_work"),
        (90, "paused"),
        (140, "paused"),
    ],
)
def test_threshold_boundaries(percent, level):
    usage = ProviderUsage("claude", "ok", percent=percent)
    assert level_for(usage, default_policy().thresholds_for("claude")) == level


@pytest.mark.parametrize("state", ["stale", "unknown"])
def test_untrusted_usage_is_never_acted_on(state):
    usage = ProviderUsage("claude", state, percent=99)
    assert level_for(usage, default_policy().thresholds_for("claude")) == state


def test_over_threshold_order_and_reasons(monkeypatch):
    use_fixture(monkeypatch, "over_threshold")
    assert _route(default_policy()) == [
        ("anthropic", True, "prefer-next"),
        ("google", False, "paused"),
        ("openai", False, "no-new-work"),
    ]


def test_prefer_next_moves_behind_a_normal_provider(tmp_path, monkeypatch):
    write_usage(
        tmp_path,
        monkeypatch,
        {"claude": {"percent_used": 10}, "gemini": {"spend_usd_month": 70}},
    )
    assert _route(default_policy(), now=None) == [
        ("anthropic", True, "ok"),
        ("google", True, "prefer-next"),
        ("openai", True, "unknown"),  # not preferred, never read as 0%
    ]


def test_all_unknown_keeps_configured_order(monkeypatch):
    use_fixture(monkeypatch, "does_not_exist")
    assert _route(default_policy()) == [
        ("google", True, "unknown"),
        ("anthropic", True, "unknown"),
        ("openai", True, "unknown"),
    ]


def test_lane_preference_wins_over_role_preference(tmp_path, monkeypatch):
    use_fixture(monkeypatch, "normal")
    policy = policy_for(
        tmp_path,
        {
            "preferences": {
                "roles": {"implementer": ["openai"]},
                "lanes": {"docs": {"implementer": ["anthropic", "openai"]}},
            }
        },
    )
    assert [r[0] for r in _route(policy)] == ["openai", "google", "anthropic"]
    assert [r[0] for r in _route(policy, lane="docs")] == ["anthropic", "openai", "google"]
    assert [r[0] for r in _route(policy, lane="other")] == ["openai", "google", "anthropic"]


def test_per_provider_threshold_override(tmp_path, monkeypatch):
    use_fixture(monkeypatch, "normal")
    policy = policy_for(
        tmp_path,
        {"providers": {"claude": {"thresholds": {"prefer_next": 10, "no_new_work": 40}}}},
    )
    assert ("anthropic", False, "no-new-work") in _route(policy)


def test_grokbot_is_read_only(tmp_path, monkeypatch):
    use_fixture(monkeypatch, "normal")
    policy = policy_for(tmp_path, {"preferences": {"roles": {"auditor": ["xai"]}}})
    candidates = evaluate_role(policy, read_usage(policy, now=NOW), "auditor")
    assert [(c.provider, c.eligible, c.reason) for c in candidates] == [
        ("grokbot", False, "not in chain")
    ]
    assert "grokbot" not in AGENT_REGISTRY


@pytest.mark.parametrize(
    ("block", "role", "problem"),
    [
        ({"providers": {"local": {}}}, "auditor", "gate_profile"),
        (STRICT_LOCAL, "implementer", "allowed_roles"),
        (
            {**STRICT_LOCAL, "providers": {"local": {"allowed_roles": ["implementer"]}}},
            "implementer",
            "file_edit, tool_use",
        ),
        (
            {**STRICT_LOCAL, "providers": {"local": {"allowed_roles": ["goal_auditor"]}}},
            "auditor",
            "allowed_roles",
        ),
    ],
)
def test_local_refused_outside_strict_and_low_risk(tmp_path, block, role, problem):
    policy = policy_for(tmp_path, block)
    with pytest.raises(LocalModelRefused, match=problem):
        require_local_allowed(policy, role, "ollama")


def test_local_allowed_for_audit_roles_under_strict(tmp_path):
    policy = policy_for(tmp_path, STRICT_LOCAL)
    require_local_allowed(policy, "auditor", "ollama")
    require_local_allowed(policy, "goal_auditor", "ollama")


def test_unconfigured_local_keeps_explicit_pins_but_is_not_routed(tmp_path):
    require_local_allowed(default_policy(), "auditor", "ollama")
    policy = policy_for(tmp_path, {"preferences": {"roles": {"auditor": ["local"]}}})
    candidates = evaluate_role(policy, read_usage(policy), "auditor")
    assert [(c.eligible, c.reason) for c in candidates] == [(False, "not in chain")]
    held = evaluate_role(policy, read_usage(policy), "auditor", configured=[("ollama", "local")])
    assert [(c.eligible, c.reason) for c in held] == [(False, "providers.local is not configured")]


def test_openai_compatible_local_is_display_only(tmp_path):
    block = {"gate_profile": "strict", "providers": {"local": {"kind": "openai_compatible"}}}
    policy = policy_for(tmp_path, block)
    candidates = evaluate_role(
        policy, read_usage(policy), "auditor", configured=[("ollama", "local")]
    )
    assert candidates[0].reason == "display-only: no openai_compatible executor"


@pytest.mark.parametrize("role", ["implementer", "auditor", "goal_auditor"])
def test_unmatched_preference_is_never_a_usable_route(tmp_path, monkeypatch, role):
    use_fixture(monkeypatch, "normal")
    policy = policy_for(tmp_path, {"preferences": {"roles": {role: ["openai", "anthropic"]}}})
    candidates = evaluate_role(
        policy, read_usage(policy, now=NOW), role, configured=[("claude", "anthropic")]
    )
    assert [(c.family, c.eligible) for c in candidates] == [("anthropic", True), ("openai", False)]
    assert candidates[-1].reason == "not in chain"


def test_goal_audit_dispatch_refuses_local_outside_strict(tmp_path, monkeypatch):
    gc.save_config(gc.GlobalConfig(executor_policy={"providers": {"local": {}}}))
    fake = FakeExecutor("ollama")
    monkeypatch.setitem(AGENT_REGISTRY, "ollama", lambda: fake)
    with pytest.raises(completion_dispatch.CompletionDispatchError, match="local model refused"):
        completion_dispatch._dispatch_via_executor("ollama", "prompt", plan_dir=tmp_path)
    assert fake.calls == 0


def _walk(tmp_path, *backups):
    primary = FakeExecutor("gemini", result("gemini", stderr="429 monthly spending cap exceeded"))
    hops = [Hop(fake.agent_name, executor=fake) for fake in backups]
    chain = FallbackExecutor(
        primary,
        hops[0],
        more=hops[1:],
        auditor_agent="openrouter",
        auditor_model="x-ai/grok-9",
    )
    return primary, chain.dispatch(task(tmp_path))


@pytest.mark.parametrize(("percent", "reason"), [(85, "no_new_work"), (90, "paused")])
def test_walk_skips_blocked_backups(tmp_path, monkeypatch, percent, reason):
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": percent}})
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")
    _, outcome = _walk(tmp_path, claude, codex)
    assert (claude.calls, codex.calls, outcome.agent) == (0, 1, "codex")
    assert outcome.fallback["hops"][0]["reason"] == f"usage_{reason}"


def test_walk_refuses_when_every_backup_is_blocked(tmp_path, monkeypatch):
    write_usage(
        tmp_path,
        monkeypatch,
        {"claude": {"percent_used": 99}, "codex": {"percent_used": 86}},
    )
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")
    _, outcome = _walk(tmp_path, claude, codex)
    assert (claude.calls, codex.calls) == (0, 0)
    assert outcome.fallback["fallback_refused_reason"] == "chain_exhausted"
    assert outcome.fallback["primary_reason"] == "spend_cap"
    assert "provider usage is at paused" in outcome.error


@pytest.mark.parametrize("fixture", ["stale", "does_not_exist", "malformed"])
def test_walk_does_not_block_on_untrusted_usage(tmp_path, monkeypatch, fixture):
    use_fixture(monkeypatch, fixture)  # stale.json claims 95%
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")
    _, outcome = _walk(tmp_path, claude, codex)
    assert (claude.calls, outcome.agent) == (1, "claude")


def test_paused_primary_is_not_dispatched(tmp_path, monkeypatch):
    write_usage(tmp_path, monkeypatch, {"gemini": {"spend_usd_month": 100}})
    primary, outcome = _walk(tmp_path, FakeExecutor("claude"))
    assert (primary.calls, outcome.agent) == (0, "claude")
    assert usage_routing.blocked_level(default_policy(), "gemini") == "paused"

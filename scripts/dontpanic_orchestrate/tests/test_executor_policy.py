"""M1 — executor_policy config layer, family map and effective-policy view."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dontpanic_orchestrate import cli, effective_policy
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate import project_config as pc
from dontpanic_orchestrate.config.resolvers import resolve_role
from dontpanic_orchestrate.effective_policy import PolicyConfigError, resolve_effective_policy
from dontpanic_orchestrate.model_family import resolve_family


def _write_global(data: dict) -> None:
    gc.ensure_dontpanic_home()
    gc.config_path().write_text(json.dumps(data))


def _write_project(root: Path, data: dict) -> None:
    path = pc.project_config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _chain_names(policy, primary):
    return [entry.name for entry in policy.chain_for(primary, primary)]


def test_defaults():
    policy = effective_policy.default_policy()
    assert _chain_names(policy, "gemini") == ["claude", "codex"]
    assert _chain_names(policy, "claude") == ["codex", "gemini"]
    assert _chain_names(policy, "codex") == ["claude", "gemini"]
    assert policy.retry_budget(None, "rate_limit") == 1
    assert policy.retry_budget(None, "rate_limit", retry_after=False) == 3
    assert policy.retry_budget(None, "spend_cap", retry_after=False) == 0
    assert policy.retry_budget(None, "spend_cap") == 0
    assert policy.retry_after_cap(None) == 30


def test_layers_merge_global_project_per_call(tmp_path):
    _write_global(
        {
            "executor_policy": {
                "chains": {"gemini": ["codex"]},
                "families": {"opus": "anthropic"},
                "default_limits": {"token_limit": 10, "retry": {"rate_limit": 2}},
                "models": {"m": {"spend_limit_usd": 5, "retry": {"rate_limit": 3}}},
            }
        }
    )
    _write_project(
        tmp_path,
        {
            "executor_policy": {
                "families": {"sonnet": "anthropic"},
                "default_limits": {"retry": {"capacity": 1}},
                "models": {"m": {"retry_after_cap_seconds": 7}},
            }
        },
    )
    policy = resolve_effective_policy(
        tmp_path, per_call={"chains": {"gemini": ["claude"]}, "models": {"m": {"token_limit": 1}}}
    )
    assert _chain_names(policy, "gemini") == ["claude"]
    assert _chain_names(policy, "codex") == ["claude", "gemini"]
    assert dict(policy.families) == {"opus": "anthropic", "sonnet": "anthropic"}
    assert policy.default_limits.token_limit == 10
    assert policy.retry_budget(None, "rate_limit") == 2
    assert policy.retry_budget(None, "capacity") == 1
    assert policy.retry_budget("m", "rate_limit") == 3
    assert policy.retry_budget("m", "capacity") == 1
    assert policy.retry_after_cap("m") == 7
    assert (policy.models["m"].spend_limit_usd, policy.models["m"].token_limit) == (5, 1)
    assert policy.sources["chains.gemini"] == "per_call"
    assert policy.sources["families.sonnet"] == "project"


@pytest.mark.parametrize("layer", ["global", "project", "per_call"])
@pytest.mark.parametrize("code", ["spend_cap", "daily_quota", "credits_depleted", "auth_failure"])
def test_billing_and_auth_retries_cannot_be_raised(tmp_path, layer, code):
    block = {"default_limits": {"retry": {code: 1}}}
    if layer == "global":
        _write_global({"executor_policy": block})
    elif layer == "project":
        _write_project(tmp_path, {"executor_policy": block})
    with pytest.raises(PolicyConfigError, match=f"invalid {layer} executor_policy.*{code}"):
        resolve_effective_policy(tmp_path, per_call=block if layer == "per_call" else None)


@pytest.mark.parametrize(
    "block",
    [
        {"nope": 1},
        {"chains": {"gemini": ["gemini"]}},
        {"chains": {"gemini": ["claude", "claude"]}},
        {"chains": {"gemini": [{"model": "x"}]}},
        {"families": {"x": "Not A Family"}},
        {"default_limits": {"retry_after_cap_seconds": 31}},
        "chains",
    ],
)
def test_invalid_blocks_are_refused(tmp_path, block):
    with pytest.raises(PolicyConfigError):
        resolve_effective_policy(tmp_path, per_call=block)


def test_invalid_block_keeps_role_pins_and_survives_save(tmp_path):
    _write_global({"roles": {"auditor": "codex"}, "executor_policy": {"typo": True}})
    assert resolve_role(tmp_path, "auditor") == "codex"
    gc.save_config(gc.load_config())
    assert json.loads(gc.config_path().read_text())["executor_policy"] == {"typo": True}
    with pytest.raises(PolicyConfigError):
        resolve_effective_policy(tmp_path)


@pytest.mark.parametrize(
    ("harness", "model", "family"),
    [
        ("claude", None, "anthropic"),
        ("claude_cli", None, "anthropic"),
        ("gemini", None, "google"),
        ("codex", None, "openai"),
        ("openrouter", None, None),
        ("ollama", None, None),
        ("x", "claude-opus", "anthropic"),
        ("x", "anthropic/y", "anthropic"),
        ("x", "google/gemma", "google"),
        ("x", "gpt-5", "openai"),
        ("x", "o3-mini", "openai"),
        ("x", "o1", "openai"),
        ("x", "codex-mini", "openai"),
        ("x", "grok-4", "xai"),
        ("x", "x-ai/y", "xai"),
        # An explicit unknown model never inherits the harness.
        ("claude", "opus", None),
        ("codex", "llama3", None),
        ("x", "my-claude-proxy", None),
    ],
)
def test_family_table(harness, model, family):
    assert resolve_family(harness, model) == family


def test_user_families_extend_but_cannot_remap_builtins():
    families = {"llama*": "meta", "llama3-special": "other", "gpt-*": "meta", "op*": "anthropic"}
    assert resolve_family("ollama", "llama3", families) == "meta"
    assert resolve_family("ollama", "llama3-special", families) == "other"
    assert resolve_family("codex", "gpt-5", families) == "openai"
    assert resolve_family("claude", "opus", families) == "anthropic"


def test_view_shows_roles_chains_classes_and_limits(tmp_path):
    _write_project(
        tmp_path, {"executor_policy": {"models": {"gemini-4-neon": {"spend_limit_usd": 50}}}}
    )
    view = effective_policy.build_policy_view(tmp_path)
    roles = {r["role"]: r for r in view["roles"]}
    assert (roles["implementer"]["harness"], roles["implementer"]["family"]) == (
        "gemini",
        "google",
    )
    assert roles["goal_auditor"]["family"] == "anthropic"
    assert view["failure_classes"]["spend_cap"]["retries"] == 0
    assert view["failure_classes"]["spend_cap"]["retries_without_retry_after"] == 0
    assert view["failure_classes"]["rate_limit"]["retries_without_retry_after"] == 3
    assert view["limits"]["note"] == "informational, not enforced"
    text = effective_policy.render_policy_view(view)
    assert "gemini -> claude -> codex" in text
    assert "informational, not enforced" in text
    assert "deprecated and has no effect" in text
    assert "gemini-4-neon" in text


def test_roles_show_appends_the_policy(tmp_path, capsys):
    assert cli.main(["roles", "show", "--project", str(tmp_path)]) == 0
    assert "EXECUTOR POLICY:" in capsys.readouterr().out
    assert cli.main(["roles", "show", "--project", str(tmp_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["executor_policy"]["chains"]["gemini"]["source"] == "default"

    _write_project(tmp_path, {"executor_policy": {"typo": 1}})
    assert cli.main(["roles", "show", "--project", str(tmp_path)]) == 0
    assert "EXECUTOR POLICY: INVALID" in capsys.readouterr().out

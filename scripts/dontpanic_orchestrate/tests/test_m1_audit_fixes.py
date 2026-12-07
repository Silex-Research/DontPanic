"""M1 fix round: one regression test per blocking audit finding (A1-A7, B1-B6).
Fakes only."""

# ruff: noqa: F811 -- imported pytest fixtures are requested by name

from __future__ import annotations

import json

import pytest

from dontpanic_orchestrate import (
    cli,
    completion_dispatch,
    executor_fallback,
    invocation_ledger,
    producers,
    sufficiency_auditor,
    supervisor,
)
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate.effective_policy import PolicyConfigError, resolve_effective_policy
from dontpanic_orchestrate.executor_fallback import FallbackExecutor, Hop, audit_markers
from dontpanic_orchestrate.executors import AGENT_REGISTRY, claude_cli, codex_cli
from dontpanic_orchestrate.usage_routing import LocalModelRefused, require_local_allowed

from ._m1_fakes import FakeExecutor, proc, result, task
from ._usage_fixtures import policy_for, write_usage
from .test_executor_fallback import (
    CLAUDE_SIGNOFF,
    CODEX_SIGNOFF,
    _make_volley_plan,
    _setup_volley_repo,
    bin_dir,  # noqa: F401 -- fixture
    sleeps,  # noqa: F401 -- fixture
)
from .test_gemini_cli_executor import (
    OK_PAYLOAD,
    calls_of,
    clean_gemini_home,  # noqa: F401 -- autouse: hermetic HOME for the preflight
    install_fake_cli,
)

# Captured before conftest's paid-dispatch guard patches it; only ever run here
# against a fake executor.
_REAL_SUFFICIENCY_DISPATCH_BUILDER = sufficiency_auditor._production_sufficiency_dispatch

INDEPENDENT = {"auditor_agent": "openrouter", "auditor_model": "x-ai/grok-9"}
SPEND_CAP = "429 monthly spending cap exceeded"


def _chain(primary, *backups, **kwargs) -> FallbackExecutor:
    hops = [Hop(fake.agent_name, executor=fake) for fake in backups]
    return FallbackExecutor(
        primary,
        hops[0] if hops else None,
        more=hops[1:],
        **{**INDEPENDENT, **kwargs},
    )


def _failed(agent="gemini", stderr="503 overloaded", **kwargs):
    return FakeExecutor(agent, result(agent, stderr=stderr, **kwargs))


def _launch_failure(agent: str, *, changed: bool | None = None):
    """What the real runner returns when Popen raises."""
    run = result(agent, stderr="FileNotFoundError: no such binary", changed=changed)
    gone = proc(1, "FileNotFoundError: no such binary", changed=changed)
    object.__setattr__(gone, "exit_code", None)
    object.__setattr__(gone, "pgid", 0)
    run.subprocess_result = gone
    return run


# ── A1: both primary identities ───────────────────────────────────────


def test_unmapped_primary_gets_no_backup(tmp_path):
    codex = FakeExecutor("codex")
    outcome = _chain(_failed(), codex).dispatch(task(tmp_path, model="mystery-1"))
    assert codex.calls == 0
    assert outcome.fallback["fallback_refused_reason"] == "primary_family_unknown"


def test_primary_reported_model_family_is_excluded(tmp_path):
    codex, claude = FakeExecutor("codex"), FakeExecutor("claude")
    outcome = _chain(_failed(model_version="gpt-5"), codex, claude).dispatch(task(tmp_path))
    assert (codex.calls, claude.calls) == (0, 1)
    assert outcome.fallback["hops"][0]["reason"] == "same_family_as_primary"


def test_primary_unknown_reported_model_gets_no_backup(tmp_path):
    codex = FakeExecutor("codex")
    outcome = _chain(_failed(model_version="mystery-1"), codex).dispatch(task(tmp_path))
    assert codex.calls == 0
    assert outcome.fallback["fallback_refused_reason"] == "primary_family_unknown"


# ── A2: a backup's closure reaches the record ─────────────────────────


def test_backup_spend_cap_closes_the_lane_and_keeps_primary_reason(tmp_path):
    codex = _failed("codex", SPEND_CAP)
    record = _chain(_failed(), codex).dispatch(task(tmp_path)).fallback
    assert record["primary_reason"] == "capacity"
    assert (record["lane_closed"], record["operator_action_required"]) == (True, True)
    assert "lane_closed=true operator_action_required=true" in audit_markers(record)


# ── A3: an explicit empty chain ───────────────────────────────────────


def _empty_chain(primary):
    policy = resolve_effective_policy(None, per_call={"chains": {"gemini": []}})
    return executor_fallback.with_fallback("gemini", "implementer", policy=policy, primary=primary)


def test_empty_chain_still_retries_a_transient_429(tmp_path, sleeps):
    primary = FakeExecutor(
        "gemini", result("gemini", stderr="429 rate limit"), result("gemini", success=True)
    )
    assert _empty_chain(primary).dispatch(task(tmp_path)).success
    assert (primary.calls, len(sleeps)) == (2, 1)


def test_empty_chain_still_records_a_spend_cap_closure(tmp_path, sleeps):
    primary = _failed(stderr=SPEND_CAP)
    record = _empty_chain(primary).dispatch(task(tmp_path)).fallback
    assert (primary.calls, sleeps) == (1, [])
    assert (record["primary_reason"], record["lane_closed"]) == ("spend_cap", True)
    assert (record["fallback_used"], record["fallback_agent"]) == (False, "(none)")


# ── A4: the runner's no-process result ────────────────────────────────


def test_returned_launch_failure_moves_to_the_next_hop(tmp_path):
    claude = FakeExecutor("claude", _launch_failure("claude"))
    codex = FakeExecutor("codex")
    outcome = _chain(_failed(), claude, codex).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls, outcome.agent) == (1, 1, "codex")
    assert outcome.fallback["hops"][0]["outcome"] == "not_started"


def test_returned_launch_failure_with_a_changed_tree_stops(tmp_path):
    claude = FakeExecutor("claude", _launch_failure("claude", changed=True))
    codex = FakeExecutor("codex")
    outcome = _chain(_failed(), claude, codex).dispatch(task(tmp_path))
    assert codex.calls == 0
    assert outcome.fallback["fallback_refused_reason"] == "fallback_worktree_changed"


# ── A5: an emptied environment is not "inherit" ───────────────────────


@pytest.mark.parametrize(
    ("module", "executor_cls"),
    [(claude_cli, claude_cli.ClaudeCLIExecutor), (codex_cli, codex_cli.CodexCLIExecutor)],
)
def test_emptied_env_reaches_the_runner_as_empty(tmp_path, monkeypatch, module, executor_cls):
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic-parent-key")
    seen = []

    def runner(argv, *, env=None, **_kwargs):
        seen.append(env)
        return proc(1, "boom")

    monkeypatch.setattr(module, "run_subprocess", runner)
    backup = executor_cls()
    monkeypatch.setattr(backup, "is_available", lambda: True)
    only_key = {"GEMINI_API_KEY": "synthetic-parent-key"}
    _chain(_failed(), backup).dispatch(task(tmp_path, subprocess_env=only_key))
    assert seen == [{}]


# ── A6: local report paths ────────────────────────────────────────────


def test_provider_report_paths_are_sanitized_everywhere(tmp_path):
    # Assembled so no home path appears in repo text.
    paths = [
        "/".join(("", "var", "folders", "zz", "synthetic-report.json")),
        "/".join(("", "Users", "synthetic-person", "report.json")),
    ]
    stderr = f"503 overloaded. Full report available at: {paths[0]} see {paths[1]}"
    primary = _failed(stderr=stderr)
    claude = _failed("claude", stderr)
    outcome = _chain(primary, claude).dispatch(task(tmp_path))
    persisted = "\n".join(
        [
            outcome.error,
            json.dumps(outcome.fallback),
            *audit_markers(outcome.fallback),
            outcome.subprocess_result.stderr.decode(),
        ]
    )
    assert "synthetic-" not in persisted
    assert "[local-path]" in outcome.fallback["primary_error"]

    stopped = _failed(stderr=f"something broke, see {paths[1]}")
    unchanged = _chain(stopped, FakeExecutor("claude")).dispatch(task(tmp_path))
    assert "synthetic-person" not in unchanged.error
    assert b"synthetic-person" not in unchanged.subprocess_result.stderr


# ── A7: envelope producer needs a matching row ────────────────────────


@pytest.mark.parametrize("case", ["empty", "other_iteration", "other_producer", "match"])
def test_envelope_producer_needs_a_matching_ledger_row(tmp_path, case):
    row = producers.ProducerRecord(
        plan_id="p",
        feature_id="F001",
        iteration=1 if case == "other_iteration" else 0,
        harness="claude" if case == "other_producer" else "codex",
        family="anthropic" if case == "other_producer" else "openai",
        recorded_at="2026-01-01T00:00:00Z",
    )
    claimed = row.model_copy(update={"harness": "codex", "family": "openai"})
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "codex-implementer-F001-i0.json").write_text(
        json.dumps({"agent": "codex", "iteration": 0, "producer": claimed.envelope_block()})
    )
    if case == "empty":
        producers.ledger_path(tmp_path, "F001").write_text("")
    else:
        producers.append(tmp_path, [row])
    state = producers.load_provenance(tmp_path, "F001").state
    assert state == ("complete" if case == "match" else "incomplete")


# ── B1: usage is checked before the primary ───────────────────────────


@pytest.mark.parametrize(("spend", "level"), [(85, "no_new_work"), (95, "paused")])
def test_blocked_primary_reroutes_without_being_called(tmp_path, monkeypatch, sleeps, spend, level):
    write_usage(tmp_path, monkeypatch, {"gemini": {"spend_usd_month": spend}})
    primary, codex = _failed(stderr="429 rate limit"), FakeExecutor("codex")
    outcome = _chain(primary, codex).dispatch(task(tmp_path))
    assert (primary.calls, codex.calls, sleeps) == (0, 1, [])
    record = outcome.fallback
    assert (record["primary_attempts"], record["primary_reason"]) == (0, f"usage_{level}")
    assert record["fallback_used"] is True


def test_blocked_primary_with_no_eligible_backup_is_refused(tmp_path, monkeypatch):
    write_usage(tmp_path, monkeypatch, {"gemini": {"spend_usd_month": 95}})
    primary, claude = FakeExecutor("gemini"), FakeExecutor("claude")
    for chain in (
        _chain(primary, claude, auditor_agent="claude", auditor_model=None),
        _chain(primary),
    ):
        outcome = chain.dispatch(task(tmp_path))
        assert outcome.fallback["fallback_refused_reason"] == "usage_paused"
    assert (primary.calls, claude.calls) == (0, 0)


def test_paused_during_a_run_gets_no_same_model_retry(tmp_path, monkeypatch, sleeps):
    class Pausing(FakeExecutor):
        def dispatch(self, dispatch_task):
            write_usage(tmp_path, monkeypatch, {"gemini": {"spend_usd_month": 95}})
            return super().dispatch(dispatch_task)

    primary = Pausing("gemini", result("gemini", stderr="429 rate limit"))
    _chain(primary, FakeExecutor("codex")).dispatch(task(tmp_path))
    assert (primary.calls, sleeps) == (1, [])


# ── B2: backup order ──────────────────────────────────────────────────


def test_healthy_backup_runs_before_one_over_70_percent(tmp_path, monkeypatch):
    write_usage(
        tmp_path, monkeypatch, {"claude": {"percent_used": 75}, "codex": {"percent_used": 5}}
    )
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")
    _chain(_failed(), claude, codex).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (0, 1)


def test_lane_preference_orders_backups(tmp_path):
    policy = policy_for(tmp_path, {"preferences": {"lanes": {"docs": {"implementer": ["openai"]}}}})
    claude, codex = FakeExecutor("claude"), FakeExecutor("codex")
    _chain(_failed(), claude, codex, policy=policy, lane="docs").dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (0, 1)


@pytest.mark.parametrize("source", ["kwarg", "env"])
@pytest.mark.parametrize("entry", ["volley", "single_agent"])
def test_supervisor_passes_the_lane(tmp_path, bin_dir, sleeps, monkeypatch, entry, source):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["claude", "codex"])
    seen = []

    def spy(*args, **kwargs):
        seen.append(kwargs.get("lane"))
        raise LookupError("stop before dispatch")

    monkeypatch.setattr(executor_fallback, "with_fallback", spy)
    monkeypatch.setattr(supervisor, "_resolve_executor", lambda name: FakeExecutor(name))
    kwargs = {}
    if source == "env":
        monkeypatch.setenv("DONTPANIC_LANE", "docs")
    else:
        kwargs["lane"] = "docs"
    call = supervisor.dispatch_volley if entry == "volley" else supervisor.dispatch_single_agent
    with pytest.raises(LookupError):
        call(plan_dir, "F001", **kwargs)
    assert seen == ["docs"]


# ── B3: pinned auditors ───────────────────────────────────────────────


@pytest.mark.parametrize("percent", [85, 90])
@pytest.mark.parametrize("entry", ["volley", "single_agent"])
def test_blocked_auditor_is_not_dispatched(tmp_path, bin_dir, sleeps, monkeypatch, entry, percent):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_SIGNOFF])
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": percent}})

    if entry == "volley":
        volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)
        assert volley.final_status == "stopped_quota"
    else:
        with pytest.raises(supervisor.QuotaExceeded, match="provider usage"):
            supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="auditor")
    assert calls_of(bin_dir, "claude") == []


@pytest.mark.parametrize("stamp", ["2000-01-01T00:00:00Z", "not-a-time"])
def test_stale_or_unknown_usage_never_blocks_the_auditor(
    tmp_path, bin_dir, sleeps, monkeypatch, stamp
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "codex"])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])
    write_usage(tmp_path, monkeypatch, {"codex": {"percent_used": 99}}, updated_at=stamp)
    supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="auditor")
    assert len(calls_of(bin_dir, "codex")) == 1


@pytest.mark.parametrize("percent", [85, 90])
def test_blocked_goal_auditor_is_not_dispatched(tmp_path, monkeypatch, percent):
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": percent}})
    fake = FakeExecutor("claude")
    monkeypatch.setitem(AGENT_REGISTRY, "claude", lambda: fake)
    with pytest.raises(completion_dispatch.CompletionDispatchError, match="provider usage"):
        completion_dispatch._dispatch_via_executor("claude", "p", plan_dir=tmp_path)
    assert fake.calls == 0


def test_blocked_goal_auditor_is_not_used_for_sufficiency(tmp_path, monkeypatch):
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": 90}})
    fake = FakeExecutor("claude")
    monkeypatch.setitem(AGENT_REGISTRY, "claude", lambda: fake)
    with pytest.raises(completion_dispatch.SufficiencyAuditError, match="provider usage"):
        _REAL_SUFFICIENCY_DISPATCH_BUILDER(tmp_path)("claude", "p")
    assert fake.calls == 0


# ── B4: openai_compatible is display only at dispatch ─────────────────


def test_openai_compatible_local_never_reaches_ollama(tmp_path, monkeypatch):
    block = {"gate_profile": "strict", "providers": {"local": {"kind": "openai_compatible"}}}
    with pytest.raises(LocalModelRefused, match="display-only"):
        require_local_allowed(policy_for(tmp_path, block), "auditor", "ollama")
    gc.save_config(gc.GlobalConfig(executor_policy=block))
    fake = FakeExecutor("ollama")
    monkeypatch.setitem(AGENT_REGISTRY, "ollama", lambda: fake)
    with pytest.raises(completion_dispatch.CompletionDispatchError, match="display-only"):
        completion_dispatch._dispatch_via_executor("ollama", "p", plan_dir=tmp_path)
    assert fake.calls == 0


# ── B5: `usage` writes nothing, through the public entry point ────────


def test_usage_command_writes_no_ledger_record(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    ledger = invocation_ledger.ledger_path()
    before = ledger.read_bytes() if ledger.exists() else None
    assert cli.main(["usage", "--json"]) == 0
    assert (ledger.read_bytes() if ledger.exists() else None) == before


# ── B6: invalid preferences never echo their input ────────────────────

MARKER = "SYNTHETIC-SECRET-MARKER"


@pytest.mark.parametrize(
    "block",
    [
        {"preferences": {"roles": {"auditor": [MARKER]}}},
        {"preferences": {"roles": {"auditor": [MARKER.lower(), MARKER.lower()]}}},
        {"families": {"some-model": MARKER}},
    ],
)
def test_invalid_values_are_not_echoed(tmp_path, monkeypatch, capsys, block):
    monkeypatch.chdir(tmp_path)
    gc.save_config(gc.GlobalConfig(executor_policy=block))
    assert cli.main(["usage"]) == 2
    assert MARKER.lower() not in capsys.readouterr().err.lower()
    with pytest.raises(PolicyConfigError) as raised:
        resolve_effective_policy(tmp_path)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__

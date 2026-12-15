"""M1 fix rounds: regression tests per blocking audit finding (A1-A7, B1-B6,
then the re-audit items). Fakes only."""

# ruff: noqa: F811 -- imported pytest fixtures are requested by name

from __future__ import annotations

import dataclasses
import io
import json
import sys
import urllib.error
from types import SimpleNamespace

import pytest

from dontpanic_orchestrate import (
    audit_writer,
    cli,
    completion_dispatch,
    executor_fallback,
    invocation_ledger,
    producers,
    subprocess_runner,
    sufficiency_auditor,
    supervisor,
    worker_profiles,
)
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate.effective_policy import PolicyConfigError, resolve_effective_policy
from dontpanic_orchestrate.executor_fallback import FallbackExecutor, Hop, audit_markers
from dontpanic_orchestrate.executors import (
    AGENT_REGISTRY,
    claude_cli,
    codex_cli,
    gemini_cli,
    ollama_cli,
    openrouter_api,
)
from dontpanic_orchestrate.executors.base import PreLaunchError
from dontpanic_orchestrate.plan_review import design_review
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
# The only shape that is retried: Retry-After with a per-minute rate message.
TRANSIENT = "429 rate limit: requests per minute. Retry-After: 1"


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


def _empty_chain(monkeypatch, primary):
    """What the supervisor dispatches for an explicit ``[]`` chain."""
    policy = resolve_effective_policy(None, per_call={"chains": {"gemini": []}})
    assert (
        executor_fallback.with_fallback("gemini", "implementer", policy=policy, primary=primary)
        is None
    )
    monkeypatch.setattr(supervisor, "_resolve_executor", lambda name: primary)
    return supervisor._resolve_role_executor("gemini", "implementer", policy=policy)


def test_empty_chain_still_retries_a_transient_429(tmp_path, sleeps, monkeypatch):
    primary = FakeExecutor(
        "gemini", result("gemini", stderr=TRANSIENT), result("gemini", success=True)
    )
    assert _empty_chain(monkeypatch, primary).dispatch(task(tmp_path)).success
    assert (primary.calls, len(sleeps)) == (2, 1)


def test_empty_chain_still_records_a_spend_cap_closure(tmp_path, sleeps, monkeypatch):
    primary = _failed(stderr=SPEND_CAP)
    record = _empty_chain(monkeypatch, primary).dispatch(task(tmp_path)).fallback
    assert (primary.calls, sleeps) == (1, [])
    assert (record["primary_reason"], record["lane_closed"]) == ("spend_cap", True)
    assert (record["fallback_used"], record["fallback_agent"]) == (False, "(none)")


# ── A4: the runner's no-process result ────────────────────────────────


def test_returned_launch_failure_moves_to_the_next_hop(tmp_path):
    claude = FakeExecutor("claude", _launch_failure("claude", changed=False))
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
        ]
    )
    # Provider text (and so its paths) is never recorded: only the failure line.
    assert "synthetic-" not in persisted
    assert " failed: class=" in outcome.fallback["primary_error"]

    stopped = _failed(stderr=f"something broke, see {paths[1]}")
    unchanged = _chain(stopped, FakeExecutor("claude")).dispatch(task(tmp_path))
    assert "synthetic-person" not in unchanged.error


# ── A7: envelope producer needs a matching row ────────────────────────


@pytest.mark.parametrize("case", ["empty", "other_iteration", "other_producer", "match"])
def test_envelope_producer_needs_a_matching_ledger_row(tmp_path, case):
    row = producers.ProducerRecord(
        plan_id=tmp_path.name,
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


# ═══════════════════ round 2 (re-audit item numbers) ════════════════════


# ── R2-1: primary families accumulate across retries ──────────────────


@pytest.mark.parametrize(
    ("reported", "refusal"), [("gpt-5", None), ("mystery-1", "primary_family_unknown")]
)
def test_family_reported_by_an_earlier_attempt_still_counts(tmp_path, sleeps, reported, refusal):
    primary = FakeExecutor(
        "gemini",
        result("gemini", stderr=TRANSIENT, model_version=reported),
        result("gemini", stderr="503 overloaded"),
    )
    codex = FakeExecutor("codex")
    outcome = _chain(primary, codex).dispatch(task(tmp_path))
    assert (primary.calls, codex.calls) == (2, 0)
    if refusal is None:
        assert outcome.fallback["hops"][0]["reason"] == "same_family_as_primary"
    else:
        assert outcome.fallback["fallback_refused_reason"] == refusal


# ── R2-3: the public None contract ────────────────────────────────────


def test_unregistered_only_chain_is_empty_and_non_implementers_are_not_wrapped():
    policy = resolve_effective_policy(None, per_call={"chains": {"gemini": ["no-such-worker"]}})
    primary = FakeExecutor("gemini")
    assert executor_fallback.with_fallback("gemini", "implementer", policy=policy) is None
    assert executor_fallback.primary_only("gemini", "auditor", primary) is None
    assert executor_fallback.primary_only("openrouter", "implementer", primary) is None


# ── R2-6: report paths with spaces ────────────────────────────────────


@pytest.mark.parametrize(
    ("prefix", "quote"),
    [
        *[("Full report available at: ", q) for q in ('"', "'", "`", "")],
        *[("see ", q) for q in ('"', "'", "`")],
    ],
)
def test_report_paths_with_spaces_are_removed_whole(tmp_path, prefix, quote):
    # Assembled so no home path appears in repo text.
    path = "/".join(("", "Users", "synthetic person", "error reports", "tail-marker.json"))
    stderr = f"503 overloaded. {prefix}{quote}{path}{quote}"
    outcome = _chain(_failed(stderr=stderr), _failed("claude", stderr)).dispatch(task(tmp_path))
    persisted = "\n".join(
        [
            outcome.error,
            json.dumps(outcome.fallback),
            *audit_markers(outcome.fallback),
        ]
    )
    # No provider text at all is recorded, so no path fragment can be.
    for fragment in ("synthetic", "person", "error reports", "tail-marker"):
        assert fragment not in persisted
    assert " failed: class=" in persisted


# ── R2-8: usage rechecked after the backoff ───────────────────────────


def test_provider_paused_during_backoff_is_not_retried(tmp_path, monkeypatch):
    def pause_while_sleeping(_delay):
        write_usage(tmp_path, monkeypatch, {"gemini": {"spend_usd_month": 95}})

    monkeypatch.setattr(executor_fallback, "_sleep", pause_while_sleeping)
    primary, codex = _failed(stderr="429 rate limit"), FakeExecutor("codex")
    outcome = _chain(primary, codex).dispatch(task(tmp_path))
    assert (primary.calls, codex.calls) == (1, 1)
    assert outcome.fallback["primary_attempts"] == 1


# ── R2-13: diagnostics never echo operator keys ───────────────────────


@pytest.mark.parametrize(
    "block",
    [
        {MARKER: 1},
        {"providers": {"claude": {MARKER: 1}}},
        {"providers": {MARKER: {}}},
        {"chains": {MARKER: [{"model": "m"}]}},
        {"chains": {MARKER: [5]}},
        {"chains": {MARKER: [MARKER]}},
        {"models": {MARKER: {MARKER: 1}}},
        {"preferences": {"lanes": {MARKER: {MARKER: []}}}},
        {"families": {MARKER: 5}},
    ],
)
def test_operator_keys_are_not_echoed(tmp_path, monkeypatch, capsys, block):
    monkeypatch.chdir(tmp_path)
    gc.save_config(gc.GlobalConfig(executor_policy=block))
    assert cli.main(["usage"]) == 2
    captured = capsys.readouterr()
    assert MARKER.lower() not in (captured.out + captured.err).lower()
    assert "executor_policy" in captured.err


# ── R2-14: swap away from a deprioritized primary ─────────────────────


def _primary_at_75(tmp_path, monkeypatch, **others):
    write_usage(tmp_path, monkeypatch, {"gemini": {"spend_usd_month": 75}, **others})


def test_prefer_next_primary_is_swapped_for_a_normal_backup(tmp_path, monkeypatch):
    _primary_at_75(tmp_path, monkeypatch, codex={"percent_used": 5})
    primary, claude, codex = (FakeExecutor(n) for n in ("gemini", "claude", "codex"))
    outcome = _chain(primary, claude, codex).dispatch(task(tmp_path))
    assert (primary.calls, claude.calls, codex.calls, outcome.agent) == (0, 0, 1, "codex")
    record = outcome.fallback
    assert (record["primary_attempts"], record["primary_reason"]) == (0, "usage_prefer_next")
    assert (record["fallback_used"], record["lane_closed"]) == (True, False)


def _over_quota(_agent):
    raise supervisor.QuotaExceeded("over")


@pytest.mark.parametrize("why", ["same_bucket", "auditor", "unavailable", "quota", "launch"])
def test_prefer_next_primary_runs_when_no_better_backup_qualifies(tmp_path, monkeypatch, why):
    percent = 75 if why == "same_bucket" else 5
    _primary_at_75(tmp_path, monkeypatch, codex={"percent_used": percent})
    primary = FakeExecutor("gemini")
    codex = FakeExecutor("codex", available=why != "unavailable")
    kwargs = {}
    if why == "auditor":
        kwargs = {"auditor_agent": "codex", "auditor_model": None}
    if why == "quota":
        kwargs = {"before_fallback": _over_quota}
    if why == "launch":
        codex = FakeExecutor("codex", _launch_failure("codex", changed=False))
    outcome = _chain(primary, codex, **kwargs).dispatch(task(tmp_path))
    assert (primary.calls, codex.calls) == (1, 1 if why == "launch" else 0)
    assert outcome.success and outcome.fallback is None


def test_all_unknown_usage_keeps_the_primary(tmp_path):
    primary, codex = FakeExecutor("gemini"), FakeExecutor("codex")
    _chain(primary, codex).dispatch(task(tmp_path))
    assert (primary.calls, codex.calls) == (1, 0)


# ── R2-14: design review is gated too ─────────────────────────────────


@pytest.mark.parametrize(
    ("harness", "expected"), [("claude", "provider usage"), ("ollama", "display-only")]
)
def test_design_review_refuses_without_dispatching(tmp_path, monkeypatch, harness, expected):
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": 85}})
    block = {"gate_profile": "strict", "providers": {"local": {"kind": "openai_compatible"}}}
    gc.save_config(gc.GlobalConfig(executor_policy=block))
    reviewer = FakeExecutor(harness)
    envelope = design_review.run_design_volley(
        "p", [{"id": "F001"}], auditor=reviewer, plan_dir=tmp_path
    )
    assert reviewer.calls == 0
    assert (envelope.verdict, envelope.reviewed) == ("blocked", False)
    assert expected in envelope.scope_note
    assert not design_review.ledger_advances(envelope)


# ── R2-15: a later launch failure keeps the mutation refusal ──────────


def test_later_launch_failure_with_a_changed_tree_refuses(tmp_path):
    claude = _failed("claude")
    codex = FakeExecutor("codex", _launch_failure("codex", changed=True))
    outcome = _chain(_failed(), claude, codex).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (1, 1)
    record = outcome.fallback
    assert record["fallback_refused_reason"] == "fallback_worktree_changed"
    assert (record["fallback_used"], record["worktree_changed"]) == (True, True)
    assert outcome.success is False
    # The mutation is kept apart from claude's own result (R3-7).
    assert outcome.subprocess_result.worktree_changed is False
    assert record["unattributed_mutation"] is True
    markers = audit_markers(record)
    assert "fallback_worktree_changed=true" in markers
    assert any(line.startswith("fallback_refused=true") for line in markers)


# ── R2-16: rows count only for their own plan and feature ledger ──────


@pytest.mark.parametrize("case", ["other_ledger", "other_plan", "own", "plan_md_id"])
def test_ledger_rows_are_scoped_to_their_candidate(tmp_path, case):
    plan_id = "declared-id" if case == "plan_md_id" else tmp_path.name
    if case == "plan_md_id":
        (tmp_path / "plan.md").write_text(f"---\nid: {plan_id}\n---\n")
    row = producers.ProducerRecord(
        plan_id="another-plan" if case == "other_plan" else plan_id,
        feature_id="F001",
        iteration=0,
        harness="codex",
        family="openai",
        recorded_at="2026-01-01T00:00:00Z",
    )
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "codex-implementer-F001-i0.json").write_text(
        json.dumps({"agent": "codex", "iteration": 0, "producer": row.envelope_block()})
    )
    holder = "F002" if case == "other_ledger" else "F001"
    producers.ledger_path(tmp_path, holder).write_text(row.model_dump_json() + "\n")
    if case == "other_ledger":
        producers.ledger_path(tmp_path, "F001").write_text("")
    prov = producers.load_provenance(tmp_path)  # plan-wide, as the goal audit reads it
    assert prov.state == ("complete" if case in ("own", "plan_md_id") else "incomplete")


# ── R2-17: unregistered auditor ───────────────────────────────────────


def test_unregistered_auditor_surfaces_the_worker_error(tmp_path, bin_dir, monkeypatch):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    real = worker_profiles.resolve_worker

    def resolve(path, role, name):
        if role == "auditor":
            raise worker_profiles.WorkerProfileError("unregistered auditor")
        return real(path, role, name)

    monkeypatch.setattr(worker_profiles, "resolve_worker", resolve)
    with pytest.raises(worker_profiles.WorkerProfileError, match="unregistered auditor"):
        supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)


# ═══════════════════ round 3 (audit-R3 item numbers) ════════════════════


# ── R3-3: scrub before the adapter cuts its excerpt ───────────────────


def test_gemini_excerpt_cutoff_inside_a_report_path(tmp_path, bin_dir):
    # Assembled so no home path appears in repo text.
    path = "/".join(("", "Users", "synthetic-person", "private-dir", "report.json"))
    head = f"503 overloaded. Full report available at: {path}"
    cut = head.index("synthetic-person") + 4  # the excerpt would start mid-name
    stderr = head + "\n" + "x" * (600 - (len(head) - cut) - 1)
    assert stderr[-600:].startswith("hetic-person/private-dir")
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": stderr}])
    env = {"PATH": str(bin_dir), "GEMINI_API_KEY": "synthetic-key"}
    outcome = AGENT_REGISTRY["gemini"]().dispatch(task(tmp_path, subprocess_env=env, cwd=tmp_path))
    assert len(calls_of(bin_dir, "gemini")) == 1
    assert outcome.error.startswith("gemini failed: class=")
    for fragment in ("person", "private-dir", "report.json"):
        assert fragment not in outcome.error


# ── Volley harness: in-process fakes behind the real supervisor ───────


def _volley(tmp_path, monkeypatch, **fakes):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    for module in (supervisor, executor_fallback):
        monkeypatch.setattr(module, "get_executor", fakes.__getitem__)
    return plan_dir, supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)


def _refusal_marker(volley, reason: str) -> bool:
    envelope = json.loads(volley.audit_paths[0].read_text())
    marker = f"fallback_refused=true fallback_refused_reason={reason}"
    return marker in envelope["validation_performed"]


# ── R3-7: an unattributable mutation is its own evidence ──────────────


def test_unattributed_mutation_is_not_credited_to_an_earlier_backup(tmp_path, monkeypatch):
    claude, auditor = _failed("claude"), FakeExecutor("claude")
    codex = FakeExecutor("codex", _launch_failure("codex", changed=True))
    # The chain has an independent auditor identity so claude may be a hop.
    chain = _chain(_failed(), claude, codex)
    monkeypatch.setattr(supervisor, "_resolve_role_executor", lambda *_a, **_k: chain)
    plan_dir, volley = _volley(tmp_path, monkeypatch, claude=auditor)

    assert (claude.calls, codex.calls, auditor.calls) == (1, 1, 0)
    assert volley.final_status == "blocked"
    ledger = producers.ledger_path(plan_dir, "F001").read_text()
    rows = [json.loads(line) for line in ledger.splitlines()]
    assert [(r["harness"], r["family"], r["landed"]) for r in rows] == [
        ("claude", "anthropic", False),
        ("unattributed", None, True),
    ]
    envelope = json.loads(volley.audit_paths[0].read_text())
    assert (envelope["producer"]["harness"], envelope["producer"]["landed"]) == ("claude", False)
    prov = producers.load_provenance(plan_dir, "F001")
    assert (prov.state, prov.families) == ("incomplete", frozenset())
    assert len(prov.problems) == 1 and "no known producer" in prov.problems[0]


# ── R3-9: explicit refusals, so nothing reaches the auditor ───────────


@pytest.mark.parametrize(
    ("backup", "reason"),
    [
        ({"stderr": "503 overloaded", "changed": True}, "fallback_worktree_changed"),
        ({"stderr": "503 overloaded", "changed": None}, "fallback_worktree_unknown"),
        ({"stderr": "401 invalid api key"}, "auth_failure"),
    ],
)
def test_backup_refusals_never_reach_the_auditor(tmp_path, monkeypatch, backup, reason):
    fakes = {
        "gemini": _failed(),
        "codex": _failed("codex", **backup),
        "claude": FakeExecutor("claude"),
    }
    _, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert (fakes["codex"].calls, fakes["claude"].calls) == (1, 0)
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, reason)


@pytest.mark.parametrize(
    ("changed", "reason"),
    [(True, "primary_worktree_changed"), (None, "primary_worktree_unknown")],
)
def test_dirty_primary_with_empty_chain_never_reaches_the_auditor(
    tmp_path, monkeypatch, changed, reason
):
    gc.save_config(gc.GlobalConfig(executor_policy={"chains": {"gemini": []}}))
    fakes = {"gemini": _failed(changed=changed), "claude": FakeExecutor("claude")}
    _, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert (fakes["gemini"].calls, fakes["claude"].calls) == (1, 0)
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, reason)


# ── R3-10: admission is refreshed before each hop ─────────────────────


def test_backup_paused_while_an_earlier_hop_ran_is_not_dispatched(tmp_path, monkeypatch):
    class PausesCodex(FakeExecutor):
        def dispatch(self, work):
            write_usage(tmp_path, monkeypatch, {"codex": {"percent_used": 95}})
            return super().dispatch(work)

    claude = PausesCodex("claude", result("claude", stderr="503 overloaded"))
    codex = FakeExecutor("codex")
    outcome = _chain(_failed(), claude, codex).dispatch(task(tmp_path))
    assert (claude.calls, codex.calls) == (1, 0)
    assert outcome.fallback["hops"][1]["reason"] == "usage_paused"


# ── R3-11: malformed legacy evidence fails closed ─────────────────────


@pytest.mark.parametrize(
    "bad", [{"model_version": 5}, {"model_version": {}}, {"validation_performed": 5}]
)
def test_malformed_legacy_envelope_is_incomplete_not_a_crash(tmp_path, bad):
    audit = tmp_path / "audit"
    audit.mkdir()
    (audit / "codex-implementer-F001-i0.json").write_text(
        json.dumps({"agent": "codex", "iteration": 0, **bad})
    )
    producers.ledger_path(tmp_path, "F001").write_text("")  # M1 evidence exists
    prov = producers.load_provenance(tmp_path)
    assert prov.state == "incomplete"
    assert "malformed implementer envelope" in prov.problems[0]
    codex = FakeExecutor("codex")
    outcome = _chain(_failed(), codex).dispatch(task(tmp_path))
    assert codex.calls == 0
    assert outcome.fallback["fallback_refused_reason"] == "incomplete_provenance"


def test_non_string_model_has_no_family():
    assert executor_fallback.same_vendor_as_auditor("codex", "claude", producer_model=5)


# ═══════════════════ round 4 (audit-R4 item numbers) ════════════════════


# ── R4-3: the tree is checked before the class decides anything ───────

# Run overrides per never-rerouted class. Exit 42 / 53 mean something only to gemini.
_NEVER_REROUTED = {
    "error": {"stderr": "segmentation fault"},
    "turn_limit": {"stderr": "stopped", "exit_code": 53},
    "bad_input": {"stderr": "bad argument", "exit_code": 42},
    "unusable_response": {"stdout": '{"response": ""}', "exit_code": 0},
}
_DIRTY = [(True, "changed"), (None, "unknown")]


@pytest.mark.parametrize(("changed", "state"), _DIRTY)
@pytest.mark.parametrize("code", sorted(_NEVER_REROUTED))
def test_dirty_primary_of_any_class_never_reaches_the_auditor(
    tmp_path, monkeypatch, code, changed, state
):
    run = result("gemini", changed=changed, **_NEVER_REROUTED[code])
    assert executor_fallback.classify(run, harness="gemini").code == code
    fakes = {name: FakeExecutor(name) for name in ("claude", "codex")}
    fakes["gemini"] = FakeExecutor("gemini", run)
    _, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert [fakes[n].calls for n in ("gemini", "codex", "claude")] == [1, 0, 0]
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, f"primary_worktree_{state}")


def test_dirty_codex_crash_never_reaches_the_auditor(tmp_path, monkeypatch):
    codex = _failed("codex", stderr="panic: crashed", changed=True)
    chain = _chain(codex, FakeExecutor("gemini"))
    monkeypatch.setattr(supervisor, "_resolve_role_executor", lambda *_a, **_k: chain)
    auditor = FakeExecutor("claude")
    _, volley = _volley(tmp_path, monkeypatch, claude=auditor)
    assert (codex.calls, auditor.calls) == (1, 0)
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, "primary_worktree_changed")


@pytest.mark.parametrize(("changed", "state"), _DIRTY)
@pytest.mark.parametrize("code", ["error", "unusable_response"])
def test_dirty_backup_of_any_class_never_reaches_the_auditor(
    tmp_path, monkeypatch, code, changed, state
):
    run = result("codex", changed=changed, **_NEVER_REROUTED[code])
    assert executor_fallback.classify(run, harness="codex").code == code
    fakes = {"gemini": _failed(), "claude": FakeExecutor("claude")}
    fakes["codex"] = FakeExecutor("codex", run)
    _, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert (fakes["codex"].calls, fakes["claude"].calls) == (1, 0)
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, f"fallback_worktree_{state}")


@pytest.mark.parametrize("code", ["turn_limit", "bad_input"])
def test_dirty_gemini_backup_of_a_gemini_only_class_is_refused(tmp_path, code):
    gemini = FakeExecutor("gemini", result("gemini", changed=True, **_NEVER_REROUTED[code]))
    last = FakeExecutor("claude")
    primary = _failed("codex")
    outcome = _chain(primary, gemini, last).dispatch(task(tmp_path))
    assert (gemini.calls, last.calls) == (1, 0)
    assert outcome.fallback["hops"][0]["failure_class"] == code
    assert outcome.fallback["fallback_refused_reason"] == "fallback_worktree_changed"


def test_clean_primary_error_is_still_not_refused(tmp_path):
    codex = FakeExecutor("codex")
    outcome = _chain(_failed(stderr="segmentation fault"), codex).dispatch(task(tmp_path))
    assert codex.calls == 0 and outcome.fallback is None


# ── R4-6: scrub the whole stderr before the adapter cuts it ───────────


def _straddling(kind: str) -> tuple[str, list[str]]:
    """stderr whose 300-byte cutoff falls inside a secret or a path, and the
    fragments that must not survive. Assembled so repo text holds neither."""
    if kind == "key":
        secret = "AI" + "za" + "SyntheticKey" * 3
        head, fragments = "503 overloaded key ", ["AIza", "Synth"]
        before_cut = 10
    else:
        path = "/".join(("", "Users", "synthetic-person", "private dir", "report.json"))
        secret = f'"{path}"'
        head, fragments = "503 overloaded. Full report available at: ", ["synth", "Users"]
        before_cut = secret.index("synthetic-person") + 5
    stderr = "x" * (300 - before_cut - len(head) - 1) + " " + head + secret + " end"
    assert any(fragment in stderr[:300] for fragment in fragments)
    return stderr, fragments


@pytest.mark.parametrize("kind", ["key", "quoted_path"])
@pytest.mark.parametrize(
    ("module", "executor_cls"),
    [(claude_cli, claude_cli.ClaudeCLIExecutor), (codex_cli, codex_cli.CodexCLIExecutor)],
)
def test_adapter_excerpt_cutoff_leaves_no_fragment(
    tmp_path, monkeypatch, module, executor_cls, kind
):
    stderr, fragments = _straddling(kind)
    monkeypatch.setattr(module, "run_subprocess", lambda *_a, **_k: proc(1, stderr))
    primary = executor_cls()
    monkeypatch.setattr(primary, "is_available", lambda: True)
    direct = primary.dispatch(task(tmp_path))
    wrapped = _chain(primary, FakeExecutor("gemini")).dispatch(task(tmp_path))
    persisted = "\n".join(
        [direct.error, json.dumps(wrapped.fallback), *audit_markers(wrapped.fallback)]
    )
    for fragment in fragments:
        assert fragment not in persisted


# ── R4-7: a failed launch is never the producer ───────────────────────


def _rows(plan_dir):
    lines = producers.ledger_path(plan_dir, "F001").read_text().splitlines()
    return [(row["harness"], row["landed"]) for row in map(json.loads, lines)]


def _assert_goal_audit_blocked(plan_dir):
    prov = producers.load_provenance(plan_dir, "F001")
    assert (prov.state, prov.families) == ("incomplete", frozenset())
    assert producers.independence_problem(prov, "claude", None) is not None


@pytest.mark.parametrize(("changed", "state"), _DIRTY)
def test_failed_primary_launch_is_unattributed(tmp_path, monkeypatch, changed, state):
    fakes = {name: FakeExecutor(name) for name in ("claude", "codex")}
    fakes["gemini"] = FakeExecutor("gemini", _launch_failure("gemini", changed=changed))
    plan_dir, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert [fakes[n].calls for n in ("gemini", "codex", "claude")] == [1, 0, 0]
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, f"primary_worktree_{state}")
    assert _rows(plan_dir) == [("gemini", False), ("unattributed", True)]
    _assert_goal_audit_blocked(plan_dir)


@pytest.mark.parametrize(("changed", "state"), _DIRTY)
def test_failed_backup_launch_is_unattributed(tmp_path, monkeypatch, changed, state):
    fakes = {"gemini": _failed(), "claude": FakeExecutor("claude")}
    fakes["codex"] = FakeExecutor("codex", _launch_failure("codex", changed=changed))
    plan_dir, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert (fakes["codex"].calls, fakes["claude"].calls) == (1, 0)
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, f"fallback_worktree_{state}")
    assert _rows(plan_dir) == [("gemini", False), ("unattributed", True)]
    _assert_goal_audit_blocked(plan_dir)


@pytest.mark.parametrize("role", ["primary", "backup"])
def test_failed_launch_on_a_retry_is_unattributed(tmp_path, sleeps, role):
    name = "codex" if role == "backup" else "gemini"
    retried = FakeExecutor(
        name,
        result(name, stderr=TRANSIENT),
        _launch_failure(name, changed=True),
    )
    last = FakeExecutor("claude")
    chain = _chain(_failed(), retried, last) if role == "backup" else _chain(retried, last)
    outcome = chain.dispatch(task(tmp_path))
    assert (retried.calls, last.calls) == (2, 0)
    assert outcome.fallback["unattributed_mutation"] is True
    assert outcome.fallback["fallback_refused"] is True


@pytest.mark.parametrize("changed", [True, None, False])
def test_launch_failure_is_never_a_landed_producer(changed):
    run = _launch_failure("codex", changed=changed)
    rows = producers.build_records(
        run, harness="codex", requested_model=None, plan_id="p", feature_id="F001"
    )
    assert [row.landed for row in rows] == [False]
    assert producers.unattributed_mutation(run) is (changed is not False)


# ── R5-1: the refusal does not depend on rereading the envelope ───────


def _damage(path, how: str) -> None:
    if how == "garbage":
        path.write_bytes(b"\xff{not json")
        return
    if how == "stripped":  # readable, but the refusal marker is gone
        envelope = json.loads(path.read_text())
        envelope["validation_performed"] = []
        path.write_text(json.dumps(envelope))
        return
    path.unlink()
    if how == "unreadable":
        path.mkdir()  # read_text raises OSError


@pytest.mark.parametrize(
    ("how", "changed"),
    [
        ("unreadable", True),
        ("unreadable", False),
        ("missing", False),
        ("garbage", False),
        ("stripped", True),
    ],
)
def test_damaged_implementer_envelope_gets_no_auditor(tmp_path, monkeypatch, how, changed):
    run = result("gemini", success=not changed, stderr="boom", changed=changed)
    fakes = {"gemini": FakeExecutor("gemini", run), "claude": FakeExecutor("claude")}
    real = supervisor._run_round

    def damaged(**kwargs):
        path = real(**kwargs)
        if kwargs["role"] == "implementer":
            _damage(path, how)
        return path

    monkeypatch.setattr(supervisor, "_run_round", damaged)
    _, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert (fakes["gemini"].calls, fakes["claude"].calls) == (1, 0)
    assert volley.final_status == "blocked"


# ── R5-3: a raised adapter exception stops the chain ──────────────────


class _Raising(FakeExecutor):
    """Returns ``runs``, then raises ``exc``; may write into the worktree."""

    def __init__(self, name, exc, *runs, writes=False):
        super().__init__(name, *runs, exc)
        self.writes = writes

    def dispatch(self, task):
        if self.writes:
            (task.cwd / "touched-by-backup.txt").write_text("x")
        return super().dispatch(task)


@pytest.mark.parametrize("exc", [OSError("pipe broke"), RuntimeError("adapter bug")])
def test_raising_backup_stops_before_any_later_call(tmp_path, monkeypatch, exc):
    codex, later, auditor = _Raising("codex", exc), FakeExecutor("claude"), FakeExecutor("claude")
    chain = _chain(_failed(), codex, later)
    monkeypatch.setattr(supervisor, "_resolve_role_executor", lambda *_a, **_k: chain)
    plan_dir, volley = _volley(tmp_path, monkeypatch, claude=auditor)

    assert (codex.calls, later.calls, auditor.calls) == (1, 0, 0)
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, "fallback_adapter_raised")
    assert _rows(plan_dir) == [("gemini", False), ("unattributed", True)]
    _assert_goal_audit_blocked(plan_dir)


@pytest.mark.parametrize(
    ("writes", "where", "continues"),
    [
        (False, "explicit", True),
        (True, "explicit", False),
        (False, "inherited", True),
        (True, "inherited", False),
        (False, "missing", False),
    ],
)
def test_pre_launch_error_continues_only_on_a_clean_tree(
    tmp_path, monkeypatch, writes, where, continues
):
    tree = tmp_path / "tree"
    tree.mkdir()
    monkeypatch.chdir(tree)
    codex = _Raising("codex", PreLaunchError("no binary"), writes=writes)
    if where == "missing":
        # The directory vanishes under the backup, after the primary was checked.
        real = codex.dispatch

        def vanishing(run_task):
            run_task.cwd.rmdir()
            return real(run_task)

        codex.dispatch = vanishing
    later = FakeExecutor("claude")
    chain = _chain(_failed(), codex, later)
    outcome = chain.dispatch(task(tmp_path, cwd=None if where == "inherited" else tree))
    assert (codex.calls, later.calls) == (1, int(continues))
    assert outcome.success is continues
    assert outcome.fallback.get("unattributed_mutation", False) is not continues


@pytest.mark.parametrize("role", ["primary", "backup"])
def test_raise_on_a_retry_is_refused(tmp_path, sleeps, role):
    name = "codex" if role == "backup" else "gemini"
    retried = _Raising(name, PreLaunchError("gone"), result(name, stderr=TRANSIENT))
    later = FakeExecutor("claude")
    chain = _chain(_failed(), retried, later) if role == "backup" else _chain(retried, later)
    outcome = chain.dispatch(task(tmp_path, cwd=tmp_path))
    assert (retried.calls, later.calls) == (2, 0)
    assert outcome.fallback["fallback_refused"] is True
    assert outcome.fallback["unattributed_mutation"] is True


def test_raising_primary_is_refused_with_incomplete_provenance(tmp_path, monkeypatch):
    fakes = {name: FakeExecutor(name) for name in ("claude", "codex")}
    fakes["gemini"] = _Raising("gemini", OSError("pipe broke"))
    plan_dir, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert [fakes[n].calls for n in ("gemini", "codex", "claude")] == [1, 0, 0]
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, "primary_adapter_raised")
    assert _rows(plan_dir) == [("gemini", False), ("unattributed", True)]
    _assert_goal_audit_blocked(plan_dir)


# ── R5-4: no key shape from a provider-reported model in logs ─────────

# Assembled so no key-shaped literal appears in repo text.
_KEY_SHAPED = "AI" + "za" + "SyntheticOnly" * 3


def test_retry_log_scrubs_a_key_shaped_reported_model(tmp_path, sleeps, capsys):
    claude = FakeExecutor(
        "claude",
        result("claude", stderr=TRANSIENT, model_version=_KEY_SHAPED),
        result("claude", success=True),
    )
    _chain(claude).dispatch(task(tmp_path))
    out = capsys.readouterr().out
    assert claude.calls == 2
    # The retry log names the class and delay only: no provider-reported model.
    assert "retry in" in out and "class=rate_limit" in out
    assert _KEY_SHAPED not in out


def test_independence_problem_scrubs_a_key_shaped_model():
    prov = producers.Provenance("complete", frozenset({"openai"}))
    problem = producers.independence_problem(prov, "openrouter", _KEY_SHAPED)
    assert "sha256=" in problem and _KEY_SHAPED not in problem


# ── R6-4: classify and scrub on full text; truncate last ──────────────

# Past every display limit (300 and 600 characters).
_PADS = [320, 650, 5000]
_LATE = "spending cap reached"

_ADAPTERS = {
    "claude": (claude_cli, claude_cli.ClaudeCLIExecutor),
    "codex": (codex_cli, codex_cli.CodexCLIExecutor),
    "gemini": (gemini_cli, gemini_cli.GeminiCLIExecutor),
    "ollama": (ollama_cli, ollama_cli.OllamaCLIExecutor),
}


def _padded(pad: int) -> str:
    return "x " * (pad // 2) + _LATE


def _cli_adapter(monkeypatch, agent, *, stderr="", stdout="", exit_code=1):
    """A real adapter over a faked runner; returns it with its call list."""
    module, cls = _ADAPTERS[agent]
    calls = []

    def run(argv, **_kwargs):
        calls.append(argv)
        return proc(exit_code, stderr, stdout)

    monkeypatch.setattr(module, "run_subprocess", run)
    if module is gemini_cli:
        monkeypatch.setattr(gemini_cli, "check_gemini_auth", lambda *_a: SimpleNamespace(ok=True))
    adapter = cls()
    adapter.binary = sys.executable  # resolvable; never executed
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    return adapter, calls


def _late_streams(agent: str, where: str, pad: int) -> dict:
    message = _padded(pad)
    if where == "stderr":
        return {"stderr": f"HTTP 429 {message}"}
    if where == "plain_stdout":
        return {"stderr": "HTTP 429", "stdout": message}
    structured = {
        "claude": {"is_error": True, "result": message},
        "codex": {"type": "turn.failed", "error": {"message": message}},
        "gemini": {"error": {"code": 429, "message": message}},
    }[agent]
    return {"stderr": "HTTP 429", "stdout": json.dumps(structured)}


def _adapter_task(tmp_path, agent: str):
    tree = tmp_path / "tree"
    tree.mkdir()
    chat_only = agent in ("ollama", "openrouter")
    return task(
        tmp_path,
        cwd=tree,
        agent_role="auditor" if chat_only else "implementer",
        model="llama3" if chat_only else None,
        subprocess_env={"PATH": "", "GEMINI_API_KEY": "k", "OPENROUTER_API_KEY": "k2"},
    )


def _assert_spend_cap_once(outcome, sleeps):
    record = outcome.fallback
    assert record["primary_reason"] == "spend_cap"
    assert record["primary_attempts"] == 1
    assert (record["lane_closed"], record["operator_action_required"]) == (True, True)
    assert sleeps == []


@pytest.mark.parametrize("pad", _PADS)
@pytest.mark.parametrize(
    ("agent", "where"),
    [
        *[
            (agent, where)
            for agent in ("claude", "codex", "gemini")
            for where in ("stderr", "structured", "plain_stdout")
        ],
        ("ollama", "stderr"),
    ],
)
def test_late_spend_cap_marker_closes_the_lane(tmp_path, monkeypatch, sleeps, agent, where, pad):
    adapter, calls = _cli_adapter(monkeypatch, agent, **_late_streams(agent, where, pad))
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, agent))
    assert len(calls) == 1
    _assert_spend_cap_once(outcome, sleeps)


@pytest.mark.parametrize("exit_code", [0, 1])
def test_gemini_long_structured_error_is_not_retried(tmp_path, monkeypatch, sleeps, exit_code):
    streams = _late_streams("gemini", "structured", 650)
    adapter, calls = _cli_adapter(monkeypatch, "gemini", exit_code=exit_code, **streams)
    run_task = _adapter_task(tmp_path, "gemini")
    raw = adapter.dispatch(run_task)
    assert _LATE not in raw.error  # provider text is never displayed
    outcome = _chain(adapter).dispatch(run_task)
    assert len(calls) == 2  # one direct, one through the chain
    _assert_spend_cap_once(outcome, sleeps)


@pytest.mark.parametrize("pad", _PADS)
@pytest.mark.parametrize("shape", ["http_error", "error_body"])
def test_openrouter_late_spend_cap_marker(tmp_path, monkeypatch, sleeps, shape, pad):
    calls = []

    def post(*_args):
        calls.append(1)
        error = {"code": 429, "message": _padded(pad)}
        if shape == "error_body":
            return {"error": error}
        body = io.BytesIO(json.dumps({"error": error}).encode())
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", None, body)

    monkeypatch.setattr(openrouter_api, "_post_chat", post)
    adapter = openrouter_api.OpenRouterAPIExecutor()
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "openrouter"))
    assert len(calls) == 1
    _assert_spend_cap_once(outcome, sleeps)


def test_secret_across_the_display_cut_leaves_no_fragment(tmp_path, monkeypatch):
    adapter, _ = _cli_adapter(monkeypatch, "claude", stderr="x" * 290 + _KEY_SHAPED)
    outcome = adapter.dispatch(_adapter_task(tmp_path, "claude"))
    for text in (outcome.error, outcome.subprocess_result.stderr.decode()):
        assert _KEY_SHAPED[:4] not in text


# ── R6-5: scrub provider strings before persisting them ───────────────

_TOKEN_SHAPED = "gh" + "p_" + "A1" * 18


def _persisted(plan_dir) -> str:
    files = [path for path in plan_dir.rglob("*") if path.is_file()]
    return "\n".join(path.read_text(errors="replace") for path in files)


@pytest.mark.parametrize("success", [True, False])
@pytest.mark.parametrize("secret", [_KEY_SHAPED, _TOKEN_SHAPED])
def test_credential_shaped_model_reaches_neither_ledger_nor_envelope(
    tmp_path, monkeypatch, capsys, success, secret
):
    # A fake that scrubs nothing itself, so the persist points are on their own.
    run = result(
        "gemini", success=success, stderr=f"boom {secret}", model_version=f"gemini-{secret}"
    )
    fakes = {name: FakeExecutor(name) for name in ("claude", "codex")}
    fakes["gemini"] = FakeExecutor("gemini", run)
    plan_dir, volley = _volley(tmp_path, monkeypatch, **fakes)

    ledger = producers.ledger_path(plan_dir, "F001").read_text()
    envelope = volley.audit_paths[0].read_text()
    for text in (ledger, envelope, _persisted(plan_dir), capsys.readouterr().out):
        assert secret not in text
    row = json.loads(ledger.splitlines()[-1])
    assert (row["model"], row["family"]) == ("unrecognized", "google")


def test_claude_adapter_keeps_the_identity_out_of_every_stored_string(tmp_path, monkeypatch):
    payload = {"result": "done", "modelUsage": {_KEY_SHAPED: {}}}
    adapter, _ = _cli_adapter(monkeypatch, "claude", exit_code=0, stdout=json.dumps(payload))
    outcome = adapter.dispatch(_adapter_task(tmp_path, "claude"))
    assert outcome.success
    assert outcome.model_version == "unrecognized"
    assert outcome.identity_model == _KEY_SHAPED
    assert _KEY_SHAPED not in repr(outcome)
    assert _KEY_SHAPED not in outcome.raw_response


def test_family_is_resolved_from_the_original_identity():
    rows = producers.build_records(
        result("openrouter", success=True, model_version=f"acme-{_TOKEN_SHAPED}"),
        harness="openrouter",
        requested_model=None,
        plan_id="p",
        feature_id="F001",
        families={f"acme-{_TOKEN_SHAPED[:4]}*": "acme"},
    )
    assert rows[-1].family == "acme"
    assert all(_TOKEN_SHAPED not in row.model_dump_json() for row in rows)


def test_fallback_record_and_markers_are_scrubbed(tmp_path):
    primary = _failed(stderr=f"503 overloaded {_KEY_SHAPED}")
    record = _chain(primary, FakeExecutor("codex")).dispatch(task(tmp_path)).fallback
    assert _KEY_SHAPED not in json.dumps([record, audit_markers(record)])


# ── R6-6: one worktree guard for every non-success ────────────────────

_PREFLIGHT_ERRORS = [
    gemini_cli.MISSING_KEY_ERROR,
    gemini_cli.MISSING_BINARY_ERROR,
    f"{gemini_cli.AUTH_PREFLIGHT_ERROR_PREFIX} wrong auth type",
]


def _preflight_failure(agent: str, error: str):
    """A returned failure with no subprocess result."""
    failed = result(agent)
    failed.error, failed.subprocess_result = error, None
    return failed


class _Writing(FakeExecutor):
    """Writes into the worktree, then returns its scripted result."""

    def dispatch(self, task):
        (task.cwd / "written-during-dispatch.txt").write_text("x")
        return super().dispatch(task)


def _tree(tmp_path):
    tree = tmp_path / "tree"
    tree.mkdir()
    return tree


@pytest.mark.parametrize("error", _PREFLIGHT_ERRORS)
@pytest.mark.parametrize("role", ["primary", "backup"])
def test_returned_preflight_failure_that_writes_stops_everything(tmp_path, role, error):
    # These messages are classified for gemini, so gemini is the writer.
    writer = _Writing("gemini", _preflight_failure("gemini", error))
    later = FakeExecutor("claude")
    chain = (
        _chain(writer, later) if role == "primary" else _chain(_failed("codex"), writer, later)
    )
    outcome = chain.dispatch(task(tmp_path, cwd=_tree(tmp_path)))
    assert (writer.calls, later.calls) == (1, 0)
    assert outcome.fallback["fallback_refused"] is True
    assert outcome.fallback["unattributed_mutation"] is True


@pytest.mark.parametrize("error", _PREFLIGHT_ERRORS[:2])
def test_returned_preflight_failure_on_unknown_tree_is_refused(tmp_path, error):
    failed = FakeExecutor("gemini", _preflight_failure("gemini", error))
    codex = FakeExecutor("codex")
    unverifiable = tmp_path / "missing"
    outcome = _chain(failed, codex).dispatch(task(tmp_path, cwd=unverifiable))
    assert codex.calls == 0
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_unknown"


@pytest.mark.parametrize("error", _PREFLIGHT_ERRORS[:2])
def test_returned_preflight_failure_on_clean_tree_still_reroutes(tmp_path, error):
    failed = FakeExecutor("gemini", _preflight_failure("gemini", error))
    chain = _chain(failed, FakeExecutor("codex"))
    outcome = chain.dispatch(task(tmp_path, cwd=_tree(tmp_path)))
    assert (outcome.success, outcome.agent) == (True, "codex")


@pytest.mark.parametrize(
    "stderr", ["503 overloaded", "429 rate limit", SPEND_CAP, "401 invalid api key", "boom"]
)
def test_wrapper_snapshot_overrides_a_clean_runner_report(tmp_path, sleeps, stderr):
    writer = _Writing("claude", result("claude", stderr=stderr, changed=False))
    codex = FakeExecutor("codex")
    outcome = _chain(writer, codex).dispatch(task(tmp_path, cwd=_tree(tmp_path)))
    assert (writer.calls, codex.calls, sleeps) == (1, 0, [])
    assert outcome.fallback["fallback_refused"] is True
    assert outcome.fallback["primary_worktree_changed"] is True


def test_preflight_write_is_recorded_without_crediting_a_producer(tmp_path, monkeypatch):
    failed = _preflight_failure("gemini", gemini_cli.MISSING_KEY_ERROR)
    fakes = {name: FakeExecutor(name) for name in ("claude", "codex")}
    fakes["gemini"] = _Writing("gemini", failed)
    tree = _tree(tmp_path)
    real = supervisor._run_round

    def with_cwd(*args, **kwargs):
        return real(*args, **{**kwargs, "cwd": tree})

    monkeypatch.setattr(supervisor, "_run_round", with_cwd)
    plan_dir, volley = _volley(tmp_path, monkeypatch, **fakes)
    assert [fakes[n].calls for n in ("gemini", "codex", "claude")] == [1, 0, 0]
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, "primary_worktree_changed")
    assert _rows(plan_dir) == [("gemini", False), ("unattributed", True)]
    _assert_goal_audit_blocked(plan_dir)


# ── R7-1: every protocol error field, for every adapter ───────────────

_CAP = "monthly spending cap reached"
_THROTTLE = "429 Too Many Requests"


def _events(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events)


_R7_STREAMS = {
    "ollama_failed_stdout": ("ollama", {"stderr": "HTTP 429", "stdout": _CAP}),
    "claude_error_without_is_error": (
        "claude",
        {"stderr": "HTTP 429", "stdout": json.dumps({"error": {"message": _CAP}})},
    ),
    "claude_errors_with_is_error_false": (
        "claude",
        {"stderr": "HTTP 429", "stdout": json.dumps({"is_error": False, "errors": [_CAP]})},
    ),
    "claude_event_after_a_warning_line": (
        "claude",
        {"stderr": "HTTP 429", "stdout": "warning\n" + json.dumps({"errors": [_CAP]})},
    ),
    "codex_outer_masks_nested": (
        "codex",
        {"stdout": _events({"type": "error", "message": _THROTTLE, "error": {"message": _CAP}})},
    ),
    "codex_nested_masks_outer": (
        "codex",
        {
            "stdout": _events(
                {"type": "turn.failed", "message": _CAP, "error": {"message": _THROTTLE}}
            )
        },
    ),
    "codex_error_item": (
        "codex",
        {
            "stderr": "HTTP 429",
            "stdout": _events(
                {"type": "item.completed", "item": {"type": "error", "message": _CAP}}
            ),
        },
    ),
    "gemini_nested_detail": (
        "gemini",
        {
            "stderr": "HTTP 429",
            "stdout": json.dumps({"error": {"code": 429, "details": [{"reason": _CAP}]}}),
        },
    ),
}


@pytest.mark.parametrize("case", sorted(_R7_STREAMS))
def test_every_protocol_error_field_closes_the_lane(tmp_path, monkeypatch, sleeps, case):
    agent, streams = _R7_STREAMS[case]
    adapter, calls = _cli_adapter(monkeypatch, agent, **streams)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, agent))
    assert len(calls) == 1
    _assert_spend_cap_once(outcome, sleeps)


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": 429, "metadata": {"raw": _CAP}}},
        {"errors": [{"code": 429, "message": _CAP}]},
        {"choices": [{"error": {"code": 429, "message": _CAP}, "message": {"content": "half"}}]},
        {"message": f"{_THROTTLE}: {_CAP}"},
    ],
    ids=["error", "errors", "choice_error", "bare_message"],
)
def test_openrouter_body_error_fields_close_the_lane(tmp_path, monkeypatch, sleeps, body):
    calls = []
    monkeypatch.setattr(openrouter_api, "_post_chat", lambda *_a: calls.append(1) or body)
    adapter = openrouter_api.OpenRouterAPIExecutor()
    monkeypatch.setattr(adapter, "is_available", lambda: True)
    outcome = _chain(adapter).dispatch(_adapter_task(tmp_path, "openrouter"))
    assert len(calls) == 1
    _assert_spend_cap_once(outcome, sleeps)


@pytest.mark.parametrize(
    ("agent", "stdout"),
    [
        ("claude", json.dumps({"is_error": False, "subtype": "success", "result": _CAP})),
        ("gemini", json.dumps({"response": _CAP})),
        (
            "codex",
            _events({"type": "item.completed", "item": {"type": "agent_message", "text": _CAP}}),
        ),
    ],
    ids=["claude", "gemini", "codex"],
)
def test_completed_reply_is_never_classified(tmp_path, monkeypatch, agent, stdout):
    # R13-4: a nonzero exit reads the whole of stdout, so a cap anywhere in it
    # fails closed instead of being retried or treated as an ordinary error.
    adapter, _ = _cli_adapter(monkeypatch, agent, stdout=stdout, stderr="boom")
    outcome = adapter.dispatch(_adapter_task(tmp_path, agent))
    assert executor_fallback.classify(outcome, harness=agent).code == "spend_cap"
    # A clean exit with the same reply is a success and is never classified.
    clean, _ = _cli_adapter(monkeypatch, agent, stdout=stdout, exit_code=0)
    other = tmp_path / "clean"
    other.mkdir()
    assert clean.dispatch(_adapter_task(other, agent)).success


# ── R7-2: one scrubber before anything is persisted ───────────────────

# Assembled so no home path appears in repo text; shapes no regex knows.
_HOME_PATH = "/Us" + "ers/synthetic-person/models/local.gguf"
_OPAQUE = {
    "OPENAI_API_KEY": "opaque-openai-value-0001",
    "ANTHROPIC_API_KEY": "opaque-anthropic-value-0002",
    "OPENROUTER_API_KEY": "opaque-router-value-0003",
    "ACME_SERVICE_TOKEN": "opaque-acme-value-0004",
}


def _set_opaque(monkeypatch) -> list[str]:
    for name, value in _OPAQUE.items():
        monkeypatch.setenv(name, value)
    return [*_OPAQUE.values(), "synthetic-person"]


@pytest.mark.parametrize("success", [True, False])
def test_paths_and_known_values_reach_neither_ledger_nor_envelope(
    tmp_path, monkeypatch, capsys, success
):
    secrets = _set_opaque(monkeypatch)
    model = f"gemini-x {_HOME_PATH} {' '.join(_OPAQUE.values())}"
    run = result("gemini", success=success, stderr=f"boom {model}", model_version=model)
    fakes = {name: FakeExecutor(name) for name in ("claude", "codex")}
    fakes["gemini"] = FakeExecutor("gemini", run)
    plan_dir, volley = _volley(tmp_path, monkeypatch, **fakes)

    ledger = producers.ledger_path(plan_dir, "F001").read_text()
    envelope = volley.audit_paths[0].read_text()
    output = capsys.readouterr().out
    for secret in secrets:
        for text in (ledger, envelope, _persisted(plan_dir), output):
            assert secret not in text
    row = json.loads(ledger.splitlines()[0])
    assert row["family"] == "google"  # from the original identity
    assert row["model"] == "unrecognized"
    assert json.loads(envelope)["producer"]["model"] == row["model"]


def test_successful_claude_model_loses_its_path_but_keeps_its_identity(tmp_path, monkeypatch):
    payload = {"result": "done", "modelUsage": {_HOME_PATH: {}}}
    adapter, _ = _cli_adapter(monkeypatch, "claude", exit_code=0, stdout=json.dumps(payload))
    outcome = adapter.dispatch(_adapter_task(tmp_path, "claude"))
    assert (outcome.model_version, outcome.identity_model) == ("unrecognized", _HOME_PATH)
    assert _HOME_PATH not in repr(outcome.model_version)


def test_home_outside_the_usual_roots_is_removed(monkeypatch):
    from dontpanic_orchestrate.diagnostic_text import clean_text

    home = "/srv/people/synthetic-person"
    monkeypatch.setenv("HOME", home)
    cleaned = clean_text(f"model=m@{home}/x.gguf end")
    assert cleaned == "model=m@[local-path] end"


def test_timeout_streams_are_fingerprinted_not_stored(monkeypatch):
    secrets = _set_opaque(monkeypatch)
    text = f"partial {_HOME_PATH} {' '.join(_OPAQUE.values())}\n".encode()
    binary = b"\xff\xfe " + text
    run = dataclasses.replace(proc(1), timed_out=True, stdout=text, stderr=binary)

    markers = audit_writer._stream_markers(run)

    assert markers[0].startswith("partial_stdout=len=")
    assert f"len={len(text)}" in markers[0] and "sha256=" in markers[0]
    assert markers[1].startswith("partial_stderr=len=")
    assert not any(word in " ".join(markers) for word in [*secrets, "partial /"])


# ── R7-3: the effective execution directory is the one observed ───────


@pytest.mark.parametrize("stderr", ["503 overloaded", "429 rate limit", SPEND_CAP])
def test_clean_runner_flag_never_replaces_an_unknown_wrapper_snapshot(
    tmp_path, monkeypatch, sleeps, stderr
):
    monkeypatch.setattr(subprocess_runner, "_snapshot_worktree", lambda _cwd: None)
    primary, codex = _failed(stderr=stderr, changed=False), FakeExecutor("codex")
    outcome = _chain(primary, codex).dispatch(task(tmp_path, cwd=None))
    # Unknown before the launch: not even the primary runs.
    assert (primary.calls, codex.calls, sleeps) == (0, 0, [])
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_unknown"


def test_write_into_the_inherited_directory_is_detected(tmp_path, monkeypatch):
    tree = _tree(tmp_path)
    monkeypatch.chdir(tree)
    writer = _Writing("gemini", result("gemini", stderr="503 overloaded", changed=False))
    codex = FakeExecutor("codex")
    outcome = _chain(writer, codex).dispatch(task(tmp_path, cwd=None))
    assert codex.calls == 0
    assert writer.tasks[0].cwd.resolve() == tree.resolve()
    assert outcome.fallback["fallback_refused_reason"] == "primary_worktree_changed"


# ── R7-4: the model a backup reports is held to the same exclusions ───


@pytest.mark.parametrize(
    ("reported", "extra", "reason"),
    [
        ("gpt-5", {}, "same_family_as_primary"),
        ("mystery-1", {}, "unmapped_family"),
        ("grok-9", {}, "same_vendor_as_auditor"),
        ("gemini-9", {"goal_auditor": ("gemini", None)}, "same_vendor_as_auditor"),
    ],
)
@pytest.mark.parametrize("success", [True, False])
def test_backup_reporting_an_excluded_model_is_refused(
    tmp_path, sleeps, success, reported, extra, reason
):
    run = result("claude", success=success, stderr="429 rate limit", model_version=reported)
    claude, later = FakeExecutor("claude", run), FakeExecutor("gemini")
    chain = _chain(_failed("codex", SPEND_CAP), claude, later, **extra)
    outcome = chain.dispatch(task(tmp_path))

    assert (claude.calls, later.calls, sleeps) == (1, 0, [])
    assert outcome.success is False
    assert outcome.fallback["fallback_refused_reason"] == "fallback_identity_conflict"
    assert outcome.fallback["hops"][0]["reason"] == f"reported_{reason}"
    assert producers.unattributed_mutation(outcome)
    marker = "producer_provenance=incomplete reason=backup_identity_conflict"
    assert marker in audit_markers(outcome.fallback)


def test_backup_reporting_a_contributor_family_is_refused(tmp_path):
    plan_id = "2026-01-01-001-feat-x"
    (tmp_path / "plan.md").write_text(f"---\nid: {plan_id}\n---\n")
    rows = producers.build_records(
        result("gemini", success=True),
        harness="gemini",
        requested_model=None,
        plan_id=plan_id,
        feature_id="F001",
    )
    producers.append(tmp_path, rows)
    claude = FakeExecutor("claude", result("claude", success=True, model_version="gemini-9"))
    outcome = _chain(_failed("codex", SPEND_CAP), claude).dispatch(task(tmp_path))
    assert outcome.fallback["hops"][0]["reason"] == "reported_contributor_family"


def test_conflicting_backup_keeps_landed_provenance_and_is_never_audited(tmp_path, monkeypatch):
    claude = FakeExecutor("claude", result("claude", success=True, model_version="gpt-5"))
    chain = _chain(_failed("codex", SPEND_CAP), claude)
    auditor = FakeExecutor("claude")
    monkeypatch.setattr(supervisor, "_resolve_role_executor", lambda *_a, **_k: chain)
    plan_dir, volley = _volley(tmp_path, monkeypatch, claude=auditor)

    assert (claude.calls, auditor.calls) == (1, 0)
    assert volley.final_status == "blocked"
    assert _refusal_marker(volley, "fallback_identity_conflict")
    # Requested and reported identities both landed, plus the incompleteness row.
    assert _rows(plan_dir) == [("claude", True), ("claude", True), ("unattributed", True)]
    prov = producers.load_provenance(plan_dir, "F001")
    assert (prov.state, prov.families) == ("incomplete", frozenset({"anthropic", "openai"}))


# ── R15-5: an unlisted fallback model does not hold an independent auditor ──


@pytest.mark.parametrize("auditor", ["claude", "codex"])
def test_single_agent_audit_after_a_fallback_with_an_unlisted_model(
    tmp_path, bin_dir, sleeps, monkeypatch, auditor
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "claude"])
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])  # names "gpt-5"
    install_fake_cli(bin_dir, "claude", [CLAUDE_SIGNOFF])

    implemented = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")
    envelope = json.loads(implemented.read_text())
    assert envelope["model_version"] == "unrecognized"
    assert (envelope["producer"]["family"], envelope["producer"]["via_fallback"]) == (
        "openai",
        True,
    )

    if auditor == "codex":  # the producer's own family is still held
        gc.save_config(gc.GlobalConfig(roles=gc.RolesConfig(auditor="codex")))
        plan_md = plan_dir / "plan.md"
        plan_md.write_text(plan_md.read_text().replace("  - claude\n", "  - codex\n"))
    path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="auditor")

    audit = json.loads(path.read_text())
    assert audit["agent"] == auditor
    held = auditor == "codex"
    assert audit["audit_status"] == ("inconclusive" if held else "signed_off")
    assert (executor_fallback.SAME_VENDOR_HOLD_MESSAGE in audit["summary"]) is held


def test_legacy_envelope_without_producer_evidence_is_still_checked(tmp_path):
    (tmp_path / "audit").mkdir()
    path = tmp_path / "audit" / "codex-implementer-F001-i0.json"
    legacy = {
        "agent": "codex",
        "model_version": "unrecognized",
        "validation_performed": ["fallback_used=yes"],
    }
    path.write_text(json.dumps(legacy))
    assert supervisor._fallback_work_matches_auditor(tmp_path, "F001", "claude", None)
    path.write_text(json.dumps({**legacy, "producer": {"family": "openai"}}))
    assert not supervisor._fallback_work_matches_auditor(tmp_path, "F001", "claude", None)
    # What the legacy check leaves alone is judged by provenance: no ledger row
    # confirms this producer, so the audit is held.
    provenance = producers.load_provenance(tmp_path, "F001")
    assert supervisor._audit_held_by_provenance(provenance, "claude", None, (), None)


# ── R16-4: a token count that is text never reaches the operator ──────


@pytest.mark.parametrize("auditor", ["claude", "codex"])
def test_text_as_a_token_count_stays_out_of_an_auditor_dispatch(
    tmp_path, bin_dir, sleeps, monkeypatch, capfd, auditor
):
    canary = "SYNTHETIC-CANARY-token-count"
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", auditor])
    if auditor == "claude":
        body = json.loads(CLAUDE_SIGNOFF["stdout"])
        body.update(usage={"input_tokens": canary}, total_cost_usd=canary, duration_ms=canary)
        run = {**CLAUDE_SIGNOFF, "stdout": json.dumps(body)}
    else:
        done = {"type": "turn.completed", "usage": {"input_tokens": canary}}
        run = {**CODEX_SIGNOFF, "stdout": f"{CODEX_SIGNOFF['stdout'].rstrip()}\n{json.dumps(done)}"}
    install_fake_cli(bin_dir, auditor, [run])

    code = cli.main([str(plan_dir), "--feature", "F001", "--role", "auditor"])

    out, err = capfd.readouterr()
    assert len(calls_of(bin_dir, auditor)) == 1
    assert code == 0, err
    assert canary not in out + err
    written = [path for path in plan_dir.rglob("*") if path.is_file()]
    assert any(path.parent.name == "audit" for path in written)
    assert not [path for path in written if canary in path.read_text(errors="replace")]

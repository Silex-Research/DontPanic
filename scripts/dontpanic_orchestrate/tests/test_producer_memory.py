"""M1 decisions 10 and 11 — independence is judged from actual producers,
remembered for the whole candidate. Fake CLIs and fake dispatch only."""

# ruff: noqa: F811 -- imported pytest fixtures are requested by name

from __future__ import annotations

import json

import pytest

from dontpanic_orchestrate import (
    completion_dispatch,
    external_goal_audit,
    producers,
    supervisor,
)
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate.config.worker_profiles import WorkerProfile
from dontpanic_orchestrate.executor_fallback import SAME_VENDOR_HOLD_MESSAGE
from dontpanic_orchestrate.executors import AGENT_REGISTRY
from dontpanic_orchestrate.sufficiency_auditor import _resolve_goal_auditor_agent

from ._m1_fakes import FakeExecutor, result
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

GEMINI_OK = {"stdout": json.dumps(OK_PAYLOAD)}
OVERRIDE = "DONTPANIC_GOAL_AUDITOR_ALLOW_SAME_VENDOR"


def _row(plan_dir, harness="codex", family="openai", **overrides) -> producers.ProducerRecord:
    values = {
        "plan_id": plan_dir.name,
        "feature_id": "F001",
        "iteration": 0,
        "harness": harness,
        "family": family,
        "via_fallback": True,
        "recorded_at": "2026-01-01T00:00:00Z",
    }
    values.update(overrides)
    return producers.ProducerRecord(**values)


def _goal_auditor(name: str, **profiles: WorkerProfile) -> None:
    gc.save_config(
        gc.GlobalConfig(roles=gc.RolesConfig(goal_auditor=name), worker_profiles=profiles or None)
    )


@pytest.fixture
def plan_dir(tmp_path):
    return _make_volley_plan(tmp_path)


# ── ledger ────────────────────────────────────────────────────────────


def test_provenance_states(plan_dir):
    assert producers.load_provenance(plan_dir).state == "absent"
    producers.append(plan_dir, [_row(plan_dir), _row(plan_dir, "claude", None, landed=False)])
    prov = producers.load_provenance(plan_dir, "F001")
    assert (prov.state, prov.families, prov.has_fallback) == (
        "complete",
        frozenset({"openai"}),
        True,
    )
    assert producers.load_provenance(plan_dir, "F002").state == "absent"
    producers.ledger_path(plan_dir, "F001").open("a").write("not json\n")
    assert producers.load_provenance(plan_dir).state == "incomplete"


def test_envelope_with_producer_but_no_ledger_is_incomplete(plan_dir):
    audit = plan_dir / "audit"
    audit.mkdir()
    (audit / "codex-implementer-F001-i0.json").write_text(
        json.dumps({"agent": "codex", "producer": {}})
    )
    assert producers.load_provenance(plan_dir, "F001").state == "incomplete"


def test_older_envelopes_are_folded_into_an_m1_candidate(plan_dir):
    producers.append(plan_dir, [_row(plan_dir, "gemini", "google", via_fallback=False)])
    (plan_dir / "audit" / "claude-implementer-F001-i1.json").write_text(
        json.dumps({"agent": "claude"})
    )
    assert producers.load_provenance(plan_dir, "F001").families == {"google", "anthropic"}


@pytest.mark.parametrize(
    ("changed", "success", "landed"),
    [(False, False, False), (True, False, True), (None, False, True), (False, True, True)],
)
def test_landed_rule(changed, success, landed):
    rows = producers.build_records(
        result("codex", success=success, changed=changed),
        harness="codex",
        requested_model=None,
        plan_id="p",
        feature_id="F001",
    )
    assert [r.landed for r in rows] == [landed]


def test_reported_model_discrepancy_records_both(plan_dir):
    rows = producers.build_records(
        result("claude", success=True, model_version="gpt-5"),
        harness="claude",
        requested_model=None,
        plan_id="p",
        feature_id="F001",
    )
    assert [r.family for r in rows] == ["anthropic", "openai"]


# ── decision 10: goal audit ───────────────────────────────────────────


def test_goal_auditor_matching_actual_producer_is_refused_before_dispatch(plan_dir, monkeypatch):
    # Configured implementer is gemini; codex fallback did the work; the goal
    # auditor is an openai model behind a different harness profile.
    monkeypatch.setenv(OVERRIDE, "1")
    _goal_auditor("router", router=WorkerProfile(harness="openrouter", model="openai/gpt-5"))
    producers.append(plan_dir, [_row(plan_dir)])
    dispatched = []

    with pytest.raises(completion_dispatch.SameVendorRefused, match="openai"):
        completion_dispatch.dispatch_completion_audit(
            plan_dir,
            findings=[],
            implementer_agent="gemini",
            dispatch=lambda *a: dispatched.append(a) or "[]",
        )
    assert dispatched == []


def test_independent_goal_auditor_proceeds(plan_dir):
    producers.append(plan_dir, [_row(plan_dir)])
    assert _resolve_goal_auditor_agent(plan_dir, use_provenance=True) == "claude"
    assert completion_dispatch._resolve_auditor_or_translate_same_vendor(plan_dir, None) == "claude"


def test_legacy_evidence_keeps_the_override(plan_dir, monkeypatch):
    _goal_auditor("gemini")
    with pytest.raises(completion_dispatch.SameVendorRefused):
        completion_dispatch._resolve_auditor_or_translate_same_vendor(plan_dir, None)
    monkeypatch.setenv(OVERRIDE, "1")
    assert completion_dispatch._resolve_auditor_or_translate_same_vendor(plan_dir, None) == "gemini"


def test_incomplete_evidence_fails_closed(plan_dir, monkeypatch):
    monkeypatch.setenv(OVERRIDE, "1")
    producers.append(plan_dir, [_row(plan_dir, family=None)])
    with pytest.raises(completion_dispatch.SameVendorRefused, match="incomplete"):
        completion_dispatch._resolve_auditor_or_translate_same_vendor(plan_dir, None)


def test_goal_audit_discards_a_reply_from_a_conflicting_model(plan_dir):
    producers.append(plan_dir, [_row(plan_dir)])
    AGENT_REGISTRY["claude"] = lambda: FakeExecutor(
        "claude", result("claude", success=True, model_version="gpt-5")
    )
    with pytest.raises(completion_dispatch.SameVendorRefused, match="discarded"):
        completion_dispatch._dispatch_via_executor("claude", "p", plan_dir=plan_dir)


def test_invalid_policy_refuses_goal_audit(plan_dir):
    gc.save_config(gc.GlobalConfig(executor_policy={"typo": 1}))
    with pytest.raises(completion_dispatch.SufficiencyAuditError, match="executor_policy"):
        completion_dispatch._resolve_auditor_or_translate_same_vendor(plan_dir, None)


def test_external_attach_checks_actual_producers(plan_dir, monkeypatch):
    monkeypatch.setenv(OVERRIDE, "1")
    assert external_goal_audit._check_producer_independence(plan_dir, "grok") is False
    producers.append(plan_dir, [_row(plan_dir, "grok", "xai")])
    with pytest.raises(external_goal_audit.ExternalGoalAuditError, match="actual producers"):
        external_goal_audit.attach_external_goal_audit(plan_dir, vendor="grok", response_text="x")
    with pytest.raises(external_goal_audit.ExternalGoalAuditError, match="unknown"):
        external_goal_audit._check_producer_independence(plan_dir, "mystery")


# ── decision 11: the whole candidate ──────────────────────────────────


def test_two_round_volley_remembers_the_fallback_round(
    tmp_path,
    bin_dir,
    sleeps,
    monkeypatch,
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    needs_work = {
        "stdout": json.dumps(
            {
                "result": "Reviewed.\nEnv: dev\nFINDING (high, correctness): still broken.\n"
                "Verdict: needs_changes",
                "usage": {},
            }
        )
    }
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}, GEMINI_OK])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])
    install_fake_cli(bin_dir, "claude", [needs_work, CLAUDE_SIGNOFF])

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "signed_off"
    assert len(calls_of(bin_dir, "gemini")) == 2
    prov = producers.load_provenance(plan_dir, "F001")
    assert (prov.families, prov.has_fallback) == (frozenset({"openai", "google"}), True)


@pytest.mark.parametrize("entry", ["volley", "single_agent"])
def test_round_one_contributor_still_cannot_audit_later_work(
    tmp_path,
    bin_dir,
    sleeps,
    monkeypatch,
    entry,
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "codex"])
    producers.append(plan_dir, [_row(plan_dir)])  # codex landed fallback work earlier
    install_fake_cli(bin_dir, "gemini", [GEMINI_OK])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])

    if entry == "volley":
        volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)
        assert volley.final_status == "blocked"
        assert SAME_VENDOR_HOLD_MESSAGE in volley.reason
        path = volley.audit_paths[-1]
    else:
        supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")
        path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="auditor")

    audit = json.loads(path.read_text())
    assert audit["audit_status"] == "inconclusive"
    assert SAME_VENDOR_HOLD_MESSAGE in audit["summary"]


def test_contributor_family_is_not_chosen_as_backup(
    tmp_path,
    bin_dir,
    sleeps,
    monkeypatch,
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    producers.append(plan_dir, [_row(plan_dir)])
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])
    install_fake_cli(bin_dir, "claude", [CLAUDE_SIGNOFF])

    path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")

    assert calls_of(bin_dir, "codex") == [] and calls_of(bin_dir, "claude") == []
    joined = "\n".join(json.loads(path.read_text())["validation_performed"])
    assert "reason=contributor_family" in joined


def test_per_call_policy_and_invalid_policy_at_the_entry_points(
    tmp_path,
    bin_dir,
    sleeps,
    monkeypatch,
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])

    path = supervisor.dispatch_single_agent(
        plan_dir, "F001", executor_policy={"chains": {"gemini": []}}
    )
    assert calls_of(bin_dir, "codex") == []
    assert json.loads(path.read_text())["agent"] == "gemini"

    with pytest.raises(ValueError, match="invalid per_call executor_policy"):
        supervisor.dispatch_volley(plan_dir, "F001", executor_policy={"typo": 1})
    assert len(calls_of(bin_dir, "gemini")) == 1

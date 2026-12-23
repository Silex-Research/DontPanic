"""Issue #109 / M1 — implementer fallback chain. Fake binaries only."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dontpanic_orchestrate import (
    audit_writer,
    executor_fallback,
    producers,
    subprocess_runner,
    supervisor,
)
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate.executors import ClaudeCLIExecutor, GeminiCLIExecutor

from ._fixture_git import disable_fixture_signing
from .test_gemini_cli_executor import (
    FAKE_KEY,
    OK_PAYLOAD,
    auth_settings,
    calls_of,
    clean_gemini_home,  # noqa: F401 -- autouse: hermetic HOME for the preflight
    install_fake_cli,
    make_task,
    write_settings,
)

_REAL_GIT = shutil.which("git")

_CLAUDE_USAGE = {"modelUsage": {"claude-sonnet-5": {}}, "usage": {}}
CLAUDE_OK = {"stdout": json.dumps({"result": "claude did it @KEY@", **_CLAUDE_USAGE})}
CLAUDE_SIGNOFF = {
    "stdout": json.dumps({"result": "Audited cleanly. Verdict: signed_off", **_CLAUDE_USAGE})
}
# The only shape that is retried: Retry-After with a per-minute rate message.
TRANSIENT = "429 rate limit: requests per minute. Retry-After: 4"
CODEX_SIGNOFF = {
    "stdout": (
        # Model evidence: a backup that names none is refused.
        json.dumps({"type": "thread.started", "model": "gpt-5"})
        + "\n"
        + json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "agent_message",
                    "text": "Audited cleanly. Verdict: signed_off",
                },
            }
        )
        + "\n"
        + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}})
        + "\n"
    )
}


@pytest.fixture
def bin_dir(tmp_path, monkeypatch) -> Path:
    """PATH holds only the fake bin dir (+ a git shim for worktree detection)."""
    path = tmp_path / "bin"
    path.mkdir()
    if _REAL_GIT:
        git_shim = path / "git"
        git_shim.write_text(
            f"#!{sys.executable}\n"
            f"import os, sys\n"
            f"os.execv({_REAL_GIT!r}, [{_REAL_GIT!r}, *sys.argv[1:]])\n"
        )
        git_shim.chmod(0o755)
    monkeypatch.setenv("PATH", str(path))
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    return path


def _init_git_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        subprocess.run([_REAL_GIT or "git", "init", "-q"], cwd=repo, check=True)
        disable_fixture_signing(repo)
    return repo


def _install_writing_gemini(
    bin_dir: Path,
    filename: str,
    content: str,
    *,
    exit_code: int = 1,
    stderr: str = "503 overloaded",
) -> Path:
    """Install a fake gemini CLI that writes a file in cwd before exiting."""
    calls = bin_dir / "gemini.calls.jsonl"
    script = bin_dir / "gemini"
    script.write_text(
        f"#!{sys.executable}\n"
        f"import json, os, sys\n"
        f"from pathlib import Path\n"
        f"with open({str(calls)!r}, 'a') as fh:\n"
        f"    fh.write(json.dumps({{'argv': sys.argv[1:]}}) + '\\n')\n"
        f"Path({filename!r}).write_text({content!r})\n"
        f"key = os.environ.get('GEMINI_API_KEY', '')\n"
        f"sys.stderr.write({stderr!r}.replace('@KEY@', key))\n"
        f"sys.exit({exit_code})\n"
    )
    script.chmod(0o755)
    return script


def _make_volley_plan(tmp_path: Path, *, agents: list[str] | None = None) -> Path:
    """Create a minimal valid plan directory for dispatch_volley / dispatch_single_agent."""
    plan_id = "2026-04-25-003-infra-fallback-volley"
    plan_dir = tmp_path / "docs" / "plans" / plan_id
    plan_dir.mkdir(parents=True, exist_ok=True)
    agents_block = ""
    if agents is not None:
        items = "\n".join(f"  - {a}" for a in agents)
        agents_block = f"agents_required:\n{items}\n"
    plan_md = (
        f"---\n"
        f"id: {plan_id}\n"
        f"title: Fallback volley test\n"
        f"type: infra\n"
        f"tier: trivial\n"
        f"status: active\n"
        f'date: "2026-04-25"\n'
        f"description: Test plan for Gemini implementer fallback policy.\n"
        f"{agents_block}"
        f"loop_caps:\n"
        f"  max_iterations: 1\n"
        f"  hard_stop: false\n"
        f"privacy_tier: internal\n"
        f"links:\n"
        f"  features: ./features.json\n"
        f"---\n\n"
        f"# Fallback volley test\n\n"
        f"## Target\n\n"
        f"```yaml\n"
        f"target_env: dev\n"
        f"target_project: none\n"
        f"```\n"
    )
    features = {
        "task_id": plan_id,
        "schema_version": "1.0",
        "features": [
            {
                "id": "F001",
                "category": "test",
                "phase": 0,
                "description": "Exercise implementer fallback policy.",
                "steps": ["implement", "audit"],
                "acceptance": "Fallback policy is enforced.",
                "passes": False,
                "depends_on": [],
            }
        ],
    }
    (plan_dir / "plan.md").write_text(plan_md)
    (plan_dir / "features.json").write_text(json.dumps(features, indent=2) + "\n")
    return plan_dir


def _setup_volley_repo(tmp_path: Path, monkeypatch) -> Path:
    repo = _init_git_repo(tmp_path / "repo")
    # The audit writer derives the repo name from the cwd.
    monkeypatch.chdir(repo)
    monkeypatch.setattr(
        supervisor,
        "_validate_environment_registry",
        lambda *args, **kwargs: (None, repo, "[test] clean repo"),
    )
    return repo


@pytest.fixture
def sleeps(monkeypatch) -> list[float]:
    recorded: list[float] = []
    monkeypatch.setattr(executor_fallback, "_sleep", recorded.append)
    return recorded


def _pin_goal_auditor_codex() -> None:
    """An unset goal auditor inherits the configured auditor (claude), which
    reserves claude for audit."""
    gc.save_config(gc.GlobalConfig(roles=gc.RolesConfig(goal_auditor="codex")))


def _seed_claude_contribution(plan_dir: Path) -> None:
    """Ledger row: claude already landed fallback work on F001."""
    producers.append(
        plan_dir,
        [
            producers.ProducerRecord(
                plan_id=plan_dir.name,
                feature_id="F001",
                iteration=0,
                harness="claude",
                family="anthropic",
                via_fallback=True,
                recorded_at="2026-01-01T00:00:00Z",
            )
        ],
    )


def _chain(**kwargs):
    # Existing fallback-to-claude unit tests exercise a non-claude auditor so
    # they test transport fallback rather than the default same-vendor refusal.
    kwargs.setdefault("auditor_agent", "codex")
    return executor_fallback.FallbackExecutor(GeminiCLIExecutor(), ClaudeCLIExecutor(), **kwargs)


def _run(tmp_path, bin_dir, gemini_runs, claude_runs=(CLAUDE_OK,), **task_overrides):
    install_fake_cli(bin_dir, "gemini", list(gemini_runs))
    install_fake_cli(bin_dir, "claude", list(claude_runs))
    task_overrides.setdefault("cwd", _init_git_repo(tmp_path / "repo"))
    return _chain().dispatch(make_task(tmp_path, **task_overrides))


def _counts(bin_dir):
    return len(calls_of(bin_dir, "gemini")), len(calls_of(bin_dir, "claude"))


def _unknown_after_launch(monkeypatch, bin_dir):
    """Snapshots work until gemini has run, then become unknown. (Unknown before
    the launch refuses the launch itself.)"""
    real = subprocess_runner._snapshot_worktree
    monkeypatch.setattr(
        subprocess_runner,
        "_snapshot_worktree",
        lambda cwd: None if calls_of(bin_dir, "gemini") else real(cwd),
    )


def test_happy_path_does_not_fall_back(tmp_path, bin_dir, sleeps):
    result = _run(tmp_path, bin_dir, [{"stdout": json.dumps(OK_PAYLOAD)}])
    assert (result.agent, result.success, result.fallback) == ("gemini", True, None)
    assert _counts(bin_dir) == (1, 0)


def test_429_retries_once_then_falls_back(tmp_path, bin_dir, sleeps, capsys):
    run = {"exit": 1, "stderr": f"HTTP {TRANSIENT} for @KEY@"}
    result = _run(tmp_path, bin_dir, [run], model="gemini-4-neon")

    assert _counts(bin_dir) == (2, 1)
    assert sleeps == [4.0]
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
        {"exit": 1, "stderr": TRANSIENT},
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
        ({"exit": 1, "stderr": "429 No capacity available"}, "spend_cap"),
        ({"stdout": "not json at all"}, "spend_cap"),
        ({"exit": 1, "stderr": "service unavailable"}, "capacity"),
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


def test_unclassified_error_stops_without_fallback(tmp_path, bin_dir, sleeps):
    result = _run(tmp_path, bin_dir, [{"exit": 1, "stderr": "something broke"}])
    assert _counts(bin_dir) == (1, 0)
    assert sleeps == []
    assert (result.agent, result.success, result.fallback) == ("gemini", False, None)
    assert executor_fallback.classify(result).code == "error"


@pytest.mark.parametrize(
    "run",
    [
        {"stdout": json.dumps({"response": "I could not finish the feature. 503 capacity"})},
        {"stdout": json.dumps({"response": ""}), "stderr": "retrying after 429"},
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
    tree = _init_git_repo(tmp_path / "repo")
    result = _chain().dispatch(make_task(tmp_path, cwd=tree))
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
    repo = _init_git_repo(tmp_path / "repo")
    result = _chain().dispatch(make_task(tmp_path, cwd=repo))
    assert (result.agent, result.success) == ("gemini", False)
    assert result.fallback["fallback_used"] is False
    assert "not run" in result.error


def test_fallback_respects_its_quota_gate(tmp_path, bin_dir, sleeps):
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    repo = _init_git_repo(tmp_path / "repo")

    def refuse(agent):
        raise supervisor.QuotaExceeded(f"{agent} over cap")

    result = _chain(before_fallback=refuse).dispatch(make_task(tmp_path, cwd=repo))
    assert result.success is False
    assert "claude over cap" in result.error
    assert calls_of(bin_dir, "claude") == []


def test_only_gemini_implementer_gets_a_chain(bin_dir):
    """M1: every coding harness has a default chain; other roles have none."""
    for primary, first in [("gemini", "claude"), ("claude", "codex"), ("codex", "claude")]:
        assert executor_fallback.fallback_harness_for(primary, "implementer") == first
        assert executor_fallback.FALLBACK_HARNESS[primary] == first
        assert executor_fallback.fallback_harness_for(primary, "auditor") is None
    assert executor_fallback.fallback_harness_for("ollama", "implementer") is None


def test_supervisor_resolves_chain_when_gemini_is_unavailable(bin_dir):
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    executor = supervisor._resolve_role_executor("gemini", "implementer")
    assert isinstance(executor, executor_fallback.FallbackExecutor)
    assert executor.auditor_agent == "claude"
    with pytest.raises(RuntimeError, match="not available"):
        supervisor._resolve_role_executor("gemini", "auditor")


def test_supervisor_fails_when_neither_harness_can_run(bin_dir):
    with pytest.raises(RuntimeError, match="not available") as excinfo:
        supervisor._resolve_role_executor("gemini", "implementer")
    for name in ("gemini", "claude", "codex"):
        assert name in str(excinfo.value)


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


# ── Finding 1: same-vendor fallback refusal & operator override ───────────


def test_allow_same_vendor_fallback_helper(monkeypatch):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    assert executor_fallback.allow_same_vendor_fallback() is False
    for falsy in ("", "0", "false", "no", "off"):
        monkeypatch.setenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, falsy)
        assert executor_fallback.allow_same_vendor_fallback() is False
    for truthy in ("1", "true", "TRUE", "yes", " Yes "):
        monkeypatch.setenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, truthy)
        assert executor_fallback.allow_same_vendor_fallback() is True


def test_volley_default_claude_auditor_refuses_fallback_closed(
    tmp_path, bin_dir, sleeps, monkeypatch, capsys
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)  # default roles: implementer=gemini, auditor=claude
    _pin_goal_auditor_codex()  # M1: nothing independent left, so exhaustion
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 overloaded @KEY@"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert calls_of(bin_dir, "claude") == []
    assert len(calls_of(bin_dir, "gemini")) == 1
    assert volley.final_status == "blocked"
    assert len(volley.audit_paths) == 1
    audit = json.loads(volley.audit_paths[0].read_text())
    assert audit["audit_status"] == "blocked"
    joined = "\n".join(audit["validation_performed"])
    assert "fallback_refused=true fallback_refused_reason=same_vendor_as_auditor" in joined
    assert "fallback to claude refused" in audit["summary"]
    assert "use an auditor from another family" in audit["summary"]
    assert "DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK" not in audit["summary"]
    out = capsys.readouterr().out
    assert "[fallback] REFUSED" in out
    assert FAKE_KEY not in out + json.dumps(audit)


def test_volley_default_roles_skip_claude_and_dispatch_codex(
    tmp_path, bin_dir, sleeps, monkeypatch
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 overloaded"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_SIGNOFF])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "signed_off"
    assert len(calls_of(bin_dir, "codex")) == 1
    # claude ran only as the auditor.
    assert len(calls_of(bin_dir, "claude")) == 1
    impl_audit = json.loads(volley.audit_paths[0].read_text())
    assert impl_audit["agent"] == "codex"
    assert impl_audit["producer"]["family"] == "openai"
    assert impl_audit["producer"]["via_fallback"] is True


def test_volley_non_claude_auditor_allows_fallback_and_attributes_producer(
    tmp_path, bin_dir, sleeps, monkeypatch
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "codex"])
    _pin_goal_auditor_codex()
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 high demand"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "signed_off"
    assert _counts(bin_dir) == (1, 1)
    assert len(calls_of(bin_dir, "codex")) == 1
    impl_audit = json.loads(volley.audit_paths[0].read_text())
    assert impl_audit["agent"] == "claude"
    joined = "\n".join(impl_audit["validation_performed"])
    assert "primary_agent=gemini fallback_agent=claude fallback_used=yes" in joined
    # Kills reverting `producer = result.agent` in supervisor._run_round.
    assert "claude implementer round (iteration 0)" in impl_audit["validation_performed"]
    assert "harness=claude" in joined
    assert "harness=gemini" not in joined
    transcript_text = (plan_dir / "audit" / "transcript.md").read_text()
    assert "| claude / implementer |" in transcript_text


def test_volley_same_vendor_override_allows_fallback_and_records_flags(
    tmp_path, bin_dir, sleeps, monkeypatch, capsys
):
    """M1: the retired override authorizes nothing and records no flags."""
    monkeypatch.setenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, "1")
    repo = _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)  # default roles: gemini impl, claude aud
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 overloaded"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    direct = _chain(auditor_agent="claude").dispatch(make_task(tmp_path, cwd=repo))
    assert direct.fallback["fallback_refused_reason"] == "same_vendor_as_auditor"
    assert "same_vendor_override" not in direct.fallback
    assert calls_of(bin_dir, "claude") == []
    assert "deprecated and has no effect" in capsys.readouterr().out

    install_fake_cli(bin_dir, "claude", [CLAUDE_SIGNOFF])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])
    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "signed_off"
    impl_audit = json.loads(volley.audit_paths[0].read_text())
    assert impl_audit["agent"] == "codex"
    joined = "\n".join(impl_audit["validation_performed"])
    assert "same_vendor_override=true" not in joined
    assert len(calls_of(bin_dir, "claude")) == 1  # the audit, never the build


def test_volley_defense_in_depth_refuses_when_actual_producer_matches_auditor(
    tmp_path, bin_dir, sleeps, monkeypatch
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)  # default auditor is claude
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 capacity"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK, CLAUDE_SIGNOFF])

    # Bypass FallbackExecutor's own pre-dispatch auditor check so _run_round /
    # dispatch_volley must catch the actual producer == auditor_agent.
    monkeypatch.setattr(
        supervisor,
        "_resolve_role_executor",
        lambda agent_name, role, **_kwargs: executor_fallback.FallbackExecutor(
            GeminiCLIExecutor(), ClaudeCLIExecutor(), auditor_agent="codex"
        ),
    )

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "blocked"
    # Claude ran once as the bypassed fallback, never as auditor.
    assert len(calls_of(bin_dir, "claude")) == 1
    assert len(volley.audit_paths) == 1
    impl_audit = json.loads(volley.audit_paths[0].read_text())
    assert impl_audit["audit_status"] == "blocked"
    joined = "\n".join(impl_audit["validation_performed"])
    assert "fallback_refused=true fallback_refused_reason=same_vendor_as_auditor" in joined
    assert "fallback to claude refused" in impl_audit["summary"]


# ── Finding 3: mutant-killing supervisor call-site & Retry-After cap ────


def test_dispatch_single_agent_uses_fallback_wrapper(tmp_path, bin_dir, sleeps, monkeypatch):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "codex"])
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 high demand"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    # Inherited claude goal auditor + codex auditor: the chain exhausts.
    refused = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")
    assert _counts(bin_dir) == (1, 0)
    assert "fallback_refused=true" in "\n".join(
        json.loads(refused.read_text())["validation_performed"]
    )
    (bin_dir / "gemini.calls.jsonl").unlink()
    _pin_goal_auditor_codex()
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 high demand"}])

    audit_path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")

    assert _counts(bin_dir) == (1, 1)
    audit = json.loads(audit_path.read_text())
    assert audit["agent"] == "claude"
    assert audit["audit_status"] == "signed_off"
    joined = "\n".join(audit["validation_performed"])
    assert "produced_by=claude" in joined
    assert "primary_agent=gemini fallback_agent=claude fallback_used=yes" in joined


def test_retry_after_cap_bounds_sleep_at_30s(tmp_path, bin_dir, sleeps):
    runs = [
        {"exit": 1, "stderr": "HTTP 429 requests per minute. Retry-After: 9999"},
        {"stdout": json.dumps(OK_PAYLOAD)},
    ]
    result = _run(tmp_path, bin_dir, runs)
    assert (result.agent, result.success) == ("gemini", True)
    assert len(sleeps) == 1
    assert sleeps[0] <= 30
    assert sleeps[0] == executor_fallback.MAX_RETRY_DELAY_SECONDS


# ── Finding 5: worktree-mutation guard & exit-41 auth failure ───────────


def test_dirty_worktree_refuses_fallback_and_preserves_edit(tmp_path, bin_dir, sleeps, capsys):
    repo = _init_git_repo(tmp_path / "repo")
    _install_writing_gemini(bin_dir, "partial.txt", "wip", exit_code=1, stderr="503 @KEY@")
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    result = _chain(auditor_agent="codex").dispatch(make_task(tmp_path, cwd=repo))

    assert result.success is False
    assert _counts(bin_dir) == (1, 0)
    assert result.fallback["fallback_used"] is False
    assert result.fallback["fallback_refused"] is True
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_changed"
    assert "changed=true" in result.error
    assert (repo / "partial.txt").read_text() == "wip"
    out = capsys.readouterr().out
    assert "[fallback] REFUSED" in out
    assert FAKE_KEY not in repr(result) + out


def test_dirty_worktree_timeout_refuses_fallback(tmp_path, bin_dir, sleeps, capsys):
    from dontpanic_orchestrate.executors import BaseExecutor, DispatchResult
    from dontpanic_orchestrate.subprocess_runner import SubprocessResult

    class _TimedOutDirtyPrimary(BaseExecutor):
        agent_name = "gemini"
        cli_binary = "gemini"

        def is_available(self) -> bool:
            return True

        def dispatch(self, task):
            proc = SubprocessResult(-15, b"", b"", True, 600, True, 0, 0, True, 1)
            return DispatchResult(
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

    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    chain = executor_fallback.FallbackExecutor(
        _TimedOutDirtyPrimary(), ClaudeCLIExecutor(), auditor_agent="codex"
    )
    result = chain.dispatch(make_task(tmp_path))

    assert result.success is False
    assert calls_of(bin_dir, "claude") == []
    assert result.fallback["fallback_used"] is False
    assert result.fallback["fallback_refused"] is True
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_changed"
    assert "changed=true" in result.error
    assert "[fallback] REFUSED" in capsys.readouterr().out


def test_unknown_worktree_state_refuses_fallback(tmp_path, bin_dir, sleeps, monkeypatch, capsys):
    repo = _init_git_repo(tmp_path / "repo")
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 overloaded"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    _unknown_after_launch(monkeypatch, bin_dir)

    result = _chain(auditor_agent="codex").dispatch(make_task(tmp_path, cwd=repo))

    assert result.success is False
    assert _counts(bin_dir) == (1, 0)
    assert result.fallback["fallback_used"] is False
    assert result.fallback["fallback_refused"] is True
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_unknown"
    assert "changed=unknown" in result.error
    assert "[fallback] REFUSED" in capsys.readouterr().out


def test_429_after_worktree_write_refuses_without_retry(tmp_path, bin_dir, sleeps, capsys):
    repo = _init_git_repo(tmp_path / "repo")
    _install_writing_gemini(
        bin_dir, "partial_429.txt", "wip", exit_code=1, stderr="HTTP 429 rate limit"
    )
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    result = _chain(auditor_agent="codex").dispatch(make_task(tmp_path, cwd=repo))

    assert result.success is False
    assert _counts(bin_dir) == (1, 0)
    assert sleeps == []
    assert result.fallback["fallback_used"] is False
    assert result.fallback["fallback_refused"] is True
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_changed"
    assert (repo / "partial_429.txt").read_text() == "wip"
    assert "[fallback] REFUSED" in capsys.readouterr().out


def test_exit_41_auth_failure_refuses_fallback_loudly(tmp_path, bin_dir, sleeps, capsys):
    repo = _init_git_repo(tmp_path / "repo")
    install_fake_cli(
        bin_dir, "gemini", [{"exit": 41, "stderr": "API key revoked or invalid @KEY@"}]
    )
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    result = _chain(auditor_agent="codex").dispatch(make_task(tmp_path, cwd=repo))

    assert result.success is False
    assert _counts(bin_dir) == (1, 0)
    assert sleeps == []
    assert result.fallback["fallback_used"] is False
    assert result.fallback["fallback_refused"] is True
    assert result.fallback["fallback_refused_reason"] == "auth_failure"
    assert result.fallback["primary_reason"] == "auth_failure"
    assert "exit 41" in result.error
    assert "GEMINI_API_KEY" in result.error
    out = capsys.readouterr().out
    assert "[fallback] REFUSED" in out
    assert "exit 41" in out
    assert FAKE_KEY not in repr(result) + out


# ── Round 2: content snapshot, unknown state, same-vendor enforcement ─────


def _commit_repo(tmp_path: Path) -> Path:
    """Repo with one commit holding ``tracked.txt`` and ``.gitignore``."""
    repo = _init_git_repo(tmp_path / "repo")
    (repo / "tracked.txt").write_text("v1")
    (repo / ".gitignore").write_text("ignored.txt\n")
    git = [_REAL_GIT or "git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "add", "tracked.txt", ".gitignore"], cwd=repo, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


@pytest.mark.parametrize("name", ["tracked.txt", "untracked.txt", "ignored.txt"])
def test_reedit_of_already_dirty_file_refuses_fallback(tmp_path, bin_dir, sleeps, name):
    repo = _commit_repo(tmp_path)
    (repo / name).write_text("dirty before dispatch")
    # Different size, so the snapshot differs even within one mtime tick.
    _install_writing_gemini(bin_dir, name, "edited again by gemini, longer than before")
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    result = _chain().dispatch(make_task(tmp_path, cwd=repo))

    assert result.fallback["fallback_refused_reason"] == "primary_worktree_changed"
    assert _counts(bin_dir) == (1, 0)


def test_same_size_reedit_of_dirty_tracked_file_refuses_fallback(tmp_path, bin_dir, sleeps):
    repo = _commit_repo(tmp_path)
    before = "dirty before dispatch"
    after = "dirty before dispatcH"
    assert len(after.encode()) == len(before.encode())
    (repo / "tracked.txt").write_text(before)

    calls = bin_dir / "gemini.calls.jsonl"
    script = bin_dir / "gemini"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"with open({str(calls)!r}, 'a') as fh:\n"
        "    fh.write(json.dumps({'argv': sys.argv[1:]}) + '\\n')\n"
        "path = Path('tracked.txt')\n"
        f"path.write_text({after!r})\n"
        "st = path.stat()\n"
        "os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000_000))\n"
        "sys.stderr.write('503 overloaded')\n"
        "sys.exit(1)\n"
    )
    script.chmod(0o755)
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    result = _chain(auditor_agent="codex").dispatch(make_task(tmp_path, cwd=repo))

    assert result.success is False
    assert result.fallback["fallback_used"] is False
    assert result.fallback["fallback_refused"] is True
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_changed"
    assert _counts(bin_dir) == (1, 0)
    assert (repo / "tracked.txt").read_text() == after


def test_untouched_dirty_tree_still_falls_back(tmp_path, bin_dir, sleeps):
    repo = _commit_repo(tmp_path)
    (repo / "tracked.txt").write_text("dirty before dispatch")
    (repo / "untracked.txt").write_text("also dirty")
    result = _run(tmp_path, bin_dir, [{"exit": 1, "stderr": "503"}], cwd=repo)
    assert (result.agent, result.success) == ("claude", True)
    assert result.fallback["primary_worktree_changed"] is False


def test_model_rejected_with_unchanged_worktree_falls_back(tmp_path, bin_dir, sleeps):
    result = _run(tmp_path, bin_dir, [{"exit": 1, "stderr": "ModelNotFoundError: x"}])
    assert (result.agent, result.success) == ("claude", True)
    assert result.fallback["primary_reason"] == "model_rejected"
    assert result.fallback["primary_worktree_changed"] is False


@pytest.mark.parametrize(
    ("stderr", "code"),
    [("ModelNotFoundError: x", "model_rejected"), ("503 overloaded", "capacity")],
)
def test_unknown_state_after_cli_ran_refuses(tmp_path, bin_dir, sleeps, monkeypatch, stderr, code):
    _unknown_after_launch(monkeypatch, bin_dir)
    result = _run(tmp_path, bin_dir, [{"exit": 1, "stderr": stderr}])
    assert result.fallback["primary_reason"] == code
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_unknown"
    assert _counts(bin_dir) == (1, 0)


def test_timeout_with_unknown_state_refuses(tmp_path, bin_dir):
    from dontpanic_orchestrate.executors import BaseExecutor, DispatchResult
    from dontpanic_orchestrate.subprocess_runner import SubprocessResult

    class _TimedOutUnknownPrimary(BaseExecutor):
        agent_name = "gemini"
        cli_binary = "gemini"

        def dispatch(self, task):
            proc = SubprocessResult(-15, b"", b"", True, 600, True, 0, 0, None, 1)
            return DispatchResult(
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

    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    chain = executor_fallback.FallbackExecutor(
        _TimedOutUnknownPrimary(), ClaudeCLIExecutor(), auditor_agent="codex"
    )
    result = chain.dispatch(make_task(tmp_path))
    assert result.fallback["primary_reason"] == "timeout"
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_unknown"
    assert calls_of(bin_dir, "claude") == []


def test_missing_binary_with_unknown_state_is_refused(tmp_path, bin_dir, monkeypatch):
    monkeypatch.setattr(subprocess_runner, "_snapshot_worktree", lambda cwd: None)
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    result = _chain().dispatch(make_task(tmp_path, cwd=tmp_path))
    assert result.success is False
    # The pre-launch guard refuses before the adapter can report anything.
    assert result.fallback["primary_reason"] == "worktree_unknown"
    assert result.fallback["fallback_refused_reason"] == "primary_worktree_unknown"
    assert calls_of(bin_dir, "claude") == []


@pytest.mark.parametrize(
    ("auditor", "model", "refused"),
    [
        ("openrouter", "anthropic/claude-sonnet-5-5", True),
        ("openrouter", "openai/gpt-5", False),
        (None, None, True),
    ],
)
def test_same_vendor_is_judged_by_model_and_unknown_fails_closed(
    tmp_path, bin_dir, sleeps, monkeypatch, auditor, model, refused
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    repo = _init_git_repo(tmp_path / "repo")

    chain = _chain(auditor_agent=auditor, auditor_model=model)
    result = chain.dispatch(make_task(tmp_path, cwd=repo))

    assert result.fallback["fallback_refused"] is refused
    assert _counts(bin_dir) == (1, 0 if refused else 1)


@pytest.mark.parametrize(
    ("harness", "model", "vendor"),
    [
        ("claude", None, "anthropic"),
        ("gemini", None, "google"),
        ("codex", None, "openai"),
        ("openrouter", "anthropic/x", "anthropic"),
        ("openrouter", "google/gemma", "google"),
        ("ollama", "gpt-oss:20b", "openai"),
        ("ollama", "llama3", "unknown"),
    ],
)
def test_vendor_of(harness, model, vendor):
    assert executor_fallback.vendor_of(harness, model) == vendor


def test_override_in_task_env_is_ignored(tmp_path, bin_dir, sleeps, monkeypatch):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    env = {
        "PATH": str(bin_dir),
        "GEMINI_API_KEY": FAKE_KEY,
        executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV: "1",
    }
    task = make_task(tmp_path, cwd=_init_git_repo(tmp_path / "repo"), subprocess_env=env)

    result = _chain(auditor_agent="claude").dispatch(task)

    assert result.fallback["fallback_refused_reason"] == "same_vendor_as_auditor"
    assert _counts(bin_dir) == (1, 0)


@pytest.mark.parametrize("entry", ["volley", "single_agent"])
def test_openrouter_auditor_model_is_wired_through_supervisor(
    tmp_path, bin_dir, sleeps, monkeypatch, entry
):
    from dontpanic_orchestrate.executors import DispatchResult, get_executor

    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-not-a-key")

    def _signoff(self, task):
        # The audit schema has no "openrouter" agent value.
        return DispatchResult(
            "claude",
            "auditor",
            task.iteration,
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:01Z",
            True,
            "Audited cleanly. Verdict: signed_off",
        )

    monkeypatch.setattr(type(get_executor("openrouter")), "dispatch", _signoff)
    monkeypatch.setattr(
        supervisor,
        "resolve_model",
        lambda plan_dir, role, **_kw: "anthropic/claude-sonnet-5-5" if role == "auditor" else None,
    )
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    # openrouter is not a plan `agents_required` value; it comes from config.
    real_defaults = supervisor.project_config.resolve_dispatch_defaults
    monkeypatch.setattr(
        supervisor.project_config,
        "resolve_dispatch_defaults",
        lambda path: {**real_defaults(path), "implementer": "gemini", "auditor": "openrouter"},
    )
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])

    if entry == "volley":
        volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)
        path = volley.audit_paths[0]
    else:
        path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")

    assert calls_of(bin_dir, "claude") == []
    assert len(calls_of(bin_dir, "codex")) == 1
    joined = "\n".join(json.loads(path.read_text())["validation_performed"])
    assert "hop=claude model=(harness default) outcome=skipped reason=same_vendor_as_auditor" in (
        joined
    )


def test_same_vendor_audit_keeps_blocking_findings_open(tmp_path, bin_dir, sleeps, monkeypatch):
    monkeypatch.setenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, "1")
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    _seed_claude_contribution(plan_dir)
    reply = "FINDING (high, correctness): the feature is still broken. Verdict: needs_changes"
    claude_findings = {"stdout": json.dumps({"result": reply, "usage": {}})}
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    install_fake_cli(bin_dir, "claude", [claude_findings, CLAUDE_SIGNOFF])

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "blocked"
    assert executor_fallback.SAME_VENDOR_HOLD_MESSAGE in volley.reason
    # No further round runs that could clear the findings.
    assert _counts(bin_dir) == (1, 1)
    audit = json.loads(volley.audit_paths[-1].read_text())
    assert audit["audit_status"] != "signed_off"
    # The finding is kept as validated fields; its text is only a fingerprint.
    assert any(
        f["severity"] == "high" and f["issue"].startswith("text withheld")
        for f in audit["findings"]
    )
    assert "still broken" not in json.dumps(audit)


def test_single_agent_same_vendor_audit_cannot_sign_off(tmp_path, bin_dir, sleeps, monkeypatch):
    monkeypatch.setenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, "1")
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    _seed_claude_contribution(plan_dir)
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_SIGNOFF])

    supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")
    path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="auditor")

    audit = json.loads(path.read_text())
    assert audit["audit_status"] == "inconclusive"
    assert executor_fallback.SAME_VENDOR_HOLD_MESSAGE in audit["summary"]


def test_volley_post_gate_blocks_when_earlier_gates_are_bypassed(
    tmp_path, bin_dir, sleeps, monkeypatch
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)  # default auditor is claude
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK, CLAUDE_SIGNOFF])
    # Lie to both the pre-dispatch check and the _run_round gate, leaving only
    # the post-gate in dispatch_volley.
    monkeypatch.setattr(
        supervisor,
        "_resolve_role_executor",
        lambda agent_name, role, **_kwargs: executor_fallback.FallbackExecutor(
            GeminiCLIExecutor(), ClaudeCLIExecutor(), auditor_agent="codex"
        ),
    )
    real_run_round = supervisor._run_round

    def _run_round(**kwargs):
        if kwargs["role"] == "implementer":
            kwargs["auditor_agent"] = "codex"
            kwargs["auditor_model"] = None
        return real_run_round(**kwargs)

    monkeypatch.setattr(supervisor, "_run_round", _run_round)

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "blocked"
    assert "fallback to claude refused" in volley.reason
    assert len(calls_of(bin_dir, "claude")) == 1
    assert len(volley.audit_paths) == 1


@pytest.mark.parametrize("producer", ["", None, "  "])
def test_same_vendor_as_auditor_missing_producer_fails_closed(producer):
    assert executor_fallback.same_vendor_as_auditor(producer, "claude") is True
    assert (
        executor_fallback.same_vendor_as_auditor(producer, "codex", producer_model="openai/gpt-5")
        is True
    )


@pytest.mark.parametrize(
    ("producer", "auditor", "auditor_model"),
    [
        ("claude", "codex", None),
        ("gemini", "claude", None),
        ("claude", "openrouter", "openai/gpt-5"),
    ],
)
def test_same_vendor_as_auditor_known_different_vendors_still_false(
    producer, auditor, auditor_model
):
    assert (
        executor_fallback.same_vendor_as_auditor(producer, auditor, auditor_model=auditor_model)
        is False
    )


@pytest.mark.parametrize("missing_agent", [None, "", "  "])
def test_volley_post_gate_refuses_missing_or_empty_producer(
    tmp_path, bin_dir, sleeps, monkeypatch, missing_agent
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "codex"])
    _pin_goal_auditor_codex()
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])

    real_run_round = supervisor._run_round

    def _strip_agent(**kwargs):
        path = real_run_round(**kwargs)
        if kwargs["role"] == "implementer":
            data = json.loads(path.read_text())
            if missing_agent is None:
                data.pop("agent", None)
            else:
                data["agent"] = missing_agent
            path.write_text(json.dumps(data, indent=2) + "\n")
        return path

    monkeypatch.setattr(supervisor, "_run_round", _strip_agent)

    volley = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)

    assert volley.final_status == "blocked"
    assert "refused" in volley.reason
    assert calls_of(bin_dir, "codex") == []
    assert len(volley.audit_paths) == 1


@pytest.mark.parametrize("missing_agent", [None, "", "  "])
def test_single_agent_auditor_holds_when_fallback_envelope_agent_missing(
    tmp_path, bin_dir, sleeps, monkeypatch, missing_agent
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "codex"])
    _pin_goal_auditor_codex()
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    install_fake_cli(bin_dir, "codex", [CODEX_SIGNOFF])

    impl_path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")
    data = json.loads(impl_path.read_text())
    if missing_agent is None:
        data.pop("agent", None)
    else:
        data["agent"] = missing_agent
    impl_path.write_text(json.dumps(data, indent=2) + "\n")

    aud_path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="auditor")

    audit = json.loads(aud_path.read_text())
    assert audit["audit_status"] == "inconclusive"
    assert executor_fallback.SAME_VENDOR_HOLD_MESSAGE in audit["summary"]


# ── Round 4: a refused auth preflight never retries or falls back ─────────


@pytest.mark.parametrize("override", [None, "1"])
def test_preflight_refusal_never_falls_back(
    tmp_path,
    bin_dir,
    sleeps,
    monkeypatch,
    capsys,
    clean_gemini_home,  # noqa: F811
    override,
):
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    if override:
        monkeypatch.setenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, override)
    write_settings(clean_gemini_home, auth_settings(selectedType="oauth-personal"))

    # _run uses a non-claude auditor, so only the preflight stops the fallback.
    result = _run(tmp_path, bin_dir, [{"stdout": json.dumps(OK_PAYLOAD)}])

    assert (result.agent, result.success) == ("gemini", False)
    assert result.error.startswith(executor_fallback.AUTH_PREFLIGHT_ERROR_PREFIX)
    assert result.fallback["fallback_used"] is False
    assert result.fallback["fallback_refused"] is True
    assert result.fallback["fallback_refused_reason"] == "auth_preflight_refused"
    assert result.fallback["primary_attempts"] == 1
    assert _counts(bin_dir) == (0, 0)
    assert sleeps == []
    assert (
        "auth_preflight=refused reason=effective auth type without the workspace layer is "
        "oauth-personal, not gemini-api-key" in executor_fallback.audit_markers(result.fallback)
    )
    out = capsys.readouterr().out
    assert "[fallback] REFUSED" in out
    assert FAKE_KEY not in out + repr(result)


def test_preflight_refusal_on_the_retry_dispatch_refuses(
    tmp_path,
    bin_dir,
    monkeypatch,
    clean_gemini_home,  # noqa: F811
):
    delays: list[float] = []

    def _switch_to_oauth(delay):
        delays.append(delay)
        write_settings(clean_gemini_home, auth_settings(selectedType="oauth-personal"))

    monkeypatch.setattr(executor_fallback, "_sleep", _switch_to_oauth)

    result = _run(tmp_path, bin_dir, [{"exit": 1, "stderr": TRANSIENT}])

    assert result.fallback["fallback_refused_reason"] == "auth_preflight_refused"
    assert result.fallback["primary_attempts"] == 2
    assert len(delays) == 1
    assert _counts(bin_dir) == (1, 0)


def test_preflight_classification_and_marker_length():
    from dontpanic_orchestrate.executors import DispatchResult

    error = f"{executor_fallback.AUTH_PREFLIGHT_ERROR_PREFIX} " + "x" * 400
    failed = DispatchResult("gemini", "implementer", 0, "s", "c", False, "", error=error)
    verdict = executor_fallback.classify(failed)
    assert (verdict.code, verdict.eligible, verdict.retry) == (
        "auth_preflight_refused",
        False,
        False,
    )
    record = {
        "primary_agent": "gemini",
        "fallback_agent": "claude",
        "fallback_reason": "r",
        "primary_attempts": 1,
        "primary_error": error,
        "fallback_refused": True,
        "fallback_refused_reason": "auth_preflight_refused",
        "auth_preflight_reason": verdict.reason,
    }
    assert "auth_preflight=refused reason=" + "x" * 200 in executor_fallback.audit_markers(record)


def test_whitespace_auditor_fails_closed():
    assert executor_fallback.same_vendor_as_auditor("gemini", "  ") is True


@pytest.mark.parametrize("agent", ["", "  "])
def test_is_same_vendor_is_false_for_a_blank_agent(agent):
    assert executor_fallback.is_same_vendor(agent, "claude") is False


@pytest.mark.parametrize(("fallback", "auditor"), [(None, "claude"), ("", None)])
def test_refusal_message_says_unknown_not_none(fallback, auditor):
    message = executor_fallback.same_vendor_refusal_message(fallback, auditor)
    assert "unknown" in message
    assert "None" not in message


# ── #112 review: model redaction in fallback reasons ────────────────────


@pytest.mark.parametrize(
    "secret_model",
    [FAKE_KEY, "AIzaSyD-not-a-real-key-0123456789abcdefghi", "GEMINI_API_KEY=hunter2-not-real"],
)
def test_classify_redacts_secret_like_model(monkeypatch, secret_model):
    from dontpanic_orchestrate.executors.base import DispatchResult

    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)

    result = DispatchResult(
        agent="gemini",
        agent_role="implementer",
        iteration=1,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        success=False,
        summary="",
        error="ModelNotFoundError: no such model",
    )
    verdict = executor_fallback.classify(result, model=secret_model)
    assert verdict is not None
    assert verdict.code == "model_rejected"
    # M1: redacted, then only a trusted id or "unrecognized" is kept.
    assert verdict.reason == "gemini rejected model 'unrecognized'"
    for leaked in (secret_model, "hunter2-not-real", "AIzaSyD"):
        assert leaked not in verdict.reason


@pytest.mark.parametrize("secret_model", [FAKE_KEY, "AIzaSyD-not-a-real-key-0123456789abcdefghi"])
def test_secret_like_task_model_is_redacted_in_fallback_reason_and_logs(
    tmp_path, bin_dir, sleeps, capsys, secret_model
):
    result = _run(
        tmp_path,
        bin_dir,
        [{"exit": 1, "stderr": "ModelNotFoundError: x"}],
        model=secret_model,
    )
    # M1: a model of no known family cannot be shown independent of a backup,
    # so the reroute is refused; the model text must not leak either way.
    assert (result.agent, result.success) == ("gemini", False)
    record = result.fallback
    assert record["primary_reason"] == "model_rejected"
    assert record["fallback_refused_reason"] == "primary_family_unknown"
    assert record["fallback_reason"] == "model_rejected: gemini rejected model 'unrecognized'"
    assert record["primary_model"] == "unrecognized"
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert "[fallback] REFUSED gemini -> claude (primary_family_unknown)" in out
    markers = "\n".join(executor_fallback.audit_markers(record))
    for text in (json.dumps(record), out, markers):
        assert secret_model not in text


def test_secret_like_task_model_is_redacted_when_fallback_is_refused(
    tmp_path, bin_dir, sleeps, capsys
):
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "ModelNotFoundError: x"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    task = make_task(tmp_path, cwd=_init_git_repo(tmp_path / "repo"), model=FAKE_KEY)
    result = _chain(auditor_agent="claude").dispatch(task)
    # M1: the unknown primary family is refused before the auditor check.
    assert result.fallback["fallback_refused_reason"] == "primary_family_unknown"
    assert result.fallback["fallback_reason"].endswith("rejected model 'unrecognized'")
    out = capsys.readouterr().out
    assert "[fallback] REFUSED" in out
    assert FAKE_KEY not in out + json.dumps(result.fallback) + (result.error or "")


# ── Astra audit: a key supplied only in task.subprocess_env ─────────────

SUBPROCESS_ONLY_KEY = "SUBPROC-ONLY-KEY-DO-NOT-LEAK"


def test_subprocess_only_key_in_task_model_is_redacted_in_reason_and_logs(
    tmp_path, bin_dir, sleeps, capsys, monkeypatch
):
    # The key reaches the child only through task.subprocess_env.
    monkeypatch.delenv("GEMINI_API_KEY")
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "ModelNotFoundError: x"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    env = {"PATH": str(bin_dir), "GEMINI_API_KEY": SUBPROCESS_ONLY_KEY}
    task = make_task(
        tmp_path,
        cwd=_init_git_repo(tmp_path / "repo"),
        subprocess_env=env,
        model=f"gemini-{SUBPROCESS_ONLY_KEY}",
    )

    result = _chain().dispatch(task)

    assert (result.agent, result.success) == ("claude", True)
    record = result.fallback
    assert record["fallback_reason"] == "model_rejected: gemini rejected model 'unrecognized'"
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert "[fallback] gemini -> claude: model_rejected" in out
    markers = "\n".join(executor_fallback.audit_markers(record))
    for text in (json.dumps(record), out, markers, repr(result)):
        assert SUBPROCESS_ONLY_KEY not in text


def test_subprocess_only_key_in_task_model_is_redacted_when_refused(
    tmp_path, bin_dir, sleeps, capsys, monkeypatch
):
    monkeypatch.delenv("GEMINI_API_KEY")
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "ModelNotFoundError: x"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    env = {"PATH": str(bin_dir), "GEMINI_API_KEY": SUBPROCESS_ONLY_KEY}
    task = make_task(
        tmp_path,
        cwd=_init_git_repo(tmp_path / "repo"),
        subprocess_env=env,
        model=SUBPROCESS_ONLY_KEY,
    )

    result = _chain(auditor_agent="claude").dispatch(task)

    # M1: the unknown primary family is refused before the auditor check.
    assert result.fallback["fallback_refused_reason"] == "primary_family_unknown"
    assert result.fallback["fallback_reason"].endswith("rejected model 'unrecognized'")
    out = capsys.readouterr().out
    assert "[fallback] REFUSED" in out
    assert SUBPROCESS_ONLY_KEY not in out + json.dumps(result.fallback) + (result.error or "")


def test_classify_redacts_model_against_subprocess_env(monkeypatch):
    from dontpanic_orchestrate.executors.base import DispatchResult

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    result = DispatchResult(
        agent="gemini",
        agent_role="implementer",
        iteration=1,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        success=False,
        summary="",
        error="ModelNotFoundError: no such model",
    )
    env = {"GEMINI_API_KEY": SUBPROCESS_ONLY_KEY}

    verdict = executor_fallback.classify(result, model=SUBPROCESS_ONLY_KEY, subprocess_env=env)

    assert verdict is not None
    assert verdict.reason == "gemini rejected model 'unrecognized'"
    assert SUBPROCESS_ONLY_KEY not in repr(verdict)


@pytest.mark.parametrize("where", ["stderr", "error", "stdout"])
def test_classify_redacts_subprocess_only_key_before_matching(monkeypatch, where):
    # A child-only credential whose value looks like a failure pattern must be
    # redacted before classification: it is not evidence of a rejected model.
    from dontpanic_orchestrate.executors.base import DispatchResult
    from dontpanic_orchestrate.subprocess_runner import SubprocessResult

    key = "ModelNotFoundError-child-only-key"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    leak = f"request failed, key={key}"
    stderr = leak if where == "stderr" else "request failed"
    stdout = json.dumps({"error": {"message": leak}}) if where == "stdout" else ""
    result = DispatchResult(
        agent="gemini",
        agent_role="implementer",
        iteration=1,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        success=False,
        summary="",
        error=leak if where == "error" else "request failed",
        subprocess_result=SubprocessResult(
            exit_code=1,
            stdout=stdout.encode(),
            stderr=stderr.encode(),
            timed_out=False,
            timeout_seconds=60,
            grace_period_used=False,
            captured_stdout_bytes=len(stdout),
            captured_stderr_bytes=len(stderr),
            worktree_changed=False,
            pgid=0,
        ),
    )

    # Control: unredacted, the key's own text reads as a rejected model.
    assert executor_fallback.classify(result).code == "model_rejected"

    verdict = executor_fallback.classify(result, subprocess_env={"GEMINI_API_KEY": key})

    assert verdict is not None
    assert verdict.code != "model_rejected"
    assert key not in repr(verdict)


def _preflight_result_leaking(key: str):
    from dontpanic_orchestrate.executors.base import DispatchResult

    return DispatchResult(
        agent="gemini",
        agent_role="implementer",
        iteration=1,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        success=False,
        summary="",
        error=f"{executor_fallback.AUTH_PREFLIGHT_ERROR_PREFIX} settings echo {key} here",
    )


def test_classify_redacts_preflight_suffix_against_subprocess_env(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env = {"GEMINI_API_KEY": SUBPROCESS_ONLY_KEY}

    verdict = executor_fallback.classify(
        _preflight_result_leaking(SUBPROCESS_ONLY_KEY), subprocess_env=env
    )

    assert verdict is not None
    assert (verdict.code, verdict.eligible) == ("auth_preflight_refused", False)
    assert verdict.reason == "settings echo [REDACTED] here"


def test_subprocess_only_key_in_preflight_error_is_redacted_in_reason_and_logs(
    tmp_path, bin_dir, sleeps, capsys, monkeypatch
):
    # The primary hands back an unredacted preflight error, and the key is
    # known only through task.subprocess_env.
    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setattr(
        GeminiCLIExecutor,
        "dispatch",
        lambda self, task: _preflight_result_leaking(SUBPROCESS_ONLY_KEY),
    )
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    env = {"PATH": str(bin_dir), "GEMINI_API_KEY": SUBPROCESS_ONLY_KEY}
    task = make_task(tmp_path, cwd=_init_git_repo(tmp_path / "repo"), subprocess_env=env)

    result = _chain().dispatch(task)

    record = result.fallback
    assert record["fallback_refused_reason"] == "auth_preflight_refused"
    assert record["fallback_reason"] == "auth_preflight_refused: settings echo [REDACTED] here"
    assert record["auth_preflight_reason"] == "settings echo [REDACTED] here"
    assert len(calls_of(bin_dir, "claude")) == 0
    captured = capsys.readouterr()
    out = captured.out + captured.err
    assert "[fallback] REFUSED" in out
    assert "[REDACTED]" in out
    markers = "\n".join(executor_fallback.audit_markers(record))
    for text in (json.dumps(record), out, markers, repr(result)):
        assert SUBPROCESS_ONLY_KEY not in text


# ── Astra audit: task.model in audit validation_performed ───────────────


@pytest.mark.parametrize("secret_model", [FAKE_KEY, "AIzaSyD-not-a-real-key-0123456789abcdefghi"])
def test_single_agent_validation_performed_redacts_secret_like_model(
    tmp_path, bin_dir, sleeps, monkeypatch, secret_model
):
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path, agents=["gemini", "codex"])
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    monkeypatch.setattr(supervisor, "resolve_model", lambda *a, **k: secret_model)

    audit_path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")

    # The secret-like model really was the dispatched task.model.
    assert secret_model in json.dumps(calls_of(bin_dir, "gemini"))
    text = audit_path.read_text()
    assert secret_model not in text
    lines = json.loads(text)["validation_performed"]
    assert any(line.endswith("harness=gemini model=unrecognized") for line in lines)


def test_evidence_model_redacts_subprocess_only_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    env = {"GEMINI_API_KEY": SUBPROCESS_ONLY_KEY}
    # Redacted first, then only a trusted id or "unrecognized" is persisted.
    assert supervisor._evidence_model(f"gemini-{SUBPROCESS_ONLY_KEY}", env) == "unrecognized"
    assert supervisor._evidence_model(SUBPROCESS_ONLY_KEY, env) == "unrecognized"
    assert supervisor._evidence_model("gemini-4-neon", env) == "gemini-4-neon"
    assert supervisor._evidence_model(None, env) == "(harness default)"


# ── #112 review: unresolved auditor profile fails closed ────────────────


def test_unresolved_auditor_is_not_replaced_by_the_default(bin_dir):
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    executor = supervisor._resolve_role_executor("gemini", "implementer", auditor_agent=None)
    assert isinstance(executor, executor_fallback.FallbackExecutor)
    assert executor.auditor_agent is None
    assert supervisor._effective_auditor_model(Path("."), None, None) is None
    assert supervisor._effective_auditor_model(Path("."), None, "some-model") is None


def test_fallback_executor_refuses_when_auditor_is_unresolved(tmp_path, bin_dir, sleeps, capsys):
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 overloaded"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])
    task = make_task(tmp_path, cwd=_init_git_repo(tmp_path / "repo"))
    result = _chain(auditor_agent=None).dispatch(task)
    assert (result.agent, result.success) == ("gemini", False)
    assert result.fallback["fallback_refused_reason"] == "same_vendor_as_auditor"
    assert _counts(bin_dir) == (1, 0)
    assert "the auditor is unknown" in capsys.readouterr().out + (result.error or "")


def test_single_agent_unresolved_auditor_profile_fails_closed(
    tmp_path, bin_dir, sleeps, monkeypatch
):
    """An auditor name that resolves to no worker must not be compared as its
    own vendor: the gemini -> claude fallback is refused, not dispatched."""
    monkeypatch.delenv(executor_fallback.ALLOW_SAME_VENDOR_FALLBACK_ENV, raising=False)
    _setup_volley_repo(tmp_path, monkeypatch)
    plan_dir = _make_volley_plan(tmp_path)
    real_defaults = supervisor.project_config.resolve_dispatch_defaults
    monkeypatch.setattr(
        supervisor.project_config,
        "resolve_dispatch_defaults",
        lambda path: {
            **real_defaults(path),
            "implementer": "gemini",
            "auditor": "no-such-auditor-profile",
        },
    )
    with pytest.raises(supervisor.worker_profiles.WorkerProfileError):
        supervisor.worker_profiles.resolve_worker(plan_dir, "auditor", "no-such-auditor-profile")
    # The raw name resolves to no family; it must still not be passed along.
    assert executor_fallback.vendor_of("no-such-auditor-profile") == "unknown"

    seen: list[tuple[object, object]] = []
    real_with_fallback = executor_fallback.with_fallback

    def _spy(agent_name, role, **kwargs):
        seen.append((kwargs.get("auditor_agent"), kwargs.get("auditor_model")))
        return real_with_fallback(agent_name, role, **kwargs)

    monkeypatch.setattr(executor_fallback, "with_fallback", _spy)
    install_fake_cli(bin_dir, "gemini", [{"exit": 1, "stderr": "503 overloaded"}])
    install_fake_cli(bin_dir, "claude", [CLAUDE_OK])

    path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="implementer")

    assert seen == [(None, None)]
    assert calls_of(bin_dir, "claude") == []
    assert len(calls_of(bin_dir, "gemini")) == 1
    audit = json.loads(path.read_text())
    assert audit["agent"] == "gemini"
    assert audit["audit_status"] == "blocked"
    joined = "\n".join(audit["validation_performed"])
    assert "fallback_refused=true fallback_refused_reason=same_vendor_as_auditor" in joined
    assert "the auditor is unknown" in audit["summary"]

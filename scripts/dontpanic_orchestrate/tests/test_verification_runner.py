"""The supervisor executes the plan's regression; the auditor only reads it.

The auditor runs under `codex --sandbox read-only` (D012) so the kernel — not
a prompt — guarantees it cannot mutate the repo. The cost is that it can
`--collect-only` but never *execute*: five consecutive audits on plan
2026-08-13-001 reported "no executed regression evidence … this read-only
environment could collect but not execute tests because no writable temporary
directory exists". Nothing else in the harness ran tests either, so a feature
could sign off with zero executed proof.

The fix keeps D012 intact. The supervisor — the trusted host process, already
the thing that writes plan artifacts — runs the plan-declared verification
command between the implementer and the auditor, persists raw output under
`evidence/`, and hands the auditor a path plus a tail to judge.

That makes the supervisor an executor of plan-declared commands, so these
tests pin the safety properties as hard as the behavioural ones:

  * a plan with no `verification` block runs nothing (opt-in, never implicit);
  * the command goes through `command_guard` first, and a rejected command
    runs nothing at all;
  * a failing command is reported honestly, not swallowed — a red suite must
    reach the auditor as red;
  * the evidence file is always written when a command ran, including on
    failure and on timeout, because "the runner crashed" and "the tests
    failed" must not look the same downstream.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from dontpanic_orchestrate import verification_runner as vr


def _plan_dir(tmp_path: Path) -> Path:
    (tmp_path / "evidence").mkdir(parents=True, exist_ok=True)
    return tmp_path


class TestSpecParsing:
    """`verification` is optional. Absent means: run nothing."""

    def test_absent_block_yields_no_spec(self):
        assert vr.spec_from_plan({"id": "p"}) is None

    def test_empty_block_yields_no_spec(self):
        assert vr.spec_from_plan({"verification": {}}) is None

    def test_command_is_required_for_a_spec(self):
        assert vr.spec_from_plan({"verification": {"cwd": "."}}) is None

    def test_spec_carries_command_and_default_cwd(self):
        spec = vr.spec_from_plan({"verification": {"command": "pytest -q"}})
        assert spec is not None
        assert spec.command == "pytest -q"
        assert spec.cwd == "."

    def test_explicit_cwd_is_preserved(self):
        spec = vr.spec_from_plan({"verification": {"command": "pytest -q", "cwd": "scripts"}})
        assert spec is not None and spec.cwd == "scripts"

    def test_accepts_a_pydantic_style_object(self):
        """plan_loader hands back a model, not a dict."""

        class _V:
            command = "pytest -q"
            cwd = "scripts"

        class _Plan:
            verification = _V()

        spec = vr.spec_from_plan(_Plan())
        assert spec is not None and spec.command == "pytest -q" and spec.cwd == "scripts"


class TestGuardIsCheckedBeforeExecution:
    """The supervisor must never run a plan-declared command unguarded."""

    def test_rejected_command_does_not_execute(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        canary = tmp_path / "canary.txt"
        spec = vr.VerificationSpec(command=f"firebase use prod && touch {canary}", cwd=".")

        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )

        assert result.status == "refused", result
        assert result.exit_code is None, "a refused command has no exit code — it never ran"
        assert not canary.exists(), "guard-rejected command still executed"
        assert "firebase use" in (result.reason or "")

    def test_refusal_is_still_recorded_as_evidence(self, tmp_path):
        """A refusal is a fact about the run; it must not vanish silently."""
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(command="firebase use prod", cwd=".")
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        assert result.output_path is not None and result.output_path.is_file()
        assert "refused" in result.output_path.read_text().lower()


class TestExecution:
    def test_passing_command_reports_passed_and_persists_output(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(
            command=f'{sys.executable} -c "print(\'42 passed\')"', cwd="."
        )
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )

        assert result.status == "passed"
        assert result.exit_code == 0
        assert result.output_path == plan_dir / "evidence" / "regression-0-implementer.txt"
        assert "42 passed" in result.output_path.read_text()
        assert "42 passed" in result.tail

    def test_failing_command_reports_failed_not_passed(self, tmp_path):
        """A red suite must reach the auditor as red."""
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(
            command=f'{sys.executable} -c "import sys; print(\'1 failed\'); sys.exit(1)"',
            cwd=".",
        )
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )

        assert result.status == "failed"
        assert result.exit_code == 1
        assert "1 failed" in result.output_path.read_text()

    def test_stderr_is_captured_too(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(
            command=f'{sys.executable} -c "import sys; sys.stderr.write(\'boom\\n\')"', cwd="."
        )
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        assert "boom" in result.output_path.read_text()

    def test_timeout_is_its_own_status(self, tmp_path):
        """'timed out' and 'tests failed' are different facts."""
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(
            command=f'{sys.executable} -c "import time; time.sleep(30)"', cwd="."
        )
        result = vr.run_verification(
            plan_dir,
            spec,
            iteration=0,
            repo_root=tmp_path,
            role="implementer",
            timeout_seconds=1,
        )
        assert result.status == "timed_out"
        assert result.output_path is not None and result.output_path.is_file()

    def test_missing_binary_is_an_error_not_a_failure(self, tmp_path):
        """'could not run' must not be reported as 'the tests failed'."""
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(command="definitely-not-a-real-binary-xyz --version", cwd=".")
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        assert result.status == "error", result
        assert result.status != "failed"

    def test_cwd_is_resolved_against_repo_root(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        sub = tmp_path / "scripts"
        sub.mkdir()
        spec = vr.VerificationSpec(
            command=f'{sys.executable} -c "import os; print(os.getcwd())"', cwd="scripts"
        )
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        assert str(sub.resolve()) in result.output_path.read_text()

    def test_cwd_escaping_the_repo_is_refused(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(command="echo hi", cwd="../../etc")
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        assert result.status == "refused"
        assert "outside" in (result.reason or "").lower()


class TestEvidenceNaming:
    def test_iterations_and_roles_do_not_collide(self, tmp_path):
        """One file per (iteration, role) — later rounds must not erase earlier ones."""
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(command=f'{sys.executable} -c "print(1)"', cwd=".")
        for i in (0, 1):
            vr.run_verification(
                plan_dir, spec, iteration=i, repo_root=tmp_path, role="implementer"
            )
        names = sorted(p.name for p in (plan_dir / "evidence").glob("regression-*.txt"))
        assert names == ["regression-0-implementer.txt", "regression-1-implementer.txt"]


class TestAuditorContextBlock:
    """What the auditor is handed. It reads this; it never runs anything."""

    def test_block_names_command_status_and_path(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(command=f'{sys.executable} -c "print(\'ok\')"', cwd=".")
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        block = vr.render_context_block(result)
        assert spec.command in block
        assert "passed" in block
        assert result.output_path.name in block

    def test_no_run_says_so_explicitly(self):
        """Silence would read as 'it passed'. It must read as 'nothing ran'."""
        block = vr.render_context_block(None)
        assert block.strip(), "an absent run must still produce a statement"
        low = block.lower()
        assert "no verification" in low or "not declared" in low
        assert "passed" not in low

    def test_failure_block_does_not_bury_the_verdict(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(
            command=f'{sys.executable} -c "import sys; sys.exit(1)"', cwd="."
        )
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        block = vr.render_context_block(result)
        assert "failed" in block.lower()

    def test_tail_is_bounded(self, tmp_path):
        """A 200k-line suite must not be pasted into the auditor prompt."""
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(
            command=f"{sys.executable} -c \"print('noise ' * 12 + chr(10), end='')\" ", cwd="."
        )
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        assert len(vr.render_context_block(result)) < 8000


class TestSidecar:
    """A machine-readable record, so downstream consumers don't parse prose."""

    def test_sidecar_records_the_run(self, tmp_path):
        plan_dir = _plan_dir(tmp_path)
        spec = vr.VerificationSpec(command=f'{sys.executable} -c "print(1)"', cwd=".")
        result = vr.run_verification(
            plan_dir, spec, iteration=0, repo_root=tmp_path, role="implementer"
        )
        sidecar = plan_dir / "evidence" / "regression-0-implementer.json"
        assert sidecar.is_file()
        data = json.loads(sidecar.read_text())
        assert data["status"] == "passed"
        assert data["exit_code"] == 0
        assert data["command"] == spec.command
        assert data["iteration"] == 0


def _run(tmp_path, code: str, *, budget_s=None, timeout_seconds=60, command=None):
    """Run a Python one-liner; return (result, its persisted JSON record)."""
    plan_dir = _plan_dir(tmp_path)
    spec = vr.VerificationSpec(
        command=command or f'{sys.executable} -c "{code}"', budget_s=budget_s
    )
    result = vr.run_verification(
        plan_dir,
        spec,
        iteration=0,
        repo_root=tmp_path,
        role="implementer",
        timeout_seconds=timeout_seconds,
    )
    return result, json.loads(result.output_path.with_suffix(".json").read_text())


class TestDuration:
    """Every result says how long the command ran, and the record keeps it."""

    @pytest.mark.parametrize(
        ("code", "status"),
        [
            ("import time; time.sleep(0.3)", "passed"),
            ("import sys, time; time.sleep(0.3); sys.exit(1)", "failed"),
        ],
    )
    def test_finished_runs_record_their_duration(self, tmp_path, code, status):
        result, record = _run(tmp_path, code)
        assert result.status == status
        assert result.duration_s >= 0.3
        assert record["duration_s"] == result.duration_s

    def test_a_timeout_records_the_time_until_it_was_stopped(self, tmp_path):
        result, record = _run(tmp_path, "import time; time.sleep(600)", timeout_seconds=0.5)
        assert result.status == "timed_out"
        assert 0.5 <= result.duration_s < 600
        assert record["duration_s"] == result.duration_s

    def test_a_command_that_cannot_start_records_a_duration(self, tmp_path):
        result, record = _run(tmp_path, "", command="definitely-not-a-real-binary-xyz")
        assert result.status == "error"
        assert result.duration_s >= 0
        assert record["duration_s"] == result.duration_s

    def test_a_refused_command_took_no_time(self, tmp_path):
        result, record = _run(tmp_path, "", command="firebase use prod")
        assert result.status == "refused"
        assert result.duration_s == record["duration_s"] == 0

    def test_the_auditor_sees_the_duration(self, tmp_path):
        result, _ = _run(tmp_path, "pass")
        assert f"- duration: {result.duration_s:.1f}s" in vr.render_context_block(result)


class TestSoftBudget:
    """A budget is a signal, never a verdict."""

    @pytest.mark.parametrize(("exit_code", "status"), [(0, "passed"), (1, "failed")])
    def test_running_over_warns_and_keeps_the_status(self, tmp_path, exit_code, status):
        code = f"import sys, time; time.sleep(0.3); sys.exit({exit_code})"
        result, record = _run(tmp_path, code, budget_s=0.1)
        assert (result.status, result.exit_code) == (status, exit_code)
        assert result.budget_exceeded
        assert len(result.warnings) == 1 and "0.1s budget" in result.warnings[0]
        assert record["status"] == status
        assert record["budget_s"] == 0.1
        assert record["budget_exceeded"] is True
        assert record["warnings"] == list(result.warnings)

        block = vr.render_context_block(result)
        assert result.warnings[0] in block
        assert ("did not pass" in block) == (status == "failed")

    @pytest.mark.parametrize("budget_s", [None, 3600])
    def test_no_warning_within_budget_or_without_one(self, tmp_path, budget_s):
        result, record = _run(tmp_path, "pass", budget_s=budget_s)
        assert result.status == "passed"
        assert not result.budget_exceeded and result.warnings == ()
        assert record["budget_s"] == budget_s
        assert record["budget_exceeded"] is False and record["warnings"] == []
        assert "- warning" not in vr.render_context_block(result)

    def test_the_budget_does_not_stop_the_command(self, tmp_path):
        result, _ = _run(tmp_path, "import time; time.sleep(0.3); print('finished')", budget_s=0.01)
        assert "finished" in result.tail

    def test_the_budget_is_compared_before_rounding(self, tmp_path, monkeypatch):
        clock = iter([100.0, 101.0004])
        monkeypatch.setattr(vr, "time", SimpleNamespace(monotonic=lambda: next(clock)))
        result, record = _run(tmp_path, "pass", budget_s=1.0)
        assert result.budget_exceeded and record["budget_exceeded"] is True
        assert record["warnings"] == ["took 1.0004s, over the 1s budget"]

    @pytest.mark.parametrize(
        ("declared", "expected"),
        [(90, 90.0), (0.5, 0.5), (None, None)]
        + [(bad, None) for bad in (0, -1, "90", True, float("nan"), float("inf"), 10**400)],
    )
    def test_spec_reads_the_budget_and_drops_unusable_ones(self, declared, expected):
        spec = vr.spec_from_plan({"verification": {"command": "pytest", "budget_s": declared}})
        assert spec is not None and spec.budget_s == expected

    @pytest.mark.parametrize(
        ("value", "valid"),
        [(90, True), (1, True), (0.5, True)]
        + [(bad, False) for bad in (None, 0, -1, "90", "90s", "", True, False, [90], {})],
    )
    def test_schema_model_and_runner_agree_on_valid_budgets(self, value, valid):
        import jsonschema  # noqa: PLC0415
        from pydantic import ValidationError  # noqa: PLC0415

        from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models import (  # noqa: PLC0415
            plan_model,
        )

        block = {"command": "pytest -q", "budget_s": value}
        path = Path(plan_model.__file__).parents[1] / "plan.schema.json"
        schema = json.loads(path.read_text())["properties"]["verification"]
        assert jsonschema.Draft202012Validator(schema).is_valid(block) == valid
        spec = vr.spec_from_plan({"verification": block})
        assert spec is not None and spec.budget_s == (value if valid else None)
        if valid:
            assert plan_model.Verification.model_validate(block).budget_s == value
        else:
            with pytest.raises(ValidationError):
                plan_model.Verification.model_validate(block)
            with pytest.raises(ValidationError):  # JSON input takes another path in Pydantic
                plan_model.Verification.model_validate_json(json.dumps(block))

    @pytest.mark.parametrize("budget", [{}, {"budget_s": 90.0}], ids=["no budget", "budget"])
    @pytest.mark.parametrize("copy", ["canonical", "packaged"])
    def test_a_plan_survives_a_round_trip(self, copy, budget):
        """An absent budget stays absent. Written as null, no schema would take it back."""
        plan_model = _plan_model(copy)
        block = {"command": "pytest -q", **budget}
        verification = plan_model.Verification.model_validate(block)
        plan = plan_model.Plan.model_validate(
            {
                "id": "2026-12-29-001-fix-round-trip",
                "title": "Round trip",
                "type": "fix",
                "tier": "local",
                "status": "draft",
                "date": "2026-12-29",
                "description": "A plan with a verification block.",
                "verification": block,
            }
        )
        for model in (verification, plan):
            read = type(model)
            assert read.model_validate(model.model_dump()) == model
            assert read.model_validate(model.model_dump(mode="json")) == model
            assert read.model_validate_json(model.model_dump_json()) == model
        for dumped in (verification.model_dump(), plan.model_dump()["verification"]):
            assert dumped == {"cwd": None, **block}
        with pytest.raises(ValueError, match="leave it out for no budget"):
            plan_model.Verification.model_validate({**block, "budget_s": None})


def _plan_model(copy: str):
    """The hand-edited model under claude/shared, or the mirror generated from it."""
    if copy == "packaged":
        from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models import (  # noqa: PLC0415
            plan_model,
        )

        return plan_model
    path = Path(__file__).resolve().parents[3] / "claude/shared/schemas/v1.0/models/plan_model.py"
    spec = importlib.util.spec_from_file_location("canonical_plan_model", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # Pydantic looks up annotations there
    spec.loader.exec_module(module)
    return module


class TestSupervisorWiring:
    """The seam is only worth anything if the volley actually calls it."""

    def test_supervisor_runs_verification_before_the_auditor_prompt(self):
        """Order matters: the auditor must be handed a result, not asked to wait."""
        import inspect

        from dontpanic_orchestrate import supervisor

        src = inspect.getsource(supervisor.dispatch_volley)
        run_at = src.find("verification_runner.run_verification")
        block_at = src.find("verification_block=verification_runner.render_context_block")
        auditor_at = src.find('role="auditor"')
        assert run_at != -1, "dispatch_volley never runs the verification"
        assert block_at != -1, "the auditor prompt never receives the result"
        assert run_at < auditor_at, "verification must run BEFORE the auditor round"

    def test_auditor_prompt_carries_the_block_and_disclaims_execution(self):
        from pathlib import Path as _P

        from dontpanic_orchestrate import prompts

        text = prompts.auditor_prompt(
            plan_id="2026-08-15-001-feat-x",
            plan_dir=_P("/tmp/plan"),
            feature={"id": "F001", "acceptance": "does the thing", "steps": []},
            iteration=0,
            implementer_audit_path=_P("/tmp/plan/audit/impl.json"),
            verification_block=vr.render_context_block(None),
        )
        assert "No verification command is declared" in text
        assert "read-only" in text, "the auditor must be told it cannot execute tests"

    def test_plan_model_round_trips_the_block(self):
        """spec_from_plan must read the real Pydantic Plan, not just a dict."""
        from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models.plan_model import (  # noqa: PLC0415
            Plan,
        )

        plan = Plan.model_validate(
            {
                "id": "2026-08-15-001-feat-x",
                "title": "t",
                "type": "feat",
                "tier": "local",
                "status": "draft",
                "date": "2026-08-15",
                "description": "a description long enough",
                "verification": {"command": "pytest -q", "cwd": "scripts"},
            }
        )
        spec = vr.spec_from_plan(plan)
        assert spec is not None
        assert spec.command == "pytest -q" and spec.cwd == "scripts"

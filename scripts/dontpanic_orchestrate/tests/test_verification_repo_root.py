"""Where a plan's ``verification.cwd`` is resolved from (issue #82).

``cwd`` is relative to the repo root. The supervisor only learned that root
while validating a cloud target against ``environments.json``, so a plan with
``target_project: none`` had its ``cwd`` resolved under the plan dir: a
repo-relative ``functions`` was "not a directory", and every path that did
exist was "outside the repo root".

Each test runs the real ``dispatch_volley`` with scripted agents and reads the
evidence the auditor would be handed. The verification command prints its
working directory, so the tests see where it ran, not only that it ran.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from dontpanic_orchestrate import projects_registry, supervisor, verification_runner
from dontpanic_orchestrate.executors import AGENT_REGISTRY
from dontpanic_orchestrate.executors.base import BaseExecutor, DispatchResult, DispatchTask
from dontpanic_orchestrate.tests._fixture_git import disable_fixture_signing

PLAN_ID = "2026-12-27-001-fix-verification-root"


class _SignsOff(BaseExecutor):
    cli_binary = None

    def __init__(self, agent: str) -> None:
        super().__init__()
        self.agent_name = agent

    def is_available(self) -> bool:
        return True

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        text = f"Repo: synthetic\nEnv: dev\nProject: (none)\n{task.agent_role} signed off."
        return DispatchResult(
            agent=self.agent_name,
            agent_role=task.agent_role,
            iteration=task.iteration,
            started_at=now,
            completed_at=now,
            success=True,
            summary=text,
            raw_response=text,
            quota_consumed={"tokens_in": 1, "tokens_out": 1},
        )


@pytest.fixture(autouse=True)
def _scripted_agents(monkeypatch):
    for agent in ("claude", "codex"):
        monkeypatch.setitem(AGENT_REGISTRY, agent, lambda agent=agent: _SignsOff(agent))
    monkeypatch.setattr(supervisor, "_quota_gate", lambda agent: (None, f"[quota] {agent}: off"))


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    disable_fixture_signing(path)
    return path


def _commit_all(repo: Path) -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")


def _write_plan(plans: Path, *, cwd: str, target_project: str = "none") -> Path:
    """A plan whose verification prints the directory it ran in."""
    plan_dir = plans / PLAN_ID
    plan_dir.mkdir(parents=True)
    command = f"{sys.executable} -c 'import os; print(os.getcwd())'"
    (plan_dir / "plan.md").write_text(
        f"""---
id: {PLAN_ID}
title: Verification root
type: fix
tier: trivial
status: active
date: "2026-12-27"
description: Synthetic plan that declares a repo-relative verification cwd.
agents_required: [claude, codex]
loop_caps:
  max_iterations: 1
  hard_stop: false
verification:
  command: {json.dumps(command)}
  cwd: {json.dumps(cwd)}
privacy_tier: internal
links:
  features: ./features.json
---

# Verification root

## Target

```yaml
target_env: dev
target_project: {target_project}
```
"""
    )
    feature = {
        "id": "F001",
        "category": "test",
        "phase": 0,
        "description": "Synthetic feature for the verification root tests.",
        "steps": ["scripted"],
        "acceptance": "The verification command runs in the declared directory.",
        "passes": False,
        "depends_on": [],
    }
    (plan_dir / "features.json").write_text(
        json.dumps({"task_id": PLAN_ID, "schema_version": "1.0", "features": [feature]}) + "\n"
    )
    return plan_dir


def _dispatch(plan_dir: Path) -> dict:
    """Run one volley round; return the verification evidence it recorded."""
    supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)
    evidence = plan_dir / "evidence"
    record = json.loads((evidence / "regression-0-supervisor.json").read_text())
    record["output"] = (evidence / "regression-0-supervisor.txt").read_text()
    return record


def _assert_ran_in(record: dict, directory: Path) -> None:
    assert record["status"] == "passed", record
    assert record["output"].splitlines()[-1] == str(directory.resolve()), record
    assert record["repo_root"] in (str(directory.resolve()), str(directory.resolve().parent))


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    repo = _git_repo(tmp_path / "repo")
    (repo / "functions").mkdir()
    (repo / "functions" / "keep").write_text("")
    return repo


@pytest.fixture()
def elsewhere(tmp_path: Path) -> Path:
    """An unrelated checkout to dispatch from, so the invoking directory
    cannot be what makes a test pass."""
    return _git_repo(tmp_path / "elsewhere")


@pytest.fixture()
def app_in_worktree(repo: Path, tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    """A registered subproject with a plan, dispatched from a linked worktree."""
    app = repo / "apps" / "one"
    (app / "functions").mkdir(parents=True)
    (app / "functions" / "keep").write_text("")
    projects_registry.add_project("one", str(app))
    plan_dir = _write_plan(app / "docs" / "plans", cwd="functions")
    _commit_all(repo)
    worktree = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "work", str(worktree))
    monkeypatch.chdir(worktree)
    return plan_dir, worktree


class TestPlanInsideTheRepo:
    # "unregistered-cloud" is a plan with a cloud project but no
    # environments.json on the path: it lost the repo root the same way.
    @pytest.mark.parametrize("target_project", ["none", "unregistered-cloud"])
    def test_relative_cwd_resolves_from_the_repo_root(
        self, repo, elsewhere, monkeypatch, target_project
    ):
        plan_dir = _write_plan(
            repo / "docs" / "plans", cwd="functions", target_project=target_project
        )
        monkeypatch.chdir(elsewhere)
        _assert_ran_in(_dispatch(plan_dir), repo / "functions")

    def test_absolute_cwd_inside_the_repo_is_accepted(self, repo, elsewhere, monkeypatch):
        plan_dir = _write_plan(repo / "docs" / "plans", cwd=str(repo / "functions"))
        monkeypatch.chdir(elsewhere)
        _assert_ran_in(_dispatch(plan_dir), repo / "functions")

    def test_default_cwd_is_the_repo_root_not_the_plan_dir(self, repo, elsewhere, monkeypatch):
        plan_dir = _write_plan(repo / "docs" / "plans", cwd=".")
        monkeypatch.chdir(elsewhere)
        _assert_ran_in(_dispatch(plan_dir), repo)

    def test_environments_json_marks_the_root_for_host_local_plans_too(
        self, repo, elsewhere, monkeypatch
    ):
        """A cloud plan in this app resolves from the app, so must a host-local one."""
        app = repo / "apps" / "one"
        (app / "functions").mkdir(parents=True)
        (app / "environments.json").write_text(
            json.dumps({"repo": "one", "dev": {"firebase_project": "one-dev"}})
        )
        plan_dir = _write_plan(app / "docs" / "plans", cwd="functions")
        monkeypatch.chdir(elsewhere)
        _assert_ran_in(_dispatch(plan_dir), app / "functions")


class TestRegisteredProject:
    """``dontpanic projects add`` declares the root, so it beats inference."""

    def test_project_without_git_is_the_root(self, tmp_path, elsewhere, monkeypatch):
        project = tmp_path / "plain"
        (project / "functions").mkdir(parents=True)
        projects_registry.add_project("plain", str(project))
        plan_dir = _write_plan(project / "docs" / "plans", cwd="functions")
        monkeypatch.chdir(elsewhere)
        _assert_ran_in(_dispatch(plan_dir), project / "functions")

    def test_project_inside_a_monorepo_wins_over_the_git_root(self, repo, elsewhere, monkeypatch):
        app = repo / "apps" / "one"
        (app / "functions").mkdir(parents=True)
        projects_registry.add_project("one", str(app))
        plan_dir = _write_plan(app / "docs" / "plans", cwd="functions")
        monkeypatch.chdir(elsewhere)
        _assert_ran_in(_dispatch(plan_dir), app / "functions")


class TestSameTreeAsTheAgents:
    """Agents of these plans inherit the supervisor's working directory. A run
    against another checkout would report on code the implementer never edited."""

    def test_linked_worktree_is_verified_not_the_checkout_holding_the_plan(
        self, repo, tmp_path, monkeypatch
    ):
        plan_dir = _write_plan(repo / "docs" / "plans", cwd="functions")
        _commit_all(repo)
        worktree = tmp_path / "linked"
        _git(repo, "worktree", "add", "-q", "-b", "work", str(worktree))
        monkeypatch.chdir(worktree)
        _assert_ran_in(_dispatch(plan_dir), worktree / "functions")

    def test_registered_subproject_is_followed_into_the_worktree(self, app_in_worktree):
        plan_dir, worktree = app_in_worktree
        _assert_ran_in(_dispatch(plan_dir), worktree / "apps" / "one" / "functions")

    def test_project_registered_in_another_letter_case(self, repo, monkeypatch):
        """macOS paths ignore case, but git reports the spelling on disk."""
        other_case = repo.with_name("REPO")
        if not other_case.is_dir():
            pytest.skip("case-sensitive filesystem")
        projects_registry.add_project("repo", str(other_case))
        _write_plan(repo / "docs" / "plans", cwd="functions")
        monkeypatch.chdir(repo)
        _assert_ran_in(_dispatch(other_case / "docs" / "plans" / PLAN_ID), repo / "functions")

    def test_plan_stored_outside_any_repo_uses_the_agents_repo(self, repo, tmp_path, monkeypatch):
        plan_dir = _write_plan(tmp_path / "plans", cwd="functions")
        monkeypatch.chdir(repo / "functions")
        _assert_ran_in(_dispatch(plan_dir), repo / "functions")


def test_auditor_is_told_which_checkout_was_verified(repo, elsewhere, monkeypatch):
    prompts_seen = []

    def spy(self, task, _dispatch=_SignsOff.dispatch):
        prompts_seen.append((task.agent_role, task.extra_context["prompt_override"]))
        return _dispatch(self, task)

    monkeypatch.setattr(_SignsOff, "dispatch", spy)
    plan_dir = _write_plan(repo / "docs" / "plans", cwd="functions")
    monkeypatch.chdir(elsewhere)
    _dispatch(plan_dir)

    auditor_prompt = dict(prompts_seen)["auditor"]
    assert f"- repo root: `{repo.resolve()}`" in auditor_prompt


class TestContainment:
    """The root moved up from the plan dir. Nothing outside it became reachable."""

    @pytest.mark.parametrize(
        "cwd",
        ["../outside", "functions/../../outside", "{outside}", "link-out", "../repo-twin", "/"],
        ids=["parent", "through-a-real-dir", "absolute", "symlink", "name-prefix", "fs-root"],
    )
    def test_cwd_outside_the_repo_root_never_runs(
        self, repo, elsewhere, tmp_path, monkeypatch, cwd
    ):
        outside = tmp_path / "outside"
        outside.mkdir()
        (tmp_path / "repo-twin").mkdir()
        (repo / "link-out").symlink_to(outside, target_is_directory=True)
        plan_dir = _write_plan(repo / "docs" / "plans", cwd=cwd.format(outside=outside))
        monkeypatch.chdir(elsewhere)

        record = _dispatch(plan_dir)

        assert record["status"] == "refused", record
        assert record["exit_code"] is None
        assert record["reason"].endswith(f"outside the repo root {repo.resolve()}")

    def test_registered_project_does_not_open_the_enclosing_repo(
        self, repo, elsewhere, monkeypatch
    ):
        app = repo / "apps" / "one"
        app.mkdir(parents=True)
        projects_registry.add_project("one", str(app))
        plan_dir = _write_plan(app / "docs" / "plans", cwd="../../functions")
        monkeypatch.chdir(elsewhere)

        record = _dispatch(plan_dir)

        assert record["status"] == "refused", record
        assert record["reason"].endswith(f"outside the repo root {app.resolve()}")

    def test_no_repo_anywhere_is_refused_not_run_in_the_plan_dir(self, tmp_path):
        plan_dir = tmp_path / "plans" / PLAN_ID
        agents_dir = tmp_path / "no-repo"
        plan_dir.mkdir(parents=True)
        agents_dir.mkdir()
        root = verification_runner.resolve_repo_root(plan_dir, agents_dir)
        assert root is None

        result = verification_runner.run_verification(
            plan_dir,
            verification_runner.VerificationSpec(command="echo ran"),
            iteration=0,
            repo_root=root,
            role="supervisor",
        )

        assert result.status == "refused", result
        assert "no repo root" in result.reason

    @pytest.mark.parametrize(
        "link, target",
        [
            ("apps/one", "outside/one"),
            ("apps", "outside"),
            ("apps/one", "linked-twin/one"),
            ("apps/one", "repo/apps/one"),
        ],
        ids=["project", "parent-of-project", "name-prefix", "checkout-holding-the-plan"],
    )
    def test_project_symlinked_out_of_the_worktree_never_runs(
        self, app_in_worktree, tmp_path, link, target
    ):
        """The branch in the worktree may hold a symlink where the plan's
        checkout has the project directory. Its target is not the worktree."""
        plan_dir, worktree = app_in_worktree
        for outside in ("outside", "linked-twin"):
            (tmp_path / outside / "one" / "functions").mkdir(parents=True)
        shutil.rmtree(worktree / link)
        (worktree / link).symlink_to(tmp_path / target, target_is_directory=True)

        record = _dispatch(plan_dir)

        assert record["status"] == "refused", record
        assert record["exit_code"] is None
        assert record["repo_root"] is None
        assert "leads outside the checkout" in record["reason"]

    def test_project_symlinked_within_the_worktree_runs(self, app_in_worktree):
        plan_dir, worktree = app_in_worktree
        (worktree / "apps" / "one").rename(worktree / "moved")
        (worktree / "apps" / "one").symlink_to(worktree / "moved", target_is_directory=True)
        _assert_ran_in(_dispatch(plan_dir), worktree / "moved" / "functions")

    def test_missing_directory_names_the_root_it_was_looked_up_in(
        self, repo, elsewhere, monkeypatch
    ):
        plan_dir = _write_plan(repo / "docs" / "plans", cwd="no-such-dir")
        monkeypatch.chdir(elsewhere)

        record = _dispatch(plan_dir)

        assert record["status"] == "refused", record
        assert record["reason"] == (
            f"cwd 'no-such-dir' is not a directory under the repo root {repo.resolve()}"
        )

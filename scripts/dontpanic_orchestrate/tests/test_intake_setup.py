"""C1 Project Init + Discovery (#181): one preview, a confirmation, then exactly
the previewed writes. Every test drives ``dontpanic projects add ... --onboard``.
"""

from __future__ import annotations

import io
import json
import os
import re
import shlex
import signal
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from dontpanic_orchestrate import agent_brief, architecture_hook, cli, dontpanic_doctor
from dontpanic_orchestrate import environments_loader as el
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate import invocation_ledger as il
from dontpanic_orchestrate import project_config as pc
from dontpanic_orchestrate import projects_registry as pr
from dontpanic_orchestrate import repo_onboarding as ro
from dontpanic_orchestrate.executors import AGENT_REGISTRY
from dontpanic_orchestrate.intake import setup as intake_setup


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    """The DontPanic home. It does not exist until something writes to it."""
    monkeypatch.delenv(gc.JARVIS_HOME_ENV, raising=False)
    home = tmp_path / "home"
    monkeypatch.setenv(gc.DONTPANIC_HOME_ENV, str(home))
    return home


@pytest.fixture
def repo(tmp_path) -> Path:
    """A git repository with something to detect in every part of the preview."""
    root = tmp_path / "app"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    _write(
        root,
        {
            ".firebaserc": {"projects": {"dev": "app-d1", "prod": "app-p1", "qa": "app-q1"}},
            "firestore.rules": "rules",
            "package.json": {"scripts": {"test": "jest"}},
            "api/tests/test_a.py": "def test_a(): pass\n",
            "AGENTS.md": "# House rules\r\nKeep these bytes.",
            "docs/adr/0001-x.md": "",
            "plans/p1/plan.md": "",
            "plans/p1/features.json": "{}",
        },
    )
    return root


def _write(root: Path, files: dict[str, str | dict]) -> None:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content)
        path.write_bytes(text.encode())


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


def _add(repo: Path, *flags: str, name: str = "app", answers: list[str] | None = None):
    """Run the command. ``answers`` are typed at a terminal; None means no terminal."""
    stdin = io.StringIO() if answers is None else _Terminal("".join(f"{a}\n" for a in answers))
    return _run(["projects", "add", name, str(repo), "--onboard", *flags], stdin)


def _run(argv: list[str], stdin: io.StringIO):
    out, err = io.StringIO(), io.StringIO()
    with pytest.MonkeyPatch.context() as patch, redirect_stdout(out), redirect_stderr(err):
        patch.setattr("sys.stdin", stdin)
        try:
            rc = cli.main(argv)
        except SystemExit as exc:
            rc = exc.code
        except Exception as exc:
            raise AssertionError(f"the command crashed instead of refusing: {exc!r}") from exc
    return rc, out.getvalue(), err.getvalue()


def _preview(repo: Path, *flags: str) -> dict:
    rc, out, err = _add(repo, "--dry-run", "--json", *flags)
    assert rc == 0, err
    return json.loads(out)


def _settings(payload: dict) -> dict[str, tuple[object, str]]:
    return {s["key"]: (s["value"], s["source"]) for s in payload["setup"]["settings"]}


def _snapshot(*roots: Path) -> dict[str, tuple]:
    """Every path under ``roots`` with its type, mode, times and content. Nothing
    is left out: the invocation ledger and its lock count as writes too."""
    seen: dict[str, tuple] = {}
    for root in roots:
        for path in [root, *root.rglob("*")]:
            if not os.path.lexists(path):
                continue
            stat = path.lstat()
            if path.is_symlink():
                content: object = os.readlink(path)
            else:
                content = path.read_bytes() if path.is_file() else None
            seen[str(path)] = (stat.st_mode, stat.st_mtime_ns, content)
    return seen


def _ledger() -> list[dict]:
    path = il.ledger_path()
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _doctor_repair(repo: Path, name: str = "app") -> list[str]:
    """The command ``dontpanic doctor`` prints for this project's managed block."""
    check = dontpanic_doctor._check_managed_block(name, repo)
    command = re.search(r"`dontpanic ([^`]+)`", check.remediation)
    assert command is not None, check
    return shlex.split(command[1])


def _config(repo: Path) -> dict:
    return json.loads(pc.project_config_path(repo).read_text())


# ── one preview ─────────────────────────────────────────────────────────────


def test_preview_shows_every_part_together_with_its_source(repo):
    rc, out, _ = _add(repo, "--dry-run")
    assert rc == 0
    for expected in (
        "Languages: python",
        "Test runners: jest, pytest",
        '[detected] npm run test - package.json script "test"',
        "[suggested] python -m pytest - api/tests/test_a.py; no test runner is configured",
        "docs/adr/ - decision records",
        '[detected] env.dev = app-d1 - .firebaserc alias "dev"',
        "[suggested] human_gates = pre_impl, pre_merge, on_escalation",
        "[suggested] protected_paths = .dontpanic/, .firebaserc, AGENTS.md, CLAUDE.md, "
        "environments.json, firestore.rules",
        "claude can be implementer, auditor, goal_auditor",
        "[suggested] implementer = claude",
        "[detected] plans_dir = plans",
        "[suggested] architecture_hook = install",
        'app-q1 (.firebaserc alias "qa") is not tied to dev, staging or prod',
        "create environments.json - declares dev = app-d1, prod = app-p1",
        f"register app in {pr.registry_path()}",
        f"install {repo}/.git/hooks/pre-commit",
    ):
        assert expected in out, expected


def test_json_preview_lists_the_whole_agent_registry(repo):
    payload = _preview(repo)
    assert payload["action"] == "dry_run"
    assert {a["name"] for a in payload["setup"]["agents"]} == set(AGENT_REGISTRY)
    assert _settings(payload)["plans_dir"] == ("plans", "detected")
    assert _settings(payload)["env.prod"] == ("app-p1", "detected")
    assert payload["setup"]["facts"]["languages"] == ["python"]


def test_an_empty_project_gets_suggestions_only(tmp_path):
    root = tmp_path / "new"
    root.mkdir()
    settings = _settings(_preview(root))
    assert settings == {
        "default_target_env": ("dev", "suggested"),
        "human_gates": (["pre_impl", "pre_merge"], "suggested"),
        "protected_paths": ([".dontpanic/", "AGENTS.md", "CLAUDE.md"], "suggested"),
        "implementer": ("claude", "suggested"),
        "auditor": ("codex", "suggested"),
        "plans_dir": ("docs/plans", "suggested"),
    }


def test_control_characters_in_file_names_cannot_redraw_the_preview(repo):
    (repo / "evil\x1b[2J").mkdir()
    (repo / "evil\x1b[2J" / "AGENTS.md").write_text("")
    _, out, _ = _add(repo, "--dry-run")
    assert "\x1b" not in out
    assert "[2J/AGENTS.md - agent instructions" in out


# ── nothing is written before confirmation ──────────────────────────────────


@pytest.mark.parametrize(
    ("flags", "answers", "rc"),
    [
        (["--dry-run"], None, 0),
        (["--dry-run", "--yes"], None, 0),
        (["--dry-run", "--json"], None, 0),
        ([], None, 2),  # no terminal to ask in
        (["--force"], None, 2),
        (["--json"], None, 2),
        (["--json"], ["y"], 2),  # JSON output never prompts
        ([], ["n"], 1),
        ([], [""], 1),  # Enter means no
        ([], [], 1),  # end of input
        ([], ["plans_dir=other", "human_gates=", "no"], 1),
    ],
)
@pytest.mark.parametrize("used_before", [False, True])
def test_nothing_is_written_without_confirmation(repo, home, flags, answers, rc, used_before):
    if used_before:  # an existing ledger must not change either
        assert _run(["projects", "list"], io.StringIO())[0] == 0
        assert len(_ledger()) == 1
    before = _snapshot(repo, home)
    actual, out, err = _add(repo, *flags, answers=answers)
    assert actual == rc
    assert _snapshot(repo, home) == before
    assert home.exists() == used_before
    if rc == 2:
        assert "nothing was written: pass --yes" in err
    if "--json" in flags and rc == 2:
        assert json.loads(out)["action"] == "needs_confirmation"


@pytest.mark.parametrize(
    "flags",
    [
        ["--onboard", "--yes", "--init-config"],
        ["--onboard", "--yes", "--set", "plans_dir=../out"],
        ["--onboard", "--yes", "--no-such-flag"],
        ["--dry-run"],  # without --onboard
    ],
)
def test_a_refused_command_and_a_plain_dry_run_write_nothing(repo, home, flags):
    before = _snapshot(repo, home)
    rc, _, _ = _run(["projects", "add", "app", str(repo), *flags], io.StringIO())
    assert rc == (0 if flags == ["--dry-run"] else 2)
    assert _snapshot(repo, home) == before


def test_being_terminated_at_the_prompt_writes_nothing(repo, home):
    class Terminated(_Terminal):
        def readline(self, *_: object) -> str:
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
            raise AssertionError("the command went on after SIGTERM")

    before = _snapshot(repo, home)
    rc, _, _ = _run(["projects", "add", "app", str(repo), "--onboard"], Terminated())
    assert rc == 143
    assert _snapshot(repo, home) == before


@pytest.mark.parametrize("answers", [None, ["y"]])
def test_a_confirmed_setup_is_recorded_once_and_only_when_it_writes(repo, answers):
    assert _add(repo, *([] if answers else ["--yes"]), answers=answers)[0] == 0
    records = _ledger()
    assert [r["result"] for r in records] == [il.RESULT_OK]
    assert records[0]["command"].startswith("projects add app ")
    assert _add(repo, "--yes")[0] == 0  # nothing to change
    assert _ledger() == records


def test_ctrl_c_at_the_prompt_declines(repo, home):
    setup = intake_setup.plan_setup(intake_setup.SetupRequest("app", repo))

    def interrupt(_: str) -> str:
        raise KeyboardInterrupt

    assert intake_setup.confirm(setup, prompt=interrupt) == (setup, False)


@pytest.mark.parametrize("answers", [None, ["y"], ["YES"]])
def test_confirming_writes_exactly_what_the_preview_listed(repo, home, answers):
    before = _snapshot(repo)
    flags = ["--yes"] if answers is None else []
    rc, out, err = _add(repo, *flags, answers=answers)
    assert rc == 0, err
    after = _snapshot(repo)
    content = {k: (v[0], v[2]) for k, v in before.items()}
    changed = {k for k, v in after.items() if content.get(k) != (v[0], v[2])}
    assert {str(Path(p).relative_to(repo)) for p in changed} == {
        ".dontpanic",
        ".dontpanic/dontpanic.json",
        "environments.json",
        "AGENTS.md",
        "CLAUDE.md",
        ".git/hooks/pre-commit",
    }
    assert set(before) <= set(after)
    assert (repo / "AGENTS.md").read_bytes().startswith(b"# House rules\r\nKeep these bytes.")

    config = _config(repo)
    assert config["plans_dir"] == "plans"
    assert config["human_gates"] == ["pre_impl", "pre_merge", "on_escalation"]
    assert pc.load_project_config(repo) is not None
    environments = el.load_environments(repo)
    assert environments.dev.firebase_project == "app-d1"
    assert environments.staging is None  # app-q1 stays a question, never a guess
    assert pr.find_project("app").path == str(repo)


def test_an_edit_made_while_the_prompt_was_open_is_not_overwritten(repo, home):
    setup = intake_setup.plan_setup(intake_setup.SetupRequest("app", repo))
    (repo / "AGENTS.md").write_text("# New rules, saved after the preview\n")
    before = _snapshot(repo, home)
    with pytest.raises(intake_setup.SetupError, match="changed since the preview"):
        intake_setup.apply_setup(setup)
    assert _snapshot(repo, home) == before


def test_a_yes_that_comes_after_an_edit_writes_nothing(repo, home):
    seen: list[dict] = []

    class Edited(_Terminal):
        def readline(self, *_: object) -> str:
            (repo / "AGENTS.md").write_text("# Saved while the prompt was open\n")
            seen.append(_snapshot(repo, home))
            return "y\n"

    rc, _, err = _run(["projects", "add", "app", str(repo), "--onboard"], Edited())
    assert rc == 2 and "changed since the preview; nothing was written" in err
    assert [_snapshot(repo, home)] == seen


# ── choices ─────────────────────────────────────────────────────────────────


def test_choices_at_the_prompt_update_the_preview_and_are_written(repo):
    rc, out, _ = _add(
        repo,
        answers=[
            "env.qa=x",  # not a setting: refused, and asked again
            "env.staging=app-q1",
            "protected_paths=infra/, infra/, secrets/",
            "architecture_hook=skip",
            "implementer=codex",
            "y",
        ],
    )
    assert rc == 0
    assert "Not changed: expected KEY=VALUE" in out
    assert "[chosen] env.staging = app-q1" in out
    assert el.load_environments(repo).staging.firebase_project == "app-q1"
    config = _config(repo)
    assert config["protected_paths"] == ["infra/", "secrets/"]
    # The reviewer moves to the other vendor when the implementer does.
    assert (config["implementer"], config["auditor"]) == ("codex", "claude")
    assert architecture_hook.status(repo)["installed"] is False


def test_confirmed_roles_can_be_swapped_at_the_prompt(repo):
    assert _add(repo, "--yes")[0] == 0
    # One at a time would pass through a pair from a single vendor.
    rc, out, _ = _add(repo, "--notes", "n", answers=["implementer=codex", "n"])
    assert rc == 1 and "Not changed: implementer and auditor are both codex" in out
    rc, _, _ = _add(repo, "--notes", "n", answers=["implementer=codex  auditor=claude", "y"])
    assert rc == 0
    assert (_config(repo)["implementer"], _config(repo)["auditor"]) == ("codex", "claude")


def test_an_empty_choice_leaves_a_suggestion_out(repo):
    rc, _, _ = _add(repo, "--yes", "--set", "env.prod=", "--set", "human_gates=")
    assert rc == 0
    assert el.load_environments(repo).prod is None
    assert _config(repo)["human_gates"] == []


@pytest.mark.parametrize(
    ("choice", "message"),
    [
        ("plans_dir=../plans", "outside the project"),
        ("plans_dir=/etc", "outside the project"),
        ("plans_dir=~/plans", "outside the project"),
        ("plans_dir=", "outside the project"),
        ("plans_dir=.", "not the project itself"),
        ("plans_dir=package.json", "is not a directory"),
        ("plans_dir=package.json/plans", "package.json is a file"),
        ("plans_dir=package.json/a/b", "package.json is a file"),
        ("plans_dir=way-out", "outside the project"),
        ("protected_paths=ok/,../x", "outside the project"),
        ("human_gates=pre_impl,whenever", "human_gates takes"),
        ("default_target_env=qa", "must be one of dev, staging, prod"),
        ("env.dev=Not An Id", "must be a Firebase project ID"),
        ("implementer=ollama", "cannot hold role 'implementer'"),
        ("implementer=nobody", "nobody"),
        ("auditor=claude", None),  # fine: the implementer suggestion moves to codex
        ("architecture_hook=maybe", "must be install or skip"),
        ("plan_dir=plans", "expected KEY=VALUE"),
        ("plans_dir", "expected KEY=VALUE"),
    ],
)
def test_choices_are_checked_before_anything_is_written(repo, home, tmp_path, choice, message):
    (tmp_path / "elsewhere").mkdir()
    (repo / "way-out").symlink_to(tmp_path / "elsewhere")
    before = _snapshot(repo, home)
    rc, _, err = _add(repo, "--yes", "--set", choice)
    if message is None:
        assert rc == 0
        assert (_config(repo)["implementer"], _config(repo)["auditor"]) == ("codex", "claude")
        return
    assert rc == 2
    assert message in err
    assert _snapshot(repo, home) == before


def test_one_vendor_cannot_be_chosen_for_both_roles(repo):
    rc, _, err = _add(repo, "--yes", "--implementer", "codex", "--auditor", "codex")
    assert rc == 2
    assert "review needs two vendors" in err


def test_set_needs_onboard(repo):
    err = io.StringIO()
    with redirect_stderr(err):
        assert cli.main(["projects", "add", "app", str(repo), "--set", "plans_dir=x"]) == 2
    assert "--set needs --onboard" in err.getvalue()


# ── running it again ────────────────────────────────────────────────────────


def test_repeated_confirmation_changes_nothing(repo, home):
    assert _add(repo, "--yes")[0] == 0
    before = _snapshot(repo, home)
    for flags in (["--yes"], ["--force", "--yes"], []):  # nothing to confirm the third time
        rc, out, err = _add(repo, *flags)
        assert (rc, err) == (0, "")
        assert "nothing to change" in out
        assert _snapshot(repo, home) == before
    sources = {source for _, source in _settings(_preview(repo)).values()}
    assert sources == {"confirmed"}


def test_confirmed_values_win_over_what_a_later_run_finds(repo, home):
    chosen = ["plans_dir=work/plans", "human_gates=pre_merge", "auditor=ollama", "env.prod="]
    assert _add(repo, "--yes", *(f for c in chosen for f in ("--set", c)))[0] == 0

    _write(repo, {".firebaserc": {"projects": {"dev": "app-d2", "prod": "app-p1"}}, "go.mod": ""})
    before = _snapshot(repo, home)
    rc, out, _ = _add(repo, "--yes")
    assert rc == 0
    assert _snapshot(repo, home) == before
    # The new facts are still shown, with what they are.
    assert "Build systems: go" in out
    assert (
        "[confirmed] plans_dir = work/plans - in the project config "
        "(not applied: [detected] plans - it already holds plans)" in out
    )
    assert "[confirmed] human_gates = pre_merge" in out
    assert "(not applied: [suggested] pre_impl, pre_merge" in out
    assert "[confirmed] auditor = ollama" in out
    assert '(not applied: [detected] app-d2 - .firebaserc alias "dev")' in out
    # An environment the operator left out is offered, not added.
    assert "It stays off; add it with env.prod=app-p1." in out


@pytest.mark.parametrize("config", ["new", "legacy", "links outside"])
def test_a_declined_environment_stays_out_until_it_is_chosen(repo, home, tmp_path, config):
    _write(repo, {".firebaserc": {"projects": {"prod": "app-p1"}}})
    if config == "legacy":
        _write(repo, {".jarvis/jarvis.json": {}})
    elif config == "links outside":  # setup does not write there
        _write(tmp_path / "shared", {"dontpanic.json": {}})
        (repo / ".dontpanic").symlink_to(tmp_path / "shared")
    environments = repo / "environments.json"
    assert _add(repo, "--yes", "--set", "env.prod=")[0] == 0
    assert not environments.exists()

    before = _snapshot(repo, home)
    for flags in (["--yes", "--set", "env.prod="], ["--yes"], ["--force", "--yes"]):
        rc, out, _ = _add(repo, *flags)
        assert rc == 0
        assert _snapshot(repo, home) == before
    assert not any(key.startswith("env.") for key in _settings(_preview(repo)))
    # It is still pointed out, with the way to add it.
    hint = re.search(r"maps prod to app-p1, .*It stays off; add it with (\S+)\.\n", out)
    assert hint is not None, out

    (repo / "AGENTS.md").unlink()  # what `dontpanic doctor` offers to repair
    assert _run(_doctor_repair(repo), io.StringIO())[0] == 0
    assert (repo / "AGENTS.md").is_file()
    assert not environments.exists()
    pr.remove_project("app")
    assert _add(repo, "--yes", name="again")[0] == 0
    assert not environments.exists()

    assert _add(repo, "--yes", "--set", hint[1], name="again")[0] == 0
    assert el.load_environments(repo).prod.firebase_project == "app-p1"


def test_an_environments_file_that_could_not_be_written_is_offered_again(repo, monkeypatch):
    real = Path.write_bytes

    def full(self: Path, data: bytes) -> int:
        if self.name == "environments.json":
            raise OSError(28, "No space left on device", str(self))
        return real(self, data)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "write_bytes", full)
        rc, _, err = _add(repo, "--yes")
    assert rc == 2 and "environments.json: No space left" in err
    assert [r["result"] for r in _ledger()] == [il.RESULT_ERROR]
    assert _add(repo, "--yes")[0] == 0
    assert (repo / "environments.json").is_file()
    assert el.load_environments(repo).prod.firebase_project == "app-p1"


@pytest.mark.parametrize(
    "choices",
    [
        ["env.dev=sample-app"],
        ["env.dev=sample-app", "human_gates=pre_impl,pre_merge"],
        ["env.staging=app-q1", "env.prod="],
        ["implementer=codex"],
        ["implementer=codex", "auditor=ollama"],
        ["plans_dir=work/plans", "default_target_env=staging"],
        ["protected_paths=infra/", "human_gates="],
        ["architecture_hook=install"],
        ["architecture_hook=skip"],
    ],
)
def test_repeating_the_same_explicit_confirmation_succeeds(repo, home, choices):
    flags = ["--yes", *(f for choice in choices for f in ("--set", choice))]
    rc, _, err = _add(repo, *flags)
    assert rc == 0, err
    before = _snapshot(repo, home)
    rc, out, err = _add(repo, *flags)
    assert (rc, err) == (0, "")
    assert "nothing to change" in out
    assert _snapshot(repo, home) == before
    if "env.dev=sample-app" in choices:
        assert "[confirmed] env.dev = sample-app - in environments.json" in out
        assert el.load_environments(repo).dev.firebase_project == "sample-app"


def test_a_confirmed_value_changes_only_by_an_explicit_choice(repo):
    assert _add(repo, "--yes")[0] == 0
    before = _config(repo)
    rc, out, _ = _add(repo, "--yes", "--set", "plans_dir=docs/plans")
    assert rc == 0
    assert "update .dontpanic/dontpanic.json - sets plans_dir; every other setting is kept" in out
    assert _config(repo) == {**before, "plans_dir": "docs/plans"}


@pytest.mark.parametrize("legacy", [False, True])
def test_existing_settings_are_kept_and_only_gaps_are_filled(repo, legacy):
    existing = {
        "roles": {"implementer": {"name": "codex", "model": "m-1"}},
        "human_gates": [],
        "protected_paths": ["vault/"],
        "runtime_evidence": {"web": {"base_url": "http://localhost:3000"}},
    }
    path = (pc.legacy_project_config_path if legacy else pc.project_config_path)(repo)
    _write(path.parent, {path.name: existing})
    assert _add(repo, "--yes")[0] == 0
    config = json.loads(path.read_text())
    assert {k: config[k] for k in existing} == existing
    assert {k: v for k, v in config.items() if k not in existing} == {
        "auditor": "claude",
        "plans_dir": "plans",
        "default_target_env": "dev",
    }
    assert pc.project_config_read_path(repo) == path
    assert pc.load_project_config(repo) is not None


def test_a_chosen_role_replaces_the_entry_that_wins_at_dispatch(repo):
    _write(repo, {".dontpanic/dontpanic.json": {"roles": {"implementer": "codex"}}})
    rc, _, err = _add(repo, "--yes", "--implementer", "claude", "--auditor", "codex")
    assert rc == 0, err
    assert pc.resolve_dispatch_defaults(repo)["implementer"] == "claude"
    assert pc.resolve_dispatch_defaults(repo)["auditor"] == "codex"


@pytest.mark.parametrize("entry", [{"name": "codex", "model": "m-1"}, {"model": "m-1"}])
def test_choosing_the_agent_already_in_use_keeps_its_model(repo, entry):
    _write(repo, {".dontpanic/dontpanic.json": {"roles": {"implementer": entry}}})
    rc, _, err = _add(repo, "--yes", "--implementer", "codex", "--auditor", "claude")
    assert rc == 0, err
    assert _config(repo)["roles"] == {"implementer": entry}
    assert pc.resolve_dispatch_defaults(repo)["implementer"] == "codex"


def test_roles_from_the_global_config_are_followed_not_copied(repo, home):
    _write(home, {"config.json": {"roles": {"implementer": "codex"}}})
    assert _settings(_preview(repo))["implementer"] == ("codex", "confirmed")
    assert _add(repo, "--yes")[0] == 0
    assert _config(repo)["implementer"] is None
    assert _config(repo)["auditor"] == "claude"
    assert pc.resolve_dispatch_defaults(repo)["implementer"] == "codex"


def test_an_existing_environments_file_is_never_rewritten_from_detection(repo):
    declared = {"repo": "x", "dev": {"gcp_project": "app-g1", "requires_gates": ["pre_impl"]}}
    _write(repo, {"environments.json": declared})
    assert _settings(_preview(repo))["env.dev"] == ("app-g1", "confirmed")
    assert _add(repo, "--yes")[0] == 0
    assert json.loads((repo / "environments.json").read_text()) == declared

    assert _add(repo, "--yes", "--set", "env.dev=app-g1")[0] == 0
    assert json.loads((repo / "environments.json").read_text()) == declared
    for other in ("app-d1", ""):
        rc, _, err = _add(repo, "--yes", "--set", f"env.dev={other}")
        assert rc == 2 and "already declares dev = app-g1" in err
    assert _add(repo, "--yes", "--set", "env.prod=app-p1")[0] == 0
    now = json.loads((repo / "environments.json").read_text())
    assert now == {**declared, "prod": {"firebase_project": "app-p1"}}


# ── registry ────────────────────────────────────────────────────────────────


def test_running_again_keeps_the_registry_entry(repo, home):
    pr.add_project("other", str(home.parent))
    assert _add(repo, "--yes", "--notes", "first")[0] == 0
    pr.update_project("app", display_name="My App", created_at="2026-01-01T00:00:00Z")
    before = pr.registry_path().read_bytes()
    assert _add(repo, "--force", "--yes")[0] == 0
    assert pr.registry_path().read_bytes() == before

    rc, out, _ = _add(repo, "--yes", "--notes", "second")
    assert rc == 0 and "notes = second" in out
    entry = pr.find_project("app")
    assert (entry.notes, entry.display_name) == ("second", "My App")
    assert entry.created_at == "2026-01-01T00:00:00Z"


def test_a_name_used_for_another_path_moves_only_with_force(repo, tmp_path, home):
    old = tmp_path / "old"
    old.mkdir()
    pr.add_project("app", str(old), notes="keep me")
    before = _snapshot(repo, home)
    rc, _, err = _add(repo, "--yes")
    assert rc == 2 and "already registered" in err
    assert _snapshot(repo, home) == before
    assert _add(repo, "--force", "--yes")[0] == 0
    assert (pr.find_project("app").path, pr.find_project("app").notes) == (str(repo), "keep me")


def test_a_path_registered_under_another_name_is_pointed_out(repo):
    assert _add(repo, "--yes")[0] == 0
    _, out, _ = _add(repo, "--dry-run", name="second")
    assert "already registered as app" in out


# ── malformed configuration and links out of the project ────────────────────


@pytest.mark.parametrize(
    ("where", "text"),
    [
        ("project", "{broken"),
        ("project", '{"no_such_key": 1}'),
        ("project", '{"human_gates": ["whenever"]}'),
        ("project", "[]"),
        ("project", '{"plans_dir": "../../elsewhere"}'),
        ("project", '{"plans_dir": "a\\u0000b"}'),
        ("project", "[" * 100_000),
        ("global", "{broken"),
        ("registry", "{broken"),
        ("registry", '{"projects": [{"name": "x"}]}'),
    ],
)
def test_configuration_that_does_not_load_stops_setup(repo, home, where, text):
    path = {
        "project": pc.project_config_path(repo),
        "global": home / gc.CONFIG_FILENAME,
        "registry": home / pr.REGISTRY_FILENAME,
    }[where]
    _write(path.parent, {path.name: text})
    before = _snapshot(repo, home)
    rc, out, err = _add(repo, "--yes")
    assert rc == 2 and err
    assert _snapshot(repo, home) == before


def test_an_instruction_file_that_links_to_itself_stops_setup(repo):
    (repo / "CLAUDE.md").symlink_to("CLAUDE.md")
    rc, _, err = _add(repo, "--yes")
    assert rc == 2 and "CLAUDE.md" in err
    assert os.readlink(repo / "CLAUDE.md") == "CLAUDE.md"
    assert pr.find_project("app") is None


def test_a_plans_directory_outside_the_project_can_be_corrected(repo):
    _write(repo, {".dontpanic/dontpanic.json": {"plans_dir": "../../elsewhere"}})
    assert _add(repo, "--yes", "--set", "plans_dir=plans")[0] == 0
    assert _config(repo)["plans_dir"] == "plans"


@pytest.mark.parametrize("name", ["environments.json", ".firebaserc"])
def test_a_broken_environment_file_is_reported_and_left_alone(repo, name):
    _write(repo, {name: "{broken"})
    rc, out, _ = _add(repo, "--yes")
    assert rc == 0
    assert (repo / name).read_text() == "{broken"
    assert f"{name} " in out[out.index("Check these") :]
    assert not any(key.startswith("env.") for key in _settings(_preview(repo)))


def test_files_that_link_out_of_the_project_are_left_alone(repo, tmp_path):
    outside = tmp_path / "outside"
    _write(outside, {"AGENTS.md": "shared rules\n", "dontpanic.json": "{}"})
    (repo / "AGENTS.md").unlink()
    (repo / "AGENTS.md").symlink_to(outside / "AGENTS.md")
    (repo / ".dontpanic").symlink_to(outside)
    (repo / "CLAUDE.md").symlink_to(outside / "not-there-yet.md")
    before = _snapshot(outside)
    rc, out, _ = _add(repo, "--yes")
    assert rc == 0
    assert _snapshot(outside) == before
    assert out.count("links outside the project") >= 3


@pytest.mark.parametrize(
    ("link", "target"), [("CLAUDE.md", "AGENTS.md"), ("AGENTS.md", "CLAUDE.md")]
)
def test_one_instruction_file_under_two_names_keeps_its_text_and_gets_the_brief(
    repo, home, link, target
):
    (repo / "AGENTS.md").unlink()
    (repo / target).write_text("# House rules\n")
    (repo / link).symlink_to(target)
    assert _add(repo, "--yes")[0] == 0
    text = (repo / target).read_text()
    assert text.startswith("# House rules\n")
    assert ro.find_block(text, ro.BLOCK_AGENTS) is not None
    assert (repo / link).is_symlink()
    before = _snapshot(repo, home)
    assert _add(repo, "--yes")[0] == 0
    assert _snapshot(repo, home) == before


@pytest.mark.parametrize(
    ("variable", "directory", "label"),
    [
        (None, ".dontpanic", "~/.dontpanic"),
        (None, ".jarvis", "~/.jarvis"),
        (gc.DONTPANIC_HOME_ENV, ".dontpanic", "~/.dontpanic"),
        (gc.DONTPANIC_HOME_ENV, "op-login-state", "$DONTPANIC_HOME"),
        (gc.JARVIS_HOME_ENV, "../op-login-state", "$JARVIS_HOME"),
    ],
)
def test_generated_files_do_not_name_the_operator(
    repo, tmp_path, monkeypatch, variable, directory, label
):
    user = tmp_path / "users" / "op-login"
    (user / directory).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.delenv(gc.DONTPANIC_HOME_ENV)
    if variable:
        monkeypatch.setenv(variable, str(user / directory))
    # A block from an earlier version, which named the absolute path.
    old = agent_brief.render_brief(
        agent_brief.collect_brief_inputs().model_copy(update={"config_home": f"{user}/.dontpanic"})
    )
    with monkeypatch.context() as patch:
        patch.setattr(ro, "ONBOARDING_GENERATOR_VERSION", "1.0")
        ro.write_onboarding(ro.plan_onboarding(repo, brief=old))
    assert str(user) in (repo / "AGENTS.md").read_text()
    assert "stale" in dontpanic_doctor._check_managed_block("app", repo).message

    assert _run(_doctor_repair(repo), io.StringIO())[0] == 0
    written = {p: p.read_text() for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}
    assert {"AGENTS.md", "CLAUDE.md", "dontpanic.json"} <= {p.name for p in written}
    for path, text in written.items():
        assert "op-login" not in text and str(tmp_path) not in text, path
    assert f"Config home: {label}" in written[repo / "AGENTS.md"]
    assert written[repo / "AGENTS.md"].startswith("# House rules\n")
    assert "current" in dontpanic_doctor._check_managed_block("app", repo).message


def test_a_truncated_scan_is_stated(repo, monkeypatch):
    monkeypatch.setattr("dontpanic_orchestrate.architecture_baseline.SCAN_ENTRY_CAP", 1)
    _, out, _ = _add(repo, "--dry-run")
    assert "detection is incomplete" in out


def test_a_failed_write_names_the_file_and_can_be_run_again(repo, monkeypatch):
    (repo / "CLAUDE.md").write_text("mine\n")
    (repo / "CLAUDE.md").chmod(0o444)
    rc, _, err = _add(repo, "--yes")
    assert rc == 2
    assert "stopped at" in err and "CLAUDE.md" in err
    assert (repo / "CLAUDE.md").read_text() == "mine\n"
    assert pr.find_project("app") is None
    (repo / "CLAUDE.md").chmod(0o644)
    assert _add(repo, "--yes")[0] == 0


# ── the git hook ────────────────────────────────────────────────────────────


def test_a_hook_left_out_stays_out_on_the_next_run(repo):
    assert _add(repo, "--yes", "--no-hooks")[0] == 0
    assert architecture_hook.status(repo)["installed"] is False
    # The command `dontpanic doctor` prints for a stale block.
    assert _add(repo, "--force", "--yes")[0] == 0
    assert architecture_hook.status(repo)["installed"] is False
    # The same directory under another name is still the directory that was asked about.
    assert _add(repo, "--yes", name="second")[0] == 0
    assert architecture_hook.status(repo)["installed"] is False
    assert _add(repo, "--yes", "--set", "architecture_hook=install")[0] == 0
    assert architecture_hook.status(repo)["installed"] is True


def test_an_installed_hook_keeps_its_mode_and_a_foreign_one_is_chained(repo):
    foreign = repo / ".git/hooks/pre-commit"
    foreign.parent.mkdir(exist_ok=True)
    foreign.write_text("#!/bin/sh\necho mine\n")
    _, out, _ = _add(repo, "--dry-run")
    assert "your current hook still runs, as pre-commit.pre-dontpanic" in out
    assert _add(repo, "--yes")[0] == 0
    assert "echo mine" in (repo / ".git/hooks/pre-commit.pre-dontpanic").read_text()

    architecture_hook.install(repo, auto_regen=False)
    assert _add(repo, "--yes", "--set", "plans_dir=docs/plans")[0] == 0
    assert architecture_hook.status(repo)["auto_regen"] is False


def test_a_hook_that_cannot_be_chained_is_not_planned(repo):
    hooks = repo / ".git/hooks"
    _write(hooks, {"pre-commit": "#!/bin/sh\n", "pre-commit.pre-dontpanic": "#!/bin/sh\n"})
    before = _snapshot(hooks)
    assert _settings(_preview(repo))["architecture_hook"] == ("skip", "suggested")
    assert _add(repo, "--yes")[0] == 0
    assert _snapshot(hooks) == before

"""C1 Project Init + Discovery (#181): one preview, a confirmation, then exactly
the previewed writes. Every test drives ``dontpanic projects add ... --onboard``.
"""

from __future__ import annotations

import io
import json
import os
import re
import resource
import shlex
import signal
import subprocess
import sys
import traceback
from collections.abc import Callable
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from dontpanic_orchestrate import (
    agent_brief,
    architecture_hook,
    cli,
    dontpanic_doctor,
    operations_guidance,
)
from dontpanic_orchestrate import environments_loader as el
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate import invocation_ledger as il
from dontpanic_orchestrate import project_config as pc
from dontpanic_orchestrate import projects_registry as pr
from dontpanic_orchestrate import repo_onboarding as ro
from dontpanic_orchestrate import worker_profiles as wp
from dontpanic_orchestrate.config import resolvers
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


def _add_with_little_room(repo: Path, limit: int, *flags: str) -> subprocess.CompletedProcess:
    """Run the command in a process that can store only ``limit`` bytes in one file. A
    write that needs more fails after those bytes, as on a disk that fills up."""
    return subprocess.run(
        [sys.executable, "-m", "dontpanic_orchestrate", "projects", "add", "app", repo, *flags],
        env={
            **os.environ,
            "PYTHONPATH": str(Path(cli.__file__).parents[1]),
            "PYTHONDONTWRITEBYTECODE": "1",  # the limit would cut those files short too
        },
        preexec_fn=lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit)),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )


@contextmanager
def _storing_fails(path: Path, stop: BaseException):
    """Raise ``stop`` when all of the new content for ``path`` was handed over and the
    disk is asked whether it has it."""
    real = os.fsync
    before = _snapshot(path)

    def fsync(fd: int) -> None:
        if list(path.parent.glob(f".{path.name}.*")):
            assert _snapshot(path) == before
            raise stop
        real(fd)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", fsync)
        yield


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


def _block_state(repo: Path) -> str:
    """What ``dontpanic doctor`` says about this project's managed block."""
    return dontpanic_doctor._check_managed_block("app", repo).message


def _doctor_repair(repo: Path, name: str = "app") -> list[str]:
    """The command ``dontpanic doctor`` prints for this project's managed block."""
    check = dontpanic_doctor._check_managed_block(name, repo)
    command = re.search(r"`dontpanic ([^`]+)`", check.remediation)
    assert command is not None, check
    return shlex.split(command[1])


def _config(repo: Path) -> dict:
    return json.loads(pc.project_config_path(repo).read_text())


def _dispatched(repo: Path, role: str) -> str:
    """What the supervisor would run for ``role``, in the words of the preview."""
    worker = wp.resolve_worker(repo, role, resolvers.resolve_role(repo, role))
    model = worker.model or resolvers.resolve_model(repo, role, harness=worker.harness)
    return f"{worker.harness} with {f'model {model}' if model else 'its default model'}"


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
    ("flags", "message"),
    [
        (["--onboard", "--yes", "--init-config"], "mutually exclusive"),
        (["--onboard", "--yes", "--set", "plans_dir=../out"], "outside the project"),
        (["--onboard", "--yes", "--no-such-flag"], "unrecognized arguments"),
        # Without --onboard:
        (["--set", "plans_dir=x"], "--set needs --onboard"),
        (["--set=plans_dir=x", "--yes", "--json"], "--set needs --onboard"),
        (["--set", "plans_dir=x", "--dry-run"], "--set needs --onboard"),
        (["--set"], "expected one argument"),
        (["--force"], "--force requires --yes"),
        (["--dry-run"], None),
    ],
)
@pytest.mark.parametrize("used_before", [False, True])
def test_a_refused_command_and_a_plain_dry_run_write_nothing(
    repo, home, flags, message, used_before
):
    if used_before:
        assert _run(["projects", "list"], io.StringIO())[0] == 0
        assert len(_ledger()) == 1
    before = _snapshot(repo, home)
    rc, _, err = _run(["projects", "add", "app", str(repo), *flags], io.StringIO())
    assert rc == (0 if message is None else 2)
    assert (message or "") in err
    assert _snapshot(repo, home) == before


@pytest.mark.parametrize(("path", "rc"), [("", 0), ("missing", 2)])
def test_a_plain_add_is_recorded(repo, path, rc):
    assert _run(["projects", "add", "app", str(repo / path)], io.StringIO())[0] == rc
    assert [r["result"] for r in _ledger()] == [il.RESULT_ERROR if rc else il.RESULT_OK]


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


CODEX = {"name": "codex_cli", "model": "m-1"}
NEW_PIN = {"name": "codex_cli", "model": "m-new"}
PROFILES = {"worker_profiles": {"fast": {"harness": "codex", "model": "m-2"}}}
SAVED_MEANWHILE = {
    "the pinned model": (
        "project",
        {"roles": {"implementer": CODEX}},
        {"roles": {"implementer": NEW_PIN}},
    ),
    "the pinned model, legacy config": (
        "legacy",
        {"roles": {"implementer": CODEX}},
        {"roles": {"implementer": NEW_PIN}},
    ),
    "the first pin": (
        "project",
        {"roles": {"implementer": "codex"}},
        {"roles": {"implementer": NEW_PIN}},
    ),
    "a pin that a worker profile overrides": (
        "project",
        {"roles": {"implementer": {"name": "fast", "model": "m-1"}}, **PROFILES},
        {"roles": {"implementer": {"name": "fast", "model": "m-new"}}, **PROFILES},
    ),
    "the pin in the global config": (
        "global",
        {"roles": {"implementer": CODEX}},
        {"roles": {"implementer": NEW_PIN}},
    ),
    "the pin in the models block": (
        "global",
        {"default_implementer": "codex", "models": {"implementer": "m-1"}},
        {"default_implementer": "codex", "models": {"implementer": "m-new"}},
    ),
}


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("saved", SAVED_MEANWHILE)
def test_a_model_saved_while_the_prompt_was_open_is_kept_and_shown(repo, home, saved, typed):
    where, before, after = SAVED_MEANWHILE[saved]
    path = {
        "project": pc.project_config_path(repo),
        "legacy": pc.legacy_project_config_path(repo),
        "global": home / gc.CONFIG_FILENAME,
    }[where]
    _write(path.parent, {path.name: before})
    flags = [] if typed else ["--set", "implementer=claude"]
    asked: list[dict] = []

    class Saving(_Terminal):
        """Saves the new model once the preview with the choice is on the screen."""

        def readline(self, *_: object) -> str:
            if typed and not asked:
                asked.append({})
                return "implementer=claude\n"
            _write(path.parent, {path.name: after})
            asked.append(_snapshot(repo, home))
            return "y\n"

    rc, out, err = _run(["projects", "add", "app", str(repo), "--onboard", *flags], Saving())
    assert rc == 2 and "changed since the preview; nothing was written" in err
    assert len(asked) == 1 + typed  # refused, not asked again
    assert _snapshot(repo, home) == asked[-1]
    assert json.loads(path.read_text()) == after
    old, _, new = out.rpartition("Setup preview")
    assert "m-new" not in old and "m-new" in new.partition("Check these")[2]

    # Run again, it is confirmed like any other choice.
    rc, out, _ = _add(repo, "--set", "implementer=claude", answers=["y"])
    assert rc == 0 and "m-new" in out
    assert _dispatched(repo, "implementer").startswith("claude ")


def test_a_setting_saved_while_the_prompt_was_open_is_not_replaced(repo, home):
    _write(repo, {".dontpanic/dontpanic.json": {"plans_dir": "docs/a"}})

    class Saving(_Terminal):
        def readline(self, *_: object) -> str:
            _write(repo, {".dontpanic/dontpanic.json": {"plans_dir": "docs/b"}})
            return "y\n"

    argv = ["projects", "add", "app", str(repo), "--onboard", "--set", "plans_dir=plans"]
    rc, _, err = _run(argv, Saving())
    assert rc == 2 and "changed since the preview" in err
    assert _config(repo) == {"plans_dir": "docs/b"}


def _saving(answers: list[str], save: Callable[[], object], states: list[dict], *roots: Path):
    """A terminal where another command saves something once the preview is on the
    screen and before the first answer. ``states`` gets a snapshot right after."""

    class Saving(_Terminal):
        def readline(self, *_: object) -> str:
            if not states:
                save()
                states.append(_snapshot(*roots))
            return answers.pop(0) + "\n"

    return Saving()


ROLES = ["--implementer", "claude", "--auditor", "codex"]
REGISTRY_EDITS = {  # entry field: options, value before, value saved meanwhile, value chosen
    "notes": (["--notes", "mine"], "old", "newer", "mine"),
    "default_implementer": (ROLES, "codex", "codex_cli", "claude"),
    "default_auditor": (ROLES, "claude", "claude_cli", "codex"),
    "path": (["--force"], "old", "moved", "app"),
}


@pytest.mark.parametrize(
    ("field", "was_set"),
    [*((field, True) for field in REGISTRY_EDITS), *((f, False) for f in [*REGISTRY_EDITS][:3])],
)
def test_a_registry_edit_saved_while_the_prompt_was_open_is_kept_and_shown(
    repo, home, tmp_path, field, was_set
):
    flags, *values = REGISTRY_EDITS[field]
    if field == "path":
        values = [str(tmp_path / name) for name in values]
        for path in values:
            Path(path).mkdir(exist_ok=True)
    before, newer, chosen = values
    pr.add_project("app", str(repo))
    if was_set:
        pr.update_project("app", **{field: before})
    states: list[dict] = []
    terminal = _saving(
        ["y"], lambda: pr.update_project("app", **{field: newer}), states, repo, home
    )
    argv = ["projects", "add", "app", str(repo), "--onboard", *flags]
    rc, out, err = _run(argv, terminal)
    assert rc == 2 and "changed since the preview; nothing was written" in err
    assert [_snapshot(repo, home)] == states
    old, _, new = out.rpartition("Setup preview")
    shown = f"{field} = {chosen} (replaces {newer!r})"
    assert shown in new and shown not in old
    assert "replaces None" not in out  # a field without a value replaces nothing

    # Run again, it is confirmed like any other change.
    rc, out, _ = _add(repo, *flags, answers=["y"])
    assert rc == 0 and shown in out
    assert getattr(pr.find_project("app"), field) == chosen


def test_a_registry_edit_saved_before_a_choice_is_typed_is_shown_before_the_yes(repo, home):
    pr.add_project("app", str(repo), notes="old")
    states: list[dict] = []
    terminal = _saving(
        ["plans_dir=docs/plans", "n"],
        lambda: pr.update_project("app", notes="newer"),
        states,
        repo,
        home,
    )
    argv = ["projects", "add", "app", str(repo), "--onboard", "--notes", "mine"]
    rc, out, _ = _run(argv, terminal)
    assert rc == 1 and [_snapshot(repo, home)] == states
    assert re.findall(r"replaces '(\w+)'", out) == ["old", "newer"]


def test_a_registry_edit_that_setup_does_not_replace_is_kept_and_does_not_stop_it(repo, home):
    pr.add_project("app", str(repo), notes="old")

    def save() -> None:
        pr.update_project("app", display_name="My App")
        pr.update_last_used("app")

    argv = ["projects", "add", "app", str(repo), "--onboard", "--notes", "mine"]
    assert _run(argv, _saving(["y"], save, []))[0] == 0
    entry = pr.find_project("app")
    assert (entry.notes, entry.display_name) == ("mine", "My App") and entry.last_used_at


def test_a_change_before_an_unattended_write_is_reported_in_json(repo, home, monkeypatch):
    _write(repo, {".dontpanic/dontpanic.json": {"roles": {"implementer": CODEX}}})
    real, plans = intake_setup.plan_setup, []

    def plan_then_save(request):
        plans.append(real(request))
        _write(repo, {".dontpanic/dontpanic.json": {"roles": {"implementer": NEW_PIN}}})
        return plans[-1]

    monkeypatch.setattr(intake_setup, "plan_setup", plan_then_save)
    rc, out, err = _add(repo, "--yes", "--json", "--set", "implementer=claude")
    assert rc == 2 and "changed since the preview" in err
    assert '"action": "needs_confirmation"' in out
    payload = json.loads(out)
    assert any("model m-new now" in w for w in payload["setup"]["warnings"])
    assert _config(repo) == {"roles": {"implementer": NEW_PIN}}
    assert _ledger() == []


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
        ("plans_dir=loop", "is not a directory"),
        ("plans_dir=loop/plans", "is not a directory"),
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
    (repo / "loop").symlink_to("loop")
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


def test_a_plans_directory_below_a_file_that_setup_writes_is_refused(tmp_path, home):
    first = tmp_path / "first"
    first.mkdir()
    assert _add(first, "--yes", "--set", "env.dev=app-d1")[0] == 0
    written = [p.relative_to(first).as_posix() for p in first.rglob("*") if p.is_file()]
    assert len(written) == 4
    empty = tmp_path / "empty"
    empty.mkdir()
    before = _snapshot(empty, home)
    for name in written:
        for value in (name, f"{name}/plans"):
            rc, _, err = _add(empty, "--yes", "--set", f"plans_dir={value}", name="empty")
            assert rc == 2 and f"{name} is a file" in err, value
            assert _snapshot(empty, home) == before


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


def test_an_environments_file_that_could_not_be_written_is_offered_again(repo):
    with _storing_fails(repo / "environments.json", OSError(28, "No space left on device")):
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


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    ("role", "name", "chosen"),
    [
        ("implementer", "codex", "codex"),
        ("implementer", "codex_cli", "codex"),
        ("implementer", "codex", "codex_cli"),
        ("auditor", "claude", "claude"),
        ("auditor", "claude_cli", "claude"),
    ],
)
def test_choosing_the_agent_already_in_use_keeps_its_model(repo, role, name, chosen, legacy):
    path = (pc.legacy_project_config_path if legacy else pc.project_config_path)(repo)
    roles = {role: {"name": name, "model": "m-1"}, "goal_auditor": "ollama"}
    _write(path.parent, {path.name: {"roles": roles}})
    before = _dispatched(repo, role)
    assert before.endswith("model m-1")
    for flags in (["--set", f"{role}={chosen}"], [f"--{role}", chosen]):
        rc, out, err = _add(repo, "--yes", *flags)
        assert rc == 0, err
        assert f"[confirmed] {role} = {name} - in the project config" in out
        assert " runs on " not in out
        assert json.loads(path.read_text())["roles"] == roles
        assert _dispatched(repo, role) == before


@pytest.mark.parametrize(
    ("project", "everywhere", "choice", "before", "after"),
    [
        # Pinned with the agent: it goes with that agent.
        ({"roles": {"implementer": CODEX}}, {}, "implementer=claude", "codex/m-1", "claude/"),
        # Pinned on its own: it stays, and now another agent gets it.
        (
            {"implementer": "codex", "models": {"implementer": "m-1"}},
            {},
            "implementer=claude",
            "codex/m-1",
            "claude/m-1",
        ),
        (
            {"roles": {"implementer": {"model": "m-1"}}},
            {},
            "implementer=codex",
            "claude/m-1",
            "codex/m-1",
        ),
        (
            {"auditor": "codex", "roles": {"goal_auditor": {"model": "m-1"}}},
            {},
            "auditor=ollama",
            "codex/m-1",
            "ollama/m-1",
        ),
        # From the global config.
        ({}, {"roles": {"implementer": CODEX}}, "implementer=claude", "codex/m-1", "claude/"),
        ({}, {"roles": {"implementer": CODEX}}, "implementer=codex", "codex/m-1", "codex/m-1"),
        # A worker profile's own model wins over the one pinned for the role.
        ({"roles": {"implementer": CODEX}}, {}, "implementer=plain", "codex/m-1", "codex/m-1"),
        ({"roles": {"implementer": CODEX}}, {}, "implementer=fast", "codex/m-1", "codex/m-2"),
        (
            {"roles": {"implementer": {"name": "fast", "model": "m-1"}}},
            {},
            "implementer=codex",
            "codex/m-2",
            "codex/m-1",
        ),
        # No model anywhere.
        ({"implementer": "codex"}, {}, "implementer=claude", "codex/", "claude/"),
    ],
)
def test_the_preview_says_which_model_a_choice_changes(
    repo, home, project, everywhere, choice, before, after
):
    profiles = {"plain": {"harness": "codex"}, "fast": {"harness": "codex", "model": "m-2"}}
    _write(repo, {".dontpanic/dontpanic.json": project})
    _write(home, {"config.json": {**everywhere, "worker_profiles": profiles}})
    role = "goal_auditor" if "goal_auditor" in str(project) else "implementer"

    def words(pair: str) -> str:
        harness, _, model = pair.partition("/")
        return f"{harness} with {f'model {model}' if model else 'its default model'}"

    assert _dispatched(repo, role) == words(before)
    warnings = _preview(repo, "--set", choice)["setup"]["warnings"]
    line = f"{role} runs on {words(before)} now, and on {words(after)} once this is written."
    changes = before != after and "m-" in before
    assert [w for w in warnings if " runs on " in w] == ([line] if changes else [])
    assert _config(repo) == project
    rc, out, err = _add(repo, "--yes", "--set", choice)
    assert rc == 0, err
    assert (line in out) == changes
    assert _dispatched(repo, role) == words(after)


IN_THE_WAY = {"fast": {"harness": "codex", "model": "m-2"}}  # wins over a pinned model


@pytest.mark.parametrize("unreadable", [0, 11, 12, 13, 40])
@pytest.mark.parametrize(
    ("project", "choices", "lines"),
    [
        (
            {"roles": {"implementer": CODEX}},
            ["implementer=claude"],
            [
                "implementer runs on codex with model m-1 now, and on claude with its default "
                "model once this is written."
            ],
        ),
        (
            {
                "roles": {
                    "implementer": {"name": "claude", "model": "c-1"},
                    "auditor": {"name": "codex", "model": "x-1"},
                }
            },
            ["implementer=codex", "auditor=claude"],
            [
                "implementer runs on claude with model c-1 now, and on codex with its default "
                "model once this is written.",
                "auditor runs on codex with model x-1 now, and on claude with its default model "
                "once this is written.",
            ],
        ),
        (
            {
                "roles": {"implementer": {"name": "fast", "model": "m-1"}},
                "worker_profiles": IN_THE_WAY,
            },
            ["implementer=claude"],
            [
                "The model m-1 pinned for implementer is removed. It is not in use now: the "
                "worker profile has its own.",
                "implementer runs on codex with model m-2 now, and on claude with its default "
                "model once this is written.",
            ],
        ),
    ],
)
def test_a_model_change_is_shown_however_much_else_was_found(
    repo, home, project, choices, lines, unreadable
):
    _write(repo, {f"broken/p{i:02}/package.json": "{broken" for i in range(unreadable)})
    _write(repo, {".dontpanic/dontpanic.json": project})
    flags = [f for choice in choices for f in ("--set", choice)]
    before = _snapshot(repo, home)
    texts = [
        _add(repo, "--dry-run", *flags)[1],
        _add(repo, answers=[" ".join(choices), "n"])[1].rpartition("Setup preview")[2],
    ]
    assert _snapshot(repo, home) == before
    rc, out, err = _add(repo, answers=[" ".join(choices), "y"])
    assert rc == 0, err
    for text in [*texts, out.rpartition("Setup preview")[2]]:
        shown = text.partition("Check these\n")[2].partition("\n\n")[0].splitlines()
        assert [row.strip() for row in shown[: len(lines)]] == lines
        found = [row for row in shown if "broken/p" in row]
        assert len(found) == min(unreadable, 12)
        assert (f"and {unreadable - 12} more (see --json)" in text) == (unreadable > 12)


def test_the_json_preview_lists_every_warning(repo):
    _write(repo, {f"broken/p{i:02}/package.json": "{broken" for i in range(40)})
    _write(repo, {".dontpanic/dontpanic.json": {"roles": {"implementer": CODEX}}})
    warnings = _preview(repo, "--set", "implementer=claude")["setup"]["warnings"]
    assert sum(" runs on codex with model m-1 now" in w for w in warnings) == 1
    assert sum("broken/p" in w for w in warnings) == 40


@pytest.mark.parametrize("legacy", [False, True])
def test_a_target_environment_that_plans_cannot_use_is_pointed_out(repo, home, legacy):
    path = (pc.legacy_project_config_path if legacy else pc.project_config_path)(repo)
    _write(path.parent, {path.name: {"default_target_env": "qa"}})
    rc, out, _ = _add(repo, "--yes")
    assert rc == 0
    assert "[confirmed] default_target_env = qa" in out
    note = "default_target_env in the project config is not one of dev, staging, prod"
    assert note in out.partition("Check these")[2]
    assert json.loads(path.read_text())["default_target_env"] == "qa"  # still kept
    rc, out, _ = _add(repo, "--yes", "--set", "default_target_env=staging")
    assert rc == 0 and note not in out
    assert json.loads(path.read_text())["default_target_env"] == "staging"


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

PRIVATE = "private-value-7f3a"


def test_running_again_keeps_the_registry_entry(repo, home):
    pr.add_project("other", str(home.parent))
    assert _add(repo, "--yes", "--notes", "first")[0] == 0
    pr.update_project("app", display_name="My App", created_at="2026-01-01T00:00:00Z")
    before = pr.registry_path().read_bytes()
    assert _add(repo, "--force", "--yes")[0] == 0
    assert pr.registry_path().read_bytes() == before

    rc, out, _ = _add(repo, "--yes", "--notes", "second")
    assert rc == 0 and "notes = second (replaces 'first')" in out
    entry = pr.find_project("app")
    assert (entry.notes, entry.display_name) == ("second", "My App")
    assert entry.created_at == "2026-01-01T00:00:00Z"


def test_a_name_used_for_another_path_moves_only_with_force(repo, tmp_path, home):
    old = tmp_path / "old"
    old.mkdir()
    pr.add_project("app", str(old), notes="keep me")
    _, _, err = _run(["projects", "add", "app", str(repo)], io.StringIO())
    assert f"already registered at {str(old)!r}; pass --force" in err
    before = _snapshot(repo, home)
    rc, _, err = _add(repo, "--yes")
    assert rc == 2 and f"already registered at {str(old)!r}; pass --force" in err
    assert _snapshot(repo, home) == before
    rc, out, _ = _add(repo, "--force", "--yes")
    assert rc == 0 and f"path = {repo} (replaces {str(old)!r})" in out
    assert (pr.find_project("app").path, pr.find_project("app").notes) == (str(repo), "keep me")


@pytest.mark.parametrize("path", ["~no-such-user-7f3a/old", "loop", "/null\0character"])
def test_a_path_that_cannot_be_resolved_is_not_this_project(repo, home, tmp_path, path):
    if path == "loop":
        (tmp_path / "loop").symlink_to("loop")
        path = str(tmp_path / "loop")
    rc, _, err = _run(["projects", "add", "app", path, "--onboard", "--yes"], io.StringIO())
    assert rc == 2 and "path does not exist" in err
    entry = {"path": path, "created_at": "2026-01-01T00:00:00Z"}
    _write(home, {"projects.json": {"projects": [{"name": n, **entry} for n in ("app", "old")]}})
    rc, _, err = _add(repo, "--yes")
    assert rc == 2 and "already registered" in err
    assert _add(repo, "--force", "--yes")[0] == 0
    assert pr.find_project("app").path == str(repo)
    assert pr.find_project("old").path == path


@pytest.mark.parametrize(
    "path",
    [
        "/{0}\0{0}",
        "/{0}\ud800",
        "/{0}\n\x1b[2J",
        "~{0}\0{0}",
        "~no-such-user-7f3a/{0}",
        "{0}/relative",
        "{tmp}/{0}.txt",
        "{tmp}/{0}.txt/below",
        "{tmp}/{0}-is-gone",
        "/{0}" + "x" * 5000,
    ],
    ids=(
        "null surrogate escape-code null-in-user no-such-user relative file below-a-file gone too-long"
    ).split(),
)
def test_a_registered_path_that_is_not_a_directory_is_never_repeated(
    repo, home, tmp_path, caplog, path
):
    (tmp_path / f"{PRIVATE}.txt").write_text("")
    entry = {"name": "app", "path": path.format(PRIVATE, tmp=tmp_path), "created_at": ""}
    _write(home, {"projects.json": {"projects": [{**entry, "notes": "keep me"}]}})
    problem = "a path that is not a directory"
    for flags in ([], ["--json"]):  # without --onboard; a refusal there is in the ledger
        rc, out, err = _run(["projects", "add", "app", str(repo), *flags], io.StringIO())
        assert rc == 2 and f"registered at {problem}; pass --force" in err
        assert PRIVATE not in out + err + caplog.text
    before = _snapshot(repo, home)
    for flags in (["--dry-run"], ["--json"], ["--dry-run", "--json"], ["--yes"], []):
        for force in ([], ["--force"]):
            if force and "--yes" in flags:
                continue
            rc, out, err = _add(repo, *flags, *force, answers=None if flags else ["n"])
            said = f"replaces {problem}" if force else f"registered at {problem}; pass --force"
            assert said in out + err
            assert PRIVATE not in out + err + caplog.text
            assert rc == (2 if not force else 0 if "--dry-run" in flags else 2 if flags else 1)
            assert _snapshot(repo, home) == before
    rc, out, err = _add(repo, "--force", "--yes")
    assert rc == 0 and PRIVATE not in out + err + caplog.text
    assert (pr.find_project("app").path, pr.find_project("app").notes) == (str(repo), "keep me")


OTHER = {"name": "other", "path": "/srv/other", "created_at": "2026-01-01T00:00:00Z"}


def _registry_with(entry: dict) -> bytes:
    defaults = {"name": "app", "path": "/srv/app", "created_at": ""}
    return json.dumps({"projects": [{**defaults, **entry}, OTHER]}).encode()


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (_registry_with({"path": [PRIVATE]}), "'projects.0.path' (string type)"),
        (
            json.dumps({"projects": [{"name": "app", "path": f"/\0{PRIVATE}"}, OTHER]}).encode(),
            "'projects.0.created_at' (missing)",
        ),
        (_registry_with({"name": f"{PRIVATE}!"}), "'projects.0.name' (value error)"),
        (_registry_with({"unexpected": PRIVATE}), "'projects.0.unexpected' (extra forbidden)"),
        (json.dumps([OTHER, PRIVATE]).encode(), "'top level' (model type)"),
        (_registry_with({})[:-1] + f', "{PRIVATE}": }}'.encode(), "not valid JSON at line 1"),
        (_registry_with({"notes": PRIVATE})[:-1] + b"\xff}", "not a readable JSON file"),
        (b"[" * 100_000 + PRIVATE.encode(), "not a readable JSON file"),
        (b"", "not valid JSON at line 1, column 1"),
    ],
    ids="array null-character name field list broken not-utf-8 too-deep empty".split(),
)
def test_a_registry_that_does_not_load_is_neither_replaced_nor_repeated(
    repo, home, caplog, text, reason
):
    home.mkdir()
    pr.registry_path().write_bytes(text)
    before = _snapshot(repo, pr.registry_path())
    add = ["projects", "add", "app", str(repo)]
    for argv in (
        *([*add, *f] for f in ([], ["--json"], ["--yes"], ["--force", "--yes"], ["--init-config"])),
        [*add, "--onboard", "--yes"],
        ["projects", "remove", "other", "--yes"],
        ["projects", "list"],
    ):
        caplog.clear()
        rc, out, err = _run(argv, io.StringIO())
        assert rc == (0 if argv[1] == "list" else 2), argv
        assert _snapshot(repo, pr.registry_path()) == before, argv
        assert reason in err + caplog.text, argv
        assert PRIVATE not in out + err + caplog.text, argv
    with pytest.raises(pr.RegistryUnreadableError) as caught:
        pr.load_registry_strict()
    assert PRIVATE not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("registered", [False, True])
def test_a_registry_that_breaks_while_setup_writes_is_not_replaced(
    repo, home, monkeypatch, registered
):
    if registered:
        assert _add(repo, "--yes")[0] == 0
    write = ro.write_onboarding
    broken = _registry_with({"path": [PRIVATE]})

    def write_then_break(files):
        write(files)
        _write(home, {pr.REGISTRY_FILENAME: broken.decode()})

    monkeypatch.setattr(ro, "write_onboarding", write_then_break)
    rc, out, err = _add(repo, "--yes", "--notes", "new")
    assert pr.registry_path().read_bytes() == broken
    assert rc == 2 and "'projects.0.path' (string type)" in err
    assert PRIVATE not in out + err


@pytest.mark.parametrize("flags", [[], ["--onboard", "--yes"]], ids=["plain", "onboard"])
def test_a_save_that_fails_half_way_keeps_every_project(repo, home, flags):
    _write(home, {pr.REGISTRY_FILENAME: {"projects": [{**OTHER, "notes": "keep " * 4000}]}})
    before = pr.registry_path().read_bytes()
    # Room for all that setup writes except the registry.
    result = _add_with_little_room(repo, 9000, *flags)
    assert result.returncode and "File too large" in result.stderr
    assert str(pr.registry_path()) in result.stderr
    assert pr.registry_path().read_bytes() == before
    assert not list(home.glob("*.tmp"))


def test_saving_the_registry_keeps_a_link_its_mode_and_a_read_only_file(repo, home, tmp_path):
    shared = tmp_path / "shared.json"
    _write(tmp_path, {shared.name: {"projects": [OTHER]}})
    shared.chmod(0o640)
    home.mkdir()
    pr.registry_path().symlink_to(shared)
    pr.add_project("app", str(repo))
    assert pr.registry_path().is_symlink() and shared.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in pr.load_registry().projects] == ["other", "app"]
    shared.chmod(0o440)
    before = _snapshot(tmp_path)
    with pytest.raises(PermissionError):
        pr.update_project("app", notes="new")
    after = _snapshot(tmp_path)
    assert after.keys() == before.keys() and after[str(shared)] == before[str(shared)]


def test_text_that_cannot_be_saved_does_not_empty_the_registry(repo):
    assert _add(repo, "--yes", "--notes", "keep me")[0] == 0
    before = pr.registry_path().read_bytes()
    with pytest.raises(UnicodeEncodeError):
        pr.update_project("app", notes="caf\udce9")
    assert pr.registry_path().read_bytes() == before
    assert not list(pr.registry_path().parent.glob("*.tmp"))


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


NOT_A_DIRECTORY = "plans_dir in the project config is not a directory: choose one with --set"


@pytest.mark.parametrize(
    ("where", "text", "reason"),
    [
        ("project", {"unexpected": PRIVATE}, "'unexpected' (extra forbidden)"),
        ("project", {"unexpected": {"a": [PRIVATE]}}, "'unexpected' (extra forbidden)"),
        ("project", {"roles": {"auditor": {"key": PRIVATE}}}, "roles.auditor"),
        ("project", {"human_gates": PRIVATE}, "'human_gates' (list type)"),
        ("project", {"human_gates": [PRIVATE]}, "'human_gates' (value error)"),
        (
            "project",
            {"worker_profiles": {"w": {"harness": "codex", "allowed_roles": [PRIVATE]}}},
            "'worker_profiles.w.allowed_roles' (value error)",
        ),
        ("project", [PRIVATE], "'top level' (model type)"),
        ("project", f'{{"implementer": "{PRIVATE}",}}', "not valid JSON at line 1, column"),
        ("project", f'{{"a": "\\{PRIVATE}"}}', "not valid JSON at line 1, column"),
        ("project", b'{"a": "\xff' + PRIVATE.encode() + b'"}', "not a readable JSON file"),
        ("project", {"plans_dir": f"../{PRIVATE}"}, "plans_dir in the project config is outside"),
        ("project", {"plans_dir": f"package.json/{PRIVATE}"}, NOT_A_DIRECTORY),
        ("project", {"plans_dir": f"{PRIVATE}/{PRIVATE}.txt"}, NOT_A_DIRECTORY),
        ("project", {"plans_dir": f"{PRIVATE}/{PRIVATE}.txt/plans"}, NOT_A_DIRECTORY),
        ("project", {"plans_dir": f"{PRIVATE}/loop"}, NOT_A_DIRECTORY),
        ("legacy", {"plans_dir": f"{PRIVATE}/{PRIVATE}.txt"}, NOT_A_DIRECTORY),
        ("legacy", {"unexpected": PRIVATE}, "'unexpected' (extra forbidden)"),
        ("global", {"unexpected": PRIVATE}, "'unexpected' (extra forbidden)"),
        ("global", {"default_auditor": [PRIVATE]}, "'default_auditor' (string type)"),
        ("global", f'{{"default_auditor": {PRIVATE}}}', "not valid JSON at line 1, column"),
        ("registry", {"unexpected": PRIVATE}, "'unexpected' (extra forbidden)"),
        (
            "registry",
            {"projects": [{"name": "x", "path": "/x", "created_at": "", "k": PRIVATE}]},
            "'projects.0.k' (extra forbidden)",
        ),
        (
            "registry",
            {"projects": [{"name": f"{PRIVATE}!", "path": "/x", "created_at": ""}]},
            "'projects.0.name' (value error)",
        ),
        ("registry", f'{{"projects": {PRIVATE}}}', "not valid JSON at line 1, column"),
        ("environments", {"repo": "x", "unexpected": PRIVATE}, "'unexpected' (extra forbidden)"),
        ("environments", {"repo": "x", "dev": {"unexpected": PRIVATE}}, "'dev.unexpected'"),
        ("environments", {"repo": "x", "dev": {"gcp_project": [PRIVATE]}}, "'dev.gcp_project'"),
        ("environments", {"repo": PRIVATE}, "at least one of ['dev', 'staging', 'prod']"),
        ("environments", {"repo": PRIVATE, "dev": {}}, "environments.json tier 'dev'"),
        ("environments", f'{{"repo": {PRIVATE}}}', "not valid JSON at line 1, column"),
    ],
)
def test_a_configuration_error_never_repeats_a_value(repo, home, caplog, where, text, reason):
    path = {
        "project": pc.project_config_path(repo),
        "legacy": pc.legacy_project_config_path(repo),
        "global": home / gc.CONFIG_FILENAME,
        "registry": home / pr.REGISTRY_FILENAME,
        "environments": repo / el.ENVIRONMENTS_FILENAME,
    }[where]
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else b"")
    if not isinstance(text, bytes):
        _write(path.parent, {path.name: text})
    _write(repo, {f"{PRIVATE}/{PRIVATE}.txt": ""})
    (repo / PRIVATE / "loop").symlink_to("loop")
    before = _snapshot(repo, home)
    choice = ["--set", "env.dev=app-d1"]
    for flags in (["--dry-run"], ["--dry-run", "--json"], ["--json"], [*choice, "--yes"]):
        rc, out, err = _add(repo, *flags)
        # A broken environments.json is left alone; choosing an environment needs it.
        left_alone = where == "environments" and choice[0] not in flags
        assert rc == (0 if left_alone and "--dry-run" in flags else 2)
        assert PRIVATE not in out + err + caplog.text
        if left_alone and "--json" in flags:
            assert any(reason in w for w in json.loads(out)["setup"]["warnings"]), out
        else:
            assert reason in (out if left_alone else err)
        assert _snapshot(repo, home) == before


@pytest.mark.parametrize(
    ("link", "target"),
    [
        (".dontpanic/dontpanic.json", "config.json"),
        (".dontpanic", "."),
        (".jarvis/jarvis.json", "config.json"),
        ("environments.json", "environments.json"),
        ("environments.json", "not-there-yet.json"),
    ],
)
def test_configuration_that_links_out_of_the_project_is_never_opened(
    repo, home, tmp_path, monkeypatch, link, target
):
    outside = tmp_path / "shared"
    profile = {"harness": "codex"}
    config = {
        "plans_dir": "out-plans",
        "human_gates": ["pre_merge"],
        "protected_paths": ["out-path/"],
        "roles": {"implementer": "out-worker"},
        "worker_profiles": {"out-worker": profile, "both": profile},
    }
    declared = {"repo": "out-repo", "dev": {"firebase_project": "out-d1"}}
    _write(
        outside, {"config.json": config, "dontpanic.json": config, "environments.json": declared}
    )
    # A role that is a profile makes setup look for the project's own profiles.
    _write(home, {"config.json": {"default_auditor": "both", "worker_profiles": {"both": profile}}})
    (repo / link).parent.mkdir(exist_ok=True)
    (repo / link).symlink_to(outside / target)
    before = _snapshot(outside)
    opened: list[Path] = []
    real = Path.open

    def spy(self: Path, *args, **kwargs):
        opened.append(self.resolve())
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    rc, out, err = _add(repo, "--dry-run")
    assert rc == 0, err
    assert "links outside the project, so it was not read" in out.partition("Check these")[2]
    payload = _preview(repo)
    settings = _settings(payload)
    if link == "environments.json":
        assert not any(key.startswith("env.") for key in settings)
        rc, _, err = _add(repo, "--yes", "--set", "env.dev=app-d1")
        assert rc == 2 and "environments.json stays as it is" in err
    else:
        assert {k for k, (_, source) in settings.items() if source == "confirmed"} == {"auditor"}
        rc, _, err = _add(repo, "--yes", "--implementer", "out-worker")
        assert rc == 2 and "'out-worker' has no executor" in err
    assert "out-" not in out + json.dumps(payload)

    assert _add(repo, "--yes")[0] == 0
    assert (repo / link).is_symlink()
    assert opened and not [p for p in opened if p.is_relative_to(outside)]
    assert _snapshot(outside) == before


def test_an_instruction_file_that_links_to_itself_stops_setup(repo):
    (repo / "CLAUDE.md").symlink_to("CLAUDE.md")
    rc, _, err = _add(repo, "--yes")
    assert rc == 2 and "CLAUDE.md" in err
    assert os.readlink(repo / "CLAUDE.md") == "CLAUDE.md"
    assert pr.find_project("app") is None


def test_a_choice_that_is_not_saved_changes_no_model(repo, home, tmp_path):
    _write(home, {"config.json": {"roles": {"implementer": CODEX}}})
    _write(tmp_path, {"shared.json": {}})
    (repo / ".dontpanic").mkdir()
    (repo / ".dontpanic/dontpanic.json").symlink_to(tmp_path / "shared.json")
    rc, out, _ = _add(repo, "--yes", "--set", "implementer=claude")
    assert rc == 0
    assert "Settings that belong in it are shown here and not saved" in out
    assert " runs on " not in out
    assert _dispatched(repo, "implementer") == "codex with model m-1"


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
    _write(outside, {"AGENTS.md": f"shared rules\n{END}\n", "dontpanic.json": "{}"})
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


def test_an_environment_found_by_a_truncated_scan_is_not_written(repo, monkeypatch):
    _write(
        repo,
        {
            ".firebaserc": {"projects": {"prod": "app-p1"}},
            "z/functions/.firebaserc": {"projects": {"production": "app-p2"}},
        },
    )
    with monkeypatch.context() as patch:
        patch.setattr("dontpanic_orchestrate.architecture_baseline.SCAN_ENTRY_CAP", 1)
        rc, out, _ = _add(repo, "--yes")
        assert rc == 0
        assert "It stays off; add it with env.prod=app-p1." in out
        assert not (repo / "environments.json").exists()
    # The whole scan sees the conflict, and it is still a question.
    rc, out, _ = _add(repo, "--yes")
    assert rc == 0
    question = out.partition("Needs your answer")[2]
    assert "prod has more than one project: app-p1" in question and "app-p2" in question
    assert not (repo / "environments.json").exists()
    assert _add(repo, "--yes", "--set", "env.prod=app-p2")[0] == 0
    assert el.load_environments(repo).prod.firebase_project == "app-p2"


# ── managed blocks and the text around them ─────────────────────────────────

MINE = "# Mine\nNever deploy on a Friday.\n"
END = "<!-- DONTPANIC:END -->"
DAMAGE = {
    "END is gone": lambda text, block: text.replace(END, "") + MINE,
    "END is gone and quoted later": (
        lambda text, block: text.replace(END, "") + MINE + f"A block ends with `{END}`.\n"
    ),
    "END is on the last line of text": (
        lambda text, block: text.replace(END, "") + MINE.rstrip() + END + "\n"
    ),
    "END is gone and a block was added": lambda text, block: text.replace(END, "") + MINE + block,
    "BEGIN is gone": lambda text, block: re.sub("<!-- DONTPANIC:BEGIN.*\n", MINE, text),
    "BEGIN has no hash": lambda text, block: re.sub(" hash=[0-9a-f]+", "", text) + MINE,
    "there are two blocks": lambda text, block: text + MINE + block,
}


@pytest.mark.parametrize("damage", DAMAGE)
@pytest.mark.parametrize("name", ["AGENTS.md", "CLAUDE.md"])
def test_unclear_block_markers_stop_setup_before_anything_is_written(repo, home, name, damage):
    assert _add(repo, "--yes")[0] == 0
    path = repo / name
    text = path.read_text()
    block = text[text.index("<!-- DONTPANIC:BEGIN") :]
    path.write_text(DAMAGE[damage](text, block))
    before = _snapshot(repo, home)
    for flags in (["--yes"], ["--force", "--yes"], ["--dry-run"], ["--json"]):
        rc, _, err = _add(repo, *flags)
        assert rc == 2
        assert re.search(rf"\] {name} line \d+ .*nothing was written", err), err
        assert _snapshot(repo, home) == before

    # Doctor and guidance do not offer the command that is refused, also when a
    # missing AGENTS.md would be a reason to run it.
    for _ in range(2):
        check = dontpanic_doctor._check_managed_block("app", repo)
        assert check.warn and re.search(rf"/{name} line \d+ ", check.message)
        assert check.remediation.startswith("remove the DontPanic markers")
        assert operations_guidance._detect_onboarding_drift(repo) == (False, False)
        if name == "CLAUDE.md":
            (repo / "AGENTS.md").unlink(missing_ok=True)

    path.write_text(MINE)  # repaired by hand, as the message says
    assert _add(repo, "--yes")[0] == 0
    assert path.read_text() == f"{MINE}\n{block}"


@pytest.mark.parametrize("name", ["AGENTS.md", "CLAUDE.md"])
def test_doctor_reports_an_instruction_file_it_cannot_read(repo, name):
    assert _add(repo, "--yes")[0] == 0
    (repo / name).chmod(0)
    try:
        check = dontpanic_doctor._check_managed_block("app", repo)
        drift = operations_guidance._detect_onboarding_drift(repo)
        rc, _, err = _add(repo, "--yes")
    finally:
        (repo / name).chmod(0o644)
    assert not check.ok and f"{name} is unreadable" in check.message
    assert check.remediation == f"check file permissions on {repo / name}"
    assert drift == (False, False)
    assert rc == 2 and "cannot read a file that setup would change" in err


def test_blocks_with_different_names_share_a_file(repo, home):
    old = ro.render_block(ro.BLOCK_AGENTS, "old brief")
    other = ro.render_block(ro.BLOCK_CLAUDE, "pointer")
    (repo / "AGENTS.md").write_text(f"# A\n{other}\n# B\n{old}\n# C\n")
    assert _add(repo, "--yes")[0] == 0
    text = (repo / "AGENTS.md").read_text()
    assert text.startswith(f"# A\n{other}\n# B\n<!-- DONTPANIC:BEGIN name={ro.BLOCK_AGENTS} ")
    assert text.endswith(f"{END}\n# C\n") and "old brief" not in text
    before = _snapshot(repo, home)
    assert _add(repo, "--yes")[0] == 0
    assert _snapshot(repo, home) == before


# ── writes that stop half way ───────────────────────────────────────────────

ROOM = 9000
PINNED = {
    "protected_paths": [f"area-{i}/" for i in range(500)] + ["PAD/"],
    "roles": {"implementer": {"name": "codex", "model": "m-1"}},
}
ENVIRONMENTS = {
    "repo": "PAD",
    "dev": {"firebase_project": "app-d1", "hosting_target": [f"site-{i}" for i in range(500)]},
}
RULES = "# Mine\r\n{}\nPAD\nLast rule.\n"


@pytest.mark.parametrize(
    ("name", "size", "text", "choice"),
    [
        (".dontpanic/dontpanic.json", 8022, json.dumps(PINNED), "human_gates=pre_merge"),
        (".jarvis/jarvis.json", 8022, json.dumps(PINNED), "human_gates=pre_merge"),
        ("environments.json", 7709, json.dumps(ENVIRONMENTS), "env.prod=app-p1"),
        ("AGENTS.md", 8655, RULES.format("No block yet."), "plans_dir=plans"),
        ("CLAUDE.md", 8897, RULES.format("No block yet."), "plans_dir=plans"),
        (
            "AGENTS.md",
            8655,
            RULES.format(ro.render_block(ro.BLOCK_AGENTS, "old")),
            "plans_dir=plans",
        ),
        (
            "CLAUDE.md",
            8897,
            RULES.format(ro.render_block(ro.BLOCK_CLAUDE, "old")),
            "plans_dir=plans",
        ),
    ],
    ids="config legacy-config environments agents claude agents-block claude-block".split(),
)
def test_an_update_that_fails_half_way_keeps_the_file(repo, name, size, text, choice):
    path = repo / name
    text = text.replace("PAD", "x" * (size - len(text) + 3))
    _write(repo, {name: text})
    assert path.stat().st_size == size < ROOM
    before = _snapshot(path)
    result = _add_with_little_room(repo, ROOM, "--onboard", "--yes", "--set", choice)
    assert result.returncode == 2
    assert path.is_file()
    assert path.read_bytes() == text.encode()
    assert _snapshot(path) == before
    assert f"stopped at {path}: File too large" in result.stderr
    assert "Setup did not replace the failed file" in result.stderr
    assert "review the preview again with the same choices" in result.stderr
    assert not list(repo.rglob("*.tmp"))
    assert pr.find_project("app") is None

    assert _add(repo, "--yes", "--set", choice)[0] == 0
    now = path.read_bytes()
    assert len(now) > ROOM
    if path.suffix == ".json":
        saved = json.loads(now)
        assert json.loads(text).items() <= saved.items()
        if name == "environments.json":
            assert saved["prod"]["firebase_project"] == "app-p1"
        else:
            assert saved["human_gates"] == ["pre_merge"]
    else:
        assert now.count(b"<!-- DONTPANIC:BEGIN") == 1 and b"\nold\n" not in now
        assert now.startswith(b"# Mine\r\n") and text[text.index("\nxx") :].encode() in now


@pytest.mark.parametrize(
    "name", [".dontpanic/dontpanic.json", "environments.json", "AGENTS.md", "CLAUDE.md"]
)
def test_a_new_file_that_fails_half_way_is_not_left_behind(repo, name):
    flags = ["--yes", "--set", "env.prod=app-p1"]
    assert _add(repo, *flags)[0] == 0
    (repo / name).unlink()
    result = _add_with_little_room(repo, 40, "--onboard", *flags)
    assert not (repo / name).exists()
    assert result.returncode == 2 and f"stopped at {repo / name}: File" in result.stderr
    assert not list(repo.rglob("*.tmp"))
    assert _add(repo, *flags)[0] == 0
    assert (repo / name).is_file() and "current" in _block_state(repo)


@pytest.mark.parametrize("name", ["AGENTS.md", ".git/hooks/pre-commit"])
@pytest.mark.parametrize(
    "stop", [OSError(28, "No space left on device"), KeyboardInterrupt()], ids=["disk", "ctrl-c"]
)
def test_a_write_stopped_at_its_last_step_changes_nothing(repo, name, stop):
    _write(repo, {".git/hooks/pre-commit": "#!/bin/sh\necho mine\n"})
    before = _snapshot(repo / name)
    with _storing_fails(repo / name, stop):
        try:
            rc, out, err = _add(repo, "--yes")
        except KeyboardInterrupt:
            assert isinstance(stop, KeyboardInterrupt)
        else:
            assert rc == (2 if name == "AGENTS.md" else 0)
            assert f"{name}: No space" in err or "hook NOT installed: [Errno 28]" in out
    assert _snapshot(repo / name) == before
    assert not list(repo.rglob("*.tmp")) + list(repo.rglob("*.pre-dontpanic"))
    assert _add(repo, "--yes", "--set", "architecture_hook=install")[0] == 0
    assert _snapshot(repo / name) != before


def test_a_short_write_without_an_exception_keeps_the_original(repo, monkeypatch):
    path = repo / "AGENTS.md"
    before = _snapshot(path)
    fdopen = os.fdopen

    def short_write(fd, *args, **kwargs):
        stream = fdopen(fd, *args, **kwargs)
        if list(repo.glob(".AGENTS.md.*.tmp")):
            write = stream.write
            stream.write = lambda data: write(data[:10])
        return stream

    monkeypatch.setattr(os, "fdopen", short_write)
    rc, _, err = _add(repo, "--yes")
    assert rc == 2 and f"stopped at {path}: Incomplete write" in err
    assert _snapshot(path) == before
    assert not list(repo.rglob("*.tmp"))


def test_replaced_files_keep_their_link_and_mode_and_new_ones_follow_the_umask(repo):
    _write(repo, {"docs/RULES.md": "mine\n", "environments.json": ENVIRONMENTS})
    (repo / "AGENTS.md").unlink()
    (repo / "AGENTS.md").symlink_to("docs/RULES.md")
    (repo / "docs/RULES.md").chmod(0o664)
    (repo / "environments.json").chmod(0o600)
    umask = os.umask(0o027)
    try:
        assert _add(repo, "--yes", "--set", "env.prod=app-p1")[0] == 0
    finally:
        os.umask(umask)
    assert (repo / "AGENTS.md").is_symlink()
    assert (repo / "docs/RULES.md").read_text().startswith("mine\n\n<!-- DONTPANIC:BEGIN")
    modes = {
        "docs/RULES.md": 0o664,
        "environments.json": 0o600,
        "CLAUDE.md": 0o640,
        ".dontpanic/dontpanic.json": 0o640,
        ".git/hooks/pre-commit": 0o751,
    }
    assert {name: (repo / name).stat().st_mode & 0o777 for name in modes} == modes


def test_a_read_only_file_is_refused_by_name_and_can_be_run_again(repo):
    _write(repo, {"CLAUDE.md": "mine\n"})
    (repo / "CLAUDE.md").chmod(0o444)
    before = _snapshot(repo / "CLAUDE.md")
    rc, _, err = _add(repo, "--yes")
    assert rc == 2 and f"stopped at {repo / 'CLAUDE.md'}: Permission denied" in err
    assert _snapshot(repo / "CLAUDE.md") == before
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


@pytest.mark.parametrize("hook", ["none", "yours", "your link", "ours"])
def test_a_hook_that_fails_half_way_leaves_the_current_one_running(repo, hook):
    assert _add(repo, "--yes", "--no-hooks")[0] == 0
    hooks, script = repo / ".git/hooks", "#!/bin/sh\necho mine\n"
    hooks.mkdir(exist_ok=True)
    if hook == "yours":
        _write(hooks, {"pre-commit": script})
    elif hook == "your link":
        _write(repo, {"tools/check.sh": script})
        (hooks / "pre-commit").symlink_to("../../tools/check.sh")
    elif hook == "ours":
        architecture_hook.install(repo, auto_regen=False)
    before = _snapshot(*hooks.iterdir(), *repo.glob("tools/*"))
    # Only `projects add` without --onboard writes over a hook that is already ours.
    flags = ["--onboard", "--yes", "--set", "architecture_hook=install"]
    flags = ["--force", "--yes"] if hook == "ours" else flags
    result = _add_with_little_room(repo, 1000, *flags)
    assert "hook NOT installed: [Errno 27] File too large" in result.stdout
    assert hook == "ours" or f"add the hook with {' '.join(flags[2:])}\n" in result.stdout
    assert _snapshot(*hooks.iterdir(), *repo.glob("tools/*")) == before

    assert _run(["projects", "add", "app", str(repo), *flags], io.StringIO())[0] == 0
    assert architecture_hook.status(repo)["auto_regen"] is True
    if hook.startswith("your"):
        assert (hooks / "pre-commit.pre-dontpanic").read_text() == script
        assert (hooks / "pre-commit.pre-dontpanic").is_symlink() == (hook == "your link")


def test_a_failed_hook_replacement_keeps_the_original_in_place(repo, monkeypatch):
    hook = repo / ".git/hooks/pre-commit"
    _write(repo, {".git/hooks/pre-commit": "#!/bin/sh\necho mine\n"})
    hook.chmod(0o755)
    before = _snapshot(hook)
    replace = os.replace

    def refuse_hook(src, dst):
        if dst == hook:
            assert _snapshot(hook) == before
            raise OSError(28, "No space left on device")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", refuse_hook)
    rc, out, _ = _add(repo, "--yes")
    assert rc == 0 and "hook NOT installed: [Errno 28]" in out
    assert _snapshot(hook) == before
    assert not list(hook.parent.glob("*.tmp")) + list(hook.parent.glob("*.pre-dontpanic"))


@pytest.mark.parametrize("moved", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM], ids=["ctrl-c", "sigterm"])
def test_an_interrupt_while_the_hook_is_replaced_keeps_your_own(repo, monkeypatch, signum, moved):
    hook = repo / ".git/hooks/pre-commit"
    backup = hook.with_name("pre-commit.pre-dontpanic")
    _write(repo, {".git/hooks/pre-commit": "#!/bin/sh\necho mine\n"})
    hook.chmod(0o755)
    before = _snapshot(hook)
    replace = os.replace

    def interrupted(src, dst):
        if dst != hook or moved:
            replace(src, dst)
        if dst == hook:
            assert callable(signal.getsignal(signum))
            signal.raise_signal(signum)

    previous = signal.signal(signal.SIGINT, signal.default_int_handler)  # ignored in some jobs
    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", interrupted)
            rc = _add(repo, "--yes")[0]
    except KeyboardInterrupt:
        rc = "ctrl-c"
    finally:
        signal.signal(signal.SIGINT, previous)
    assert rc == ("ctrl-c" if signum == signal.SIGINT else 143)
    original = backup if moved else hook
    assert _snapshot(original) == {str(original): before[str(hook)]}
    assert backup.exists() == architecture_hook.is_dontpanic_hook(hook) == moved
    assert not list(hook.parent.glob("*.tmp"))

    assert _add(repo, "--yes", "--set", "architecture_hook=install")[0] == 0
    assert list(_snapshot(backup).values()) == list(before.values())
    architecture_hook.uninstall(repo)
    assert _snapshot(hook) == before


def test_an_own_hook_that_is_set_aside_and_does_not_run_is_pointed_out(repo):
    hooks = repo / ".git/hooks"
    _write(hooks, {"pre-commit": "#!/bin/sh\necho mine\n"})
    assert _add(repo, "--yes")[0] == 0
    (hooks / "pre-commit").unlink()  # the wrapper was removed without restoring the backup
    before = _snapshot(repo)
    rc, out, _ = _add(repo, "--yes")
    assert rc == 0 and _snapshot(repo) == before
    assert "architecture_hook=install adds it and runs your own hook again, now set aside as" in out
    assert _add(repo, "--yes", "--set", "architecture_hook=install")[0] == 0
    assert architecture_hook.status(repo)["backup_present"] is True
    (hooks / "pre-commit.pre-dontpanic").unlink()
    (hooks / "pre-commit").unlink()
    assert "own hook" not in _add(repo, "--dry-run")[1]


def test_a_hook_that_cannot_be_chained_is_not_planned(repo):
    hooks = repo / ".git/hooks"
    _write(hooks, {"pre-commit": "#!/bin/sh\n", "pre-commit.pre-dontpanic": "#!/bin/sh\n"})
    before = _snapshot(hooks)
    assert _settings(_preview(repo))["architecture_hook"] == ("skip", "suggested")
    assert _add(repo, "--yes")[0] == 0
    assert _snapshot(hooks) == before

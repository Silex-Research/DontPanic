"""Every CLI subcommand works, or refuses clearly, from an installed wheel (#92).

The wheel is built and installed by the fixtures in ``test_wheel_standalone``.
Commands run in a throwaway project outside this repository, once as a git
repository and once as a plain directory, with no repository path on
``PYTHONPATH`` and every proxy pointed at a closed port.
"""

from __future__ import annotations

import ast
import itertools
import json
import re
import shlex
import subprocess
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import pytest

from dontpanic_orchestrate.tests.test_wheel_standalone import (  # noqa: F401  # fixtures
    REPO_ROOT,
    SCRIPTS_DIR,
    _hermetic_runtime_env,
    _write_standalone_plan,
    installed_wheel_venv,
    pytestmark,
    wheel_path,
)

PLAN = "2026-11-03-003-feat-standalone-cli"

# (command line, exit code, text that must appear). Every non-zero exit names
# the text of its intended refusal.
SCENARIOS: list[tuple[str, int, str]] = [
    ("setup --implementer claude", 0, ""),
    ("config show", 0, ""),
    ("config set roles.implementer claude", 0, "wrote roles.implementer"),
    ("project config init", 0, "wrote"),
    ("project config set roles.auditor codex", 3, "per-project config does not exist"),
    ("projects add fixture .", 0, ""),
    ("projects list", 0, "no projects registered"),
    ("projects show fixture", 2, "fixture"),
    ("projects remove fixture", 2, "fixture"),
    ("manifest init", 0, "wrote"),
    ("manifest show", 2, "manifest not found"),
    ("agent brief", 0, "operating brief"),
    ("agent status", 0, ""),
    ("agent setup codex", 0, ""),
    ("agent commands", 0, ""),
    ("agent guide", 0, ""),
    ("agent register-worker codex", 0, "wrote roles.implementer"),
    ("roles show", 0, ""),
    ("roles set auditor codex", 0, "wrote roles.auditor"),
    ("workers list", 0, ""),
    ("workers add honey --harness claude", 0, "wrote worker_profiles.honey"),
    ("workers set honey model sonnet", 2, "honey"),
    ("workers show honey", 2, "honey"),
    ("workers buzz-bindings", 0, ""),
    ("models list --harness codex", 0, ""),
    ("models aliases", 0, ""),
    ("operator-roles set reviewer codex", 0, ""),
    ("operator-roles list", 0, ""),
    (f"skills recommend {PLAN}", 2, "pass --skills-dir"),
    ("skills rubric --list-missing", 2, "pass --skills-dir"),
    ("orchestrate", 0, ""),
    (f"orchestrate {PLAN}", 0, ""),
    ("doctor --skip-auth", 2, "requires a source checkout"),
    # Exit 1 here is the worst probe being a WARN, not a failure to run.
    ("doctor --channel cursor", 1, "outcome: ok"),
    ("init --help", 0, "Interactive installer"),
    ("smoke", 0, "volley=signed_off"),
    ("smoke --trials 1", 0, "reached=1"),
    ("architecture regen", 0, "wrote"),
    ("architecture status", 0, ""),
    ("architecture diff", 0, ""),
    ("showcase regen", 2, "requires a source checkout"),
    ("capabilities status", 0, ""),
    ("capabilities setup cursor --print-steps", 0, ""),
    ("reconcile baseline", 0, "not written"),
    ("reconcile check", 1, "dontpanic reconcile baseline --yes"),
    ("dashboard build", 0, ""),
    ("dashboard open", 0, ""),
    ("dashboard serve --once --port 0", 0, ""),
    ("repair plan", 0, ""),
    ("repair apply --safe-derived-state", 0, ""),
    ("next", 0, ""),
    (f"state snapshot --plan {PLAN}", 0, ""),
    ("state export-dashboard --out exported", 0, "wrote"),
    (f"plan lock {PLAN}", 3, "REFUSED"),
    (f"plan audit {PLAN}", 0, "DECISION"),
    (f"plan close {PLAN}", 0, "status flipped"),
    (f"close {PLAN} F001 --reason fixture", 2, "--operator-resolved flag is required"),
    (f"dispatch-from-plan {PLAN}", 0, ""),
    (f"approve {PLAN} pre_impl", 2, "not currently pending"),
    (f"resume {PLAN}", 2, "usage: dontpanic resume"),
    ("ps", 0, "No active supervisors"),
    (f"buzz-gate {PLAN}", 2, "--payload --poll is required"),
    ("quota-caps init", 0, "wrote"),
    ("quota-caps show", 2, "caps file not found"),
    ("calibrate-claude --dashboard-pct 10", 2, "-m dontpanic_orchestrate.quota_check` first"),
    ("mcp serve", 0, ""),
    # Named in the --help preamble rather than the command table.
    (f"what-now {PLAN}", 0, "what-now:"),
]


def _listed_subcommands(help_text: str) -> set[tuple[str, ...]]:
    """Expand the ``--help`` command table: ``a b|c`` → ``(a, b)``, ``(a, c)``."""
    table = help_text.split("command surface:", 1)[1].split("\nCompatibility:", 1)[0]
    listed: set[tuple[str, ...]] = set()
    for row in re.findall(r"^  (\S.*)$", table, flags=re.MULTILINE):
        words = itertools.takewhile(re.compile(r"[a-z][a-z|-]*").fullmatch, _usage(row).split())
        listed.update(itertools.product(*(word.split("|") for word in words)))
    return listed


def _usage(row: str) -> str:
    """The command column. One table row separates it by a single space."""
    return re.split(r"\s{2,}| (?=[A-Z])", row, maxsplit=1)[0]


@dataclass(frozen=True)
class Sandbox:
    """A hermetic home plus a project holding one valid plan."""

    bin_dir: Path
    env: dict[str, str]
    home: Path
    project: Path

    def run(self, *command: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.bin_dir / command[0]), *command[1:]],
            cwd=self.project,
            env={**self.env, **extra_env},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )


@pytest.fixture(params=["git", "no-git"])
def sandbox(
    request: pytest.FixtureRequest,
    installed_wheel_venv: tuple[Path, Path],  # noqa: F811
    tmp_path: Path,
) -> Sandbox:
    _venv_dir, bin_dir = installed_wheel_venv
    env, home, *_ = _hermetic_runtime_env(tmp_path, bin_dir)
    project = tmp_path / "project"
    assert not project.resolve().is_relative_to(REPO_ROOT.resolve())
    _write_standalone_plan(project, PLAN)
    env["GIT_CEILING_DIRECTORIES"] = str(tmp_path)  # no repository above the project counts
    if request.param == "git":
        subprocess.run(["git", "init", "-q", str(project)], env=env, check=True)
    return Sandbox(bin_dir, env, home, project)


def test_every_listed_subcommand_has_a_scenario(sandbox: Sandbox) -> None:
    listed = _listed_subcommands(sandbox.run("dontpanic", "--help").stdout)
    assert {("doctor",), ("quota-caps",), ("mcp", "serve"), ("next",)} <= listed
    covered = [tuple(command.split()) for command, _code, _text in SCENARIOS]
    missing = {path for path in listed if not any(c[: len(path)] == path for c in covered)}
    assert not missing, f"add a scenario for {sorted(missing)}"


@pytest.mark.parametrize(
    ("command", "exit_code", "expected_text"), SCENARIOS, ids=[s[0] for s in SCENARIOS]
)
def test_subcommand_runs_or_refuses_clearly(
    sandbox: Sandbox, command: str, exit_code: int, expected_text: str
) -> None:
    result = sandbox.run("dontpanic", *command.split())
    output = result.stdout + result.stderr
    for crash in ("ModuleNotFoundError", "No module named", "Traceback"):
        assert crash not in output, output[-3000:]
    assert result.returncode == exit_code, output[-3000:]
    assert expected_text in output, output[-3000:]


def test_quota_calibration_round_trip(sandbox: Sandbox) -> None:
    """The command ``calibrate-claude`` prints works, and feeds calibration."""
    session = sandbox.home / ".claude" / "projects" / "fixture" / "session.jsonl"
    session.parent.mkdir(parents=True)
    session.write_text(
        json.dumps(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "message": {"model": "fixture", "usage": {"input_tokens": 1000}},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    calibrate = ("dontpanic", "calibrate-claude", "--dashboard-pct", "10")
    refused = sandbox.run(*calibrate)
    hint = re.search(r"run `(.+?)` first", refused.stderr)
    assert hint, refused.stderr
    interpreter, dash_m, module = shlex.split(hint[1])  # tolerates a quoted path with spaces
    assert dash_m == "-m"
    assert Path(interpreter).parent == sandbox.bin_dir

    tracked = sandbox.run("python", "-m", module)
    assert tracked.returncode == 0, tracked.stderr
    calibrated = sandbox.run(*calibrate)
    assert calibrated.returncode == 0, calibrated.stderr
    assert "observed_native=1000" in calibrated.stdout


def test_sandbox_ignores_the_operators_showcase_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise ``showcase regen`` in the sandbox writes into the operator's directory."""
    monkeypatch.setenv("DONTPANIC_SHOWCASE_HOME", str(tmp_path / "operator-showcase"))
    env, *_ = _hermetic_runtime_env(tmp_path, tmp_path / "bin")
    inherited = env.get("DONTPANIC_SHOWCASE_HOME")
    assert inherited is None  # an assert on ``env`` itself would print the caller's variables


def test_showcase_runs_with_explicit_config_and_home(sandbox: Sandbox, tmp_path: Path) -> None:
    """The refusal's advice works, including the packaged doctor's checks."""
    target = {
        "repo_key": "fixture",
        "label": "Fixture",
        "repo_root": str(sandbox.project),
        "supported_artifacts": ["architecture", "validate_plans_strict"],
        "has_dontpanic_plans": True,
    }
    config = tmp_path / "showcase.json"
    config.write_text(json.dumps([target]), encoding="utf-8")
    output_home = tmp_path / "showcase-home"
    command = ("dontpanic", "showcase", "regen", "--config", str(config))

    refused = sandbox.run(*command)
    assert refused.returncode == 2
    assert "set DONTPANIC_SHOWCASE_HOME" in refused.stderr

    result = sandbox.run(*command, DONTPANIC_SHOWCASE_HOME=str(output_home))
    assert result.returncode == 0, result.stdout + result.stderr
    plans = json.loads((output_home / "docs/showcase/fixture-validate-plans.json").read_text())
    assert [entry["plan_id"] for entry in plans["per_plan"]] == [PLAN]


@pytest.mark.parametrize(
    ("command", "exit_code", "expected_text"),
    [
        ("dontpanic-quota-check", 0, "quota_state.json"),
        ("dontpanic-doctor --help", 0, "--skip-auth"),
        ("dontpanic-doctor --skip-auth", 2, "requires a source checkout"),
        ("jarvis-doctor --skip-auth", 2, "requires a source checkout"),
    ],
)
def test_helper_commands_are_installed(
    sandbox: Sandbox, command: str, exit_code: int, expected_text: str
) -> None:
    result = sandbox.run(*command.split())
    output = result.stdout + result.stderr
    assert "Traceback" not in output, output[-3000:]
    assert result.returncode == exit_code, output[-3000:]
    assert expected_text in output, output[-3000:]


def test_wheel_adds_only_its_own_packages_to_site_packages(
    wheel_path: Path,  # noqa: F811
) -> None:
    """A generic top-level name such as ``quota_check`` can collide with another package."""
    with zipfile.ZipFile(wheel_path) as wheel:
        top_level = {name.split("/")[0] for name in wheel.namelist()}
    packages = {name for name in top_level if not name.endswith(".dist-info")}
    assert packages == {"dontpanic_orchestrate", "jarvis_orchestrate"}


def test_wheel_imports_no_script_and_does_no_path_lookups(
    wheel_path: Path,  # noqa: F811
) -> None:
    script_modules = {path.stem for path in SCRIPTS_DIR.glob("*.py")}
    imported: set[str] = set()
    path_lookups: list[str] = []
    with zipfile.ZipFile(wheel_path) as wheel:
        for name in (name for name in wheel.namelist() if name.endswith(".py")):
            for node in ast.walk(ast.parse(wheel.read(name))):
                if isinstance(node, ast.Import):
                    imported.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    imported.add(node.module.split(".")[0])
                elif (
                    isinstance(node, ast.Attribute)
                    and node.attr == "path"
                    and isinstance(node.value, ast.Name)
                    and node.value.id in {"sys", "_sys"}
                ):
                    path_lookups.append(f"{name}:{node.lineno}")
    unshipped = imported & script_modules
    assert not unshipped, f"imports scripts that are not in the wheel: {sorted(unshipped)}"
    assert not path_lookups, f"sys.path use in the wheel: {path_lookups}"


def test_showcase_runs_with_explicit_config_and_showcase_dir(
    sandbox: Sandbox, tmp_path: Path
) -> None:
    """Outside a checkout, --config plus --showcase-dir needs no DONTPANIC_SHOWCASE_HOME."""
    target = {
        "repo_key": "fixture",
        "label": "Fixture",
        "repo_root": str(sandbox.project),
        "supported_artifacts": ["architecture", "validate_plans_strict"],
        "has_dontpanic_plans": True,
    }
    config = tmp_path / "showcase.json"
    config.write_text(json.dumps([target]), encoding="utf-8")
    out_dir = tmp_path / "out"

    result = sandbox.run(
        "dontpanic", "showcase", "regen", "--config", str(config), "--showcase-dir", str(out_dir)
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    assert (out_dir / "fixture-validate-plans.json").is_file()
    assert (out_dir / "fixture-architecture.json").is_file()


def test_agent_doctor_runs_from_installed_wheel(sandbox: Sandbox) -> None:
    """`dontpanic-doctor --agent` reads only the config home, so a wheel can run it."""
    home_override = sandbox.env.get("DONTPANIC_HOME")
    manifest = (Path(home_override) if home_override else sandbox.home / ".dontpanic") / "agent-manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("{not json", encoding="utf-8")

    result = sandbox.run("dontpanic-doctor", "--agent")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "requires a source checkout" not in result.stderr
    assert "fix or remove" in result.stdout

    plain = sandbox.run("dontpanic-doctor", "--agent", "--project", "fixture")
    assert plain.returncode == 2
    assert "requires a source checkout" in plain.stderr


def test_what_now_wheel_recovery_shows_packaged_doctor_and_remediation(
    sandbox: Sandbox,
) -> None:
    """With an invalid manifest, wheel what-now must render, name a doctor
    command that runs here, and show the fix-or-remove remediation."""
    home_override = sandbox.env.get("DONTPANIC_HOME")
    manifest = (Path(home_override) if home_override else sandbox.home / ".dontpanic") / "agent-manifest.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("{not json", encoding="utf-8")

    text = sandbox.run("dontpanic", "what-now", PLAN)
    assert text.returncode == 0, text.stdout + text.stderr
    assert "Traceback" not in text.stderr
    assert "$ dontpanic-doctor --agent" in text.stdout
    assert "fix or remove" in text.stdout
    assert "dontpanic manifest init" in text.stdout
    assert "dontpanic agent init" not in text.stdout

    as_json = sandbox.run("dontpanic", "what-now", PLAN, "--format", "json")
    assert as_json.returncode == 0, as_json.stdout + as_json.stderr
    assert "dontpanic-doctor --agent" in as_json.stdout

    doctor = sandbox.run("dontpanic-doctor", "--agent")
    assert doctor.returncode == 2
    assert "requires a source checkout" not in doctor.stderr

"""No process that DontPanic starts gets the status webhook URL (#183).

The URL can hold the receiver's token. The programs started here are stand-ins on
``PATH`` that record only a control and a marker flag. Deliveries go to a receiver on 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import runpy
import shlex
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

import dontpanic_orchestrate
from dontpanic_orchestrate import (
    evidence_cli,
    notify,
    notify_buzz,
    notify_webhook,
    pty_bridge,
    subprocess_runner,
)
from dontpanic_orchestrate.tests._status_receiver import (
    SAFE_RECORD,
    UNRELATED,
    assert_clean,
    configure,
    receiver,
    write_probe,
)
from dontpanic_orchestrate.tests._timing import SUBPROCESS_SECONDS, WAIT_SECONDS
from dontpanic_orchestrate.tests.test_dispatch_from_plan import _seed_caps_ok, _seed_state_ok
from dontpanic_orchestrate.tests.test_notify_buzz_sink import VALID_CONFIG
from dontpanic_orchestrate.tests.test_notify_webhook_sink import _pause
from dontpanic_orchestrate.tests.test_status_webhook_journey import Project

SCRIPTS = Path(dontpanic_orchestrate.__file__).parents[1]
HELPERS = ("terminal-notifier", "buzz")


class Programs:
    """The stand-ins. ``git`` still does its work after it wrote its record."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bin, self.records = root / "bin", root / "records"
        self.bin.mkdir()
        self.records.mkdir()
        self.probe = write_probe(root, monkeypatch)
        self.command = shlex.join([sys.executable, str(self.probe)])
        self.install("git", f'exec "{shutil.which("git")}" "$@"')
        self.install("program")
        for name in (*HELPERS, "gcloud", "firebase"):
            (self.bin / name).symlink_to("program")
        self.program = str(self.bin / "program")

    def install(self, name: str, then: str = "") -> None:
        path = self.bin / name
        records = shlex.quote(str(self.records))
        path.write_text(f'#!/bin/sh -e\n{self.command} > {records}/"${{0##*/}}".$$\n{then}\n')
        path.chmod(0o755)

    def started(self) -> list[str]:
        return sorted(path.stem for path in self.records.iterdir())

    def assert_none_got_the_url(self) -> None:
        for path in self.records.iterdir():
            record = path.read_text()
            assert_clean(record)
            assert json.loads(record) == SAFE_RECORD, path.stem


@pytest.fixture
def programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Programs:
    stand_ins = Programs(tmp_path, monkeypatch)
    monkeypatch.setenv("PATH", f"{stand_ins.bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv(notify_webhook.DISABLE_ENV, raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("DONTPANIC_DISCORD_DISABLE", "1")
    for name in ("JARVIS_NOTIFY_DISABLE", "DONTPANIC_NOTIFY_LEVEL", "JARVIS_NOTIFY_LEVEL"):
        monkeypatch.delenv(name, raising=False)
    home = Path(os.environ["DONTPANIC_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "buzz.json").write_text(json.dumps(VALID_CONFIG))
    monkeypatch.setenv("BUZZ_PRIVATE_KEY", "synthetic")
    return stand_ins


def _dashboard_terminal(program: str) -> None:
    browser, server = socket.socketpair()
    with browser, server:
        pty_bridge.pump_pty(server, shell=program)


@pytest.mark.parametrize("disabled", ["0", "1"])
@pytest.mark.parametrize(
    ("start", "started"),
    [
        pytest.param(
            lambda program, cwd: notify.notify("title", "message"),
            ["terminal-notifier"],
            id="terminal-notifier",
        ),
        pytest.param(lambda program, cwd: notify_buzz.notify(_pause()), ["buzz"], id="buzz"),
        pytest.param(
            lambda program, cwd: subprocess_runner.run_subprocess([program], cwd=cwd),
            ["git", "git", "program"],
            id="agent-between-its-git-probes",
        ),
        pytest.param(
            lambda program, cwd: evidence_cli._get_git_revision(cwd),
            ["git", "git"],
            id="evidence-git-probes",
        ),
        pytest.param(
            lambda program, cwd: _dashboard_terminal(program), ["program"], id="dashboard-terminal"
        ),
        # Nothing uses these two. Code that does so later is covered as well.
        pytest.param(lambda program, cwd: os.system(program), ["program"], id="os.system"),  # noqa: S605
        pytest.param(
            lambda program, cwd: os.waitpid(os.posix_spawn(program, [program], os.environ), 0),
            ["program"],
            id="os.posix_spawn",
        ),
    ],
)
def test_a_child_process_lacks_the_url_and_the_sender_has_it(
    start: Callable[[str, Path], object],
    started: list[str],
    disabled: str,
    programs: Programs,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(notify_webhook, "ATTEMPT_TIMEOUT_SECONDS", WAIT_SECONDS)
    monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", WAIT_SECONDS)
    monkeypatch.setenv(notify_webhook.DISABLE_ENV, disabled)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        start(programs.program, tmp_path)
        assert notify_webhook.notify(_pause()) is (disabled == "0")
    assert len(hook.requests) == (1 if disabled == "0" else 0)
    assert programs.started() == started
    programs.assert_none_got_the_url()


@pytest.mark.parametrize("package", ["dontpanic_orchestrate", "jarvis_orchestrate"])
def test_a_real_process_delivers_and_none_of_its_children_gets_the_url(
    package: str, programs: Programs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested dispatch inherits only the reference and can notify independently."""
    _seed_caps_ok()
    _seed_state_ok()
    project = Project(tmp_path / "work", monkeypatch)
    for path in programs.records.iterdir():  # from preparing the plan
        path.unlink()
    command = ["dispatch-from-plan", str(project.plan), "--feature", "F001", "--confirm"]
    monkeypatch.setenv("PYTHONPATH", str(SCRIPTS))
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        done = subprocess.run(
            [sys.executable, "-m", package, *command],
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_SECONDS,
        )
    assert_clean(done.stdout + done.stderr)
    assert done.returncode == 3
    assert [body["event_type"] for body in hook.bodies] == ["gate_paused"]
    assert programs.started() == sorted(HELPERS)
    programs.assert_none_got_the_url()


def test_probe_positive_control(
    programs: Programs, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Inject only in this interpreter. The probe never needs a URL or marker argument.
    monkeypatch.setenv("TEST_INJECTION", "synthetic-status-marker")
    runpy.run_path(str(programs.probe))
    recorded = capsys.readouterr().out
    assert_clean(recorded)
    assert json.loads(recorded) == SAFE_RECORD | {"marker_present": True}


def test_failed_hygiene_check_does_not_print_its_input() -> None:
    with pytest.raises(AssertionError) as caught:
        assert_clean(UNRELATED)
    assert_clean(str(caught.value))


def test_evidence_command(
    programs: Programs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        code, output, *_ = evidence_cli._run_command(shlex.split(programs.command), tmp_path, 60)
        assert code == 0
        assert_clean(output.decode())
        assert json.loads(output) == SAFE_RECORD
        assert notify_webhook.notify(_pause())
    assert len(hook.requests) == 1


def test_agent_and_verification_environments(
    programs: Programs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Start a fresh interpreter so the first copy really predates package import."""
    script = tmp_path / "embedded.py"
    script.write_text(
        """import os
import shlex
import sys
from pathlib import Path

before = os.environ.copy()
reference = os.environ.pop("DONTPANIC_STATUS_WEBHOOK_FILE")
from dontpanic_orchestrate import notify_webhook, subprocess_runner, verification_runner
from dontpanic_orchestrate.execution_environment import ExecutionEnvironment
from dontpanic_orchestrate.tests.test_notify_webhook_sink import _pause

os.environ["DONTPANIC_STATUS_WEBHOOK_FILE"] = reference
after = os.environ.copy()
argv = [sys.executable, sys.argv[1]]
root = Path.cwd()
with ExecutionEnvironment(plan_id="example") as volley:
    for i, env in enumerate((None, before, after, volley.subprocess_env())):
        agent = subprocess_runner.run_subprocess(argv, cwd=root, env=env)
        assert agent.exit_code == 0
        print(agent.stdout.decode().strip())
        result = verification_runner.run_verification(
            root, verification_runner.VerificationSpec(shlex.join(argv)),
            iteration=i, repo_root=root, role="supervisor", env=env,
        )
        assert result.status == "passed"
        assert result.tail in verification_runner.render_context_block(result)
        assert notify_webhook.notify(_pause())
"""
    )
    monkeypatch.setenv("PYTHONPATH", str(SCRIPTS))
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        done = subprocess.run(
            [sys.executable, script, programs.probe],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_SECONDS,
        )
    assert_clean(done.stdout + done.stderr)
    assert done.returncode == 0
    assert len(hook.requests) == 4
    assert done.stdout.splitlines() == [json.dumps(SAFE_RECORD)] * 4
    for i in range(4):
        text = (tmp_path / "evidence" / f"regression-{i}-supervisor.txt").read_text()
        assert_clean(text)
        assert text == f"$ {programs.command}\n{json.dumps(SAFE_RECORD)}\n"
    assert programs.started() == ["git"] * 8
    programs.assert_none_got_the_url()


@pytest.mark.parametrize("entry", ["doctor", "showcase"])
def test_launches_before_package_import(
    entry: str, programs: Programs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if entry == "doctor":
        # Use the implementation directly in a synthetic checkout with no operator files.
        scripts = tmp_path / "scripts"
        doctor = scripts / "dontpanic_orchestrate" / "dontpanic_doctor.py"
        doctor.parent.mkdir(parents=True)
        (scripts / "dontpanic_doctor.py").touch()
        shutil.copyfile(SCRIPTS / "dontpanic_orchestrate" / doctor.name, doctor)
        argv = [sys.executable, str(doctor), "--json"]
        expected = {"gcloud", "firebase"}
    else:
        programs.install("git", "pwd")
        programs.install("python")
        argv = ["bash", str(SCRIPTS / "showcase.sh")]
        expected = {"git", "python"}
    monkeypatch.setenv("PYTHONPATH", str(SCRIPTS))
    monkeypatch.setenv("HOME", str(tmp_path))
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        done = subprocess.run(
            argv, cwd=tmp_path, capture_output=True, text=True, timeout=SUBPROCESS_SECONDS
        )
        assert_clean(done.stdout + done.stderr)
        assert expected.issubset(programs.started())
        programs.assert_none_got_the_url()
        assert notify_webhook.notify(_pause())
    assert len(hook.requests) == 1

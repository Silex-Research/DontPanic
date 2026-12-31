"""No process that DontPanic starts gets the status webhook URL (#183).

The URL can hold the receiver's token. The programs started here are stand-ins on
``PATH`` that record their environment. Deliveries go to a receiver on 127.0.0.1.
"""

from __future__ import annotations

import json
import os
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
from dontpanic_orchestrate.tests._status_receiver import export_url, receiver
from dontpanic_orchestrate.tests._timing import SUBPROCESS_SECONDS, WAIT_SECONDS
from dontpanic_orchestrate.tests.test_dispatch_from_plan import _seed_caps_ok, _seed_state_ok
from dontpanic_orchestrate.tests.test_notify_buzz_sink import VALID_CONFIG
from dontpanic_orchestrate.tests.test_notify_webhook_sink import _pause
from dontpanic_orchestrate.tests.test_status_webhook_journey import Project

HELPERS = ("terminal-notifier", "buzz")


class Programs:
    """The stand-ins. ``git`` still does its work after it wrote its record."""

    def __init__(self, root: Path) -> None:
        self.bin, self.records = root / "bin", root / "records"
        self.bin.mkdir()
        self.records.mkdir()
        for name in (*HELPERS, "git", "program"):
            then = f'exec "{shutil.which("git")}" "$@"' if name == "git" else ""
            path = self.bin / name
            path.write_text(f'#!/bin/sh\n/usr/bin/env > "{self.records}/{name}.$$"\n{then}\n')
            path.chmod(0o755)
        self.program = str(self.bin / "program")

    def started(self) -> list[str]:
        return sorted(path.stem for path in self.records.iterdir())

    def assert_none_got_the_url(self) -> None:
        for path in self.records.iterdir():
            environment = path.read_text()
            assert "SOMETHING_ELSE=kept" in environment, path.stem
            # Not the whole text in a failure message: it is a real environment.
            leaked = notify_webhook.URL_ENV in environment or "url-secret" in environment
            assert not leaked, f"{path.stem} got the URL"


@pytest.fixture
def programs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Programs:
    stand_ins = Programs(tmp_path)
    monkeypatch.setenv("PATH", f"{stand_ins.bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("SOMETHING_ELSE", "kept")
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
        export_url(monkeypatch, hook.url)
        start(programs.program, tmp_path)
        assert notify_webhook.notify(_pause()) is (disabled == "0")
    assert len(hook.requests) == (1 if disabled == "0" else 0)
    assert programs.started() == started
    programs.assert_none_got_the_url()


@pytest.mark.parametrize("package", ["dontpanic_orchestrate", "jarvis_orchestrate"])
def test_a_real_process_delivers_and_none_of_its_children_gets_the_url(
    package: str, programs: Programs, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dispatch that pauses on a gate, started with the URL in its environment."""
    _seed_caps_ok()
    _seed_state_ok()
    project = Project(tmp_path / "work", monkeypatch)
    for path in programs.records.iterdir():  # from preparing the plan
        path.unlink()
    command = ["dispatch-from-plan", str(project.plan), "--feature", "F001", "--confirm"]
    scripts = Path(dontpanic_orchestrate.__file__).parents[1]
    with receiver() as hook:
        done = subprocess.run(
            [sys.executable, "-m", package, *command],
            env=os.environ | {notify_webhook.URL_ENV: hook.url, "PYTHONPATH": str(scripts)},
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_SECONDS,
        )
    assert done.returncode == 3, done.stderr
    assert [body["event_type"] for body in hook.bodies] == ["gate_paused"]
    assert programs.started() == sorted(HELPERS)
    programs.assert_none_got_the_url()
    assert "url-secret" not in done.stdout + done.stderr

"""Audits and signoffs of Codex runs record the model that ran (issue #87).

A stand-in ``codex`` on PATH writes a synthetic session file and event stream
the way the real CLI does, so the volley and single-agent paths run end to end
offline.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from pathlib import Path

import pytest

from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate import supervisor
from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models.signoff_model import Signoff
from dontpanic_orchestrate.executors import codex_cli
from dontpanic_orchestrate.executors.base import DispatchTask
from dontpanic_orchestrate.executors.codex_cli import CodexCLIExecutor
from dontpanic_orchestrate.subprocess_runner import SubprocessResult
from dontpanic_orchestrate.tests import test_lifecycle_staged_gates as staged

PLAN_ID = "2026-12-28-087-infra-codex-model-audit"
THREAD = "00000000-0000-4000-8000-000000000087"
OTHER_THREAD = "00000000-0000-4000-8000-000000000088"
SESSION_TEXT = "SYNTHETIC-SESSION-CONTENT"

VOLLEY_IDENTITY = "worker: profile_id=None harness=codex"
SESSION_FILE = f"sessions/2026/12/28/rollout-2026-12-28T00-00-00-{THREAD}.jsonl"

# Copies the prepared session (next to it) into CODEX_HOME, then prints the
# prepared event stream.
FAKE_CODEX = f"""#!{sys.executable} -S
import os, pathlib, sys

here = pathlib.Path(__file__).parent
args = sys.argv[1:]
requested = args[args.index("--model") + 1] if "--model" in args else "default-model"
if os.environ["FAKE_CODEX_SESSION"]:
    session = (here / "{SESSION_FILE}").read_text()
    out = pathlib.Path(os.environ["CODEX_HOME"], "{SESSION_FILE}")
    out.write_text(session.replace("@MODEL@", os.environ["FAKE_CODEX_RAN"] or requested))
print((here / "stream.jsonl").read_text())
"""


def stream(message: str) -> str:
    """A Codex event stream; an empty ``message`` is a run that never answered."""
    events = [
        {"type": "thread.started", "thread_id": THREAD},
        {"type": "item.completed", "item": {"type": "agent_message", "text": message}},
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
    ]
    return "\n".join(json.dumps(e) for e in events)


def write_session(home: Path, thread_id: str, model: str) -> None:
    path = home / SESSION_FILE.replace(THREAD, thread_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session_meta", "payload": {"id": thread_id, "base_instructions": SESSION_TEXT}},
        {"type": "turn_context", "payload": {"model": model, "summary": SESSION_TEXT}},
        {"type": "response_item", "payload": {"model": "quoted-model", "text": SESSION_TEXT}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")


class _Claude(staged._ScriptedExecutor):
    def dispatch(self, task):
        return dataclasses.replace(super().dispatch(task), model_version="claude-reported")


@pytest.fixture
def codex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A Codex home whose config and other session name models that did not run."""
    home = tmp_path / "codex-home"
    write_session(home, OTHER_THREAD, "other-session-model")
    (home / "config.toml").write_text('model = "config-model"\n')
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


@pytest.fixture
def plan_dir(tmp_path: Path, codex_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake = tmp_path / "bin" / "codex"
    fake.parent.mkdir()
    fake.write_text(FAKE_CODEX)
    fake.chmod(0o755)
    write_session(fake.parent, THREAD, "@MODEL@")
    (fake.parent / "stream.jsonl").write_text(stream(staged._summary("codex", "auditor")))
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    staged._install_runtime(monkeypatch, _Claude("claude", order=[]), CodexCLIExecutor())
    return staged._make_plan(tmp_path, PLAN_ID, [])


def _codex_run(monkeypatch, *, requested: str | None, ran: str, session: bool) -> None:
    monkeypatch.setenv("FAKE_CODEX_RAN", ran)
    monkeypatch.setenv("FAKE_CODEX_SESSION", "1" if session else "")
    if requested:
        auditor = {"name": "codex", "model": requested}
        gc.save_config(gc.GlobalConfig.model_validate({"roles": {"auditor": auditor}}))


RUNS = pytest.mark.parametrize(
    ("requested", "ran", "session", "recorded"),
    [
        pytest.param("explicit-model", "", True, "explicit-model", id="explicit"),
        pytest.param("explicit-model", "", False, None, id="explicit-no-session"),
        pytest.param("explicit-model", "served-model", True, "served-model", id="explicit-differs"),
        pytest.param(None, "", True, "default-model", id="codex-default"),
        pytest.param(None, "", False, None, id="unresolved"),
    ],
)


def _assert_audit(path: Path, identity: str, requested: str | None, recorded: str | None) -> None:
    text = path.read_text()
    audit = json.loads(text)
    unknown = f"(unknown; requested {requested})" if requested else "(harness default)"
    assert f"{identity} model={recorded or unknown}" in audit["validation_performed"]
    assert audit.get("model_version") == recorded
    assert SESSION_TEXT not in text


@RUNS
def test_volley_audit_and_signoff(plan_dir, monkeypatch, requested, ran, session, recorded):
    _codex_run(monkeypatch, requested=requested, ran=ran, session=session)
    result = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)
    assert result.final_status == "signed_off", result
    _assert_audit(result.audit_paths[-1], VOLLEY_IDENTITY, requested, recorded)
    # Other harnesses' identity line still names the requested model only.
    claude = json.loads(result.audit_paths[0].read_text())["validation_performed"]
    assert "worker: profile_id=None harness=claude model=(harness default)" in claude

    text = (plan_dir / "audit" / f"signoff-{PLAN_ID}.json").read_text()
    signoff = json.loads(text)
    assert signoff["signoff_reason"] == f"{result.reason} (Codex model: {recorded or 'unknown'})"
    # Older checkouts refuse a signoff with any other key.
    assert signoff.keys() <= {*Signoff.model_fields, "patch_completeness", "audit_digests"}
    assert SESSION_TEXT not in text


def test_unanswered_run_names_no_model(plan_dir, monkeypatch):
    _codex_run(monkeypatch, requested="explicit-model", ran="", session=False)
    (plan_dir.parents[2] / "bin" / "stream.jsonl").write_text(stream(""))
    result = supervisor.dispatch_volley(plan_dir, "F001", max_iterations=1)
    assert result.final_status == "blocked", result
    _assert_audit(result.audit_paths[-1], VOLLEY_IDENTITY, "explicit-model", None)
    signoff = json.loads((plan_dir / "audit" / f"signoff-{PLAN_ID}.json").read_text())
    assert signoff["signoff_reason"].endswith(" (Codex model: unknown)")


@RUNS
def test_single_agent_audit(plan_dir, monkeypatch, requested, ran, session, recorded):
    _codex_run(monkeypatch, requested=requested, ran=ran, session=session)
    path = supervisor.dispatch_single_agent(plan_dir, "F001", agent_role="auditor")
    _assert_audit(path, "worker_profile=(none) harness=codex", requested, recorded)
    assert json.loads(path.read_text())["audit_status"] == "signed_off"


@pytest.mark.parametrize("exit_code", [None, 1, 0], ids=["timeout", "exit-1", "no-answer"])
@pytest.mark.parametrize("session", [True, False])
def test_failed_run_records_only_a_model_that_ran(
    tmp_path, codex_home, monkeypatch, exit_code, session
):
    # The child's CODEX_HOME counts, not the supervisor's.
    child_home = tmp_path / "child-home"
    write_session(codex_home, THREAD, "supervisor-home-model")
    if session:
        write_session(child_home, THREAD, "explicit-model")
    out = stream("").encode()
    failed = SubprocessResult(
        exit_code=exit_code,
        stdout=out,
        stderr=b"",
        timed_out=exit_code is None,
        timeout_seconds=600,
        grace_period_used=False,
        captured_stdout_bytes=len(out),
        captured_stderr_bytes=0,
        worktree_changed=False,
        pgid=1,
    )
    monkeypatch.setattr(codex_cli, "run_subprocess", lambda *a, **k: failed)
    result = CodexCLIExecutor().dispatch(
        DispatchTask(
            plan_id="p",
            plan_dir=tmp_path,
            feature_id="F001",
            feature_description="d",
            feature_acceptance="a",
            feature_steps=[],
            agent_role="auditor",
            subprocess_env={"CODEX_HOME": str(child_home)},
            model="explicit-model",
        )
    )
    assert not result.success
    assert result.model_version == ("explicit-model" if session else None)

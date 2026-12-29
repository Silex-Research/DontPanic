"""Issue #85: a Codex token is recorded once.

Codex reports ``cached_input_tokens`` as part of ``input_tokens`` and
``reasoning_output_tokens`` as part of ``output_tokens``. Claude reports its
cache fields next to ``input_tokens``, so there the sum is the real input.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from dontpanic_orchestrate import audit_writer
from dontpanic_orchestrate.executors import claude_cli, codex_cli
from dontpanic_orchestrate.executors.base import DispatchResult, DispatchTask
from dontpanic_orchestrate.plan_loader import LoadedPlan
from dontpanic_orchestrate.subprocess_runner import SubprocessResult

# Input as in the issue: 174,179 real tokens were recorded as 320,227. The issue
# names no output numbers; the ones here are examples.
ISSUE_USAGE = {
    "input_tokens": 174_179,
    "cached_input_tokens": 146_048,
    "output_tokens": 3_926,
    "reasoning_output_tokens": 1_662,
}


def _dispatch(monkeypatch, tmp_path: Path, module, executor_cls, stdout: str) -> DispatchResult:
    body = stdout.encode()

    def _fake_runner(argv, **kwargs):
        return SubprocessResult(
            exit_code=0,
            stdout=body,
            stderr=b"",
            timed_out=False,
            timeout_seconds=600,
            grace_period_used=False,
            captured_stdout_bytes=len(body),
            captured_stderr_bytes=0,
            worktree_changed=False,
            pgid=123,
        )

    monkeypatch.setattr(module, "run_subprocess", _fake_runner)
    task = DispatchTask(
        plan_id="2026-12-26-001-test-plan",
        plan_dir=tmp_path,
        feature_id="F001",
        feature_description="d",
        feature_acceptance="a",
        feature_steps=[],
        agent_role="implementer",
        cwd=tmp_path,
    )
    return executor_cls(binary="/bin/echo").dispatch(task)


def _codex(monkeypatch, tmp_path: Path, usage: dict) -> DispatchResult:
    events = [
        {"type": "thread.started", "thread_id": "thread-a"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": "ok"}},
        {"type": "turn.completed", "usage": usage},
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    result = _dispatch(monkeypatch, tmp_path, codex_cli, codex_cli.CodexCLIExecutor, stdout)
    assert result.success is True
    return result


def test_codex_cached_input_is_counted_once(monkeypatch, tmp_path):
    result = _codex(monkeypatch, tmp_path, ISSUE_USAGE)
    assert result.quota_consumed["tokens_in"] == 174_179


def test_codex_reasoning_output_is_counted_once(monkeypatch, tmp_path):
    result = _codex(monkeypatch, tmp_path, ISSUE_USAGE)
    assert result.quota_consumed["tokens_out"] == 3_926


@pytest.mark.parametrize(
    "details",
    [
        {"cached_input_tokens": 0, "reasoning_output_tokens": 0},
        {"cached_input_tokens": None, "reasoning_output_tokens": None},
        {},
    ],
    ids=["zero", "null", "missing"],
)
def test_codex_usage_without_cache_or_reasoning(monkeypatch, tmp_path, details):
    usage = {"input_tokens": 1_200, "output_tokens": 340, **details}
    result = _codex(monkeypatch, tmp_path, usage)
    assert result.quota_consumed == {"tokens_in": 1_200, "tokens_out": 340}


def test_codex_audit_file_records_each_token_once(monkeypatch, tmp_path):
    # The writer otherwise names the git repository the tests happen to run in.
    monkeypatch.setattr(audit_writer, "resolve_repo", lambda _context: "test-repo")
    result = _codex(monkeypatch, tmp_path, ISSUE_USAGE)
    loaded = LoadedPlan(
        plan_dir=tmp_path,
        plan_id="2026-12-26-001-test-plan",
        plan=None,
        features=None,
        schemas_dir=None,
        target_env="dev",
        target_project=None,
        orchestration=None,
        child_charter=None,
        commit_policy=None,
    )
    audit = audit_writer.build_audit(
        loaded=loaded,
        result=result,
        feature_id="F001",
        validation_performed=["mocked dispatch"],
        target_context={"env": "dev", "project": None},
    )
    path = audit_writer.write(audit, tmp_path, feature_id="F001")
    assert json.loads(path.read_text())["quota_consumed"] == {
        "tokens_in": 174_179,
        "tokens_out": 3_926,
        "api_calls": 1,
    }


def test_claude_cache_fields_still_add_to_input(monkeypatch, tmp_path):
    usage = {
        "input_tokens": 100,
        "cache_read_input_tokens": 1_000,
        "cache_creation_input_tokens": 10,
        "output_tokens": 25,
    }
    stdout = json.dumps({"result": "ok", "is_error": False, "usage": usage})
    result = _dispatch(monkeypatch, tmp_path, claude_cli, claude_cli.ClaudeCLIExecutor, stdout)
    assert result.success is True
    assert result.quota_consumed["tokens_in"] == 1_110
    assert result.quota_consumed["tokens_out"] == 25

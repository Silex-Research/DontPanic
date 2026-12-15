"""In-process fake executors for the M1 tests. Nothing here starts a process."""

from __future__ import annotations

from pathlib import Path

from dontpanic_orchestrate.executors.base import BaseExecutor, DispatchResult, DispatchTask
from dontpanic_orchestrate.subprocess_runner import SubprocessResult

SPEND_CAP_FIXTURE = Path(__file__).parent / "fixtures" / "spend_cap_gemini_cli_0_72_dec5.stderr.txt"


def proc(
    exit_code: int = 1,
    stderr: str = "",
    stdout: str = "",
    changed: bool | None = False,
) -> SubprocessResult:
    return SubprocessResult(
        exit_code,
        stdout.encode(),
        stderr.encode(),
        False,
        600,
        False,
        0,
        0,
        changed,
        1,
    )


def result(
    agent: str,
    *,
    success: bool = False,
    stderr: str = "",
    stdout: str = "",
    exit_code: int | None = None,
    changed: bool | None = False,
    model_version: str | None = "",
) -> DispatchResult:
    # Like the real adapters, each names its model unless a test
    # passes ``model_version=None`` to omit the evidence.
    if model_version == "":
        model_version = {
            "claude": "claude-sonnet-5",
            "codex": "gpt-5.2-codex",
            "gemini": "gemini-4-neon",
        }.get(agent)
    code = exit_code if exit_code is not None else (0 if success else 1)
    return DispatchResult(
        agent=agent,
        agent_role="implementer",
        iteration=0,
        started_at="2026-01-01T00:00:00Z",
        completed_at="2026-01-01T00:00:01Z",
        success=success,
        summary="done" if success else "",
        model_version=model_version,
        error=None if success else f"exit={code}; stderr={stderr[-600:]}",
        subprocess_result=proc(code, stderr, stdout, changed),
    )


class FakeExecutor(BaseExecutor):
    """Returns the scripted results in order; the last one repeats."""

    def __init__(self, name: str, *runs, available: bool = True) -> None:
        self.agent_name = name
        self.cli_binary = name
        self.runs = list(runs) or [result(name, success=True)]
        self.available = available
        self.tasks: list[DispatchTask] = []

    @property
    def calls(self) -> int:
        return len(self.tasks)

    def is_available(self) -> bool:
        return self.available

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        self.tasks.append(task)
        run = self.runs[min(self.calls, len(self.runs)) - 1]
        if isinstance(run, BaseException):
            raise run
        return run


def task(plan_dir: Path, **overrides) -> DispatchTask:
    # A verifiable (empty) execution directory; pass cwd=None to omit it.
    tree = plan_dir / "_exec_tree"
    tree.mkdir(exist_ok=True)
    values = {
        "cwd": tree,
        "plan_id": "2026-01-01-001-feat-x",
        "plan_dir": plan_dir,
        "feature_id": "F001",
        "feature_description": "d",
        "feature_acceptance": "a",
        "feature_steps": [],
        "agent_role": "implementer",
        "subprocess_env": {"PATH": ""},
    }
    values.update(overrides)
    return DispatchTask(**values)

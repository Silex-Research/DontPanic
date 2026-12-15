"""Codex CLI executor — invokes `codex exec --json`.

Codex emits newline-delimited JSON events to stdout; the agent's response is the
`item.text` field of the `item.completed` event whose `item.type == agent_message`.
Usage data appears in the `turn.completed` event.

The stream normally names no model. The effective one is then read from the
CLI's session record (``$CODEX_HOME/sessions/**/rollout-*-<thread_id>.jsonl``,
``turn_context`` entries). With neither, the model stays unknown.

F005b: role-aware permission policy. Global flags (--ask-for-approval,
--sandbox) are inserted BEFORE the `exec` subcommand per Codex CLI
convention; `codex --help` confirms these are global, not subcommand-local.
None preserves legacy behavior (no flags) for synthetic-disagreement mocks.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from dontpanic_orchestrate.executors.base import (
    BaseExecutor,
    DispatchResult,
    DispatchTask,
    check_forbidden_flags,
)
from dontpanic_orchestrate.executors.diagnostics import (
    error_fields,
    json_object,
    occurrences,
    read_stdout,
    single,
    token_count,
)
from dontpanic_orchestrate.executors.identity import reported_models
from dontpanic_orchestrate.executors.result_builder import ErrorPart, build_result
from dontpanic_orchestrate.subprocess_runner import run_subprocess

DEFAULT_BIN = "codex"

# F005b — Codex implementer: workspace-write sandbox enforces edit-in-cwd at
# the OS level. Auditor: read-only sandbox refuses any write at the OS level
# regardless of what command Codex tries — the right place for command-running
# audit (pytest --collect-only, git log/diff/status, etc.) since the kernel
# enforces no-mutation. See D012.
_IMPLEMENTER_FLAGS: tuple[str, ...] = (
    "--ask-for-approval",
    "never",
    "--sandbox",
    "workspace-write",
)
_AUDITOR_FLAGS: tuple[str, ...] = (
    "--ask-for-approval",
    "never",
    "--sandbox",
    "read-only",
)


def _permission_flags(policy: str | None) -> tuple[str, ...]:
    if policy == "implementer":
        return _IMPLEMENTER_FLAGS
    if policy == "auditor":
        return _AUDITOR_FLAGS
    return ()


def terminal_errors(stdout: bytes) -> list[str]:
    """Errors that end the run: ``turn.failed``, a top-level ``error`` field, or
    an ``error`` event or completed ``error`` item that no later
    ``turn.completed`` recovered from. An event that repeats its ``type`` or
    ``item`` is ambiguous, so an error in it is never taken as recovered."""
    fatal: list[str] = []
    pending: list[str] = []
    for event in read_stdout(stdout).objects:
        types, items = occurrences(event, "type"), occurrences(event, "item")
        if types == ["turn.completed"]:
            pending = []
        failed_item = "item.completed" in types and any(
            "error" in occurrences(item, "type") for item in items if isinstance(item, dict)
        )
        if "error" in types or failed_item:
            if len(types) > 1 or len(items) > 1:
                fatal += error_fields(event)
            else:
                pending += error_fields(event)
        elif "turn.failed" in types or any(
            value for key in ("error", "errors") for value in occurrences(event, key)
        ):
            fatal += error_fields(event)
    return fatal + pending


_THREAD_ID_RE = re.compile(r"[0-9A-Za-z-]{1,128}")


def session_models(stdout: bytes, env: Mapping[str, str] | None) -> tuple[str, ...]:
    """Models in the session record of the thread this run started. Empty when
    the record cannot be found or read."""
    source: Mapping[str, str] = os.environ if env is None else env
    threads = [
        str(thread or "")
        for event in read_stdout(stdout).objects
        if "thread.started" in occurrences(event, "type")
        for thread in occurrences(event, "thread_id")
    ]
    found: list[str] = []
    try:
        for thread in filter(_THREAD_ID_RE.fullmatch, threads):
            home = source.get("CODEX_HOME") or os.path.join(
                source.get("HOME") or os.path.expanduser("~"), ".codex"
            )
            for path in Path(home, "sessions").glob(f"**/rollout-*-{thread}.jsonl"):
                for line in path.read_text(errors="replace").splitlines():
                    entry = json_object(line) or {}
                    if "turn_context" not in occurrences(entry, "type"):
                        continue
                    for payload in occurrences(entry, "payload"):
                        named = occurrences(payload, "model") if isinstance(payload, dict) else []
                        found += [m for m in named if isinstance(m, str) and m.strip()]
    except OSError:
        return ()
    return tuple(dict.fromkeys(found))


class CodexCLIExecutor(BaseExecutor):
    agent_name = "codex"
    cli_binary = DEFAULT_BIN
    # F014: full coding harness — sandboxed non-interactive CLI with tool
    # use + file edit, so it may hold the implementer role.
    capabilities = frozenset({"file_edit", "tool_use", "non_interactive"})

    def __init__(self, binary: str = DEFAULT_BIN) -> None:
        self.binary = shutil.which(binary) or binary

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        prompt = self._build_prompt(task)
        started = dt.datetime.now(dt.timezone.utc)

        # Global flags MUST come before the `exec` subcommand per Codex CLI.
        argv: list[str] = [self.binary]
        argv.extend(_permission_flags(task.permission_policy))
        argv.extend(["exec", "--json"])
        # F012 — model pass-through: `--model` is an exec-subcommand option;
        # unset keeps the harness CLI default (pre-F012 argv unchanged).
        if task.model:
            argv.extend(["--model", task.model])
        argv.append(prompt)
        # F005b — final pre-dispatch assertion that no bypass flag slipped in.
        check_forbidden_flags(argv)

        proc = run_subprocess(
            argv,
            input_data=b"",
            env=task.child_env(),
            cwd=task.cwd,
        )
        raw = proc.stdout.decode(errors="replace")

        # Any model the stream names counts, and so does the session record.
        named = [*reported_models(proc.stdout), *session_models(proc.stdout, task.child_env())]
        models = tuple(dict.fromkeys(named))

        def result(**fields: Any) -> DispatchResult:
            return build_result(
                task,
                agent=self.agent_name,
                started=started,
                proc=proc,
                reported_models=models,
                model_version=models[0] if models else None,
                **fields,
            )

        if proc.timed_out:
            return result(raw=raw, error=f"timeout after {proc.timeout_seconds}s")

        if proc.exit_code != 0 or not raw.strip():
            return result(raw=raw, error=[ErrorPart(proc.stderr)])

        summary, usage = self._parse_event_stream(proc.stdout)

        # A terminal protocol error wins over any reply text.
        failed = terminal_errors(proc.stdout)

        return result(
            success=bool(summary) and not failed,
            summary="" if failed else summary,
            error=[ErrorPart(failed)] if failed else None,
            raw=raw,
            quota={
                "tokens_in": token_count(usage, "input_tokens", "cached_input_tokens"),
                "tokens_out": token_count(usage, "output_tokens", "reasoning_output_tokens"),
            },
        )

    def _parse_event_stream(self, stdout: bytes) -> tuple[str, Any]:
        """The last agent_message text and the last turn usage. A last message
        that is ambiguous (repeated with different values) is no reply."""
        text = ""
        usage: Any = None
        for event in read_stdout(stdout).objects:
            types = occurrences(event, "type")
            if "item.completed" in types:
                items = [i for i in occurrences(event, "item") if isinstance(i, dict)]
                if any("agent_message" in occurrences(item, "type") for item in items):
                    reply = single(single(event, "item"), "text")
                    text = reply.strip() if isinstance(reply, str) else ""
            if "turn.completed" in types:
                usage = single(event, "usage")
        return text, usage

    def _build_prompt(self, task: DispatchTask) -> str:
        override = (task.extra_context or {}).get("prompt_override")
        if override:
            return str(override)
        steps_block = "\n".join(f"- {s}" for s in task.feature_steps) or "(none specified)"
        return f"""You are the {task.agent_role} for plan {task.plan_id}, iteration {task.iteration}.

Plan directory: {task.plan_dir}
Feature: {task.feature_id}
Description: {task.feature_description}
Acceptance: {task.feature_acceptance}

Steps:
{steps_block}

Execute the feature according to your role. If verification commands are specified, run them.
Reply with a single concise paragraph (3-6 sentences) summarizing exactly what you did and the outcome.
Do NOT output JSON; the supervisor wraps your reply.
"""

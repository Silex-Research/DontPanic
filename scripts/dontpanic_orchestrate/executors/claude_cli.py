"""Claude Code CLI executor — invokes `claude -p --output-format json`.

F005b: role-aware permission policy. When task.permission_policy is set,
the executor prepends non-interactive permission flags so subprocess
dispatch doesn't deadlock on permission prompts. None preserves legacy
behavior (no flags) for synthetic-disagreement mocks and pre-F005b tests.

v3 F002 (D007 follow-up): the dispatch passes
`--exclude-dynamic-system-prompt-sections` so per-machine surfaces
(cwd, env info, memory paths, git status) move from the cached system
prompt into the first user message. This improves cross-dispatch prompt-
cache reuse (less cache_creation_input_tokens; more cache_read hits at
the discounted rate). Safe for OAuth + API-key auth; no behavioral
change beyond cache amortization.
"""

from __future__ import annotations

import datetime as dt
import shutil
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
    safe_number,
    single,
    token_count,
)
from dontpanic_orchestrate.executors.identity import reported_models
from dontpanic_orchestrate.executors.result_builder import ErrorPart, build_result
from dontpanic_orchestrate.subprocess_runner import run_subprocess

DEFAULT_BIN = "claude"

# F005b — Claude implementer: writes inside cwd auto-allowed, broad Bash + Read.
# Auditor: Read-only, no Bash matchers (matcher-restricted Bash is not truly
# read-only; pytest writes caches, python is arbitrary code execution. See D012.)
_IMPLEMENTER_FLAGS: tuple[str, ...] = (
    "--permission-mode",
    "acceptEdits",
    "--allowedTools",
    "Read Edit Write Bash",
)
_AUDITOR_FLAGS: tuple[str, ...] = (
    "--permission-mode",
    "dontAsk",
    "--allowedTools",
    "Read",
)


def _permission_flags(policy: str | None) -> tuple[str, ...]:
    if policy == "implementer":
        return _IMPLEMENTER_FLAGS
    if policy == "auditor":
        return _AUDITOR_FLAGS
    return ()


class ClaudeCLIExecutor(BaseExecutor):
    agent_name = "claude"
    cli_binary = DEFAULT_BIN
    # F014: full coding harness — sandboxed non-interactive CLI with tool
    # use + file edit, so it may hold the implementer role.
    capabilities = frozenset({"file_edit", "tool_use", "non_interactive"})

    def __init__(self, binary: str = DEFAULT_BIN) -> None:
        self.binary = shutil.which(binary) or binary

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        prompt = self._build_prompt(task)
        started = dt.datetime.now(dt.timezone.utc)

        argv = [
            self.binary,
            "-p",
            "--output-format",
            "json",
            "--exclude-dynamic-system-prompt-sections",
        ]
        argv.extend(_permission_flags(task.permission_policy))
        # F012 — model pass-through: forward the resolved model when set;
        # unset keeps the harness CLI default (pre-F012 argv unchanged).
        if task.model:
            argv.extend(["--model", task.model])
        # F005b — final pre-dispatch assertion that no bypass flag slipped in.
        check_forbidden_flags(argv)

        proc = run_subprocess(
            argv,
            input_data=prompt,
            env=task.child_env(),
            cwd=task.cwd,
        )
        raw = proc.stdout.decode(errors="replace")

        # Identity is read before any status branch: a failed run names models too.
        models = reported_models(proc.stdout)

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

        payload = json_object(raw)
        if payload is None:
            return result(raw=raw, raw_limit=1000, error="JSON decode: stdout is not one JSON object")
        reply = single(payload, "result")
        summary = reply.strip() if isinstance(reply, str) else ""
        usage = single(payload, "usage")
        # A terminal protocol error wins over any reply text.
        failed = error_fields(payload)

        return result(
            success=bool(summary) and not failed,
            summary="" if failed else summary,
            error=[ErrorPart(failed)] if failed else None,
            raw=raw,
            quota={
                "tokens_in": token_count(
                    usage,
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                ),
                "tokens_out": token_count(usage, "output_tokens"),
                "cost_usd": safe_number(single(payload, "total_cost_usd")),
                "duration_ms": safe_number(single(payload, "duration_ms")),
            },
        )

    def _build_prompt(self, task: DispatchTask) -> str:
        # Supervisor may inject a fully-formed prompt for volley dispatches.
        override = (task.extra_context or {}).get("prompt_override")
        if override:
            return str(override)
        steps_block = "\n".join(f"- {s}" for s in task.feature_steps) or "(none specified)"
        return f"""You are the {task.agent_role} for plan {task.plan_id}, iteration {task.iteration}.

Plan directory: {task.plan_dir}
Feature to {task.agent_role[:-2] if task.agent_role.endswith("er") else task.agent_role}: {task.feature_id}
Description: {task.feature_description}
Acceptance: {task.feature_acceptance}

Steps:
{steps_block}

Execute the feature. If verification commands are specified in steps, run them and confirm results.
Then reply with a single concise paragraph (3-6 sentences) summarizing exactly what you did and the outcome.
Do NOT output JSON; the supervisor wraps your reply.
"""

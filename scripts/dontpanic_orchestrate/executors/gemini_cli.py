"""Gemini CLI executor — invokes `gemini --prompt ... --output-format json`.

Issue #109. Auth is API-key only: the CLI reads ``GEMINI_API_KEY`` from the
inherited environment, and enforcement is the Python preflight
(:func:`dontpanic_orchestrate.executors.gemini_auth_preflight.check_gemini_auth`)
that runs before every dispatch and refuses unless the effective Gemini CLI auth
type resolves to ``gemini-api-key`` both with and without the workspace
``.gemini/settings.json`` layer. A root-owned system settings file at the
CLI's system path (for example macOS
``/Library/Application Support/GeminiCli/settings.json``) with root-owned,
non-group/other-writable ancestor directories is also honored by the preflight.

Each dispatch also passes a private temporary settings file as best-effort only:
installed Gemini CLI 0.72.0 loads a system settings file only when it is
root-owned with root-owned, non-group/other-writable ancestors, so our
user-owned temp file is skipped. It is not created when the operator already
sets ``GEMINI_CLI_SYSTEM_SETTINGS_PATH`` or a file exists at the CLI's own system
path, so that the CLI keeps reading what the preflight read. Dispatch passes
``--skip-trust`` on argv and does not inject ``GEMINI_CLI_TRUST_WORKSPACE`` into
the child environment. Because with ``--skip-trust`` alone the CLI's first load
is untrusted and ignores the workspace ``.gemini/settings.json`` file, while a
trusted folder (operator ``GEMINI_CLI_TRUST_WORKSPACE``,
``trustedFolders.json``, or folder-trust disabled) would apply it, the preflight
computes the effective auth type twice — once with the workspace layer and once
without it — and refuses unless both are ``gemini-api-key``. Exit 41 (for
example a rejected or revoked key) is still refused loudly. The key is never
placed in argv, the prompt, or a settings file, and every string that leaves
this adapter (summary, error, raw_response, captured subprocess bytes) is
redacted first.

The model is always passed explicitly so an unset model means
:data:`DEFAULT_MODEL` and not the CLI's own ``auto`` choice.

Fallback to another harness is NOT decided here; see
:mod:`dontpanic_orchestrate.executor_fallback`.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import tempfile
from collections.abc import Mapping
from typing import Any

from dontpanic_orchestrate.diagnostic_text import diagnostic_text
from dontpanic_orchestrate.executors.base import (
    BaseExecutor,
    DispatchResult,
    DispatchTask,
    check_forbidden_flags,
)
from dontpanic_orchestrate.executors.diagnostics import error_fields
from dontpanic_orchestrate.executors.gemini_auth_preflight import (
    check_gemini_auth,
    default_system_settings_path,
)
from dontpanic_orchestrate.executors.identity import reported_models
from dontpanic_orchestrate.executors.result_builder import (
    GEMINI_API_KEY_ENV,
    ErrorPart,
    build_result,
)
from dontpanic_orchestrate.subprocess_runner import SubprocessResult, run_subprocess

DEFAULT_BIN = "gemini"
DEFAULT_MODEL = "gemini-4-neon"
API_KEY_ENV = GEMINI_API_KEY_ENV
# Best-effort only: installed Gemini CLI 0.72.0 only loads a system settings
# file that is root-owned with root-owned, non-group/other-writable ancestor
# directories, so this user-owned temp file is skipped by the CLI. Enforcement
# is the Python preflight (check_gemini_auth) before dispatch. Never place
# GEMINI_API_KEY or any secret in this file.
SYSTEM_SETTINGS_ENV = "GEMINI_CLI_SYSTEM_SETTINGS_PATH"
_SYSTEM_SETTINGS_JSON = json.dumps(
    {"security": {"auth": {"selectedType": "gemini-api-key", "enforcedType": "gemini-api-key"}}}
)

MISSING_BINARY_ERROR = "gemini binary not found on PATH"
MISSING_KEY_ERROR = f"{API_KEY_ENV} is not set; set {API_KEY_ENV}"
AUTH_PREFLIGHT_ERROR_PREFIX = "gemini auth preflight refused:"
REPORTED_ERROR_PREFIX = "gemini reported error:"

# Implementer: edits auto-approved, other tools still need approval (never
# yolo). Auditor: plan mode is read-only.
_IMPLEMENTER_FLAGS: tuple[str, ...] = ("--approval-mode", "auto_edit")
_AUDITOR_FLAGS: tuple[str, ...] = ("--approval-mode", "plan")

def _permission_flags(policy: str | None) -> tuple[str, ...]:
    if policy == "implementer":
        return _IMPLEMENTER_FLAGS
    if policy == "auditor":
        return _AUDITOR_FLAGS
    return ()


def _env_value(task_env: Mapping[str, str] | None, name: str) -> str:
    source: Mapping[str, str] = os.environ if task_env is None else task_env
    return source.get(name) or ""


class GeminiCLIExecutor(BaseExecutor):
    agent_name = "gemini"
    cli_binary = DEFAULT_BIN
    capabilities = frozenset({"file_edit", "tool_use", "non_interactive"})

    def __init__(self, binary: str = DEFAULT_BIN) -> None:
        self.binary = shutil.which(binary) or binary

    def is_available(self) -> bool:
        return shutil.which(self.binary) is not None and bool(
            os.environ.get(API_KEY_ENV, "").strip()
        )

    def availability_hint(self) -> str:
        missing = []
        if shutil.which(self.binary) is None:
            missing.append(f"install `{DEFAULT_BIN}` (not on PATH)")
        if not os.environ.get(API_KEY_ENV, "").strip():
            missing.append(f"set {API_KEY_ENV}")
        detail = "; ".join(missing) or f"check `{DEFAULT_BIN}` and {API_KEY_ENV}"
        return f"{self.agent_name}: {detail} (headless dispatch uses API-key auth)"

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        started = dt.datetime.now(dt.timezone.utc)
        model = task.model or DEFAULT_MODEL
        env = task.child_env()

        def result(**fields: Any) -> DispatchResult:
            proc = fields.get("proc")
            # With no process the requested model is all there is. Once one ran,
            # only what it reported counts: no evidence means unknown.
            model_version: str | None = model
            if proc is not None:
                # Read before any status branch.
                models = reported_models(proc.stdout)
                fields["reported_models"] = models
                model_version = model if model in models else next(iter(models), None)
            return build_result(
                task,
                agent=self.agent_name,
                started=started,
                model_version=model_version,
                **fields,
            )

        path = _env_value(env, "PATH") or None
        if shutil.which(self.binary, path=path) is None:
            return result(error=MISSING_BINARY_ERROR)
        if not _env_value(env, API_KEY_ENV).strip():
            return result(error=MISSING_KEY_ERROR)

        effective_env: Mapping[str, str] = env if env is not None else os.environ
        workspace = str(task.cwd) if task.cwd is not None else os.getcwd()
        preflight = check_gemini_auth(effective_env, workspace)
        if not preflight.ok:
            safe_reason = diagnostic_text(preflight.reason, env)
            print(f"[gemini-auth-preflight] REFUSED: {safe_reason}")
            # The prefix is our own text and must survive an unreadable reason.
            part = ErrorPart(f"{AUTH_PREFLIGHT_ERROR_PREFIX} ", preflight.reason)
            return result(error=[part])

        argv = [
            self.binary,
            "--prompt",
            self._build_prompt(task),
            "--model",
            model,
            "--output-format",
            "json",
            # A folder-trust dialog would deadlock a headless run.
            "--skip-trust",
        ]
        argv.extend(_permission_flags(task.permission_policy))
        check_forbidden_flags(argv)

        child_env = dict(effective_env)
        if effective_env.get(SYSTEM_SETTINGS_ENV):
            print(f"[gemini-auth-preflight] keeping operator {SYSTEM_SETTINGS_ENV}")
            proc = _run_cli(argv, child_env, task)
        elif os.path.exists(default_system_settings_path()):
            # Overriding the path would hide this file from the CLI.
            proc = _run_cli(argv, child_env, task)
        else:
            settings_dir = tempfile.mkdtemp(prefix="dontpanic-gemini-settings-")
            try:
                os.chmod(settings_dir, 0o700)
                settings_path = os.path.join(settings_dir, "settings.json")
                fd = os.open(settings_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(_SYSTEM_SETTINGS_JSON)
                os.chmod(settings_path, 0o600)

                # Best-effort only (see SYSTEM_SETTINGS_ENV above); the
                # preflight is what enforces API-key auth.
                child_env[SYSTEM_SETTINGS_ENV] = settings_path
                proc = _run_cli(argv, child_env, task)
            finally:
                shutil.rmtree(settings_dir, ignore_errors=True)
        raw = proc.stdout.decode(errors="replace")

        if proc.timed_out:
            return result(error=f"timeout after {proc.timeout_seconds}s", raw=raw, proc=proc)

        payload: Any = None
        decode_error: str | None = None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            decode_error = str(exc)
        reported: Any = None
        if isinstance(payload, dict):
            reported = payload.get("error") or error_fields(payload) or None

        if proc.exit_code != 0 or not raw.strip():
            stderr = proc.stderr.decode(errors="replace")
            parts = [ErrorPart(f"exit={proc.exit_code}; stderr=", stderr, limit=600, tail=True)]
            if reported:
                parts.append(_reported_part("; ", reported))
            return result(error=parts, raw=raw, proc=proc)

        if not isinstance(payload, dict):
            return result(
                error=f"JSON decode: {decode_error or 'top-level value is not an object'}",
                raw=raw,
                proc=proc,
            )

        if reported:
            return result(error=[_reported_part("", reported)], raw=raw, proc=proc)

        response = payload.get("response")
        summary = response.strip() if isinstance(response, str) else ""
        stats = payload.get("stats")
        return result(
            success=bool(summary),
            summary=summary,
            error=None if summary else "empty response from gemini",
            raw=raw,
            proc=proc,
            quota=_read_stats(stats if isinstance(stats, dict) else {}),
        )

    def _build_prompt(self, task: DispatchTask) -> str:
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


def _run_cli(argv: list[str], env: dict[str, str], task: DispatchTask) -> SubprocessResult:
    # Empty stdin: the CLI must not wait on the supervisor's terminal.
    return run_subprocess(argv, input_data="", env=env, cwd=task.cwd)


def _reported_part(separator: str, reported: Any) -> ErrorPart:
    """The provider's structure is passed on as is, never as its ``str``, so the
    normalizer can decode it."""
    if isinstance(reported, dict):
        chosen = [
            reported[k] for k in ("type", "code", "status", "message") if reported.get(k)
        ]
        text: Any = chosen or reported
    else:
        text = reported
    label = f"{separator}{REPORTED_ERROR_PREFIX} "
    return ErrorPart(label, text, limit=600, joiner=" ")


def _read_stats(stats: dict[str, Any]) -> dict[str, Any]:
    """Best-effort token counts from the CLI's ``stats`` block."""
    models = stats.get("models")
    if not isinstance(models, dict) or not models:
        return {}
    tokens_in = tokens_out = 0
    for entry in models.values():
        tokens = entry.get("tokens") if isinstance(entry, dict) else None
        if not isinstance(tokens, dict):
            continue
        tokens_in += _as_int(tokens.get("prompt"))
        tokens_out += _as_int(tokens.get("candidates"))
    return {"tokens_in": tokens_in, "tokens_out": tokens_out}


def _as_int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")

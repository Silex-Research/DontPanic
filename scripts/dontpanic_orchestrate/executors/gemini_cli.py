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

import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import tempfile
from collections.abc import Mapping
from typing import Any

from dontpanic_orchestrate.executors.base import (
    BaseExecutor,
    DispatchResult,
    DispatchTask,
    check_forbidden_flags,
)
from dontpanic_orchestrate.executors.gemini_auth_preflight import (
    check_gemini_auth,
    default_system_settings_path,
)
from dontpanic_orchestrate.secret_patterns import SECRET_REGEXES
from dontpanic_orchestrate.subprocess_runner import SubprocessResult, run_subprocess

DEFAULT_BIN = "gemini"
DEFAULT_MODEL = "gemini-4-neon"
API_KEY_ENV = "GEMINI_API_KEY"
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

_REDACTED = "[REDACTED]"
_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_\-]*")
_KEY_ASSIGNMENT_RE = re.compile(
    rf"({API_KEY_ENV}[\"']?\s*[=:]\s*[\"']?)(?!\[REDACTED\])[^\s\"',}}\\]+"
)


def _permission_flags(policy: str | None) -> tuple[str, ...]:
    if policy == "implementer":
        return _IMPLEMENTER_FLAGS
    if policy == "auditor":
        return _AUDITOR_FLAGS
    return ()


def redact_secrets(text: str, env: Mapping[str, str] | None = None) -> str:
    """Remove the Gemini key (literal value, ``AIza`` shape, ``KEY=value``)
    and every shared secret shape from ``text``."""
    if not text:
        return text
    out = text
    for source in (env or {}, os.environ):
        key = (source.get(API_KEY_ENV) or "").strip()
        if key:
            out = out.replace(key, _REDACTED)
    out = _GOOGLE_KEY_RE.sub(_REDACTED, out)
    # A bare "GEMINI_API_KEY is not set; set GEMINI_API_KEY" has no = or :
    # and is left readable.
    out = _KEY_ASSIGNMENT_RE.sub(rf"\g<1>{_REDACTED}", out)
    for rx in SECRET_REGEXES:
        out = rx.sub(_REDACTED, out)
    return out


# Providers print the location of their local error reports; temp and home
# paths carry machine and user names.
# A quoted location ends at its quote; an unquoted one may contain spaces, so
# the rest of its line goes.
_REPORT_PATH_RE = re.compile(
    r"(report (?:is )?available at:?[ \t]*(?:\r?\n[ \t]*)?)"
    r"(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|`[^`\r\n]*`|[^\r\n]+)",
    re.IGNORECASE,
)
_ROOTS = r"(?:(?:/private)?/(?:var/folders|var/tmp|tmp)|/Users|/home|/root)/"
_DRIVE = r"[A-Za-z]:[\\/]Users[\\/]"
_PATH_START = rf"(?:(?:file://)?{_ROOTS}|{_DRIVE})"
_QUOTED_PATH_RE = re.compile(
    "|".join(rf"(?<={q}){_PATH_START}[^{q}\r\n]*(?={q})" for q in ('"', "'", "`"))
)
_LOCAL_PATH_RE = re.compile(
    rf"(?:file://|(?<![\w./~-])){_ROOTS}[^\s\"'`<>|,;()\[\]{{}}]*"
    rf"|\b{_DRIVE}[^\s\"'<>|]*"
)
_LOCAL_PATH = "[local-path]"


def scrub_local_paths(text: str) -> str:
    """Replace local filesystem paths. Run on the complete text: an excerpt that
    starts inside a path no longer looks like one."""
    out = _REPORT_PATH_RE.sub(rf"\g<1>{_LOCAL_PATH}", text)
    return _LOCAL_PATH_RE.sub(_LOCAL_PATH, _QUOTED_PATH_RE.sub(_LOCAL_PATH, out))


def scrubbed_excerpt(text: str, task: DispatchTask, limit: int) -> str:
    """The first ``limit`` characters of ``text``, scrubbed BEFORE the cut: a
    truncated key or path no longer matches its pattern."""
    return scrub_local_paths(redact_secrets(text, task.subprocess_env or None))[:limit]


def stderr_excerpt(stderr: bytes, task: DispatchTask) -> str:
    """The stderr excerpt the other CLI adapters put in their error string."""
    return scrubbed_excerpt(stderr.decode(errors="replace"), task, 300)


def redact_subprocess_result(
    proc: SubprocessResult | None, env: Mapping[str, str] | None = None
) -> SubprocessResult | None:
    """The audit writer persists captured bytes to sidecars on timeout, so
    the bytes themselves must be redacted too."""
    if proc is None:
        return None
    return dataclasses.replace(
        proc,
        stdout=redact_secrets(proc.stdout.decode(errors="replace"), env).encode(),
        stderr=redact_secrets(proc.stderr.decode(errors="replace"), env).encode(),
    )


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

        def result(
            *,
            success: bool = False,
            summary: str = "",
            error: str | None = None,
            raw: str = "",
            proc: SubprocessResult | None = None,
            model_version: str | None = model,
            quota: dict[str, Any] | None = None,
        ) -> DispatchResult:
            return DispatchResult(
                agent=self.agent_name,
                agent_role=task.agent_role,
                iteration=task.iteration,
                started_at=_iso(started),
                completed_at=_iso(dt.datetime.now(dt.timezone.utc)),
                success=success,
                summary=redact_secrets(summary, env),
                model_version=redact_secrets(model_version, env) if model_version else None,
                raw_response=redact_secrets(raw, env),
                error=redact_secrets(error, env) if error else None,
                quota_consumed=quota or {},
                subprocess_result=redact_subprocess_result(proc, env),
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
            safe_reason = redact_secrets(preflight.reason, env)
            print(f"[gemini-auth-preflight] REFUSED: {safe_reason}")
            return result(error=f"{AUTH_PREFLIGHT_ERROR_PREFIX} {safe_reason}")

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
        reported = payload.get("error") if isinstance(payload, dict) else None

        if proc.exit_code != 0 or not raw.strip():
            # Scrub the whole stream before cutting the excerpt so neither a
            # key nor a local path can survive as a truncated fragment.
            stderr = scrub_local_paths(redact_secrets(proc.stderr.decode(errors="replace"), env))
            error = f"exit={proc.exit_code}; stderr={stderr[-600:]}"
            if reported:
                error += f"; {REPORTED_ERROR_PREFIX} {_describe(reported, env)}"
            return result(error=error, raw=raw, proc=proc)

        if not isinstance(payload, dict):
            return result(
                error=f"JSON decode: {decode_error or 'top-level value is not an object'}",
                raw=raw,
                proc=proc,
            )

        if reported:
            return result(
                error=f"{REPORTED_ERROR_PREFIX} {_describe(reported, env)}", raw=raw, proc=proc
            )

        response = payload.get("response")
        summary = response.strip() if isinstance(response, str) else ""
        stats = payload.get("stats")
        model_version, quota = _read_stats(stats if isinstance(stats, dict) else {}, model)
        return result(
            success=bool(summary),
            summary=summary,
            error=None if summary else "empty response from gemini",
            raw=raw,
            proc=proc,
            model_version=model_version,
            quota=quota,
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


def _describe(reported: Any, env: Mapping[str, str] | None) -> str:
    if isinstance(reported, dict):
        text = " ".join(
            str(reported[k]) for k in ("type", "code", "status", "message") if reported.get(k)
        ) or json.dumps(reported)
    else:
        text = str(reported)
    return scrub_local_paths(redact_secrets(text, env))[:600]


def _read_stats(stats: dict[str, Any], requested: str) -> tuple[str, dict[str, Any]]:
    """Best-effort model id + token counts from the CLI's ``stats`` block."""
    models = stats.get("models")
    if not isinstance(models, dict) or not models:
        return requested, {}
    tokens_in = tokens_out = 0
    for entry in models.values():
        tokens = entry.get("tokens") if isinstance(entry, dict) else None
        if not isinstance(tokens, dict):
            continue
        tokens_in += _as_int(tokens.get("prompt"))
        tokens_out += _as_int(tokens.get("candidates"))
    model_version = requested if requested in models else str(next(iter(models)))
    return model_version, {"tokens_in": tokens_in, "tokens_out": tokens_out}


def _as_int(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


def _iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")

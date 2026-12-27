"""OpenRouter API executor — chat completions over HTTPS (F014, Track D3).

OpenRouter is a HARNESS (D012): one transport adapter, unbounded model
slugs (``openai/gpt-5.2``, ``x-ai/grok-4.5``, …) carried as DATA on
``DispatchTask.model``. There is no default model and no model is ever an
AGENT_REGISTRY key.

Read-oriented harness: a chat completion has NO sandboxed tool use or
file editing, so the adapter declares ``non_interactive`` only and may
hold audit-style roles (auditor / goal_auditor), never implementer. The
refusal is enforced at resolution (worker_profiles) and again here as
defense-in-depth.

Availability is an env probe (``OPENROUTER_API_KEY``) — there is no CLI
binary. The key is read from the dispatch env at call time and is never
embedded in argv, results, or errors. Model discovery for the doctor
stays in :mod:`model_catalog` (models API + offline cache).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import urllib.error
import urllib.request
from typing import Any

from dontpanic_orchestrate import subprocess_runner
from dontpanic_orchestrate.executors.base import (
    BaseExecutor,
    DispatchResult,
    DispatchTask,
)
from dontpanic_orchestrate.executors.diagnostics import (
    error_fields,
    json_object,
    occurrences,
    single,
    stated_fields,
    token_count,
)
from dontpanic_orchestrate.executors.identity import models_in
from dontpanic_orchestrate.executors.result_builder import ErrorPart, build_result

API_KEY_ENV = "OPENROUTER_API_KEY"
CHAT_COMPLETIONS_URL = "https://openrouter.ai/api/v1/chat/completions"
_REQUEST_TIMEOUT_SECONDS = 600

CAPABILITIES: frozenset[str] = frozenset({"non_interactive"})
"""F014 capability declaration: chat-only, no file_edit / tool_use. Must
stay in sync with ``config.worker_profiles.HARNESS_CAPABILITIES`` — the
drift test in test_f014_harness_adapters asserts they agree."""


def _post_chat(payload: dict, api_key: str, timeout: int) -> dict:
    """POST the chat-completion payload; returns the decoded JSON body.

    Module-level seam so unit tests monkeypatch this instead of the
    network. Raises OSError/HTTPError/JSONDecodeError on failure — the
    executor converts those into a failed DispatchResult.
    """
    request = urllib.request.Request(  # noqa: S310 — fixed https vendor endpoint
        CHAT_COMPLETIONS_URL,
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        text = response.read().decode()
    # Repeated keys keep every value; anything but an object is parsed as before.
    body = json_object(text)
    return json.loads(text) if body is None else body


def _without_key(text: str, api_key: str) -> str:
    key = api_key.strip()
    return text.replace(key, "[REDACTED]") if key else text


def _keyless(value: object, api_key: str) -> object:
    """:func:`_without_key` over every string of a JSON value."""
    if isinstance(value, str):
        return _without_key(value, api_key)
    if isinstance(value, list):
        return [_keyless(item, api_key) for item in value]
    if isinstance(value, dict):
        return {key: _keyless(item, api_key) for key, item in value.items()}
    return value


def _reply(body: dict) -> str:
    """The reply text, or "" when there is none or the body holds several."""
    choices = single(body, "choices")
    replies = [
        single(single(choice, "message"), "content")
        for choice in (choices if isinstance(choices, list) else [])
    ]
    if not replies or not isinstance(replies[0], str) or any(r != replies[0] for r in replies):
        return ""
    return replies[0].strip()


def _empty_completion(body: dict, api_key: str) -> str | list[ErrorPart]:
    """Our own message, or the fixed failure line when the body explained itself in a
    bare ``message``, which is evidence only as a stated field of the body."""
    message, stated = (
        _keyless([m for m in occurrences(fields, "message") if m], api_key)
        for fields in (body, stated_fields(body))
    )
    return [ErrorPart(message, stated)] if message else "empty completion from OpenRouter"


def _describe_exception(exc: Exception) -> list[Any]:
    """The exception plus the header and the whole error body an HTTP failure
    carries, each as its own piece. The body is decoded; the header stays a field,
    so it is evidence only when it holds a delay."""
    parts: list[Any] = [str(exc)]
    if isinstance(exc, urllib.error.HTTPError):
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            parts.append({"headers": {"Retry-After": str(retry_after)}})
        with contextlib.suppress(Exception):  # the body is optional
            parts.append(exc.read().decode(errors="replace"))
    return parts


class OpenRouterAPIExecutor(BaseExecutor):
    agent_name = "openrouter"
    cli_binary = None  # API harness — availability is the env-key probe
    capabilities = CAPABILITIES

    def is_available(self) -> bool:
        return bool(os.environ.get(API_KEY_ENV, "").strip())

    def availability_hint(self) -> str:
        return f"{self.agent_name}: set {API_KEY_ENV} (create a key at https://openrouter.ai/keys)"

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        started = dt.datetime.now(dt.timezone.utc)

        error = self._refusal_error(task)
        if error is not None:
            return self._failure(task, started, error=error)

        api_key = (task.subprocess_env or {}).get(API_KEY_ENV) or os.environ.get(API_KEY_ENV, "")
        if not api_key.strip():
            return self._failure(
                task,
                started,
                error=f"{API_KEY_ENV} is not set; export it or add it to the dispatch env",
            )

        payload = {
            "model": task.model,
            "messages": [{"role": "user", "content": self._build_prompt(task)}],
        }
        models: tuple[str, ...] = ()
        # No subprocess here, so the spawn-boundary check is made directly.
        subprocess_runner.check_launch_baseline(task.cwd)
        try:
            body = _post_chat(payload, api_key.strip(), _REQUEST_TIMEOUT_SECONDS)
            if not isinstance(body, dict):
                raise TypeError("the response body is not a JSON object")
            # Read before any status branch.
            models = tuple(_without_key(m, api_key) for m in models_in(body))
            reported = error_fields(body)
            if reported:
                return self._failure(
                    task,
                    started,
                    # There is no process output, so the whole body goes along:
                    # a cap beside the error still decides the class.
                    error=[ErrorPart(body, stated=reported)],
                    api_key=api_key,
                    opaque=True,
                    models=models,
                )
            summary = _reply(body)
        except Exception as exc:  # noqa: BLE001 — dispatch must not raise (BaseExecutor contract)
            return self._failure(
                task,
                started,
                error=[ErrorPart(_describe_exception(exc))],
                api_key=api_key,
                opaque=True,
                models=models,
            )

        usage = single(body, "usage")
        reply = _without_key(summary, api_key)
        return build_result(
            task,
            agent=self.agent_name,
            started=started,
            success=bool(summary),
            summary=reply,
            model_version=models[0] if models else None,
            reported_models=models,
            opaque=not summary,
            # raw_response is the model's reply text, mirroring the CLI
            # harnesses' raw-stdout contract: completion/sufficiency
            # callers parse it as the auditor's response. The vendor
            # envelope must never land here (i1 — codex audit i0 high:
            # a valid assistant `[]` parsed as dispatch_response_malformed).
            raw=reply,
            error=None if summary else _empty_completion(body, api_key),
            quota={
                "tokens_in": token_count(usage, "prompt_tokens"),
                "tokens_out": token_count(usage, "completion_tokens"),
            },
        )

    def _refusal_error(self, task: DispatchTask) -> str | None:
        if task.agent_role == "implementer" or task.permission_policy == "implementer":
            return (
                "openrouter harness refuses implementer dispatch: chat completions "
                "have no file_edit/tool_use sandbox (capabilities: non_interactive "
                "only). Assign a coding harness (claude/codex) to the implementer role."
            )
        if not task.model:
            return (
                "no model configured for openrouter dispatch; set profile.model or a "
                "role-level model override (an OpenRouter slug such as "
                "openai/gpt-5.2). Models are data, never registry keys (D010)."
            )
        return None

    def _failure(
        self,
        task: DispatchTask,
        started: dt.datetime,
        *,
        error: str | list[ErrorPart],
        api_key: str = "",
        opaque: bool = False,
        models: tuple[str, ...] = (),
    ) -> DispatchResult:
        # A string is our own message; parts are provider text (key removed).
        if not isinstance(error, str):
            error = [
                ErrorPart(_keyless(p.text, api_key), _keyless(p.stated, api_key)) for p in error
            ]
        return build_result(
            task,
            agent=self.agent_name,
            started=started,
            error=error,
            opaque=opaque,
            reported_models=models,
            model_version=models[0] if models else None,
        )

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

You are a read-oriented reviewer: assess the feature against its acceptance criteria.
Reply with a single concise paragraph (3-6 sentences) summarizing your assessment.
Do NOT output JSON; the supervisor wraps your reply.
"""

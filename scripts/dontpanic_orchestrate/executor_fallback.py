"""Implementer fallback chain (issue #109, M1).

Kept out of the vendor adapters so each executor stays a single-harness
adapter.

Only the implementer role falls back, along the ordered chain of the effective
executor policy (default: gemini -> claude -> codex; claude -> codex ->
gemini; codex -> claude -> gemini). Failure classes and their retry / reroute
rules are in :mod:`dontpanic_orchestrate.failure_classes`. A run where the
model actually answered is the primary result, however unhelpful; the auditor
judges it. Auth refusals never retry and never fall back. Once an attempt may
have changed the worktree, nothing further runs.

Independence is fail closed: a candidate is skipped when it shares a model
family with the failed primary, with either auditor (auditor, goal auditor) or
with any recorded contributor, and an unknown family is never treated as
independent. With the default roles (implementer ``gemini``, auditor
``claude``) a Gemini failure therefore skips ``claude`` and goes to ``codex``.
When no candidate is eligible the dispatch is refused.
A candidate whose provider the usage status file puts at ``no_new_work`` or
``paused`` is skipped too (:mod:`dontpanic_orchestrate.usage_routing`).
``DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK`` is deprecated and authorizes nothing.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from dontpanic_orchestrate import model_catalog, producers, usage_routing, worker_profiles
from dontpanic_orchestrate.config.executor_policy import DEFAULT_CHAINS
from dontpanic_orchestrate.effective_policy import EffectivePolicy, default_policy
from dontpanic_orchestrate.executors import get_executor
from dontpanic_orchestrate.executors.base import BaseExecutor, DispatchResult, DispatchTask
from dontpanic_orchestrate.executors.gemini_cli import (
    API_KEY_ENV,
    AUTH_PREFLIGHT_ERROR_PREFIX,
    DEFAULT_MODEL,
    redact_secrets,
    redact_subprocess_result,
)
from dontpanic_orchestrate.failure_classes import (
    AUTH_CODES,
    AUTH_FAILURE_ERROR,
    MAX_RETRY_DELAY_SECONDS,
    RETRY_DELAY_SECONDS,
    Classification,
    classification,
    classify,
    retry_delay,
)
from dontpanic_orchestrate.model_family import resolve_family

FALLBACK_HARNESS: dict[str, str] = {primary: chain[0] for primary, chain in DEFAULT_CHAINS.items()}
"""Deprecated first-hop view of the default chains."""

ALLOW_SAME_VENDOR_FALLBACK_ENV = "DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})
SAME_VENDOR_HOLD_MESSAGE = (
    "same-vendor audit cannot clear blocking findings; operator review required"
)
_REMEDY = "use an auditor from another family or add an eligible family to the chain"

_sleep = time.sleep

# Failures where the CLI never ran. Every other class started a process, so an
# unknown worktree state is as risky as a changed one.
_NO_WORKTREE_RISK_CODES: frozenset[str] = frozenset(
    {"missing_binary", "missing_key", "auth_preflight_refused"}
)
_AUDITOR_SKIPS: frozenset[str] = frozenset({"auditor_family_unknown", "same_vendor_as_auditor"})


def allow_same_vendor_fallback() -> bool:
    """True when the deprecated ``DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK`` is
    truthy in the process environment. It no longer authorizes anything."""
    raw = os.environ.get(ALLOW_SAME_VENDOR_FALLBACK_ENV, "")
    return raw.strip().lower() in _TRUTHY_ENV_VALUES


def vendor_of(
    harness: str, model: str | None = None, *, families: Mapping[str, str] | None = None
) -> str:
    """Model family behind a harness + model pair, or ``"unknown"``."""
    return resolve_family(harness, model, families) or "unknown"


def is_same_vendor(
    agent_a: str | None,
    agent_b: str | None,
    *,
    model_a: str | None = None,
    model_b: str | None = None,
    families: Mapping[str, str] | None = None,
) -> bool:
    """True when both pairs resolve to the same known family."""
    if not (agent_a and agent_a.strip()) or not (agent_b and agent_b.strip()):
        return False
    family_a = resolve_family(agent_a, model_a, families)
    return family_a is not None and family_a == resolve_family(agent_b, model_b, families)


def same_vendor_as_auditor(
    producer: str | None,
    auditor_agent: str | None,
    *,
    producer_model: str | None = None,
    auditor_model: str | None = None,
    families: Mapping[str, str] | None = None,
) -> bool:
    """Like :func:`is_same_vendor`, but a blank or unknown side counts as the
    same family (fail closed)."""
    if not (producer and producer.strip()) or not (auditor_agent and auditor_agent.strip()):
        return True
    produced = resolve_family(producer, producer_model, families)
    audited = resolve_family(auditor_agent, auditor_model, families)
    return produced is None or audited is None or produced == audited


def same_vendor_refusal_message(
    fallback_agent: str | None, auditor_agent: str | None, *, role: str = "auditor"
) -> str:
    """Fixed redacted refusal message when a producer is not independent."""
    producer = (fallback_agent or "").strip() or "unknown"
    auditor = (
        f"the configured {role} is {auditor_agent.strip()} (the same vendor would write and audit)"
        if auditor_agent and auditor_agent.strip()
        else f"the {role} is unknown (the same vendor could write and audit)"
    )
    return f"fallback to {producer} refused: {auditor}; {_REMEDY}"


def _detect_primary_worktree_changed(result: DispatchResult) -> bool | None:
    """Worktree mutation state: False=unchanged, True=changed, None=unknown."""
    proc = result.subprocess_result
    if proc is None:
        return None
    return getattr(proc, "worktree_changed", None)


def _worktree_refusal(
    verdict: Classification, worktree_changed: bool | None
) -> tuple[str, str] | None:
    """Return ``(refusal_reason, message)`` when worktree state forbids retry/fallback."""
    if worktree_changed is False:
        return None
    if worktree_changed is True:
        return (
            "primary_worktree_changed",
            "fallback refused: the primary may have modified the worktree (changed=true)",
        )
    if verdict.code in _NO_WORKTREE_RISK_CODES:
        return None
    return (
        "primary_worktree_unknown",
        "fallback refused: the primary may have modified the worktree (changed=unknown)",
    )


def _available(executor: BaseExecutor) -> bool:
    probe = getattr(executor, "is_available", None)
    return True if probe is None else bool(probe())


def _hint(executor: BaseExecutor) -> str:
    probe = getattr(executor, "availability_hint", None)
    return probe() if probe is not None else "not available"


def _redacted_result(result: DispatchResult, env: Mapping[str, str] | None) -> DispatchResult:
    proc = result.subprocess_result
    if dataclasses.is_dataclass(proc):
        proc = redact_subprocess_result(proc, env)
    return dataclasses.replace(
        result,
        summary=redact_secrets(result.summary, env),
        model_version=redact_secrets(result.model_version, env) if result.model_version else None,
        raw_response=redact_secrets(result.raw_response, env),
        error=redact_secrets(result.error, env) if result.error else None,
        subprocess_result=proc,
    )


def fallback_harness_for(
    agent_name: str, role: str, *, policy: EffectivePolicy | None = None
) -> str | None:
    """First backup for this primary + role, or None."""
    if role != "implementer":
        return None
    chain = (policy or default_policy()).chain_for(agent_name, agent_name)
    return chain[0].name if chain else None


@dataclass
class Hop:
    """One backup candidate. ``name`` is a harness or worker-profile id."""

    name: str
    model: str | None = None
    executor: BaseExecutor | None = None  # built lazily with get_executor
    harness: str | None = None

    @property
    def harness_name(self) -> str:
        if self.executor is not None:
            return self.executor.agent_name
        return self.harness or self.name

    def build(self) -> BaseExecutor:
        if self.executor is None:
            self.executor = get_executor(self.harness_name)
        return self.executor


class FallbackExecutor(BaseExecutor):
    """Runs ``primary``, then walks the backups on an eligible failure.

    The returned result's ``agent`` is whichever harness produced it, and
    ``fallback`` records why the switch happened (or why it was refused).
    """

    def __init__(
        self,
        primary: BaseExecutor,
        fallback: BaseExecutor | Hop,
        *,
        before_fallback: Callable[[str], object] | None = None,
        auditor_agent: str | None = None,
        auditor_model: str | None = None,
        more: Sequence[Hop] = (),
        goal_auditor: tuple[str, str | None] | None = None,
        policy: EffectivePolicy | None = None,
        primary_name: str | None = None,
    ) -> None:
        first = (
            fallback
            if isinstance(fallback, Hop)
            else Hop(name=fallback.agent_name, executor=fallback)
        )
        self.primary = primary
        self.hops: list[Hop] = [first, *more]
        self.fallback = first.build()
        self.before_fallback = before_fallback
        self.auditor_agent = auditor_agent
        self.auditor_model = auditor_model
        self.goal_auditor = goal_auditor
        self.policy = policy or default_policy()
        self.agent_name = getattr(primary, "agent_name", "") or (primary_name or "")
        self.primary_name = primary_name or self.agent_name
        self.cli_binary = getattr(primary, "cli_binary", None)
        self.capabilities = getattr(primary, "capabilities", BaseExecutor.capabilities)
        self.binary = getattr(primary, "binary", None)

    def is_available(self) -> bool:
        return _available(self.primary) or any(_available(hop.build()) for hop in self.hops)

    def availability_hint(self) -> str:
        return "; fallback ".join([_hint(self.primary), *(_hint(hop.build()) for hop in self.hops)])

    # ── one harness, with its same-model retry budget ──────────────────

    def _attempt(
        self, executor: BaseExecutor, task: DispatchTask, harness: str
    ) -> tuple[DispatchResult, Classification | None, int, tuple[str, str] | None]:
        """Dispatch, retrying within budget. Returns ``(result, verdict,
        attempts, worktree_refusal_that_stopped_a_retry)``."""
        model = task.model or (DEFAULT_MODEL if harness == "gemini" else None)
        result = executor.dispatch(task)
        verdict = classify(result, model=model, harness=harness)
        attempts = 1
        while (
            verdict is not None
            and verdict.eligible
            and attempts - 1 < self.policy.retry_budget(model, verdict.code)
        ):
            refusal = _worktree_refusal(verdict, _detect_primary_worktree_changed(result))
            if refusal is not None:
                return result, verdict, attempts, refusal
            delay = retry_delay(
                result,
                self.policy.retry_after_cap(model),
                default=RETRY_DELAY_SECONDS,
                maximum=MAX_RETRY_DELAY_SECONDS,
            )
            print(f"[fallback] {harness}: {verdict.reason}; retry in {delay}s")
            _sleep(delay)
            result = executor.dispatch(task)
            verdict = classify(result, model=model, harness=harness)
            attempts += 1
        return result, verdict, attempts, None

    # ── records and refusals ───────────────────────────────────────────

    def _record(
        self,
        first: DispatchResult,
        verdict: Classification,
        attempts: int,
        task: DispatchTask,
        hops: list[dict[str, Any]],
    ) -> dict[str, Any]:
        env = task.subprocess_env or None
        harness = self.agent_name
        model = task.model or (DEFAULT_MODEL if harness == "gemini" else None)
        dispatched = [h for h in hops if h["outcome"] == "dispatched"]
        return {
            "primary_agent": harness,
            "fallback_agent": dispatched[-1]["harness"]
            if dispatched
            else self.hops[0].harness_name,
            "fallback_used": bool(dispatched),
            "fallback_refused": False,
            "fallback_reason": redact_secrets(f"{verdict.code}: {verdict.reason}", env),
            "primary_reason": verdict.code,
            "primary_error": redact_secrets(first.error or "(no error string)", env),
            "primary_attempts": attempts,
            "primary_worktree_changed": _detect_primary_worktree_changed(first),
            "lane_closed": verdict.lane_closed,
            "operator_action_required": verdict.operator_action_required,
            "closed_until": verdict.closed_until,
            "primary_model": model,
            "primary_family": resolve_family(harness, model, self.policy.families),
            "hops": hops,
        }

    def _refuse(
        self,
        first: DispatchResult,
        record: dict[str, Any],
        task: DispatchTask,
        refusal_reason: str,
        refusal_message: str,
    ) -> DispatchResult:
        # Fixed redacted log line — never includes stderr or API keys.
        short = refusal_message.split(" | ", 1)[0]
        print(
            f"[fallback] REFUSED {record['primary_agent']} -> {record['fallback_agent']} "
            f"({refusal_reason}): {short}"
        )
        record["fallback_refused"] = True
        record["fallback_refused_reason"] = refusal_reason
        return dataclasses.replace(
            _redacted_result(first, task.subprocess_env or None),
            success=False,
            error=refusal_message,
            fallback=record,
        )

    def _refuse_auth(
        self,
        first: DispatchResult,
        verdict: Classification,
        record: dict[str, Any],
        task: DispatchTask,
    ) -> DispatchResult:
        """A rejected credential or a refused preflight: never switch vendors."""
        reason = redact_secrets(verdict.reason, task.subprocess_env or None)
        if verdict.code == "auth_preflight_refused":
            record["auth_preflight_reason"] = reason
            message = f"{AUTH_PREFLIGHT_ERROR_PREFIX} {reason}"
        else:
            message = reason
        return self._refuse(first, record, task, verdict.code, message)

    # ── candidate eligibility ──────────────────────────────────────────

    def _identity(self, hop: Hop, task: DispatchTask) -> tuple[str, str | None]:
        harness, model = hop.harness_name, hop.model
        if hop.executor is None and hop.harness is None:
            peeked = worker_profiles.peek_worker(task.plan_dir, hop.name)
            if peeked is not None:
                harness, model = peeked.harness, model or peeked.model
                hop.harness = harness
        return harness, model_catalog.resolve_alias(model, task.plan_dir)

    def _skip_reason(
        self,
        hop: Hop,
        harness: str,
        model: str | None,
        task: DispatchTask,
        primary_family: str | None,
        contributors: frozenset[str],
    ) -> tuple[str, str] | None:
        """``(code, message)`` when this candidate may not run."""
        families = self.policy.families
        family = resolve_family(harness, model, families)
        refused = f"fallback to {harness} refused"
        not_run = f"fallback {harness} not run"

        auditors: list[tuple[str, str | None, str | None]] = [
            ("auditor", self.auditor_agent, self.auditor_model)
        ]
        if self.goal_auditor is not None:
            auditors.append(("goal auditor", *self.goal_auditor))
        resolved = [
            (
                role,
                agent,
                resolve_family(agent, agent_model, families) if agent and agent.strip() else None,
            )
            for role, agent, agent_model in auditors
        ]

        if family is not None and family == primary_family:
            return (
                "same_family_as_primary",
                f"{refused}: same family ({family}) as the failed primary",
            )
        for role, agent, audited in resolved:
            if audited is None:
                known = agent if agent and agent.strip() else None
                detail = (
                    f"{refused}: the {role} {known} has an unknown family; {_REMEDY}"
                    if known
                    else same_vendor_refusal_message(harness, None, role=role)
                )
                return "auditor_family_unknown", detail
        if family is None:
            return (
                "unmapped_family",
                f"{refused}: model {model!r} has no mapped family",
            )
        for role, agent, audited in resolved:
            if audited == family:
                return "same_vendor_as_auditor", same_vendor_refusal_message(
                    harness, agent, role=role
                )
        if family in contributors:
            return (
                "contributor_family",
                f"{refused}: family {family} already contributed to this work",
            )
        try:
            worker_profiles.resolve_worker(task.plan_dir, "implementer", hop.name)
        except worker_profiles.WorkerProfileError as exc:
            return "capability", f"{not_run}: {exc}"
        try:
            executor = hop.build()
        except KeyError:
            return "unavailable", f"{not_run}: no registered executor"
        if not _available(executor):
            return "unavailable", f"{not_run}: {_hint(executor)}"
        blocked = usage_routing.blocked_level(self.policy, harness)
        if blocked is not None:
            return f"usage_{blocked}", f"{not_run}: provider usage is at {blocked}"
        if self.before_fallback is not None:
            try:
                self.before_fallback(harness)
            except RuntimeError as exc:  # e.g. supervisor.QuotaExceeded
                return "quota", f"{not_run}: {exc}"
        return None

    # ── dispatch ───────────────────────────────────────────────────────

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        env = task.subprocess_env or None
        harness = self.agent_name
        retry_refusal: tuple[str, str] | None = None

        # Gemini reports its own missing binary; other adapters would raise.
        if harness != "gemini" and not _available(self.primary):
            now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            error = f"{harness} not available: {_hint(self.primary)}"
            first = DispatchResult(
                agent=harness,
                agent_role=task.agent_role,
                iteration=task.iteration,
                started_at=now,
                completed_at=now,
                success=False,
                summary="",
                error=error,
                requested_model=task.model,
            )
            verdict: Classification | None = classification("missing_binary", error)
            attempts = 0
        else:
            first, verdict, attempts, retry_refusal = self._attempt(self.primary, task, harness)
        if verdict is None:
            return first

        hops: list[dict[str, Any]] = []
        if verdict.code in AUTH_CODES:
            record = self._record(first, verdict, attempts, task, hops)
            return self._refuse_auth(first, verdict, record, task)
        if not verdict.eligible:
            return first

        record = self._record(first, verdict, attempts, task, hops)
        refusal = retry_refusal or _worktree_refusal(verdict, record["primary_worktree_changed"])
        if refusal is not None:
            return self._refuse(first, record, task, *refusal)

        provenance = producers.load_provenance(
            task.plan_dir, task.feature_id, families=self.policy.families
        )
        if provenance.state == "incomplete":
            return self._refuse(
                first,
                record,
                task,
                "incomplete_provenance",
                "fallback refused: producer provenance is incomplete: "
                + "; ".join(provenance.problems[:3]),
            )
        return self._walk(first, verdict, attempts, task, provenance.families, env)

    def _walk(
        self,
        first: DispatchResult,
        verdict: Classification,
        attempts: int,
        task: DispatchTask,
        contributors: frozenset[str],
        env: Mapping[str, str] | None,
    ) -> DispatchResult:
        if allow_same_vendor_fallback():
            print(f"[fallback] {ALLOW_SAME_VENDOR_FALLBACK_ENV} is deprecated and has no effect")
        record = self._record(first, verdict, attempts, task, [])
        reason = record["fallback_reason"]
        primary_family = record["primary_family"]
        hops: list[dict[str, Any]] = []
        messages: list[str] = []
        skip_codes: list[str] = []
        last: DispatchResult | None = None

        for hop in self.hops:
            harness, model = self._identity(hop, task)
            entry: dict[str, Any] = {
                "harness": harness,
                "model": model,
                "outcome": "skipped",
                "reason": None,
                "failure_class": None,
            }
            hops.append(entry)
            skip = self._skip_reason(hop, harness, model, task, primary_family, contributors)
            if skip is not None:
                entry["reason"] = skip[0]
                skip_codes.append(skip[0])
                messages.append(redact_secrets(skip[1], env))
                print(f"[fallback] skip {harness}: {skip[0]}")
                continue

            print(f"[fallback] {self.agent_name} -> {harness}: {reason}")
            # Only a gemini hop may see the Gemini key.
            child_env = dict(task.subprocess_env or os.environ)
            if harness != "gemini":
                child_env.pop(API_KEY_ENV, None)
            hop_task = dataclasses.replace(task, model=model, subprocess_env=child_env)
            try:
                result, hop_verdict, _, retry_refusal = self._attempt(
                    hop.build(), hop_task, harness
                )
            except OSError as exc:
                entry["outcome"] = "not_started"
                skip_codes.append("not_started")
                messages.append(
                    f"fallback {harness} failed to start: {redact_secrets(str(exc), env)}"
                )
                continue

            entry["outcome"] = "dispatched"
            last = dataclasses.replace(_redacted_result(result, env), requested_model=model)
            if hop_verdict is None:
                break
            entry["failure_class"] = hop_verdict.code
            detail = last.error or "(no error string)"
            if hop_verdict.code in AUTH_CODES:
                detail = f"{redact_secrets(hop_verdict.reason, env)}: {detail}"
            messages.append(f"fallback {harness} failed: {detail}")
            if not hop_verdict.eligible or retry_refusal is not None:
                break
            if _worktree_refusal(hop_verdict, _detect_primary_worktree_changed(result)):
                break

        record = self._record(first, verdict, attempts, task, hops)
        primary_failed = f"{self.agent_name} failed ({reason}): {record['primary_error']}"
        if last is None:
            refusal_reason = (
                "same_vendor_as_auditor"
                if skip_codes and set(skip_codes) <= _AUDITOR_SKIPS
                else "chain_exhausted"
            )
            return self._refuse(
                first, record, task, refusal_reason, " | ".join([*messages, primary_failed])
            )
        error = None if last.success else " | ".join([primary_failed, *messages])
        return dataclasses.replace(last, error=error, fallback=record)


def with_fallback(
    agent_name: str,
    role: str,
    *,
    before_fallback: Callable[[str], object] | None = None,
    auditor_agent: str | None = None,
    auditor_model: str | None = None,
    goal_auditor: tuple[str, str | None] | None = None,
    policy: EffectivePolicy | None = None,
    primary: BaseExecutor | None = None,
    plan_dir: Any = None,
    primary_name: str | None = None,
) -> FallbackExecutor | None:
    """Build the fallback chain for ``agent_name``, or None when this
    primary / role has no fallback. Raises RuntimeError when no harness in the
    chain can run."""
    if role != "implementer":
        return None
    policy = policy or default_policy()
    primary_name = primary_name or agent_name
    hops: list[Hop] = []
    for spec in policy.chain_for(primary_name, agent_name):
        peeked = worker_profiles.peek_worker(plan_dir, spec.name or "")
        if peeked is None:
            print(f"[fallback] chain entry {spec.name!r} is not a registered worker; skipped")
            continue
        hops.append(Hop(name=spec.name, model=spec.model or peeked.model, harness=peeked.harness))
    if not hops:
        return None
    executor = FallbackExecutor(
        primary if primary is not None else get_executor(agent_name),
        hops[0],
        more=hops[1:],
        before_fallback=before_fallback,
        auditor_agent=auditor_agent,
        auditor_model=auditor_model,
        goal_auditor=goal_auditor,
        policy=policy,
        primary_name=primary_name,
    )
    # A primary passed in by the caller was already found available.
    if primary is None and not executor.is_available():
        raise RuntimeError(f"agent {agent_name!r} not available — {executor.availability_hint()}")
    return executor


def audit_markers(record: dict) -> list[str]:
    """``validation_performed`` lines for the audit envelope."""
    used = "yes" if record.get("fallback_used") else "no"
    changed = record.get("primary_worktree_changed")
    markers = [
        f"primary_agent={record['primary_agent']} fallback_agent={record['fallback_agent']} "
        f"fallback_used={used}",
        f"fallback_reason={record['fallback_reason']}",
        f"primary_attempts={record['primary_attempts']} primary_worktree_changed="
        f"{'unknown' if changed is None else str(changed).lower()}",
        f"primary_error={record['primary_error'][:600]}",
    ]
    if "lane_closed" in record:
        until = record.get("closed_until")
        markers.append(
            f"lane_closed={str(bool(record['lane_closed'])).lower()} "
            f"operator_action_required="
            f"{str(bool(record.get('operator_action_required'))).lower()}"
            + (f" closed_until={until}" if until else "")
        )
    markers.extend(
        f"hop={hop['harness']} model={hop.get('model') or '(harness default)'} "
        f"outcome={hop['outcome']} reason={hop.get('reason') or '-'} "
        f"failure_class={hop.get('failure_class') or '-'}"
        for hop in record.get("hops") or []
    )
    if record.get("fallback_refused"):
        markers.append(
            f"fallback_refused=true "
            f"fallback_refused_reason={record.get('fallback_refused_reason', 'unknown')}"
        )
    if record.get("fallback_refused_reason") == "auth_preflight_refused":
        raw_reason = str(
            record.get("auth_preflight_reason") or record.get("fallback_reason") or "unknown"
        )
        clean_reason = " ".join(raw_reason.split())[:200]
        markers.append(f"auth_preflight=refused reason={clean_reason}")
    # Historical records from before the override was retired.
    if record.get("same_vendor_override") or record.get("same_vendor_audit"):
        markers.append(
            f"same_vendor_override={str(bool(record.get('same_vendor_override'))).lower()} "
            f"same_vendor_audit={str(bool(record.get('same_vendor_audit'))).lower()}"
        )
    return markers


__all__ = [
    "ALLOW_SAME_VENDOR_FALLBACK_ENV",
    "AUTH_FAILURE_ERROR",
    "AUTH_PREFLIGHT_ERROR_PREFIX",
    "FALLBACK_HARNESS",
    "Classification",
    "FallbackExecutor",
    "Hop",
    "MAX_RETRY_DELAY_SECONDS",
    "RETRY_DELAY_SECONDS",
    "SAME_VENDOR_HOLD_MESSAGE",
    "allow_same_vendor_fallback",
    "audit_markers",
    "classify",
    "fallback_harness_for",
    "is_same_vendor",
    "same_vendor_as_auditor",
    "same_vendor_refusal_message",
    "vendor_of",
    "with_fallback",
]

"""Implementer fallback chain (issue #109, M1).

Kept out of the vendor adapters so each executor stays a single-harness
adapter.

Only the implementer role falls back, along the ordered chain of the effective
executor policy (default: gemini -> claude -> codex; claude -> codex ->
gemini; codex -> claude -> gemini). Failure classes and their retry / reroute
rules are in :mod:`dontpanic_orchestrate.failure_classes`. A run where the
model actually answered is the primary result, however unhelpful; the auditor
judges it. Auth refusals never retry and never fall back. Once a failed attempt
may have changed the worktree, whatever its class, nothing further runs, audit
included. A launch that never happened is never credited as the producer.
An adapter that raises stops everything too, unless it raised
:class:`PreLaunchError` and the worktree is known to be unchanged.

Independence is fail closed: a candidate is skipped when it shares a model
family with the failed primary, with either auditor (auditor, goal auditor) or
with any recorded contributor, and an unknown family is never treated as
independent. With the default roles (implementer ``gemini``, auditor
``claude``) a Gemini failure therefore skips ``claude`` and goes to ``codex``.
When no candidate is eligible the dispatch is refused.
Provider usage (:mod:`dontpanic_orchestrate.usage_routing`) is checked before
any dispatch: a primary at ``no_new_work`` or ``paused`` is not called and the
chain is walked instead, such a backup is skipped, and backups are ordered by
measured usage and the lane / role family preference. A primary that is not
blocked is swapped for an eligible backup in a strictly better usage bucket,
and runs itself when none qualifies. Stale or unknown usage never blocks. With
an explicitly empty chain :func:`with_fallback` returns None and
:func:`primary_only` keeps classification and retries without any backup.
``DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK`` is deprecated and authorizes nothing.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import os
import random
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dontpanic_orchestrate import (
    model_catalog,
    producers,
    subprocess_runner,
    usage_routing,
    worker_profiles,
)
from dontpanic_orchestrate.config.executor_policy import DEFAULT_CHAINS
from dontpanic_orchestrate.diagnostic_text import clean_text
from dontpanic_orchestrate.effective_policy import EffectivePolicy, default_policy
from dontpanic_orchestrate.executors import get_executor
from dontpanic_orchestrate.executors.base import (
    BaseExecutor,
    DispatchResult,
    DispatchTask,
    PreLaunchError,
)
from dontpanic_orchestrate.executors.gemini_cli import (
    API_KEY_ENV,
    AUTH_PREFLIGHT_ERROR_PREFIX,
    DEFAULT_MODEL,
)
from dontpanic_orchestrate.executors.result_builder import (
    fingerprint,
    scrub_result,
)
from dontpanic_orchestrate.failure_classes import (
    AUTH_CODES,
    AUTH_FAILURE_ERROR,
    MAX_RETRY_DELAY_SECONDS,
    RETRY_DELAY_SECONDS,
    Classification,
    classification,
    classify,
    retry_after_seconds,
    retry_delay,
)
from dontpanic_orchestrate.model_family import resolve_family, stored_model

FALLBACK_HARNESS: dict[str, str] = {primary: chain[0] for primary, chain in DEFAULT_CHAINS.items()}
"""Deprecated first-hop view of the default chains."""

ALLOW_SAME_VENDOR_FALLBACK_ENV = "DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK"
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes"})
SAME_VENDOR_HOLD_MESSAGE = (
    "same-vendor audit cannot clear blocking findings; operator review required"
)
_REMEDY = "use an auditor from another family or add an eligible family to the chain"

# Seams: tests replace both, so they are deterministic and never wait.
_sleep = time.sleep
_jitter = random.random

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


_TREE_STATES: dict[bool | None, str] = {False: "unchanged", True: "changed", None: "unknown"}
_TREE_CHANGED: dict[str, bool | None] = {state: flag for flag, state in _TREE_STATES.items()}


def _tree_changed(result: DispatchResult) -> bool | None:
    """Worktree mutation state: False=unchanged, True=changed, None=unknown."""
    if result.tree_state is not None:
        return _TREE_CHANGED[result.tree_state]
    return getattr(result.subprocess_result, "worktree_changed", None)


def _observed_changed(result: DispatchResult, observed: bool | None) -> bool | None:
    """Combine the snapshots taken around the adapter call with the runner's.
    An unknown wrapper observation is never replaced by a clean runner flag."""
    proc = result.subprocess_result
    if observed is True or getattr(proc, "worktree_changed", None) is True:
        return True
    if observed is None or proc is None:
        return observed
    return getattr(proc, "worktree_changed", None)


def _effective_cwd(task: DispatchTask) -> DispatchTask:
    """Pin the directory the subprocess would inherit, so it can be snapshotted.
    It stays None (unknown) when it cannot be resolved."""
    if task.cwd is not None:
        return task
    try:
        return dataclasses.replace(task, cwd=Path(os.getcwd()))
    except OSError:
        return task


def tree_guard(changed: bool | None) -> tuple[str, str] | None:
    """THE worktree rule for every non-success: only a tree known to be
    unchanged lets anything else run. Returns ``(state, shown)`` to refuse."""
    if changed is False:
        return None
    return ("unknown", "unknown") if changed is None else ("changed", "true")


def _primary_refusal(changed: bool | None) -> tuple[str, str] | None:
    """``(refusal_reason, message)`` when the primary's tree forbids going on."""
    guard = tree_guard(changed)
    if guard is None:
        return None
    return (
        f"primary_worktree_{guard[0]}",
        f"fallback refused: the primary may have modified the worktree (changed={guard[1]})",
    )


class _AdapterRaised(Exception):
    """An adapter raised, and "never launched, tree unchanged" is not proven."""

    def __init__(self, cause: Exception, worktree_changed: bool | None) -> None:
        super().__init__(type(cause).__name__)
        self.cause = cause
        self.worktree_changed = worktree_changed

    def describe(self, env: Mapping[str, str] | None = None) -> str:
        """Exception text can quote the provider: only its type and a fingerprint."""
        return f"{type(self.cause).__name__} ({fingerprint(str(self.cause))})"


class _TreeRefused(Exception):
    """The pre-launch guard refused: nothing was launched."""

    def __init__(self, changed: bool | None) -> None:
        super().__init__(_TREE_STATES[changed])
        self.changed = changed


def _available(executor: BaseExecutor) -> bool:
    probe = getattr(executor, "is_available", None)
    return True if probe is None else bool(probe())


def _hint(executor: BaseExecutor) -> str:
    probe = getattr(executor, "availability_hint", None)
    return probe() if probe is not None else "not available"


# Our own composed messages (never provider text, which only ever appears as
# ``failure_line``) still lose secret shapes and local paths.
_clean = clean_text


def scrub_diagnostic(text: str) -> str:
    """Secrets and local paths out of one of our own messages."""
    return _clean(text)


def _redacted_result(result: DispatchResult, env: Mapping[str, str] | None) -> DispatchResult:
    return scrub_result(result, env)


def _ours(result: DispatchResult, error: str | None) -> DispatchResult:
    """``result`` with one of our own messages as its error."""
    return dataclasses.replace(result, error=error, error_local=True)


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
        fallback: BaseExecutor | Hop | None,
        *,
        before_fallback: Callable[[str], object] | None = None,
        auditor_agent: str | None = None,
        auditor_model: str | None = None,
        more: Sequence[Hop] = (),
        goal_auditor: tuple[str, str | None] | None = None,
        policy: EffectivePolicy | None = None,
        primary_name: str | None = None,
        lane: str | None = None,
    ) -> None:
        first = (
            fallback
            if fallback is None or isinstance(fallback, Hop)
            else Hop(name=fallback.agent_name, executor=fallback)
        )
        self.primary = primary
        self.hops: list[Hop] = [] if first is None else [first, *more]
        self.fallback = None if first is None else first.build()
        self.lane = lane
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
        # The tree as it was when this dispatch began; every launch of the
        # dispatch is compared against it.
        self._baseline: Any = None

    def is_available(self) -> bool:
        return _available(self.primary) or any(_available(hop.build()) for hop in self.hops)

    def availability_hint(self) -> str:
        return "; fallback ".join([_hint(self.primary), *(_hint(hop.build()) for hop in self.hops)])

    # ── one harness, with its same-model retry budget ──────────────────

    def _observed(self, task: DispatchTask) -> bool | None:
        """The tree now, against the dispatch's original baseline."""
        return subprocess_runner._worktree_changed(
            self._baseline, subprocess_runner._snapshot_worktree(_effective_cwd(task).cwd)
        )

    def _dispatch_one(
        self, executor: BaseExecutor, task: DispatchTask, attempts: int
    ) -> DispatchResult:
        """One adapter call: guarded immediately before the launch, and checked
        after every non-success, returned or raised, always against the
        dispatch's original baseline. A raised exception propagates unchanged
        only when it is a first-attempt pre-launch failure on an unchanged
        tree."""
        task = _effective_cwd(task)

        def observed() -> bool | None:
            return self._observed(task)

        current = observed()
        if tree_guard(current) is not None:
            raise _TreeRefused(current)
        try:
            # The adapter may do setup first, so the baseline goes with it.
            with subprocess_runner.launch_baseline(self._baseline):
                result = scrub_result(executor.dispatch(task), task.subprocess_env or None)
        except subprocess_runner.LaunchRefused as refused:
            raise _TreeRefused(refused.changed) from refused
        except Exception as exc:
            changed = observed()
            if isinstance(exc, PreLaunchError) and attempts == 0 and tree_guard(changed) is None:
                raise
            raise _AdapterRaised(exc, changed) from exc
        if result.success:
            return result
        changed = _observed_changed(result, observed())
        return dataclasses.replace(result, tree_state=_TREE_STATES[changed])

    def _attempt(
        self,
        executor: BaseExecutor,
        task: DispatchTask,
        harness: str,
        reported: list[str] | None = None,
        vet: Callable[[DispatchResult], tuple[str, str] | None] | None = None,
    ) -> tuple[DispatchResult, Classification | None, int, _TreeRefused | None]:
        """Dispatch, retrying within budget. Returns ``(result, verdict,
        attempts, late_change)``. ``late_change`` is set when the tree moved, or
        became unreadable, after the returned attempt finished: that attempt
        keeps its own tree state and the change belongs to no producer.
        ``reported`` collects the model each attempt says it ran. A result
        ``vet`` objects to is never retried. A throttle that names no
        ``Retry-After`` has its own budget and backs off exponentially."""
        seen = [] if reported is None else reported
        model = task.model or (DEFAULT_MODEL if harness == "gemini" else None)
        # A key supplied only to the child is redacted from the reason too.
        env = task.subprocess_env or None
        result = self._dispatch_one(executor, task, 0)
        seen.extend(result.identity_models)
        verdict = classify(result, model=model, harness=harness, subprocess_env=env)
        attempts = 1
        # Once one attempt named no delay, the backoff budget bounds the total.
        named_delay = retry_after_seconds(result, env) is not None
        while (
            verdict is not None
            and verdict.eligible
            and (vet is None or vet(result) is None)
            and attempts - 1
            < self.policy.retry_budget(model, verdict.code, retry_after=named_delay)
            and usage_routing.blocked_level(self.policy, harness) != "paused"
        ):
            # The attempt's own change: the caller refuses on its tree state.
            if tree_guard(_tree_changed(result)) is not None:
                break
            delay = retry_delay(
                result,
                self.policy.retry_after_cap(model),
                default=RETRY_DELAY_SECONDS,
                maximum=MAX_RETRY_DELAY_SECONDS,
                attempt=attempts - 1,
                jitter=_jitter(),
                subprocess_env=env,
            )
            print(f"[fallback] {harness}: class={verdict.code}; retry in {delay:.1f}s")
            _sleep(delay)
            current = self._observed(task)
            if tree_guard(current) is not None:
                return result, verdict, attempts, _TreeRefused(current)
            # The provider may have been paused while we waited.
            if usage_routing.blocked_level(self.policy, harness) == "paused":
                print(f"[fallback] {harness}: paused during backoff; retry skipped")
                break
            try:
                result = self._dispatch_one(executor, task, attempts)
            except _TreeRefused as refused:
                # The tree moved before the retry launched: nothing further.
                return result, verdict, attempts, refused
            seen.extend(result.identity_models)
            verdict = classify(result, model=model, harness=harness, subprocess_env=env)
            named_delay = named_delay and retry_after_seconds(result, env) is not None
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
        if hops:
            first_candidate = hops[0]["harness"]
        else:
            first_candidate = self.hops[0].harness_name if self.hops else "(none)"
        return {
            "primary_agent": harness,
            "fallback_agent": dispatched[-1]["harness"] if dispatched else first_candidate,
            "fallback_used": bool(dispatched),
            "fallback_refused": False,
            "fallback_reason": _clean(f"{verdict.code}: {verdict.reason}", env),
            "primary_reason": verdict.code,
            # The fixed failure line or one of our own messages. Cleaned anyway:
            # a key known only through the task's child env must not persist.
            "primary_error": _clean(first.error or "(no error string)", env),
            "primary_attempts": attempts,
            "primary_worktree_changed": _tree_changed(first),
            # Includes every attempted backup, not only the primary.
            "lane_closed": verdict.lane_closed or any(h.get("lane_closed") for h in hops),
            "operator_action_required": verdict.operator_action_required
            or any(h.get("operator_action_required") for h in hops),
            "closed_until": verdict.closed_until
            or next((h["closed_until"] for h in hops if h.get("closed_until")), None),
            "primary_model": stored_model(model),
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
        short = _clean(refusal_message, task.subprocess_env or None).split(" | ", 1)[0]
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
            error_local=True,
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
        reason = _clean(verdict.reason, task.subprocess_env or None)
        if verdict.code == "auth_preflight_refused":
            record["auth_preflight_reason"] = reason
            message = f"{AUTH_PREFLIGHT_ERROR_PREFIX} {reason}"
        else:
            message = reason
        return self._refuse(first, record, task, verdict.code, message)

    def _refuse_raised(self, task: DispatchTask, raised: _AdapterRaised) -> DispatchResult:
        """The primary adapter raised after it may have launched."""
        detail = raised.describe(task.subprocess_env or None)
        message = (
            f"fallback refused: {self.agent_name} raised and may have modified the "
            f"worktree | {detail}"
        )
        first = dataclasses.replace(
            self._not_dispatched(task, message),
            tree_state=_TREE_STATES[raised.worktree_changed],
        )
        verdict = Classification("adapter_raised", detail, eligible=False)
        record = self._record(first, verdict, 1, task, [])
        record["primary_worktree_changed"] = raised.worktree_changed
        record["unattributed_mutation"] = True
        return self._refuse(first, record, task, "primary_adapter_raised", message)

    def _refuse_unlaunched(self, task: DispatchTask, refused: _TreeRefused) -> DispatchResult:
        """The guard refused the primary: nothing ran, so whatever moved the
        tree (or may have) is nobody's known work."""
        state = _TREE_STATES[refused.changed]
        message = f"{self.agent_name} not dispatched: the worktree state is {state}"
        first = dataclasses.replace(self._not_dispatched(task, message), tree_state=state)
        verdict = Classification(f"worktree_{state}", message, eligible=False)
        record = self._record(first, verdict, 0, task, [])
        record["primary_worktree_changed"] = refused.changed
        record["unattributed_mutation"] = True
        return self._refuse(first, record, task, f"primary_worktree_{state}", message)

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
        primary_families: frozenset[str],
        contributors: frozenset[str],
        blocked: str | None,
    ) -> tuple[str, str] | None:
        """``(code, message)`` when this candidate may not run."""
        conflict = self._family_conflict(harness, model, primary_families, contributors)
        if conflict is not None:
            return conflict
        return self._cannot_run(hop, harness, task, blocked)

    def _family_conflict(
        self,
        harness: str,
        model: str | None,
        primary_families: frozenset[str],
        contributors: frozenset[str],
    ) -> tuple[str, str] | None:
        """THE independence exclusions, for a requested and a reported model."""
        families = self.policy.families
        family = resolve_family(harness, model, families)
        refused = f"fallback to {harness} refused"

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

        if family is not None and family in primary_families:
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
                f"{refused}: model {stored_model(model)!r} has no mapped family",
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
        return None

    def _identity_conflict(
        self,
        run: DispatchResult,
        harness: str,
        requested: str | None,
        primary_families: frozenset[str],
        contributors: frozenset[str],
    ) -> tuple[str, str] | None:
        """Why what a backup run reports about itself is not admissible: no
        evidence, an excluded or unknown family, or one that contradicts the
        requested model."""
        models = run.identity_models
        refused = f"fallback to {harness} refused"
        if not models:
            ran = run.subprocess_result is not None and not producers.launch_failed(run)
            # Every launched backup needs the evidence, failed or not, whatever
            # its harness and whatever the tree looks like: without it nothing
            # is retried and the walk stops.
            if run.success or ran:
                return "identity_missing", f"{refused}: it reported no model"
            return None
        for model in models:
            conflict = self._family_conflict(harness, model, primary_families, contributors)
            if conflict is not None:
                return conflict
        expected = resolve_family(harness, requested, self.policy.families)
        if any(resolve_family(harness, m, self.policy.families) != expected for m in models):
            return "identity_contradictory", f"{refused}: reported models contradict the request"
        return None

    def _cannot_run(
        self, hop: Hop, harness: str, task: DispatchTask, blocked: str | None
    ) -> tuple[str, str] | None:
        """Why an independent candidate still cannot be dispatched."""
        not_run = f"fallback {harness} not run"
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
        if blocked is not None:
            return f"usage_{blocked}", f"{not_run}: provider usage is at {blocked}"
        if self.before_fallback is not None:
            try:
                self.before_fallback(harness)
            except RuntimeError as exc:  # e.g. supervisor.QuotaExceeded
                return "quota", f"{not_run}: {exc}"
        return None

    # ── dispatch ───────────────────────────────────────────────────────

    def _not_dispatched(self, task: DispatchTask, error: str) -> DispatchResult:
        now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return DispatchResult(
            agent=self.agent_name,
            agent_role=task.agent_role,
            iteration=task.iteration,
            started_at=now,
            completed_at=now,
            success=False,
            summary="",
            error=error,
            error_local=True,
            requested_model=task.model,
            # No adapter was called, so nothing can have written.
            tree_state=_TREE_STATES[False],
        )

    def _primary_families(
        self, task: DispatchTask, reported: Sequence[str]
    ) -> frozenset[str] | None:
        """Families of the requested model and of every model any primary
        attempt reported, or None when one of them is unknown."""
        harness = self.agent_name
        models = [task.model or (DEFAULT_MODEL if harness == "gemini" else None), *reported]
        families = {resolve_family(harness, model, self.policy.families) for model in models}
        return None if None in families else frozenset(families)

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        env = task.subprocess_env or None
        harness = self.agent_name
        late: _TreeRefused | None = None
        reported: list[str] = []
        blocked = usage_routing.blocked_level(self.policy, harness)
        verdict: Classification | None
        self._baseline = subprocess_runner._snapshot_worktree(_effective_cwd(task).cwd)

        if blocked is not None:
            reason = f"{harness} provider usage is at {blocked}"
            first = self._not_dispatched(task, f"{harness} not dispatched: {reason}")
            verdict = Classification(f"usage_{blocked}", reason, eligible=True)
            attempts = 0
        # Gemini reports its own missing binary; other adapters would raise.
        elif harness != "gemini" and not _available(self.primary):
            error = f"{harness} not available: {_hint(self.primary)}"
            first = self._not_dispatched(task, error)
            verdict = classification("missing_binary", error)
            attempts = 0
        else:
            swapped = self._swap_deprioritized(task, env)
            if swapped is not None:
                return swapped
            try:
                first, verdict, attempts, late = self._attempt(
                    self.primary, task, harness, reported
                )
            except _AdapterRaised as raised:
                return self._refuse_raised(task, raised)
            except _TreeRefused as refused:
                return self._refuse_unlaunched(task, refused)
        if verdict is None:
            return _redacted_result(first, env)

        record = self._record(first, verdict, attempts, task, [])
        if producers.unattributed_mutation(first):
            record["unattributed_mutation"] = True
        if verdict.code in AUTH_CODES:
            return self._refuse_auth(first, verdict, record, task)
        if late is not None:
            state = _TREE_STATES[late.changed]
            record["primary_worktree_changed"] = late.changed
            record["unattributed_mutation"] = True
            return self._refuse(
                first,
                record,
                task,
                f"primary_worktree_{state}",
                f"fallback refused: the worktree state is {state} after the backoff, "
                f"before a retry of {harness}",
            )
        # Before eligibility: a class that is never rerouted must not carry a
        # dirty or unknown tree to the auditor either.
        refusal = _primary_refusal(record["primary_worktree_changed"])
        if refusal is not None:
            code, message = refusal
            if not verdict.eligible:
                # Nothing was going to be rerouted: keep what actually failed.
                message = f"{message} | {record['primary_error']}"
            return self._refuse(first, record, task, code, message)
        if not verdict.eligible:
            return _redacted_result(first, env)
        if not self.hops:
            # No backup is configured: report the primary failure and its
            # disposition. A usage block means the primary was never called.
            if blocked is not None:
                return self._refuse(first, record, task, verdict.code, first.error or "")
            return dataclasses.replace(_redacted_result(first, env), fallback=record)

        primary_families = self._primary_families(task, reported)
        if primary_families is None:
            return self._refuse(
                first,
                record,
                task,
                "primary_family_unknown",
                "fallback refused: the primary's model family is unknown, so no backup can "
                "be shown independent; map it in executor_policy.families | "
                f"{record['primary_error']}",
            )

        provenance = producers.load_provenance(
            task.plan_dir, task.feature_id, families=self.policy.families
        )
        if provenance.state == "incomplete":
            return self._refuse(
                first,
                record,
                task,
                "incomplete_provenance",
                _clean(
                    "fallback refused: producer provenance is incomplete: "
                    + "; ".join(provenance.problems[:3]),
                    env,
                ),
            )
        return self._walk(
            first, verdict, attempts, task, primary_families, provenance.families, env
        )

    def _swap_deprioritized(
        self, task: DispatchTask, env: Mapping[str, str] | None
    ) -> DispatchResult | None:
        """Technical Lock B4: before calling a primary, prefer an eligible
        backup in a strictly better usage bucket. None keeps the primary."""
        harness = self.agent_name
        level, better = usage_routing.better_harnesses(
            self.policy, harness, [self._identity(hop, task)[0] for hop in self.hops]
        )
        if not better:
            return None
        primary_families = self._primary_families(task, [])
        provenance = producers.load_provenance(
            task.plan_dir, task.feature_id, families=self.policy.families
        )
        # Either one means no backup can be shown independent.
        if primary_families is None or provenance.state == "incomplete":
            return None
        reason = f"{harness} provider usage is {level} and a backup is in a better bucket"
        first = self._not_dispatched(task, f"{harness} not dispatched: {reason}")
        verdict = Classification(f"usage_{level}", reason, eligible=True)
        return self._walk(
            first, verdict, 0, task, primary_families, provenance.families, env, only=better
        )

    def _walk(
        self,
        first: DispatchResult,
        verdict: Classification,
        attempts: int,
        task: DispatchTask,
        primary_families: frozenset[str],
        contributors: frozenset[str],
        env: Mapping[str, str] | None,
        *,
        only: frozenset[str] | None = None,
    ) -> DispatchResult | None:
        """Walk the backups. ``only`` marks an optional usage swap limited to
        those harnesses: it returns None when none of them ran and the tree is
        not known to have changed."""
        if allow_same_vendor_fallback():
            print(f"[fallback] {ALLOW_SAME_VENDOR_FALLBACK_ENV} is deprecated and has no effect")
        reason = self._record(first, verdict, attempts, task, [])["fallback_reason"]
        hops: list[dict[str, Any]] = []
        messages: list[str] = []
        # Our own skip messages, which may be persisted. ``messages`` may not:
        # it quotes the providers.
        notes: list[str] = []
        skip_codes: list[str] = []
        last: DispatchResult | None = None
        # Set when the tree may have changed around a failed launch or a raise.
        mutation: tuple[str, str] | None = None  # (refusal_reason, message)
        # Set when a backup's result forbids anything further, audit included.
        stopped: tuple[str, str] | None = None  # (refusal_reason, message)
        # Set when a conflicting backup reported success: its work landed.
        conflict_landed = False

        candidates = []
        for hop in self.hops:
            harness, model = self._identity(hop, task)
            if only is not None and harness not in only:
                continue
            family = resolve_family(harness, model, self.policy.families)
            candidates.append(((hop, harness, model), harness, family))
        ordered = usage_routing.order_backups(
            self.policy, candidates, role="implementer", lane=self.lane
        )

        # The snapshot only orders the walk; admission is read per candidate.
        for (hop, harness, model), _ in ordered:
            entry: dict[str, Any] = {
                "harness": harness,
                "model": model,
                "outcome": "skipped",
                "reason": None,
                "failure_class": None,
            }
            hops.append(entry)
            # An earlier hop may have run long enough for usage to move.
            blocked = usage_routing.blocked_level(self.policy, harness)
            skip = self._skip_reason(
                hop, harness, model, task, primary_families, contributors, blocked
            )
            if skip is not None:
                entry["reason"] = skip[0]
                skip_codes.append(skip[0])
                messages.append(_clean(skip[1], env))
                notes.append(messages[-1])
                print(f"[fallback] skip {harness}: {skip[0]}")
                continue

            print(f"[fallback] {self.agent_name} -> {harness}: {reason}")
            # Only a gemini hop may see the Gemini key.
            inherited = task.child_env()
            child_env = dict(os.environ if inherited is None else inherited)
            if harness != "gemini":
                child_env.pop(API_KEY_ENV, None)
            # explicit_env: an emptied environment must not read as "inherit".
            hop_task = dataclasses.replace(
                task, model=model, subprocess_env=child_env, explicit_env=True
            )
            def vet(
                run: DispatchResult, name: str = harness, requested: str | None = model
            ) -> tuple[str, str] | None:
                return self._identity_conflict(
                    run, name, requested, primary_families, contributors
                )

            try:
                result, hop_verdict, hop_attempts, late = self._attempt(
                    hop.build(), hop_task, harness, vet=vet
                )
            except PreLaunchError as exc:  # proven: not launched, tree unchanged
                entry["outcome"] = "not_started"
                skip_codes.append("not_started")
                messages.append(
                    f"fallback {harness} failed to start: "
                    f"{type(exc).__name__} ({fingerprint(str(exc))})"
                )
                continue
            except _AdapterRaised as raised:
                entry["outcome"] = "raised"
                entry["worktree_changed"] = raised.worktree_changed
                mutation = (
                    "fallback_adapter_raised",
                    f"fallback refused: {harness} raised and may have modified the worktree",
                )
                messages.append(f"{mutation[1]}: {raised.describe(env)}")
                break
            except _TreeRefused as refused:
                state = _TREE_STATES[refused.changed]
                entry["outcome"] = "not_started"
                entry["worktree_changed"] = refused.changed
                mutation = (
                    f"fallback_worktree_{state}",
                    f"fallback refused: the worktree state is {state} before launching {harness}",
                )
                messages.append(mutation[1])
                break

            if late is not None:
                # The hop ran (and passed ``vet``); the later change is not its.
                state = _TREE_STATES[late.changed]
                entry["outcome"] = "dispatched"
                entry["failure_class"] = hop_verdict.code
                entry["lane_closed"] = hop_verdict.lane_closed
                entry["operator_action_required"] = hop_verdict.operator_action_required
                entry["closed_until"] = hop_verdict.closed_until
                entry["worktree_changed"] = late.changed
                last = dataclasses.replace(_redacted_result(result, env), requested_model=model)
                mutation = (
                    f"fallback_worktree_{state}",
                    f"fallback refused: the worktree state is {state} after the backoff, "
                    f"before a retry of {harness}",
                )
                messages.append(mutation[1])
                break

            # Admission judged the requested model; what actually ran is judged
            # here, before the result is accepted.
            conflict = vet(result)
            # A failure that already stops everything keeps its own reason; its
            # work still has no verified producer.
            if (
                conflict is not None
                and conflict[0] == "identity_missing"
                and not result.success
                and hop_verdict is not None
                and (hop_verdict.code in AUTH_CODES or _tree_changed(result) is not False)
            ):
                if _tree_changed(result) is not False:
                    entry["identity_unverified"] = True
                conflict = None
            if conflict is not None:
                entry["outcome"] = "dispatched"
                entry["reason"] = f"reported_{conflict[0]}"
                if hop_verdict is not None:
                    entry["failure_class"] = hop_verdict.code
                    entry["lane_closed"] = hop_verdict.lane_closed
                    entry["operator_action_required"] = hop_verdict.operator_action_required
                    entry["closed_until"] = hop_verdict.closed_until
                if not result.success and _tree_changed(result) is not False:
                    entry["worktree_changed"] = _tree_changed(result)
                last = dataclasses.replace(_redacted_result(result, env), requested_model=model)
                conflict_landed = result.success
                if hop_verdict is not None:
                    messages.append(f"fallback {harness} failed: {last.error or '(no error)'}")
                stopped = (
                    "fallback_identity_conflict",
                    f"fallback refused: {harness} reported a model that is not admissible "
                    f"({conflict[0]})",
                )
                messages.append(stopped[1])
                break

            # The guard runs on every non-success, before anything else may.
            changed = False if result.success else _tree_changed(result)
            guard = tree_guard(changed)
            # No provider process: a failed launch (a retry counts too, unless
            # its tree is clean) or a returned preflight failure that wrote.
            never_ran = not result.success and (
                (producers.launch_failed(result) and (hop_attempts == 1 or guard is not None))
                or (result.subprocess_result is None and guard is not None)
            )
            if never_ran:
                entry["outcome"] = "not_started"
                skip_codes.append("not_started")
                if hop_verdict is not None:
                    entry["failure_class"] = hop_verdict.code
                    entry["lane_closed"] = hop_verdict.lane_closed
                    entry["operator_action_required"] = hop_verdict.operator_action_required
                detail = result.error or "(no error string)"
                messages.append(f"fallback {harness} failed to start: {detail}")
                if guard is None:
                    continue
                entry["worktree_changed"] = changed
                mutation = (
                    f"fallback_worktree_{guard[0]}",
                    f"fallback refused: the worktree may have changed while starting {harness} "
                    f"(changed={guard[1]})",
                )
                messages.append(mutation[1])
                break

            entry["outcome"] = "dispatched"
            last = dataclasses.replace(_redacted_result(result, env), requested_model=model)
            if hop_verdict is None:
                break
            entry["failure_class"] = hop_verdict.code
            entry["lane_closed"] = hop_verdict.lane_closed
            entry["operator_action_required"] = hop_verdict.operator_action_required
            entry["closed_until"] = hop_verdict.closed_until
            detail = last.error or "(no error string)"
            if hop_verdict.code in AUTH_CODES:
                detail = f"{_clean(hop_verdict.reason, env)}: {detail}"
            messages.append(f"fallback {harness} failed: {detail}")
            if guard is not None:
                entry["worktree_changed"] = changed
            if hop_verdict.code in AUTH_CODES:
                if hop_verdict.code == "auth_preflight_refused":
                    entry["auth_preflight_reason"] = _clean(hop_verdict.reason, env)
                stopped = (hop_verdict.code, f"fallback refused: {harness} authentication failed")
                break
            if guard is not None:
                stopped = (
                    f"fallback_worktree_{guard[0]}",
                    f"fallback refused: {harness} may have modified the worktree "
                    f"(changed={guard[1]})",
                )
                break
            if not hop_verdict.eligible:
                break

        record = self._record(first, verdict, attempts, task, hops)
        record["notes"] = notes
        if any(h.get("identity_unverified") for h in hops):
            record["unattributed_mutation"] = True
        primary_failed = f"{self.agent_name} failed ({reason}): {record['primary_error']}"
        if mutation is not None:
            # Also when an earlier backup ran: nothing may go on to audit.
            # That hop returned no result of a run, so nobody can be named as
            # the writer: the producer ledger records it apart from any result.
            if hops[-1]["worktree_changed"]:
                record["worktree_changed"] = True
            record["unattributed_mutation"] = True
            return self._refuse(
                last or first,
                record,
                task,
                mutation[0],
                " | ".join([*messages, primary_failed]),
            )
        if stopped is not None and last is not None:
            if stopped[0] == "fallback_identity_conflict":
                record["identity_conflict"] = True
                record["conflict_landed"] = conflict_landed
            if hops[-1].get("worktree_changed"):
                record["worktree_changed"] = True
            if hops[-1].get("auth_preflight_reason"):
                record["auth_preflight_reason"] = hops[-1]["auth_preflight_reason"]
            return self._refuse(
                last,
                record,
                task,
                stopped[0],
                " | ".join([stopped[1], primary_failed, *messages]),
            )
        if last is None:
            if only is not None:
                print(f"[fallback] no better backup qualifies; keeping {self.agent_name}")
                return None
            if verdict.code.startswith("usage_"):
                refusal_reason = verdict.code
            elif skip_codes and set(skip_codes) <= _AUDITOR_SKIPS:
                refusal_reason = "same_vendor_as_auditor"
            else:
                refusal_reason = "chain_exhausted"
            return self._refuse(
                first, record, task, refusal_reason, " | ".join([*messages, primary_failed])
            )
        error = None if last.success else " | ".join([primary_failed, *messages])
        return dataclasses.replace(_ours(last, error), fallback=record)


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
    lane: str | None = None,
) -> FallbackExecutor | None:
    """Build the fallback chain for ``agent_name``, or None for a
    non-implementer or an empty chain (no entry, ``[]``, or no registered
    backup). Raises RuntimeError when no harness in the chain can run."""
    if role != "implementer":
        return None
    policy = policy or default_policy()
    primary_name = primary_name or agent_name
    if primary_name not in policy.chains and agent_name not in policy.chains:
        return None
    hops: list[Hop] = []
    for spec in policy.chain_for(primary_name, agent_name):
        peeked = worker_profiles.peek_worker(plan_dir, spec.name or "")
        if peeked is None:
            line = f"[fallback] chain entry {spec.name!r} is not a registered worker; skipped"
            print(_clean(line))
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
        lane=lane,
    )
    # A primary passed in by the caller was already found available.
    if primary is None and not executor.is_available():
        raise RuntimeError(f"agent {agent_name!r} not available — {executor.availability_hint()}")
    return executor


def primary_only(
    agent_name: str,
    role: str,
    primary: BaseExecutor,
    *,
    policy: EffectivePolicy | None = None,
    primary_name: str | None = None,
) -> FallbackExecutor | None:
    """Usage check, classification and same-model retries with no backup, for
    an implementer whose chain entry is empty. None when it has no entry."""
    policy = policy or default_policy()
    primary_name = primary_name or agent_name
    if role != "implementer" or not {primary_name, agent_name} & set(policy.chains):
        return None
    return FallbackExecutor(primary, None, policy=policy, primary_name=primary_name)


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
        # Provider text is never persisted, only its fingerprint.
        f"primary_error={fingerprint(record['primary_error'])}",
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
        f"hop={hop['harness']} model={stored_model(hop.get('model')) or '(harness default)'} "
        f"outcome={hop['outcome']} reason={hop.get('reason') or '-'} "
        f"failure_class={hop.get('failure_class') or '-'}"
        + (" lane_closed=true" if hop.get("lane_closed") else "")
        + (" operator_action_required=true" if hop.get("operator_action_required") else "")
        for hop in record.get("hops") or []
    )
    if record.get("worktree_changed"):
        markers.append("fallback_worktree_changed=true")
    if record.get("unattributed_mutation"):
        markers.append("producer_provenance=incomplete reason=unattributed_worktree_mutation")
    if record.get("identity_conflict"):
        markers.append("producer_provenance=incomplete reason=backup_identity_conflict")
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
    return [_clean(m) for m in markers]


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
    "primary_only",
    "same_vendor_as_auditor",
    "same_vendor_refusal_message",
    "scrub_diagnostic",
    "tree_guard",
    "vendor_of",
    "with_fallback",
]

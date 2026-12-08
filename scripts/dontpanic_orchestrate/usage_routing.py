"""Swap rules over provider usage, and the local-model gate (M1, v0).

Enforced in dispatch (stale or unknown usage never blocks):

* an implementer primary or backup whose provider is at ``no_new_work`` or
  ``paused`` is not called (:func:`blocked_level`), and a paused provider gets
  no same-model retry;
* backups are ordered by usage and family preference (:func:`order_backups`);
* an implementer primary is swapped for an eligible backup in a strictly better
  bucket (:func:`better_harnesses`), and runs itself when none qualifies;
* a pinned auditor or goal auditor at those levels is refused, never
  reassigned (:func:`usage_refusal`);
* once ``providers.local`` is configured, a local (``ollama``) role dispatch
  needs ``gate_profile: strict``, an allowed role, the role's capabilities and
  a ``kind`` that has an executor.

:func:`evaluate_role` backs the read-only view.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypeVar

from dontpanic_orchestrate.config.executor_policy import READ_ONLY_PROVIDERS
from dontpanic_orchestrate.config.worker_profiles import harness_missing_capabilities_for_role
from dontpanic_orchestrate.effective_policy import EffectivePolicy, resolve_effective_policy
from dontpanic_orchestrate.usage_status import ProviderUsage, read_usage

Level = Literal["normal", "prefer_next", "no_new_work", "paused", "unknown", "stale"]

T = TypeVar("T")

LOCAL_HARNESS = "ollama"
_PROVIDER_FOR_HARNESS = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "gemini",
    LOCAL_HARNESS: "local",
}
_PROVIDER_FOR_FAMILY = {
    "anthropic": "claude",
    "openai": "codex",
    "google": "gemini",
    "local": "local",
    "xai": "grokbot",
}
BLOCKING_LEVELS: frozenset[str] = frozenset({"no_new_work", "paused"})
# Not-preferred order. Unknown and stale sit behind every measured provider.
_RANK = {"normal": 0, "prefer_next": 1, "unknown": 2, "stale": 2}


def provider_for_harness(harness: str) -> str | None:
    return _PROVIDER_FOR_HARNESS.get(harness)


def level_for(usage: ProviderUsage, thresholds: Mapping[str, float]) -> Level:
    """A stale or unknown percent is never acted on."""
    if usage.state != "ok" or usage.percent is None:
        return "stale" if usage.state == "stale" else "unknown"
    if usage.percent >= thresholds["pause"]:
        return "paused"
    if usage.percent >= thresholds["no_new_work"]:
        return "no_new_work"
    if usage.percent >= thresholds["prefer_next"]:
        return "prefer_next"
    return "normal"


def blocked_level(policy: EffectivePolicy, harness: str) -> str | None:
    """``no_new_work`` / ``paused`` when this harness may take no new work."""
    provider = provider_for_harness(harness)
    if provider is None:
        return None
    level = level_for(read_usage(policy)[provider], policy.thresholds_for(provider))
    return level if level in BLOCKING_LEVELS else None


def better_harnesses(
    policy: EffectivePolicy, primary: str, backups: Sequence[str]
) -> tuple[Level, frozenset[str]]:
    """``(primary level, backups in a strictly better bucket)`` from one usage
    snapshot. Buckets are normal, prefer_next, then unknown/stale. No backup is
    better for an unmetered or blocked primary (the caller handles blocked)."""
    usage = read_usage(policy)

    def level(harness: str) -> Level:
        provider = provider_for_harness(harness)
        if provider is None:
            return "unknown"
        return level_for(usage[provider], policy.thresholds_for(provider))

    current = level(primary)
    if provider_for_harness(primary) is None or current in BLOCKING_LEVELS:
        return current, frozenset()
    return current, frozenset(
        h for h in backups if level(h) in _RANK and _RANK[level(h)] < _RANK[current]
    )


def order_backups(
    policy: EffectivePolicy,
    candidates: Sequence[tuple[T, str, str | None]],
    *,
    role: str,
    lane: str | None = None,
) -> list[tuple[T, str | None]]:
    """Order ``(item, harness, family)`` backups from one usage snapshot and
    return ``(item, blocking_level)`` pairs.

    Dispatchable ones sort by usage (normal, prefer_next, unknown/stale), then
    by the lane / role family preference, then configured order. Blocked ones
    can only be skipped; they lead so the record says why.
    """
    usage = read_usage(policy)
    preferred = policy.preference_for(role, lane)

    def level(harness: str) -> Level:
        provider = provider_for_harness(harness)
        if provider is None:
            return "unknown"
        return level_for(usage[provider], policy.thresholds_for(provider))

    def key(candidate: tuple[T, str, str | None]) -> tuple[int, int]:
        _, harness, family = candidate
        position = preferred.index(family) if family in preferred else len(preferred)
        return _RANK.get(level(harness), -1), position

    ordered: list[tuple[T, str | None]] = []
    for item, harness, _ in sorted(candidates, key=key):
        current = level(harness)
        ordered.append((item, current if current in BLOCKING_LEVELS else None))
    return ordered


def usage_refusal(policy: EffectivePolicy, role: str, harness: str) -> str | None:
    """Why a pinned (never reassigned) role holder may take no new work."""
    level = blocked_level(policy, harness)
    if level is None:
        return None
    return f"{role} {harness} not dispatched: provider usage is at {level}"


def local_problem(policy: EffectivePolicy, role: str) -> str | None:
    """Why the local model may not hold ``role``, or None."""
    local = policy.providers.get("local")
    if local is None:
        return "providers.local is not configured"
    if local.kind == "openai_compatible":
        return "display-only: no openai_compatible executor"
    if policy.gate_profile != "strict":
        return f'local needs gate_profile "strict" (is "{policy.gate_profile}")'
    if role not in policy.local_roles():
        return f"{role} is not in providers.local.allowed_roles"
    missing = harness_missing_capabilities_for_role(LOCAL_HARNESS, role)
    if missing:
        return f"local lacks {', '.join(missing)} required by {role}"
    return None


class UsageRefused(ValueError):
    """A pinned role holder's provider takes no new work."""


class LocalModelRefused(ValueError):
    """The local model is configured but not allowed for this dispatch."""


def require_local_allowed(policy: EffectivePolicy, role: str, harness: str) -> None:
    """Gate a local role dispatch. Without ``providers.local``, explicit role
    pins keep working as before."""
    if harness != LOCAL_HARNESS or "local" not in policy.providers:
        return
    problem = local_problem(policy, role)
    if problem is not None:
        raise LocalModelRefused(f"local model refused as {role}: {problem}")


def require_goal_audit_allowed(plan_dir: Path, harness: str) -> None:
    """Local gate and usage check before a goal-auditor dispatch. Raises
    ValueError (refusal or invalid policy). Reads config only for a harness
    with a metered provider."""
    if provider_for_harness(harness) is None:
        return
    policy = resolve_effective_policy(plan_dir)
    require_local_allowed(policy, "goal_auditor", harness)
    refusal = usage_refusal(policy, "goal_auditor", harness)
    if refusal is not None:
        raise UsageRefused(refusal)


@dataclass(frozen=True)
class Candidate:
    family: str | None
    provider: str | None
    level: Level
    eligible: bool
    reason: str


def _candidate(
    family: str | None,
    provider: str | None,
    role: str,
    policy: EffectivePolicy,
    usage: Mapping[str, ProviderUsage],
) -> Candidate:
    level: Level = (
        level_for(usage[provider], policy.thresholds_for(provider)) if provider else "unknown"
    )
    refusal: str | None = None
    if provider in READ_ONLY_PROVIDERS:
        refusal = "read-only: never dispatched"
    elif provider == "local":
        refusal = local_problem(policy, role)
    elif family is None:
        refusal = "unmapped family"
    if refusal is None and level in BLOCKING_LEVELS:
        refusal = level.replace("_", "-")
    reason = refusal or ("ok" if level == "normal" else level.replace("_", "-"))
    return Candidate(family, provider, level, refusal is None, reason)


def evaluate_role(
    policy: EffectivePolicy,
    usage: Mapping[str, ProviderUsage],
    role: str,
    *,
    lane: str | None = None,
    configured: Sequence[tuple[str, str | None]] = (),
) -> tuple[Candidate, ...]:
    """Families for ``role``: eligible ones first (normal, then prefer-next,
    then unknown/stale, each in preference order), then the ineligible ones.

    ``configured`` is ``(harness, family)`` for the role holder and its backups,
    and only those can be eligible. The preference list (lane first) orders
    them; a preferred family none of them has is listed as ``not in chain``.
    Independence checks are not applied here.
    """
    pairs = [(family, provider_for_harness(harness)) for harness, family in configured]
    ordered: list[tuple[str | None, str | None]] = []
    unrouted: list[Candidate] = []
    for family in policy.preference_for(role, lane):
        matches = [pair for pair in pairs if pair[0] == family]
        ordered.extend(matches)
        if not matches:
            shown = _candidate(family, _PROVIDER_FOR_FAMILY.get(family), role, policy, usage)
            unrouted.append(dataclasses.replace(shown, eligible=False, reason="not in chain"))
    ordered.extend(pairs)
    candidates = [
        _candidate(family, provider, role, policy, usage)
        for family, provider in dict.fromkeys(ordered)
    ]
    eligible = sorted((c for c in candidates if c.eligible), key=lambda c: _RANK[c.level])
    return (*eligible, *(c for c in candidates if not c.eligible), *unrouted)


__all__ = [
    "BLOCKING_LEVELS",
    "Candidate",
    "LocalModelRefused",
    "UsageRefused",
    "better_harnesses",
    "blocked_level",
    "evaluate_role",
    "level_for",
    "local_problem",
    "order_backups",
    "provider_for_harness",
    "require_goal_audit_allowed",
    "require_local_allowed",
    "usage_refusal",
]

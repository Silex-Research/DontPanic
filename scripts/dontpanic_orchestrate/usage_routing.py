"""Swap rules over provider usage, and the local-model gate (M1, v0).

Enforced in dispatch:

* an implementer backup whose provider is at ``no_new_work`` or ``paused`` is
  skipped (:func:`blocked_level`);
* once ``providers.local`` is configured, a local (``ollama``) role dispatch
  needs ``gate_profile: strict``, an allowed role and the role's capabilities.

The ordering :func:`evaluate_role` returns is advisory: v0 does not swap a
primary, reorder a backup chain or hold an auditor.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dontpanic_orchestrate.config.executor_policy import READ_ONLY_PROVIDERS
from dontpanic_orchestrate.config.worker_profiles import harness_missing_capabilities_for_role
from dontpanic_orchestrate.effective_policy import EffectivePolicy, resolve_effective_policy
from dontpanic_orchestrate.usage_status import ProviderUsage, read_usage

Level = Literal["normal", "prefer_next", "no_new_work", "paused", "unknown", "stale"]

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


def local_problem(policy: EffectivePolicy, role: str) -> str | None:
    """Why the local model may not hold ``role``, or None."""
    if "local" not in policy.providers:
        return "providers.local is not configured"
    if policy.gate_profile != "strict":
        return f'local needs gate_profile "strict" (is "{policy.gate_profile}")'
    if role not in policy.local_roles():
        return f"{role} is not in providers.local.allowed_roles"
    missing = harness_missing_capabilities_for_role(LOCAL_HARNESS, role)
    if missing:
        return f"local lacks {', '.join(missing)} required by {role}"
    return None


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


def require_local_for_goal_audit(plan_dir: Path, harness: str) -> None:
    """Raises ValueError (refusal or invalid policy). Reads config only for a
    local harness."""
    if harness == LOCAL_HARNESS:
        require_local_allowed(resolve_effective_policy(plan_dir), "goal_auditor", harness)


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
        local = policy.providers.get("local")
        if local is not None and local.kind == "openai_compatible":
            refusal = "display-only: no openai_compatible executor"
        else:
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

    ``configured`` is ``(harness, family)`` for the role holder and its backups.
    The preference list (lane first) leads; families it does not name keep their
    configured order after it. Independence checks are not applied here.
    """
    pairs = [(family, provider_for_harness(harness)) for harness, family in configured]
    ordered: list[tuple[str | None, str | None]] = []
    for family in policy.preference_for(role, lane):
        matches = [pair for pair in pairs if pair[0] == family]
        ordered.extend(matches or [(family, _PROVIDER_FOR_FAMILY.get(family))])
    ordered.extend(pairs)
    candidates = [
        _candidate(family, provider, role, policy, usage)
        for family, provider in dict.fromkeys(ordered)
    ]
    eligible = sorted((c for c in candidates if c.eligible), key=lambda c: _RANK[c.level])
    return (*eligible, *(c for c in candidates if not c.eligible))


__all__ = [
    "BLOCKING_LEVELS",
    "Candidate",
    "LocalModelRefused",
    "blocked_level",
    "evaluate_role",
    "level_for",
    "local_problem",
    "provider_for_harness",
    "require_local_allowed",
    "require_local_for_goal_audit",
]

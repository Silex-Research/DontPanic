"""Resolve the ``executor_policy`` layers into one effective policy (M1).

Layering: built-in defaults -> global -> project -> per call. ``chains``
replaces per key (the whole list); ``families`` merges per pattern;
``default_limits`` and ``models.<id>`` merge field by field, ``retry``
included.

The config files keep the block raw and it is validated here, so a typo in it
refuses dispatch (:class:`PolicyConfigError`) without discarding the rest of
the config file, role pins included.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate import project_config as pc
from dontpanic_orchestrate.config.executor_policy import (
    DEFAULT_CHAINS,
    MAX_RETRY_AFTER_CAP_SECONDS,
    ExecutorPolicyConfig,
    ModelLimits,
    RetryBudget,
)
from dontpanic_orchestrate.config.roles import RoleSpec
from dontpanic_orchestrate.failure_classes import CLASS_POLICY
from dontpanic_orchestrate.model_family import BUILTIN_FAMILY_PATTERNS, resolve_family

SAME_VENDOR_POLICY = (
    "fail closed; third family only; DONTPANIC_ALLOW_SAME_VENDOR_FALLBACK is "
    "deprecated and has no effect"
)
LIMITS_NOTE = "informational, not enforced"


class PolicyConfigError(ValueError):
    """An ``executor_policy`` layer failed validation."""


@dataclass(frozen=True)
class EffectivePolicy:
    chains: Mapping[str, tuple[RoleSpec, ...]]
    families: Mapping[str, str]
    default_limits: ModelLimits
    models: Mapping[str, ModelLimits]
    sources: Mapping[str, str]  # dotted key -> default|global|project|per_call

    def chain_for(self, name: str, harness: str) -> tuple[RoleSpec, ...]:
        """Backups for a primary: its own key first, then its harness's."""
        if name in self.chains:
            return self.chains[name]
        return self.chains.get(harness, ())

    def _limit(self, model: str | None, getter: Any) -> Any:
        for limits in (self.models.get(model or ""), self.default_limits):
            if limits is None:
                continue
            value = getter(limits)
            if value is not None:
                return value
        return None

    def retry_budget(self, model: str | None, code: str) -> int:
        default = CLASS_POLICY[code].retries
        if code not in RetryBudget.model_fields:
            return default
        value = self._limit(
            model, lambda lim: getattr(lim.retry, code) if lim.retry is not None else None
        )
        return default if value is None else value

    def retry_after_cap(self, model: str | None) -> float:
        value = self._limit(model, lambda lim: lim.retry_after_cap_seconds)
        return MAX_RETRY_AFTER_CAP_SECONDS if value is None else value


def default_policy() -> EffectivePolicy:
    return _merge([])


def _validate_layer(layer: str, raw: Any) -> ExecutorPolicyConfig:
    if isinstance(raw, ExecutorPolicyConfig):
        return raw
    try:
        return ExecutorPolicyConfig.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"executor_policy.{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
            if err["loc"]
            else f"executor_policy: {err['msg']}"
            for err in exc.errors()
        )
        raise PolicyConfigError(f"invalid {layer} executor_policy: {details}") from exc


def _merge_limits(
    base: ModelLimits,
    over: ModelLimits,
    layer: str,
    prefix: str,
    sources: dict[str, str],
) -> ModelLimits:
    merged = base.model_dump(exclude_none=True)
    for key, value in over.model_dump(exclude_none=True).items():
        if key == "retry":
            merged["retry"] = {**merged.get("retry", {}), **value}
            for code in value:
                sources[f"{prefix}.retry.{code}"] = layer
        else:
            merged[key] = value
            sources[f"{prefix}.{key}"] = layer
    return ModelLimits.model_validate(merged)


def _merge(layers: list[tuple[str, ExecutorPolicyConfig]]) -> EffectivePolicy:
    chains: dict[str, tuple[RoleSpec, ...]] = {
        primary: tuple(RoleSpec(name=name) for name in names)
        for primary, names in DEFAULT_CHAINS.items()
    }
    families: dict[str, str] = {}
    default_limits = ModelLimits()
    models: dict[str, ModelLimits] = {}
    sources: dict[str, str] = {f"chains.{primary}": "default" for primary in chains}

    for layer, cfg in layers:
        for primary, entries in (cfg.chains or {}).items():
            chains[primary] = tuple(
                entry if isinstance(entry, RoleSpec) else RoleSpec(name=entry) for entry in entries
            )
            sources[f"chains.{primary}"] = layer
        for pattern, family in (cfg.families or {}).items():
            families[pattern] = family
            sources[f"families.{pattern}"] = layer
        if cfg.default_limits is not None:
            default_limits = _merge_limits(
                default_limits, cfg.default_limits, layer, "default_limits", sources
            )
        for model, limits in (cfg.models or {}).items():
            models[model] = _merge_limits(
                models.get(model, ModelLimits()), limits, layer, f"models.{model}", sources
            )

    return EffectivePolicy(
        chains=chains,
        families=families,
        default_limits=default_limits,
        models=models,
        sources=sources,
    )


def resolve_effective_policy(
    plan_dir_or_project: Path | None,
    *,
    per_call: dict | ExecutorPolicyConfig | None = None,
) -> EffectivePolicy:
    """The policy dispatch and display both use. Raises PolicyConfigError."""
    from dontpanic_orchestrate import worker_profiles

    raw_layers: list[tuple[str, Any]] = [("global", gc.load_config().executor_policy)]
    root = worker_profiles.project_root_for(
        Path(plan_dir_or_project) if plan_dir_or_project is not None else None
    )
    if root is not None:
        project_cfg = pc.load_project_config(root)
        if project_cfg is not None:
            raw_layers.append(("project", project_cfg.executor_policy))
    raw_layers.append(("per_call", per_call))
    return _merge(
        [(layer, _validate_layer(layer, raw)) for layer, raw in raw_layers if raw is not None]
    )


def _role_view(path: Path, role: str, value: str, source: str, policy: EffectivePolicy) -> dict:
    from dontpanic_orchestrate import model_catalog, worker_profiles
    from dontpanic_orchestrate.config.resolvers import resolve_goal_audit_model, resolve_model

    peeked = worker_profiles.peek_worker(path, value)
    harness = peeked.harness if peeked is not None else value
    model = peeked.model if peeked is not None else None
    if not model:
        model = (
            resolve_goal_audit_model(path, harness=harness)
            if role == "goal_auditor"
            else resolve_model(path, role, harness=harness)
        )
    model = model_catalog.resolve_alias(model, path)
    return {
        "role": role,
        "name": value,
        "harness": harness,
        "model": model,
        "family": resolve_family(harness, model, policy.families),
        "source": source,
    }


def build_policy_view(
    plan_dir_or_project: Path,
    *,
    per_call: dict | ExecutorPolicyConfig | None = None,
) -> dict:
    """Read-only, JSON-ready view of the effective executor policy.

    Roles come from config; a plan's ``agents_required`` is not reflected.
    """
    from dontpanic_orchestrate import role_assignment, worker_profiles

    path = Path(plan_dir_or_project).resolve()
    policy = resolve_effective_policy(path, per_call=per_call)
    root = worker_profiles.project_root_for(path) or path
    roles = [
        _role_view(root, r.role, r.value, r.source_layer, policy)
        for r in role_assignment.resolve_all(role_assignment.ProjectScope(path=root, name=None))
    ]
    return {
        "roles": roles,
        "chains": {
            primary: {
                "backups": [entry.model_dump(exclude_none=True) for entry in entries],
                "source": policy.sources.get(f"chains.{primary}", "default"),
            }
            for primary, entries in policy.chains.items()
        },
        "failure_classes": {
            code: {
                "retries": policy.retry_budget(None, code),
                "reroute": rule.eligible,
                "lane_closed": rule.lane_closed,
                "operator_action_required": rule.operator_action_required,
                "closed_until": rule.closed_until,
            }
            for code, rule in CLASS_POLICY.items()
        },
        "limits": {
            "note": LIMITS_NOTE,
            "retry_after_cap_seconds": policy.retry_after_cap(None),
            "default": policy.default_limits.model_dump(exclude_none=True),
            "models": {
                model: limits.model_dump(exclude_none=True)
                for model, limits in policy.models.items()
            },
        },
        "families": {
            "builtin": {family: pattern for family, pattern in BUILTIN_FAMILY_PATTERNS},
            "configured": dict(policy.families),
        },
        "same_vendor_policy": SAME_VENDOR_POLICY,
    }


def render_policy_view(view: dict) -> str:
    lines = ["EXECUTOR POLICY:", "  roles:"]
    for role in view["roles"]:
        lines.append(
            f"    - {role['role']}: {role['name']} harness={role['harness']} "
            f"model={role['model'] or '(harness default)'} "
            f"family={role['family'] or 'unknown'} source={role['source']}"
        )
    lines.append("  implementer backup chains:")
    for primary, chain in view["chains"].items():
        backups = " -> ".join(
            f"{e['name']}({e['model']})" if e.get("model") else e["name"] for e in chain["backups"]
        )
        lines.append(f"    - {primary} -> {backups or '(no fallback)'} [{chain['source']}]")
    lines.append("  failure classes:")
    for code, rule in view["failure_classes"].items():
        flags = [f"retries={rule['retries']}", "reroute" if rule["reroute"] else "stop"]
        if rule["lane_closed"]:
            flags.append("lane_closed")
        if rule["operator_action_required"]:
            flags.append("operator_action_required")
        if rule["closed_until"]:
            flags.append(f"until={rule['closed_until']}")
        lines.append(f"    - {code}: {' '.join(flags)}")
    limits = view["limits"]
    lines.append(f"  token / spend limits ({limits['note']}):")
    lines.append(f"    - default: {limits['default'] or '(none)'}")
    for model, entry in limits["models"].items():
        lines.append(f"    - {model}: {entry}")
    lines.append(f"  Retry-After cap: {limits['retry_after_cap_seconds']:g}s")
    lines.append("  model families:")
    for family, pattern in view["families"]["builtin"].items():
        lines.append(f"    - {family}: {pattern}")
    for pattern, family in view["families"]["configured"].items():
        lines.append(f"    - {pattern} -> {family} (configured)")
    lines.append(f"  same-vendor policy: {view['same_vendor_policy']}")
    return "\n".join(lines) + "\n"


__all__ = [
    "EffectivePolicy",
    "LIMITS_NOTE",
    "PolicyConfigError",
    "SAME_VENDOR_POLICY",
    "build_policy_view",
    "default_policy",
    "render_policy_view",
    "resolve_effective_policy",
]

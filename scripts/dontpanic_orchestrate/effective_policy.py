"""Resolve the ``executor_policy`` layers into one effective policy (M1).

Layering: built-in defaults -> global -> project -> per call. ``chains``
replaces per key (the whole list); ``families`` merges per pattern;
``default_limits`` and ``models.<id>`` merge field by field, ``retry``
included. ``providers`` merge field by field (``thresholds`` too);
``preferences`` replace per role (and per lane and role).

The config files keep the block raw and it is validated here, so a typo in it
refuses dispatch (:class:`PolicyConfigError`) without discarding the rest of
the config file, role pins included.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_args

from pydantic import ValidationError

from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate import project_config as pc
from dontpanic_orchestrate.config.executor_policy import (
    DEFAULT_CHAINS,
    DEFAULT_GATE_PROFILE,
    DEFAULT_GEMINI_MONTHLY_CAP_USD,
    DEFAULT_LOCAL_ROLES,
    DEFAULT_STALENESS_SECONDS,
    DEFAULT_THRESHOLDS,
    DEFAULT_USAGE_STATUS_FILE,
    MAX_RETRY_AFTER_CAP_SECONDS,
    PROVIDER_NAMES,
    ExecutorPolicyConfig,
    ModelLimits,
    PolicyRole,
    Preferences,
    ProviderConfig,
    RetryBudget,
    Thresholds,
    UsageConfig,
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
    providers: Mapping[str, ProviderConfig] = field(default_factory=dict)  # configured only
    usage_status_file: str = DEFAULT_USAGE_STATUS_FILE  # unexpanded
    staleness_seconds: int = DEFAULT_STALENESS_SECONDS
    role_preferences: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    lane_preferences: Mapping[str, Mapping[str, tuple[str, ...]]] = field(default_factory=dict)
    gate_profile: str = DEFAULT_GATE_PROFILE

    def thresholds_for(self, provider: str) -> dict[str, float]:
        cfg = self.providers.get(provider)
        configured = cfg.thresholds if cfg is not None else None
        overrides = configured.model_dump(exclude_none=True) if configured is not None else {}
        return {**DEFAULT_THRESHOLDS, **overrides}

    def monthly_cap_usd(self, provider: str) -> float | None:
        """Only gemini is metered by spend."""
        if provider != "gemini":
            return None
        cfg = self.providers.get(provider)
        configured = cfg.monthly_cap_usd if cfg is not None else None
        return DEFAULT_GEMINI_MONTHLY_CAP_USD if configured is None else configured

    def local_roles(self) -> tuple[str, ...]:
        cfg = self.providers.get("local")
        if cfg is None or cfg.allowed_roles is None:
            return DEFAULT_LOCAL_ROLES
        return tuple(cfg.allowed_roles)

    def preference_for(self, role: str, lane: str | None = None) -> tuple[str, ...]:
        """A lane preference wins over the role preference."""
        by_lane = self.lane_preferences.get(lane or "", {})
        return by_lane[role] if role in by_lane else self.role_preferences.get(role, ())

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

    def retry_budget(self, model: str | None, code: str, *, retry_after: bool = True) -> int:
        """Same-model retries. ``retry_after=False``: the provider named no
        delay, so the class's backoff budget applies; config may only lower it."""
        rule = CLASS_POLICY[code]
        ceiling = None if retry_after else rule.backoff_retries
        default = rule.retries if ceiling is None else ceiling
        if code not in RetryBudget.model_fields:
            return default
        value = self._limit(
            model, lambda lim: getattr(lim.retry, code) if lim.retry is not None else None
        )
        if value is None:
            return default
        return value if ceiling is None else min(value, ceiling)

    def retry_after_cap(self, model: str | None) -> float:
        value = self._limit(model, lambda lim: lim.retry_after_cap_seconds)
        return MAX_RETRY_AFTER_CAP_SECONDS if value is None else value


def default_policy() -> EffectivePolicy:
    return _merge([])


# The only strings a validation diagnostic may take from an error location.
# Anything else there is an operator-supplied key, which could be a secret.
_FIXED_LABELS: frozenset[str] = frozenset(
    {"str", "RoleSpec", "[key]", *PROVIDER_NAMES, *get_args(PolicyRole)}
).union(
    *(
        model.model_fields
        for model in (
            ExecutorPolicyConfig,
            ModelLimits,
            RetryBudget,
            ProviderConfig,
            Thresholds,
            UsageConfig,
            Preferences,
            RoleSpec,
        )
    )
)


def _diagnostic(error: Mapping[str, Any]) -> str:
    """A fixed field label plus an error code. Pydantic's messages can
    interpolate input, so only our validators' fixed messages are kept."""
    loc = ".".join(
        str(part) if isinstance(part, int) or part in _FIXED_LABELS else "<key>"
        for part in error["loc"]
    )
    detail = error["msg"] if error["type"] == "value_error" else error["type"]
    return f"executor_policy{'.' if loc else ''}{loc}: {detail}"


def _validate_layer(layer: str, raw: Any) -> ExecutorPolicyConfig:
    if isinstance(raw, ExecutorPolicyConfig):
        return raw
    try:
        return ExecutorPolicyConfig.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(_diagnostic(err) for err in exc.errors())
        # ``from None``: the chained ValidationError carries the raw input.
        raise PolicyConfigError(f"invalid {layer} executor_policy: {details}") from None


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

    providers: dict[str, dict[str, Any]] = {}
    status_file = DEFAULT_USAGE_STATUS_FILE
    staleness = DEFAULT_STALENESS_SECONDS
    role_prefs: dict[str, tuple[str, ...]] = {}
    lane_prefs: dict[str, dict[str, tuple[str, ...]]] = {}
    gate_profile = DEFAULT_GATE_PROFILE

    for layer, cfg in layers:
        for name, provider in (cfg.providers or {}).items():
            merged = providers.setdefault(name, {})
            for key, value in provider.model_dump(exclude_none=True).items():
                merged[key] = {**merged.get(key, {}), **value} if key == "thresholds" else value
                sources[f"providers.{name}.{key}"] = layer
        if cfg.usage is not None:
            if cfg.usage.status_file is not None:
                status_file, sources["usage.status_file"] = cfg.usage.status_file, layer
            if cfg.usage.staleness_seconds is not None:
                staleness = cfg.usage.staleness_seconds
                sources["usage.staleness_seconds"] = layer
        if cfg.preferences is not None:
            for role, preferred in (cfg.preferences.roles or {}).items():
                role_prefs[role] = tuple(preferred)
                sources[f"preferences.roles.{role}"] = layer
            for lane, by_role in (cfg.preferences.lanes or {}).items():
                for role, preferred in by_role.items():
                    lane_prefs.setdefault(lane, {})[role] = tuple(preferred)
                    sources[f"preferences.lanes.{lane}.{role}"] = layer
        if cfg.gate_profile is not None:
            gate_profile, sources["gate_profile"] = cfg.gate_profile, layer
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

    policy = EffectivePolicy(
        chains=chains,
        families=families,
        default_limits=default_limits,
        models=models,
        sources=sources,
        providers={name: ProviderConfig.model_validate(v) for name, v in providers.items()},
        usage_status_file=status_file,
        staleness_seconds=staleness,
        role_preferences=role_prefs,
        lane_preferences=lane_prefs,
        gate_profile=gate_profile,
    )
    for name in policy.providers:
        levels = policy.thresholds_for(name)
        if not levels["prefer_next"] <= levels["no_new_work"] <= levels["pause"]:
            raise PolicyConfigError(
                f"invalid executor_policy: providers.{name}.thresholds must satisfy "
                f"prefer_next <= no_new_work <= pause, got {levels}"
            )
    return policy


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
                "retries_without_retry_after": policy.retry_budget(None, code, retry_after=False),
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
        if rule["retries_without_retry_after"] != rule["retries"]:
            flags.insert(1, f"retries_without_retry_after={rule['retries_without_retry_after']}")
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

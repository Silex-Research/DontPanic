"""The read-only usage and routing view behind ``dontpanic usage`` and
``roles show`` (M1, v0)."""

from __future__ import annotations

import dataclasses
import datetime as dt
from pathlib import Path

from dontpanic_orchestrate import usage_routing, usage_status, worker_profiles
from dontpanic_orchestrate.config.executor_policy import PROVIDER_NAMES, READ_ONLY_PROVIDERS
from dontpanic_orchestrate.effective_policy import (
    EffectivePolicy,
    build_policy_view,
    resolve_effective_policy,
)
from dontpanic_orchestrate.model_family import resolve_family

SWAP_RULES: tuple[tuple[str, str, str], ...] = (
    ("prefer_next", "prefer the next family in the preference list", "advisory"),
    ("no_new_work", "no new work on that provider", "enforced for implementer backups"),
    ("pause", "pause that provider", "enforced for implementer backups"),
)
ENFORCEMENT_NOTE = (
    "v0 enforces: implementer backups at no-new-work or paused are skipped, and the "
    "local-model gate. Routing order, primary swap and auditor holds are advisory."
)


def _dispatchable(name: str, policy: EffectivePolicy) -> bool:
    if name in READ_ONLY_PROVIDERS:
        return False
    if name != "local":
        return True
    local = policy.providers.get("local")
    return (
        local is not None
        and local.kind != "openai_compatible"
        and any(usage_routing.local_problem(policy, role) is None for role in policy.local_roles())
    )


def _configured(root: Path, holder: dict, policy: EffectivePolicy) -> list[tuple[str, str | None]]:
    """(harness, family) for a role holder and, for the implementer, backups."""
    pairs = [(holder["harness"], holder["family"])]
    if holder["role"] != "implementer":
        return pairs
    for spec in policy.chain_for(holder["name"], holder["harness"]):
        peeked = worker_profiles.peek_worker(root, spec.name or "")
        if peeked is None:
            continue
        model = spec.model or peeked.model
        pairs.append((peeked.harness, resolve_family(peeked.harness, model, policy.families)))
    return pairs


def build_usage_view(
    plan_dir_or_project: Path,
    *,
    lane: str | None = None,
    now: dt.datetime | None = None,
) -> dict:
    """JSON-ready. Raises PolicyConfigError for an invalid policy."""
    path = Path(plan_dir_or_project).resolve()
    policy = resolve_effective_policy(path)
    base = build_policy_view(path)
    root = worker_profiles.project_root_for(path) or path
    usage = usage_status.read_usage(policy, now=now)

    providers = []
    for name in PROVIDER_NAMES:
        entry = usage[name]
        thresholds = policy.thresholds_for(name)
        providers.append(
            {
                "name": name,
                "percent": entry.percent,
                "state": entry.state,
                "level": usage_routing.level_for(entry, thresholds),
                "reason": entry.reason,
                "updated_at": entry.updated_at,
                "thresholds": thresholds,
                "spend_usd_month": entry.spend_usd_month,
                "cap_usd": entry.cap_usd,
                "dispatchable": _dispatchable(name, policy),
            }
        )

    roles = []
    for holder in base["roles"]:
        candidates = usage_routing.evaluate_role(
            policy,
            usage,
            holder["role"],
            lane=lane,
            configured=_configured(root, holder, policy),
        )
        roles.append({**holder, "routing": [dataclasses.asdict(c) for c in candidates]})

    local = policy.providers.get("local")
    return {
        "status_file": usage_status.status_file(policy),
        "staleness_seconds": policy.staleness_seconds,
        "gate_profile": policy.gate_profile,
        "lane": lane,
        "local": {
            "configured": local is not None,
            "kind": local.kind if local is not None else None,
            "allowed_roles": list(policy.local_roles()),
        },
        "providers": providers,
        "roles": roles,
        "backup_chain": base["chains"],
        "preferences": {
            "roles": {role: list(v) for role, v in policy.role_preferences.items()},
            "lanes": {
                name: {role: list(v) for role, v in by_role.items()}
                for name, by_role in policy.lane_preferences.items()
            },
        },
        "swap_rules": [
            {"threshold": key, "action": action, "enforcement": enforcement}
            for key, action, enforcement in SWAP_RULES
        ],
        "limits": base["limits"],
        "enforcement": ENFORCEMENT_NOTE,
    }


def render_usage_view(view: dict) -> str:
    lines = [
        "PROVIDER USAGE:",
        f"  status file: {view['status_file']} (stale after {view['staleness_seconds']}s)",
        f"  gate profile: {view['gate_profile']}",
    ]
    for p in view["providers"]:
        # Unknown and stale are spelled out; a stale percent is labelled.
        if p["state"] == "ok":
            used = f"{p['percent']:g}% used, {p['level'].replace('_', '-')}"
        elif p["state"] == "stale":
            used = f"stale (last {p['percent']:g}%, {p['reason']})"
        else:
            used = f"unknown ({p['reason']})"
        t = p["thresholds"]
        line = (
            f"    - {p['name']}: {used} "
            f"[{t['prefer_next']:g}/{t['no_new_work']:g}/{t['pause']:g}]"
        )
        if p["cap_usd"] is not None:
            spend = p["spend_usd_month"]
            shown = "unknown" if spend is None else f"${spend:.2f}"
            line += f" spend={shown} of ${p['cap_usd']:.2f}/month"
        if p["name"] in READ_ONLY_PROVIDERS:
            line += " (read-only, never dispatched)"
        elif not p["dispatchable"]:
            line += " (not dispatchable)"
        lines.append(line)
    lane = f" (lane {view['lane']})" if view["lane"] else ""
    lines.append(f"  role holders and routing{lane}:")
    for role in view["roles"]:
        lines.append(
            f"    - {role['role']}: {role['name']} family={role['family'] or 'unknown'}"
        )
        for position, c in enumerate(role["routing"], 1):
            verdict = "eligible" if c["eligible"] else "not eligible"
            lines.append(
                f"        {position}. {c['family'] or 'unknown'} "
                f"({c['provider'] or 'no provider'}): {verdict}, {c['reason']}"
            )
    lines.append("  backup chain:")
    for primary, chain in view["backup_chain"].items():
        backups = " -> ".join(e["name"] for e in chain["backups"]) or "(no fallback)"
        lines.append(f"    - {primary} -> {backups}")
    lines.append("  swap rules (thresholds per provider above):")
    for rule in view["swap_rules"]:
        lines.append(f"    - >= {rule['threshold']}: {rule['action']} [{rule['enforcement']}]")
    limits = view["limits"]
    lines.append(f"  model limits ({limits['note']}): default={limits['default'] or '(none)'}")
    for model, entry in limits["models"].items():
        lines.append(f"    - {model}: {entry}")
    lines.append(f"  {view['enforcement']}")
    return "\n".join(lines) + "\n"


__all__ = ["build_usage_view", "render_usage_view"]

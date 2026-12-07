"""``executor_policy`` config block (M1, v0).

Lives in the global config (``config.json``) and the per-project config
(``.dontpanic/dontpanic.json``) and may be passed per call. Layering and
resolution are in :mod:`dontpanic_orchestrate.effective_policy`. Roles stay in
the existing ``roles`` block.

Token and spend limits are data in v0: surfaced in the effective-policy view,
not enforced. The provider, usage-file, threshold and preference defaults below
are the documented data behind ``dontpanic usage``.
"""

from __future__ import annotations

import re
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dontpanic_orchestrate.config.roles import RoleSpec, role_name
from dontpanic_orchestrate.config.worker_profiles import normalize_harness

DEFAULT_CHAINS: dict[str, tuple[str, ...]] = {
    "gemini": ("claude", "codex"),
    "claude": ("codex", "gemini"),
    "codex": ("claude", "gemini"),
}
"""Primary harness -> ordered implementer backups."""

MAX_RETRY_AFTER_CAP_SECONDS = 30.0

ProviderName = Literal["claude", "codex", "gemini", "local", "grokbot"]
PolicyRole = Literal["implementer", "auditor", "goal_auditor"]
GateProfile = Literal["standard", "strict"]

PROVIDER_NAMES: tuple[str, ...] = get_args(ProviderName)
READ_ONLY_PROVIDERS: frozenset[str] = frozenset({"grokbot"})
"""Externally supplied: displayed from the status file, never dispatched."""

DEFAULT_THRESHOLDS: dict[str, float] = {"prefer_next": 70, "no_new_work": 85, "pause": 90}
DEFAULT_USAGE_STATUS_FILE = "~/silex/runner/usage.json"
DEFAULT_STALENESS_SECONDS = 900
DEFAULT_GEMINI_MONTHLY_CAP_USD = 100.0
DEFAULT_LOCAL_ROLES: tuple[str, ...] = ("auditor", "goal_auditor")
DEFAULT_GATE_PROFILE = "standard"

_FAMILY_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class RetryBudget(BaseModel):
    """Same-model retries per failure class. ``None`` means the default.

    Billing and auth classes accept only 0: no config can make dispatch hammer
    an exhausted budget or a rejected credential.
    """

    model_config = ConfigDict(extra="forbid")

    rate_limit: int | None = Field(None, ge=0, le=5)
    capacity: int | None = Field(None, ge=0, le=3)
    spend_cap: int | None = Field(None, ge=0, le=0)
    daily_quota: int | None = Field(None, ge=0, le=0)
    credits_depleted: int | None = Field(None, ge=0, le=0)
    auth_failure: int | None = Field(None, ge=0, le=0)
    auth_preflight_refused: int | None = Field(None, ge=0, le=0)


class ModelLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token_limit: int | None = Field(None, gt=0)  # informational in v0
    spend_limit_usd: float | None = Field(None, ge=0)  # informational in v0
    retry: RetryBudget | None = None
    retry_after_cap_seconds: float | None = Field(None, ge=0, le=MAX_RETRY_AFTER_CAP_SECONDS)


class Thresholds(BaseModel):
    """Percent-used levels. Ordering is checked after the layers are merged."""

    model_config = ConfigDict(extra="forbid")

    prefer_next: float | None = Field(None, gt=0, le=100)
    no_new_work: float | None = Field(None, gt=0, le=100)
    pause: float | None = Field(None, gt=0, le=100)


class ProviderConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    thresholds: Thresholds | None = None
    monthly_cap_usd: float | None = Field(None, gt=0, allow_inf_nan=False)  # gemini only
    kind: Literal["ollama", "openai_compatible"] | None = None  # local only
    allowed_roles: list[PolicyRole] | None = None  # local only


class UsageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status_file: str | None = Field(None, min_length=1)
    staleness_seconds: int | None = Field(None, gt=0)


class Preferences(BaseModel):
    """Ordered model families, per role and per lane."""

    model_config = ConfigDict(extra="forbid")

    roles: dict[PolicyRole, list[str]] | None = None
    lanes: dict[str, dict[PolicyRole, list[str]]] | None = None

    @model_validator(mode="after")
    def _validate_families(self) -> Preferences:
        lists = list((self.roles or {}).values())
        for roles in (self.lanes or {}).values():
            lists.extend(roles.values())
        for families in lists:
            for family in families:
                if not _FAMILY_NAME_RE.fullmatch(family):
                    raise ValueError(f"family {family!r} must match {_FAMILY_NAME_RE.pattern}")
            if len(set(families)) != len(families):
                raise ValueError(f"duplicate family in preference {families!r}")
        return self


class ExecutorPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chains: dict[str, list[str | RoleSpec]] | None = None
    """Primary harness or worker-profile id -> ordered backups. ``[]`` means
    no fallback."""

    families: dict[str, str] | None = None
    """Model id or glob -> family. Built-in patterns win."""

    default_limits: ModelLimits | None = None

    models: dict[str, ModelLimits] | None = None
    """Exact model id -> limits."""

    providers: dict[ProviderName, ProviderConfig] | None = None
    usage: UsageConfig | None = None
    preferences: Preferences | None = None
    gate_profile: GateProfile | None = None
    """The local model is usable only under ``strict``."""

    @field_validator("providers")
    @classmethod
    def _validate_providers(
        cls, value: dict[str, ProviderConfig] | None
    ) -> dict[str, ProviderConfig] | None:
        for name, cfg in (value or {}).items():
            if name != "local" and (cfg.kind is not None or cfg.allowed_roles is not None):
                raise ValueError(f"{name}: kind and allowed_roles apply to local only")
            if name != "gemini" and cfg.monthly_cap_usd is not None:
                raise ValueError(f"{name}: monthly_cap_usd applies to gemini only")
        return value

    @field_validator("families")
    @classmethod
    def _validate_families(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        for pattern, family in (value or {}).items():
            if not _FAMILY_NAME_RE.fullmatch(family):
                raise ValueError(
                    f"family {family!r} for {pattern!r} must match {_FAMILY_NAME_RE.pattern}"
                )
        return value

    @model_validator(mode="after")
    def _validate_chains(self) -> ExecutorPolicyConfig:
        for primary, entries in (self.chains or {}).items():
            seen: set[str] = set()
            for entry in entries:
                name = role_name(entry)
                if not name or not name.strip():
                    raise ValueError(f"chains.{primary}: every entry needs a name")
                key = normalize_harness(name)
                if key in READ_ONLY_PROVIDERS:
                    raise ValueError(f"chains.{primary}: {name!r} is read-only, never dispatched")
                if key == normalize_harness(primary):
                    raise ValueError(f"chains.{primary}: a chain cannot name its own primary")
                if key in seen:
                    raise ValueError(f"chains.{primary}: duplicate entry {name!r}")
                seen.add(key)
        return self


__all__ = [
    "DEFAULT_CHAINS",
    "DEFAULT_GATE_PROFILE",
    "DEFAULT_GEMINI_MONTHLY_CAP_USD",
    "DEFAULT_LOCAL_ROLES",
    "DEFAULT_STALENESS_SECONDS",
    "DEFAULT_THRESHOLDS",
    "DEFAULT_USAGE_STATUS_FILE",
    "ExecutorPolicyConfig",
    "MAX_RETRY_AFTER_CAP_SECONDS",
    "ModelLimits",
    "PROVIDER_NAMES",
    "Preferences",
    "ProviderConfig",
    "READ_ONLY_PROVIDERS",
    "RetryBudget",
    "Thresholds",
    "UsageConfig",
]

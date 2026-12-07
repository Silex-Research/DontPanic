"""``executor_policy`` config block (M1, v0).

Lives in the global config (``config.json``) and the per-project config
(``.dontpanic/dontpanic.json``) and may be passed per call. Layering and
resolution are in :mod:`dontpanic_orchestrate.effective_policy`. Roles stay in
the existing ``roles`` block.

Token and spend limits are data in v0: surfaced in the effective-policy view,
not enforced.
"""

from __future__ import annotations

import re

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
                if key == normalize_harness(primary):
                    raise ValueError(f"chains.{primary}: a chain cannot name its own primary")
                if key in seen:
                    raise ValueError(f"chains.{primary}: duplicate entry {name!r}")
                seen.add(key)
        return self


__all__ = [
    "DEFAULT_CHAINS",
    "ExecutorPolicyConfig",
    "MAX_RETRY_AFTER_CAP_SECONDS",
    "ModelLimits",
    "RetryBudget",
]

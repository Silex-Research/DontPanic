"""Read the provider usage status file (M1, v0).

Another program (the lane runner) writes the file; DontPanic only reads it.
Anything missing or doubtful is ``unknown`` or ``stale``, never 0%. No keys are
read, no network is used, and reasons are fixed codes rather than file content.
"""

from __future__ import annotations

import datetime as dt
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from dontpanic_orchestrate.config.executor_policy import PROVIDER_NAMES
from dontpanic_orchestrate.effective_policy import EffectivePolicy

USAGE_FILE_ENV = "DONTPANIC_USAGE_FILE"
SCHEMA_VERSION = 1
MAX_FILE_BYTES = 1024 * 1024
MAX_FUTURE_SKEW_SECONDS = 300

State = Literal["ok", "stale", "unknown"]


@dataclass(frozen=True)
class ProviderUsage:
    provider: str
    state: State
    percent: float | None = None
    spend_usd_month: float | None = None
    cap_usd: float | None = None
    updated_at: str | None = None
    reason: str | None = None


def status_file(policy: EffectivePolicy) -> str:
    """Configured path, unexpanded. The environment variable wins."""
    return os.environ.get(USAGE_FILE_ENV, "").strip() or policy.usage_status_file


def _load(path: str) -> tuple[dict[str, Any] | None, str | None]:
    """``(document, None)`` or ``(None, reason_code)``."""
    try:
        target = Path(path).expanduser()
        if not target.exists():
            return None, "file_missing"
        if not target.is_file():  # a FIFO or device could block the read
            return None, "file_unreadable"
        with target.open("rb") as handle:
            raw = handle.read(MAX_FILE_BYTES + 1)
    except (OSError, RuntimeError, ValueError):
        return None, "file_unreadable"
    if len(raw) > MAX_FILE_BYTES:
        return None, "file_too_large"
    try:
        document = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None, "bad_json"
    if not isinstance(document, dict) or not isinstance(document.get("providers"), dict):
        return None, "bad_schema"
    version = document.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        return None, "bad_schema_version"
    return document, None


def _number(value: Any) -> float | None:
    """A finite, non-negative number; booleans and strings are refused."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def _timestamp(value: Any) -> dt.datetime | None:
    """A timezone-aware ISO 8601 timestamp, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _provider(
    name: str, entry: Any, default_updated: Any, policy: EffectivePolicy, now: dt.datetime
) -> ProviderUsage:
    cap = policy.monthly_cap_usd(name)

    def unknown(reason: str) -> ProviderUsage:
        return ProviderUsage(name, "unknown", cap_usd=cap, reason=reason)

    if not isinstance(entry, dict):
        return unknown("provider_missing")
    # Gemini is metered by spend against the configured monthly cap.
    key = "percent_used" if cap is None else "spend_usd_month"
    if key not in entry:
        return unknown("no_percent" if cap is None else "no_spend")
    value = _number(entry[key])
    percent = value if cap is None or value is None else _number(value * 100 / cap)
    if percent is None:
        return unknown("bad_value")
    stamp = _timestamp(entry["updated_at"] if "updated_at" in entry else default_updated)
    if stamp is None:
        return unknown("bad_timestamp")
    age = (now - stamp).total_seconds()
    reason = None
    if age > policy.staleness_seconds:
        reason = "stale"
    elif age < -MAX_FUTURE_SKEW_SECONDS:
        reason = "future_timestamp"
    return ProviderUsage(
        name,
        "stale" if reason else "ok",
        percent=percent,
        spend_usd_month=None if cap is None else value,
        cap_usd=cap,
        updated_at=stamp.isoformat(),
        reason=reason,
    )


def read_usage(
    policy: EffectivePolicy, *, now: dt.datetime | None = None
) -> dict[str, ProviderUsage]:
    """Usage for every known provider. Never raises on file content."""
    now = now or dt.datetime.now(dt.timezone.utc)
    document, problem = _load(status_file(policy))
    if document is None:
        return {
            name: ProviderUsage(
                name, "unknown", cap_usd=policy.monthly_cap_usd(name), reason=problem
            )
            for name in PROVIDER_NAMES
        }
    entries = document["providers"]
    return {
        name: _provider(name, entries.get(name), document.get("updated_at"), policy, now)
        for name in PROVIDER_NAMES
    }


__all__ = [
    "MAX_FILE_BYTES",
    "ProviderUsage",
    "USAGE_FILE_ENV",
    "read_usage",
    "status_file",
]

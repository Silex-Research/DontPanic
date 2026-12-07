"""Shared helpers for the usage / routing tests."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

from dontpanic_orchestrate.effective_policy import EffectivePolicy, resolve_effective_policy
from dontpanic_orchestrate.usage_status import USAGE_FILE_ENV

FIXTURES = Path(__file__).parent / "fixtures" / "usage"
NOW = dt.datetime(2026, 12, 7, 21, 5, tzinfo=dt.timezone.utc)


def use_fixture(monkeypatch, name: str) -> None:
    monkeypatch.setenv(USAGE_FILE_ENV, str(FIXTURES / f"{name}.json"))


def write_usage(
    tmp_path: Path, monkeypatch, providers: dict, *, updated_at: str | None = None
) -> Path:
    """A status file stamped now (or ``updated_at``)."""
    stamp = updated_at or dt.datetime.now(dt.timezone.utc).isoformat()
    path = tmp_path / "usage.json"
    path.write_text(
        json.dumps({"schema_version": 1, "updated_at": stamp, "providers": providers})
    )
    monkeypatch.setenv(USAGE_FILE_ENV, str(path))
    return path


def policy_for(tmp_path: Path, block: dict | None = None) -> EffectivePolicy:
    return resolve_effective_policy(tmp_path, per_call=block)

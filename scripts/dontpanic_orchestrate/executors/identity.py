"""Every model a provider's output names, read before any status branch."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from dontpanic_orchestrate.executors.diagnostics import read_stdout


def models_in(payload: Any) -> Iterator[str]:
    """Models named by one protocol object. Reply text is never searched."""
    if not isinstance(payload, dict):
        return
    for key in ("model", "model_version", "modelVersion"):
        if isinstance(payload.get(key), str) and payload[key].strip():
            yield payload[key]
    for holder in (payload, payload.get("stats")):
        if not isinstance(holder, dict):
            continue
        for key in ("modelUsage", "models"):
            if isinstance(holder.get(key), dict):
                yield from (str(name) for name in holder[key])
    for key in ("message", "item", "turn", "error"):
        if isinstance(payload.get(key), dict):
            yield from models_in(payload[key])


def reported_models(stdout: bytes) -> tuple[str, ...]:
    """Every model named on stdout, in order of appearance."""
    objects = read_stdout(stdout).objects
    return tuple(dict.fromkeys(model for obj in objects for model in models_in(obj)))


__all__ = ["models_in", "reported_models"]

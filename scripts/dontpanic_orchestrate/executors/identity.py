"""Every model a provider's output names, read before any status branch."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from dontpanic_orchestrate.executors.diagnostics import occurrences, original_key, read_stdout


def models_in(payload: Any) -> Iterator[str]:
    """Models named by one protocol object, every occurrence of a repeated key
    included. Reply text is never searched."""
    if not isinstance(payload, dict):
        return
    for key in ("model", "model_version", "modelVersion"):
        for value in occurrences(payload, key):
            if isinstance(value, str) and value.strip():
                yield value
    for holder in (payload, *occurrences(payload, "stats")):
        if not isinstance(holder, dict):
            continue
        for key in ("modelUsage", "models"):
            for usage in occurrences(holder, key):
                if isinstance(usage, dict):
                    yield from (original_key(str(name)) for name in usage)
    for key in ("message", "item", "turn", "error"):
        for value in occurrences(payload, key):
            yield from models_in(value)


def reported_models(stdout: bytes) -> tuple[str, ...]:
    """Every model named on stdout, in order of appearance."""
    objects = read_stdout(stdout).objects
    return tuple(dict.fromkeys(model for obj in objects for model in models_in(obj)))


__all__ = ["models_in", "reported_models"]

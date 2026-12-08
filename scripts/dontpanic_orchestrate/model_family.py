"""Model family resolution (M1): which vendor's model really did the work.

Independence between writer and auditor is judged by family. An unknown family
is never assumed independent: an explicit model nobody has mapped does NOT
inherit its harness's vendor. Bare CLI aliases (``opus``, ``sonnet``) are
unknown until mapped in ``executor_policy.families`` or ``model_aliases``.

Resolve ``model_aliases`` before calling.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from fnmatch import fnmatchcase

from dontpanic_orchestrate.config.worker_profiles import normalize_harness

BUILTIN_FAMILY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("anthropic", r"^(?:anthropic/|claude)"),
    ("google", r"^(?:google/|gemini)"),
    ("openai", r"^(?:openai/|gpt-|codex|o[134](?:$|-))"),
    ("xai", r"^(?:x-ai/|grok)"),
)
"""Built-in model slug patterns. User config cannot remap these."""

_BUILTIN = tuple((family, re.compile(rx)) for family, rx in BUILTIN_FAMILY_PATTERNS)

HARNESS_DEFAULT_FAMILIES: dict[str, str] = {
    "claude": "anthropic",
    "gemini": "google",
    "codex": "openai",
}
"""Family used only when no model is set."""


UNRECOGNIZED_MODEL = "unrecognized"

# Known model ids only: an optional vendor prefix, a known stem, then short
# lowercase segments. Anything long or random-looking does not fit.
_KNOWN_MODEL_RE = re.compile(
    r"(?:(?:anthropic|google|openai|x-ai|meta-llama|mistralai|qwen|deepseek)/)?"
    r"(?:claude|gemini|gpt|codex|o[134]|grok|llama[0-9]?|qwen[0-9]?|mistral|mixtral|gemma[0-9]?"
    r"|deepseek|phi[0-9]?|opus|sonnet|haiku|fable)"
    r"(?:[-.:](?:[0-9]{1,8}[a-z]{0,2}|[a-z]{1,10}[0-9]?)){0,8}"
    r"(?:\[1m\])?"
)


def stored_model(model: object) -> str | None:
    """The only form a model identity may be persisted in: a known model id, or
    ``"unrecognized"``. Resolve families from the original, before this."""
    if model is None or model == "":
        return None
    if isinstance(model, str) and len(model) <= 80 and _KNOWN_MODEL_RE.fullmatch(model):
        return model
    return UNRECOGNIZED_MODEL


def resolve_family(
    harness: str, model: str | None, families: Mapping[str, str] | None = None
) -> str | None:
    """Family for a harness + model pair, or None when unknown."""
    # A model read back from stored JSON may be any type.
    if model is not None and not isinstance(model, str):
        return None
    slug = (model or "").strip().lower()
    if not slug:
        return HARNESS_DEFAULT_FAMILIES.get(normalize_harness((harness or "").strip().lower()))
    for family, pattern in _BUILTIN:
        if pattern.search(slug):
            return family
    if families:
        lowered = {key.strip().lower(): value for key, value in families.items()}
        if slug in lowered:
            return lowered[slug]
        matches = [key for key in lowered if fnmatchcase(slug, key)]
        if matches:
            return lowered[max(matches, key=lambda key: (len(key), key))]
    return None


__all__ = [
    "BUILTIN_FAMILY_PATTERNS",
    "HARNESS_DEFAULT_FAMILIES",
    "UNRECOGNIZED_MODEL",
    "resolve_family",
    "stored_model",
]

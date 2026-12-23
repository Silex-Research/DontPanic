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

TRUSTED_MODELS: frozenset[str] = frozenset(
    {
        # Defaults and examples this repo's executors, roles and docs use.
        "claude-opus-5",
        "claude-sonnet-5",
        "gemini-4-neon",
        "gpt-5.2-codex",
        "gpt-5.2",
        "openai/gpt-5.2",
        "x-ai/grok-4.5",
    }
)
"""Base model ids that may be persisted or printed, as they are or with one
suffix of :data:`_VARIANT_RE`. A provider can report any string, so every other
identity is stored as ``"unrecognized"``. Family resolution is separate and in
memory only."""

_MONTH = "(?:0[1-9]|1[0-2])"
_DAY = "(?:0[1-9]|[12][0-9]|3[01])"
_VARIANT_RE = re.compile(
    rf"-(?:20[2-9][0-9]{_MONTH}{_DAY}|20[2-9][0-9]-{_MONTH}-{_DAY}|preview|latest)"
)
"""All that may follow a trusted id: one date or one fixed word."""


def is_variant(model: str, base: str) -> bool:
    """``model`` is ``base`` itself or a dated or variant form of it."""
    return model == base or bool(
        model.startswith(base) and _VARIANT_RE.fullmatch(model, len(base))
    )


def _is_trusted(model: str) -> bool:
    return any(is_variant(model, base) for base in TRUSTED_MODELS)


def stored_model(model: object) -> str | None:
    """The only form a model identity may be persisted in: a trusted id, a dated
    or variant form of one, or ``"unrecognized"``. Resolve families from the
    original, before this."""
    if model is None or model == "":
        return None
    if isinstance(model, str) and _is_trusted(model):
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
    "is_variant",
    "resolve_family",
    "stored_model",
]

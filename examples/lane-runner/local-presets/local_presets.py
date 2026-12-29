"""Presets and model families for local OpenAI-compatible endpoints.

Standalone: standard library only, no DontPanic imports, no network access.
Nothing here registers an executor.
"""

from __future__ import annotations

import ipaddress
import json
import re
from pathlib import Path

SCHEMA_VERSION = 1
UNKNOWN_FAMILY = "unknown"

_HERE = Path(__file__).resolve().parent
PRESETS_PATH = _HERE / "presets.json"
FAMILY_MAP_PATH = _HERE / "family_map.json"

_PRESET_FIELDS = {"label", "default_port", "base_url_pattern", "audit_only"}
_FAMILY_NAME_RE = re.compile(r"[a-z][a-z0-9_-]*")
# A hostname is dot-separated labels. Each label is 1-63 ASCII letters, digits
# or hyphens, and starts and ends with a letter or digit. So empty labels
# ("a..b", a trailing dot) and labels that start or end with a hyphen are
# rejected. The total length is not limited here.
_HOSTNAME_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HOSTNAME_RE = re.compile(rf"{_HOSTNAME_LABEL}(?:\.{_HOSTNAME_LABEL})*")
# The whole authority is exactly {host}:{port}, so the caller's host and port
# always decide the destination. Then an optional path of plain segments: no
# userinfo, query, fragment, escapes, empty segments or further placeholders.
_BASE_URL_PATTERN_RE = re.compile(
    r"https?://\{host\}:\{port\}(?P<path>(?:/[A-Za-z0-9._~-]+)*/?)"
)


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate key: {key!r}")
        result[key] = value
    return result


def _load_table(path, section):
    """Read one versioned JSON table. Raises ValueError if it is malformed."""
    data = json.loads(
        Path(path).read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
    )
    if not isinstance(data, dict) or set(data) != {"schema_version", section}:
        raise ValueError(f"expected exactly 'schema_version' and {section!r}")
    version = data["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ValueError(f"unsupported schema_version: {version!r}")
    if not isinstance(data[section], dict):
        raise ValueError(f"{section!r} must be an object")
    return data[section]


def _is_port(value):
    return type(value) is int and 1 <= value <= 65535


def _is_base_url_pattern(pattern):
    # Exactly str: a subclass could override replace() and change the result.
    if type(pattern) is not str:
        return False
    match = _BASE_URL_PATTERN_RE.fullmatch(pattern)
    if match is None:
        return False
    # Dot segments would be resolved away by clients; keep the path literal.
    return not any(segment in (".", "..") for segment in match["path"].split("/"))


def _validate_preset(name, preset):
    """Return (base_url_pattern, default_port) of a well-formed, audit-only preset.

    Raises ValueError otherwise. Callers must use the returned values, which
    are the ones that were checked, and not read the preset again.
    """
    # Exactly dict: a subclass could answer validation and later reads differently.
    if type(preset) is not dict or set(preset) != _PRESET_FIELDS:
        raise ValueError(f"{name}: fields must be {sorted(_PRESET_FIELDS)}")
    label = preset["label"]
    default_port = preset["default_port"]
    pattern = preset["base_url_pattern"]
    audit_only = preset["audit_only"]
    if not isinstance(label, str) or not label:
        raise ValueError(f"{name}: label must be a non-empty string")
    if not _is_port(default_port):
        raise ValueError(f"{name}: default_port must be 1-65535")
    if not _is_base_url_pattern(pattern):
        raise ValueError(
            f"{name}: base_url_pattern must be http(s)://{{host}}:{{port}} "
            "plus an optional plain path"
        )
    # These are chat-only presets. A data edit must not grant more.
    if audit_only is not True:
        raise ValueError(f"{name}: audit_only must be true")
    return pattern, default_port


def load_presets(path=PRESETS_PATH):
    """Return {name: preset}. Every preset must be audit-only."""
    presets = _load_table(path, "presets")
    for name, preset in presets.items():
        _validate_preset(name, preset)
    return presets


def base_url(name, host="127.0.0.1", port=None, presets=None):
    """Build the base URL for a preset. Unknown presets raise ValueError.

    A caller-supplied presets table is not trusted: the selected preset is
    validated again here, so a malformed or mutated one raises ValueError
    instead of choosing the destination.
    """
    table = load_presets() if presets is None else presets
    if type(table) is not dict:
        raise ValueError("presets must be a dict")
    # Exactly str: a subclass could override __hash__/__eq__ to select a
    # different preset than the one its text names.
    if type(name) is not str:
        # Its repr is not trusted: a subclass could make repr() raise.
        raise ValueError("unknown preset: name must be exactly a str")
    if name not in table:
        raise ValueError(f"unknown preset: {name!r}")
    pattern, default_port = _validate_preset(name, table[name])
    port = default_port if port is None else port
    if not _is_port(port):
        # Its repr is not trusted: an arbitrary object could make repr() raise.
        raise ValueError("invalid port: must be an int from 1 to 65535")
    # Exactly str: a subclass could override the checks or formatting below.
    if type(host) is not str:
        raise ValueError("host must be a str")
    if ":" in host:
        # IPv6 literal, given without brackets. Zone ids are not supported.
        if "%" in host:
            raise ValueError(f"invalid host: {host!r}")
        ipaddress.IPv6Address(host)  # raises a ValueError subclass
        host = f"[{host}]"
    elif not _HOSTNAME_RE.fullmatch(host):
        raise ValueError(f"invalid host: {host!r}")
    return pattern.replace("{host}", host).replace("{port}", str(port))


def _validate_family_map(families):
    """Return a plain copy of a well-formed {lowercase model id: family} table.

    Raises ValueError otherwise. Callers must look up in the returned copy,
    which holds the entries that were checked, and not in the argument.
    """
    # Exactly dict: a subclass could answer validation and later reads differently.
    if type(families) is not dict:
        raise ValueError("families must be a dict")
    checked = {}
    for model, family in families.items():
        # Exactly str, checked before anything else touches the key or value:
        # a subclass could override __hash__/__eq__ to match an unlisted
        # model, or the methods used below. Its repr is not trusted either.
        if type(model) is not str:
            raise ValueError("model id must be exactly a str")
        if (
            not model
            or not model.isascii()
            or model != model.lower()
            or any(char in model for char in "*?[]")
            or any(char.isspace() for char in model)
        ):
            raise ValueError(f"model id must be a lowercase literal: {model!r}")
        if type(family) is not str:
            raise ValueError(f"{model}: family must be exactly a str")
        if not _FAMILY_NAME_RE.fullmatch(family) or family == UNKNOWN_FAMILY:
            raise ValueError(f"{model}: invalid family: {family!r}")
        checked[model] = family
    return checked


def load_family_map(path=FAMILY_MAP_PATH):
    """Return {lowercase model id: family}. Ids are literal, never patterns."""
    return _validate_family_map(_load_table(path, "families"))


def resolve_local_family(model, families=None):
    """Family for a local model id, or 'unknown'.

    Only a whole-id match counts (ASCII case is ignored). There is no prefix,
    pattern or tag fallback, so fine-tunes, new tags and re-uploads stay
    unknown until someone lists them.

    'unknown' means no evidence. It is not a family and must never count as
    independent of any other family, including another 'unknown'.

    A caller-supplied families table is not trusted: it is validated again
    here, entry by entry. Anything but an exact dict of exact-str lowercase
    literal ids to exact-str valid families raises ValueError.
    """
    table = load_family_map() if families is None else _validate_family_map(families)
    # Exactly str: a subclass could override lower() to name a listed model.
    # isascii first: some non-ASCII characters lowercase into ASCII.
    if type(model) is not str or not model.isascii():
        return UNKNOWN_FAMILY
    return table.get(model.lower(), UNKNOWN_FAMILY)

"""Pre-dispatch Gemini CLI auth preflight (issue #109).

Computes the effective auth type for Gemini CLI 0.72.0 twice before spawning
the subprocess — once with the workspace ``.gemini/settings.json`` layer and
once without it — and refuses unless both resolve strictly to
``gemini-api-key``.

Mirrors logic read from the installed Gemini CLI 0.72.0 bundle
(``/opt/homebrew/lib/node_modules/@google/gemini-cli/bundle``):

- ``chunk-CP2ZRJOD.js``:
  - ``homedir()``: uses ``GEMINI_CLI_HOME`` if set, else OS home directory.
  - ``Storage.getGlobalGeminiDir()`` / ``Storage.getGlobalSettingsPath()``:
    ``<home>/.gemini/settings.json``.
  - ``Storage.getWorkspaceSettingsPath()``:
    ``<workspace>/.gemini/settings.json``.
  - ``Storage.isWorkspaceHomeDir()``: skips workspace settings when the
    workspace realpath equals the home realpath.
  - ``getSystemSettingsPath()``: ``GEMINI_CLI_SYSTEM_SETTINGS_PATH`` env, else
    ``/Library/Application Support/GeminiCli/settings.json`` on darwin, else
    ``/etc/gemini-cli/settings.json``.
  - ``getSystemDefaultsPath()``: ``GEMINI_CLI_SYSTEM_DEFAULTS_PATH`` env, else
    ``system-defaults.json`` alongside the system settings path.
  - ``isFileAndDirectorySecureSync`` / ``checkPosixStatsSecurity``: system and
    system-defaults files are loaded ONLY when the file and every ancestor
    directory are owned by root (uid 0) and not group- or other-writable;
    otherwise the CLI skips them and treats the layer as ``{}``.
- ``chunk-43ORM4XC.js``:
  - ``_doLoadSettings`` / ``loadSystemFile``: load order and security skip for
    system layers.
  - ``mergeSettings``: precedence (last defined value wins):
    schema defaults < system-defaults < user < workspace (when trusted) < system.
  - ``findEnvFile`` / ``loadEnvironment``: walks upward from workspace checking
    ``<dir>/.gemini/.env`` then ``<dir>/.env`` at each level, then falls back to
    ``<home>/.gemini/.env`` then ``<home>/.env``; variables already present in
    the process environment are never overwritten.
  - ``GEMINI_CLI_AUTH_OVERRIDE``: a valid ``AuthType`` rewrites the USER
    layer's ``security.auth.selectedType`` before merging (invalid values are
    ignored by the CLI; this preflight conservatively refuses unknown values).
- ``gemini-3QGW7DCE.js`` / ``gemini-WZWZZYPL.js``:
  - startup: with no ``selectedType`` and ``CLOUD_SHELL`` or
    ``GEMINI_CLI_USE_COMPUTE_ADC`` equal to ``"true"``, the CLI selects
    ``compute-default-credentials`` even when ``GEMINI_API_KEY`` is set.
  - startup: with ``--skip-trust`` alone (and without injecting
    ``GEMINI_CLI_TRUST_WORKSPACE``), the CLI's first settings load runs before
    ``--skip-trust`` is parsed, so that load is untrusted and ignores the
    workspace ``.gemini/settings.json`` file, whereas a trusted folder (operator
    ``GEMINI_CLI_TRUST_WORKSPACE``, ``trustedFolders.json``, or folder-trust
    disabled) would apply it. Because the preflight cannot know which stack the
    CLI will use, it computes the effective auth type twice — once with the
    workspace ``.gemini/settings.json`` layer and once without it — and refuses
    unless both are ``gemini-api-key`` (and both pass ``enforcedType``).
  - ``validateNonInteractiveAuth``:
    ``effectiveAuthType = configuredAuthType || getAuthTypeFromEnv()`` where
    ``configuredAuthType`` is merged ``security.auth.selectedType``; if merged
    ``security.auth.enforcedType`` is set and differs from the effective type,
    the CLI exits 41; ``security.auth.useExternal`` skips ``validateAuthMethod``.
- ``chunk-NNAVPOZ2.js``:
  - ``getAuthTypeFromEnv`` order:
    1. ``GOOGLE_GENAI_USE_GCA == "true"`` -> ``oauth-personal``
    2. ``GOOGLE_GENAI_USE_VERTEXAI == "true"`` -> ``vertex-ai``
    3. ``GOOGLE_GEMINI_BASE_URL`` set -> ``gateway``
    4. ``GEMINI_API_KEY`` set -> ``gemini-api-key``
    5. ``CLOUD_SHELL == "true"`` or ``GEMINI_CLI_USE_COMPUTE_ADC == "true"`` ->
       ``compute-default-credentials``
    6. otherwise ``None``
  - ``AuthType`` values: ``oauth-personal``, ``gemini-api-key``, ``vertex-ai``,
    ``compute-default-credentials``, ``gateway``, ``cloud-shell``.

Stricter than the CLI on purpose: comments or other non-strict JSON, ``$``
interpolation, ``useExternal``, an unknown override, restricted mode, and a
``.env`` containing NUL bytes, a misplaced U+FEFF, or any auth-flag /
``GEMINI_CLI_*`` / ``GEMINI_RESTRICTED_MODE`` name (unless already set in the
process environment) are all refused.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

REQUIRED_AUTH_TYPE = "gemini-api-key"

KNOWN_AUTH_TYPES: frozenset[str] = frozenset(
    {
        "oauth-personal",
        "gemini-api-key",
        "vertex-ai",
        "compute-default-credentials",
        "gateway",
        "cloud-shell",
    }
)

# The line grammar of ``dotenv.parse``, which the CLI uses for ``.env`` files.
_DOTENV_LINE_RE = re.compile(
    r"""^\s*(?:export\s+)?([\w.-]+)(?:\s*=\s*?|:\s+?)"""
    r"""(\s*'(?:\\'|[^'])*'|\s*"(?:\\"|[^"])*"|\s*`(?:\\`|[^`])*`|[^#\r\n]+)?"""
    r"""\s*(?:#.*)?$""",
    re.MULTILINE,
)
_AUTH_FLAG_ENV_KEYS: tuple[str, ...] = (
    "GOOGLE_GENAI_USE_GCA",
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GEMINI_BASE_URL",
    "CLOUD_SHELL",
    "GEMINI_CLI_USE_COMPUTE_ADC",
)
# Raw .env name checks run independently of the dotenv parser so comments,
# quoting, or parser mismatches cannot hide auth flags or CLI controls.
_DOTENV_REFUSED_NAMES: tuple[str, ...] = (
    *_AUTH_FLAG_ENV_KEYS,
    "GEMINI_RESTRICTED_MODE",
)
_DOTENV_GEMINI_CLI_NAME_RE = re.compile(r"GEMINI_CLI_[A-Z0-9_]*")

_DARWIN_SYSTEM_SETTINGS_PATH = "/Library/Application Support/GeminiCli/settings.json"
_POSIX_SYSTEM_SETTINGS_PATH = "/etc/gemini-cli/settings.json"


@dataclass(frozen=True)
class AuthPreflightResult:
    """Outcome of :func:`check_gemini_auth`. Never contains secret values."""

    ok: bool
    effective_type: str | None
    reason: str
    details: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _AuthLayer:
    selected_type: str | None = None
    selected_type_set: bool = False
    enforced_type: str | None = None
    ignore_local_env: bool | None = None


def _resolve_home(env: Mapping[str, str]) -> str:
    """Mirror ``homedir()`` in ``chunk-CP2ZRJOD.js``."""
    return env.get("GEMINI_CLI_HOME") or env.get("HOME") or os.path.expanduser("~")


def default_system_settings_path() -> str:
    """The CLI's system settings path when no env override is set."""
    if sys.platform == "darwin":
        return _DARWIN_SYSTEM_SETTINGS_PATH
    return _POSIX_SYSTEM_SETTINGS_PATH


def _get_system_settings_path(env: Mapping[str, str]) -> str:
    """Mirror ``getSystemSettingsPath()`` in ``chunk-CP2ZRJOD.js``."""
    return env.get("GEMINI_CLI_SYSTEM_SETTINGS_PATH") or default_system_settings_path()


def _get_system_defaults_path(env: Mapping[str, str], system_settings_path: str) -> str:
    """Mirror ``getSystemDefaultsPath()`` in ``chunk-CP2ZRJOD.js``."""
    override = env.get("GEMINI_CLI_SYSTEM_DEFAULTS_PATH")
    if override:
        return override
    return os.path.join(os.path.dirname(system_settings_path), "system-defaults.json")


def _posix_stats_secure(st: os.stat_result) -> bool:
    """Mirror ``checkPosixStatsSecurity`` in ``chunk-CP2ZRJOD.js``."""
    return st.st_uid == 0 and (st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)) == 0


def is_system_file_secure(path: str) -> bool:
    """Return True iff ``path`` and every ancestor directory are root-owned
    and not group- or other-writable.

    Mirrors ``isFileAndDirectorySecureSync`` / ``checkPosixStatsSecurity`` in
    ``chunk-CP2ZRJOD.js``.
    """
    try:
        abs_path = os.path.abspath(path)
        cur = abs_path
        while True:
            lst = os.lstat(cur)
            if stat.S_ISLNK(lst.st_mode):
                if lst.st_uid != 0:
                    return False
            elif not _posix_stats_secure(lst):
                return False
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent

        real_path = os.path.realpath(abs_path)
        file_st = os.stat(real_path)
        if not stat.S_ISREG(file_st.st_mode) or not _posix_stats_secure(file_st):
            return False

        cur = os.path.dirname(real_path)
        while True:
            dir_st = os.stat(cur)
            if not _posix_stats_secure(dir_st):
                return False
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
    except OSError:
        return False
    return True


def _read_settings_file(path: str) -> str:
    """Read raw UTF-8 text from a settings file."""
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _reject_constant(name: str) -> None:
    # ``NaN`` / ``Infinity`` are valid to Python but not to the CLI, which
    # would drop the whole file and fall back to a lower layer.
    raise ValueError(name)


def _load_layer(
    path: str,
    label: str,
    *,
    require_root_secure: bool,
    details: list[str],
) -> tuple[_AuthLayer | None, str | None]:
    """Load and validate one settings layer.

    Returns ``(layer, None)`` on success or ``(None, fixed_reason)`` on refusal.
    """
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return _AuthLayer(), None
    except OSError:
        return None, f"unreadable {label} settings"

    if require_root_secure and not is_system_file_secure(path):
        details.append(f"{label} settings ignored: failed root ownership/permission check")
        return _AuthLayer(), None

    # A FIFO or device would block the read.
    if not os.path.isfile(path):
        return None, f"unreadable {label} settings"
    try:
        raw_text = _read_settings_file(path)
    except (OSError, UnicodeDecodeError):
        return None, f"unreadable {label} settings"

    try:
        data: Any = json.loads(raw_text, parse_constant=_reject_constant)
    except ValueError:
        return None, f"invalid JSON in {label} settings"

    if not isinstance(data, dict):
        return None, f"invalid {label} settings structure"

    advanced = data.get("advanced")
    ignore_raw = advanced.get("ignoreLocalEnv") if isinstance(advanced, dict) else None

    security = data.get("security")
    if security is not None and not isinstance(security, dict):
        return None, f"invalid {label} settings structure"
    auth = (security or {}).get("auth")
    if auth is not None and not isinstance(auth, dict):
        return None, f"invalid {label} settings structure"
    auth = auth or {}

    if auth.get("useExternal"):
        return None, f"external auth enabled in {label} settings"

    selected_type_set = "selectedType" in auth
    selected_type: str | None = None
    if selected_type_set:
        raw_selected = auth["selectedType"]
        if raw_selected is None:
            selected_type = None
        elif not isinstance(raw_selected, str):
            return None, f"invalid selectedType in {label} settings"
        elif raw_selected == "":
            selected_type = None
        elif "$" in raw_selected:
            return None, f"unsupported env interpolation in {label} settings"
        elif not raw_selected.strip():
            return None, f"invalid selectedType in {label} settings"
        else:
            selected_type = raw_selected

    raw_enforced = auth.get("enforcedType")
    if raw_enforced is not None:
        if not isinstance(raw_enforced, str):
            return None, f"invalid enforcedType in {label} settings"
        if "$" in raw_enforced:
            return None, f"unsupported env interpolation in {label} settings"

    details.append(f"loaded {label} settings")
    layer = _AuthLayer(
        selected_type=selected_type,
        selected_type_set=selected_type_set,
        enforced_type=raw_enforced,
        ignore_local_env=None if ignore_raw is None else bool(ignore_raw),
    )
    return layer, None


def _find_env_file(workspace: str, home: str, *, ignore_local_env: bool) -> str | None:
    """Mirror ``findEnvFile`` in ``chunk-43ORM4XC.js``."""
    cur = workspace
    while True:
        candidate = os.path.join(cur, ".gemini", ".env")
        if os.path.exists(candidate):
            return candidate
        candidate = os.path.join(cur, ".env")
        if os.path.exists(candidate) and (not ignore_local_env or cur == home):
            return candidate
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent

    for candidate in (
        os.path.join(home, ".gemini", ".env"),
        os.path.join(home, ".env"),
    ):
        if os.path.exists(candidate):
            return candidate
    return None


def _read_dotenv_bytes(path: str) -> bytes | None:
    """Read raw bytes from a regular ``.env`` file; ``None`` on read error."""
    if not os.path.isfile(path):
        return None
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as fh:
            return fh.read()
    except OSError:
        return None


def _check_dotenv_raw(raw_bytes: bytes, env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Run parser-independent raw checks on ``.env`` bytes.

    Returns ``(decoded_text, None)`` on pass or ``(None, reason)`` on refusal.
    Never includes file contents in the refusal reason.
    """
    if b"\x00" in raw_bytes:
        return None, ".env contains a NUL byte"
    text = raw_bytes.decode("utf-8", errors="replace")
    if "\ufeff" in text[1:]:
        return None, ".env contains a misplaced U+FEFF"
    for name in _DOTENV_REFUSED_NAMES:
        if name in text and name not in env:
            return None, f".env names {name}"
    for match in _DOTENV_GEMINI_CLI_NAME_RE.finditer(text):
        name = match.group(0)
        if name not in env:
            return None, ".env names GEMINI_CLI_*"
    return text, None


def _parse_dotenv_text(text: str) -> dict[str, str]:
    """``KEY=VALUE`` pairs from already-checked ``.env`` text. ``GEMINI_API_KEY``
    is reduced to a presence marker so no secret value leaves this function.
    """
    body = text.removeprefix("\ufeff")
    values: dict[str, str] = {}
    for match in _DOTENV_LINE_RE.finditer(body):
        key = match.group(1)
        val = (match.group(2) or "").strip()
        if len(val) > 1 and val[0] == val[-1] and val[0] in "'\"`":
            val = val[1:-1]
        if key == "GEMINI_API_KEY":
            val = "set" if val else ""
        values[key] = val
    return values


def _auth_type_from_env(flags: Mapping[str, str], has_api_key: bool) -> str | None:
    """Mirror ``getAuthTypeFromEnv`` in ``chunk-NNAVPOZ2.js``."""
    if flags.get("GOOGLE_GENAI_USE_GCA") == "true":
        return "oauth-personal"
    if flags.get("GOOGLE_GENAI_USE_VERTEXAI") == "true":
        return "vertex-ai"
    if flags.get("GOOGLE_GEMINI_BASE_URL"):
        return "gateway"
    if has_api_key:
        return REQUIRED_AUTH_TYPE
    if flags.get("CLOUD_SHELL") == "true" or flags.get("GEMINI_CLI_USE_COMPUTE_ADC") == "true":
        return "compute-default-credentials"
    return None


def _refusal(
    reason: str, details: list[str], effective_type: str | None = None
) -> AuthPreflightResult:
    return AuthPreflightResult(
        ok=False, effective_type=effective_type, reason=reason, details=details
    )


def _evaluate_stack(
    layers: tuple[_AuthLayer, ...],
    stack_label: str,
    flags: Mapping[str, str],
    has_api_key: bool,
    details: list[str],
) -> AuthPreflightResult:
    """Merge ``layers`` and run env-fallback, enforcedType, and redirect checks."""
    merged_selected: str | None = None
    merged_enforced: str | None = None
    for layer in layers:
        if layer.selected_type_set:
            merged_selected = layer.selected_type
        if layer.enforced_type is not None:
            merged_enforced = layer.enforced_type

    effective = merged_selected or _auth_type_from_env(flags, has_api_key)
    if not merged_selected and (
        flags.get("CLOUD_SHELL") == "true" or flags.get("GEMINI_CLI_USE_COMPUTE_ADC") == "true"
    ):
        effective = "compute-default-credentials"
    safe_effective = effective if effective in KNOWN_AUTH_TYPES else None

    if merged_enforced is not None and merged_enforced != REQUIRED_AUTH_TYPE:
        return _refusal(f"enforcedType is not {REQUIRED_AUTH_TYPE}", details, safe_effective)

    if effective != REQUIRED_AUTH_TYPE:
        if effective is None:
            reason = f"no auth type resolved {stack_label} (GEMINI_API_KEY not set)"
        elif safe_effective is not None:
            reason = (
                f"effective auth type {stack_label} is {safe_effective}, not {REQUIRED_AUTH_TYPE}"
            )
        else:
            reason = f"effective auth type {stack_label} is unknown"
        return _refusal(reason, details, safe_effective)

    # These switch or redirect the provider whatever selectedType says.
    if flags.get("GOOGLE_GENAI_USE_GCA") == "true":
        reason = "GOOGLE_GENAI_USE_GCA=true conflicts with API-key auth"
    elif flags.get("GOOGLE_GENAI_USE_VERTEXAI") == "true":
        reason = "GOOGLE_GENAI_USE_VERTEXAI=true conflicts with API-key auth"
    elif flags.get("GOOGLE_GEMINI_BASE_URL"):
        reason = "GOOGLE_GEMINI_BASE_URL is set and redirects provider"
    else:
        return AuthPreflightResult(
            ok=True, effective_type=REQUIRED_AUTH_TYPE, reason="ok", details=details
        )
    return _refusal(reason, details, safe_effective)


def _check_gemini_auth_inner(
    env: Mapping[str, str],
    workspace: str | os.PathLike[str] | None,
) -> AuthPreflightResult:
    details: list[str] = []
    # The CLI sees its cwd with symlinks resolved, and resolves relative
    # override paths against it.
    ws = os.path.realpath(os.fspath(workspace) if workspace else os.getcwd())
    home = os.path.normpath(os.path.join(ws, _resolve_home(env)))

    if env.get("GEMINI_RESTRICTED_MODE") == "true":
        return _refusal("GEMINI_RESTRICTED_MODE=true is not supported", details)

    system_settings_path = os.path.join(ws, _get_system_settings_path(env))
    system_defaults_path = os.path.join(ws, _get_system_defaults_path(env, system_settings_path))
    user_settings_path = os.path.join(home, ".gemini", "settings.json")
    workspace_settings_path = os.path.join(ws, ".gemini", "settings.json")

    system_defaults_layer, err = _load_layer(
        system_defaults_path,
        "system-defaults",
        require_root_secure=True,
        details=details,
    )
    if err is not None or system_defaults_layer is None:
        return _refusal(err or "preflight error", details)

    user_layer, err = _load_layer(
        user_settings_path,
        "user",
        require_root_secure=False,
        details=details,
    )
    if err is not None or user_layer is None:
        return _refusal(err or "preflight error", details)

    # chunk-43ORM4XC.js: GEMINI_CLI_AUTH_OVERRIDE rewrites the USER layer's
    # security.auth.selectedType before merging. Conservative: refuse unknown.
    auth_override = env.get("GEMINI_CLI_AUTH_OVERRIDE")
    if auth_override:
        if auth_override not in KNOWN_AUTH_TYPES:
            return _refusal("unknown GEMINI_CLI_AUTH_OVERRIDE value", details)
        user_layer = dataclasses.replace(
            user_layer, selected_type=auth_override, selected_type_set=True
        )
        details.append(f"applied GEMINI_CLI_AUTH_OVERRIDE={auth_override} to user layer")

    # chunk-CP2ZRJOD.js: Storage.isWorkspaceHomeDir() skips workspace settings
    # when workspace realpath equals home realpath. Otherwise load them so we
    # can evaluate the merged auth stack both with and without the workspace
    # layer.
    if ws == os.path.realpath(home):
        workspace_layer: _AuthLayer | None = _AuthLayer()
        details.append("skipped workspace settings (workspace equals home)")
    else:
        workspace_layer, err = _load_layer(
            workspace_settings_path,
            "workspace",
            require_root_secure=False,
            details=details,
        )
    if err is not None or workspace_layer is None:
        return _refusal(err or "preflight error", details)

    system_layer, err = _load_layer(
        system_settings_path,
        "system",
        require_root_secure=True,
        details=details,
    )
    if err is not None or system_layer is None:
        return _refusal(err or "preflight error", details)

    # Compute ignoreLocalEnv once across all loaded layers so .env discovery
    # runs once conservatively.
    ignore_local_env = False
    for layer in (system_defaults_layer, user_layer, workspace_layer, system_layer):
        if layer.ignore_local_env is not None:
            ignore_local_env = layer.ignore_local_env

    # Environment for auth detection: given env + single .env file (without
    # overwriting keys already present in env). Raw checks run first on the
    # raw bytes/text before the dotenv parser.
    dotenv: dict[str, str] = {}
    env_file = _find_env_file(ws, home, ignore_local_env=ignore_local_env)
    if env_file is not None:
        details.append("found .env file")
        raw_bytes = _read_dotenv_bytes(env_file)
        if raw_bytes is not None:
            dotenv_text, dotenv_err = _check_dotenv_raw(raw_bytes, env)
            if dotenv_err is not None or dotenv_text is None:
                return _refusal(dotenv_err or "preflight error", details)
            dotenv = _parse_dotenv_text(dotenv_text)

    flags: dict[str, str] = {}
    for key in _AUTH_FLAG_ENV_KEYS:
        value = env[key] if key in env else dotenv.get(key)
        if value is not None:
            flags[key] = value
    if "GEMINI_API_KEY" in env:
        has_api_key = bool((env["GEMINI_API_KEY"] or "").strip())
    else:
        has_api_key = bool(dotenv.get("GEMINI_API_KEY"))

    # Precedence (last set value wins; an explicit null or "" selectedType
    # resets to unset so environment fallback runs):
    # schema defaults < system-defaults < user < workspace (when trusted) < system.
    # Evaluate both stacks and refuse unless both resolve to gemini-api-key.
    without_workspace = _evaluate_stack(
        (system_defaults_layer, user_layer, system_layer),
        "without the workspace layer",
        flags,
        has_api_key,
        details,
    )
    with_workspace = _evaluate_stack(
        (system_defaults_layer, user_layer, workspace_layer, system_layer),
        "with the workspace layer",
        flags,
        has_api_key,
        details,
    )
    if not without_workspace.ok:
        return without_workspace
    if not with_workspace.ok:
        return with_workspace
    return with_workspace


def check_gemini_auth(
    env: Mapping[str, str],
    workspace: str | os.PathLike[str] | None,
) -> AuthPreflightResult:
    """Compute effective Gemini CLI auth with and without the workspace layer,
    and refuse unless both resolve to ``gemini-api-key``.

    Never raises: any unexpected exception yields ``ok=False`` with
    ``reason="preflight error"``. Never returns secret values.
    """
    try:
        return _check_gemini_auth_inner(env, workspace)
    except Exception:
        return AuthPreflightResult(
            ok=False,
            effective_type=None,
            reason="preflight error",
            details=["unexpected error during auth preflight"],
        )


__all__ = [
    "KNOWN_AUTH_TYPES",
    "REQUIRED_AUTH_TYPE",
    "AuthPreflightResult",
    "check_gemini_auth",
    "default_system_settings_path",
    "is_system_file_secure",
]

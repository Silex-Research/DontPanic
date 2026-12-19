"""Issue #109 — unit tests for the Gemini auth preflight. tmp_path only."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from dontpanic_orchestrate.executors import gemini_auth_preflight as preflight

from .test_gemini_cli_executor import (
    FAKE_KEY,
    auth_settings,
    clean_gemini_home,  # noqa: F401 -- autouse: hermetic HOME for the preflight
    write_settings,
)

OAUTH = auth_settings(selectedType="oauth-personal")
API_KEY = auth_settings(selectedType="gemini-api-key")


@pytest.fixture
def home(clean_gemini_home) -> Path:  # noqa: F811
    return clean_gemini_home


@pytest.fixture
def ws(tmp_path) -> Path:
    path = tmp_path / "worktree"
    path.mkdir()
    return path


def check(home: Path, ws: Path, **extra) -> preflight.AuthPreflightResult:
    env = {"HOME": str(home), "GEMINI_API_KEY": FAKE_KEY, **extra}
    result = preflight.check_gemini_auth({k: v for k, v in env.items() if v is not None}, str(ws))
    assert FAKE_KEY not in repr(result)
    return result


def test_no_settings_resolves_from_the_api_key(home, ws):
    result = check(home, ws)
    assert (result.ok, result.effective_type) == (True, "gemini-api-key")


def test_user_api_key_is_ok(home, ws):
    write_settings(home, API_KEY)
    assert check(home, ws).ok is True


def test_user_oauth_is_refused(home, ws):
    write_settings(home, OAUTH)
    result = check(home, ws)
    assert (result.ok, result.effective_type) == (False, "oauth-personal")


def test_workspace_cannot_override_user_oauth_and_workspace_oauth_refuses(home, ws):
    write_settings(home, OAUTH)
    write_settings(ws, API_KEY)
    without_ws_fail = check(home, ws)
    assert (without_ws_fail.ok, without_ws_fail.effective_type) == (False, "oauth-personal")
    assert "without the workspace layer" in without_ws_fail.reason

    write_settings(home, API_KEY)
    write_settings(ws, OAUTH)
    with_ws_fail = check(home, ws)
    assert (with_ws_fail.ok, with_ws_fail.effective_type) == (False, "oauth-personal")
    assert "with the workspace layer" in with_ws_fail.reason


def test_workspace_equal_to_home_is_not_a_workspace_layer(home, tmp_path, monkeypatch):
    write_settings(home, API_KEY)
    link = tmp_path / "home-link"
    link.symlink_to(home)
    result = check(home, link)
    assert result.ok is True
    assert "skipped workspace settings (workspace equals home)" in result.details
    assert "loaded workspace settings" not in result.details


@pytest.mark.parametrize("layer", ["user", "workspace"])
@pytest.mark.parametrize(
    "auth",
    [
        {"enforcedType": "oauth-personal"},
        {"enforcedType": "vertex-ai", "selectedType": "gemini-api-key"},
        {"enforcedType": "gemini-api-key", "selectedType": "oauth-personal"},
    ],
)
def test_enforced_type_refusals(home, ws, layer, auth):
    write_settings(home if layer == "user" else ws, auth_settings(**auth))
    assert check(home, ws).ok is False


@pytest.mark.parametrize("value", ["oauth-personal", "not-an-auth-type"])
def test_auth_override_is_refused(home, ws, value):
    write_settings(home, API_KEY)
    assert check(home, ws, GEMINI_CLI_AUTH_OVERRIDE=value).ok is False


def test_gemini_cli_home_replaces_home(home, ws, tmp_path):
    other = tmp_path / "cli-home"
    write_settings(home, OAUTH)
    write_settings(other, API_KEY)
    assert check(home, ws, GEMINI_CLI_HOME=str(other)).ok is True

    write_settings(home, API_KEY)
    write_settings(other, OAUTH)
    assert check(home, ws, GEMINI_CLI_HOME=str(other)).ok is False


def test_relative_gemini_cli_home_is_resolved_against_the_workspace(home, ws):
    write_settings(ws / "rel", OAUTH)
    assert check(home, ws, GEMINI_CLI_HOME="rel").ok is False


@pytest.mark.parametrize(
    "extra",
    [
        {"GOOGLE_GENAI_USE_GCA": "true"},
        {"GOOGLE_GENAI_USE_VERTEXAI": "true"},
        {"GOOGLE_GEMINI_BASE_URL": "https://example.invalid"},
        {"GEMINI_RESTRICTED_MODE": "true"},
    ],
)
@pytest.mark.parametrize("selected", [True, False])
def test_redirecting_env_is_refused(home, ws, extra, selected):
    if selected:
        write_settings(home, API_KEY)
    assert check(home, ws, **extra).ok is False


def test_no_key_and_nothing_else_is_refused(home, ws):
    result = check(home, ws, GEMINI_API_KEY=None)
    assert (result.ok, result.effective_type) == (False, None)


@pytest.mark.parametrize("flag", ["CLOUD_SHELL", "GEMINI_CLI_USE_COMPUTE_ADC"])
@pytest.mark.parametrize("key", [FAKE_KEY, None])
def test_compute_adc_wins_when_nothing_is_selected(home, ws, flag, key):
    result = check(home, ws, GEMINI_API_KEY=key, **{flag: "true"})
    assert (result.ok, result.effective_type) == (False, "compute-default-credentials")


@pytest.mark.parametrize(
    "line",
    [
        "GOOGLE_GENAI_USE_GCA=true",
        'export GOOGLE_GENAI_USE_GCA="true"',
        "GOOGLE_GENAI_USE_GCA: true",
        "GOOGLE_GENAI_USE_GCA=true#comment",
        "GOOGLE_GENAI_USE_GCA=`true`",
        "GOOGLE_GENAI_USE_GCA=\n'true'",
    ],
)
@pytest.mark.parametrize("name", [".env", ".gemini/.env"])
def test_workspace_dotenv_is_applied(home, ws, line, name):
    path = ws / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"# comment\n\n{line}\n")
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, ".env names GOOGLE_GENAI_USE_GCA")


def test_dotenv_with_invalid_utf8_is_still_parsed(home, ws):
    (ws / ".env").write_bytes(b"X=\xff\nGOOGLE_GENAI_USE_GCA=true\n")
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, ".env names GOOGLE_GENAI_USE_GCA")


def test_process_env_wins_over_dotenv(home, ws):
    (ws / ".env").write_text("GOOGLE_GENAI_USE_GCA=true\n")
    assert check(home, ws, GOOGLE_GENAI_USE_GCA="false").ok is True


def test_dotenv_search_starts_from_the_resolved_workspace(home, tmp_path):
    real = tmp_path / "parent" / "worktree"
    real.mkdir(parents=True)
    (real.parent / ".env").write_text("GOOGLE_GENAI_USE_GCA=true\n")
    link = tmp_path / "link"
    link.symlink_to(real)
    result = check(home, link)
    assert (result.ok, result.reason) == (False, ".env names GOOGLE_GENAI_USE_GCA")


def test_ignore_local_env_falls_through_to_the_home_dotenv(home, ws):
    (ws / ".env").write_text("UNRELATED=1\n")
    (home / ".env").write_text("GOOGLE_GENAI_USE_GCA=true\n")
    assert check(home, ws).ok is True

    write_settings(home, {"advanced": {"ignoreLocalEnv": True}})
    assert check(home, ws).ok is False


@pytest.mark.parametrize(
    "key",
    [
        "GEMINI_CLI_HOME",
        "GEMINI_CLI_SYSTEM_SETTINGS_PATH",
        "GEMINI_CLI_SYSTEM_DEFAULTS_PATH",
        "GEMINI_CLI_AUTH_OVERRIDE",
        "GEMINI_CLI_TRUST_WORKSPACE",
        "GEMINI_CLI_ANYTHING",
        "GEMINI_RESTRICTED_MODE",
    ],
)
def test_dotenv_that_relocates_settings_is_refused(home, ws, key):
    (ws / ".env").write_text(f"{key}=somewhere\n")
    result = check(home, ws)
    expected_reason = (
        ".env names GEMINI_CLI_*" if key.startswith("GEMINI_CLI_") else f".env names {key}"
    )
    assert (result.ok, result.reason) == (False, expected_reason)


@pytest.mark.parametrize("layer", ["user", "workspace"])
@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        '// comment\n{"security": {}}',
        '{"x": NaN}',
        "[]",
        '"text"',
        {"security": "x"},
        {"security": {"auth": []}},
        auth_settings(selectedType=1),
        auth_settings(enforcedType=["gemini-api-key"]),
        auth_settings(selectedType="$AUTH"),
        auth_settings(selectedType="gemini-api-key", useExternal=True),
    ],
)
def test_unevaluable_settings_are_refused(home, ws, layer, content):
    write_settings(home if layer == "user" else ws, content)
    assert check(home, ws).ok is False


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read a chmod 000 file")
def test_unreadable_settings_are_refused(home, ws):
    path = write_settings(home, API_KEY)
    path.chmod(0)
    try:
        result = check(home, ws)
    finally:
        path.chmod(0o600)
    assert (result.ok, result.reason) == (False, "unreadable user settings")


def test_never_raises(home, ws, monkeypatch):
    write_settings(home, API_KEY)

    def _boom(path):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(preflight, "_read_settings_file", _boom)
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, "preflight error")
    assert "secret detail" not in repr(result)


def test_insecure_system_file_is_ignored(home, ws, tmp_path):
    write_settings(home, API_KEY)
    system = write_settings(tmp_path / "system", OAUTH)
    result = check(home, ws, GEMINI_CLI_SYSTEM_SETTINGS_PATH=str(system))
    assert result.ok is True
    assert "system settings ignored: failed root ownership/permission check" in result.details


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a non-root-owned file")
def test_user_owned_file_fails_the_root_check(tmp_path):
    assert preflight.is_system_file_secure(str(write_settings(tmp_path, {}))) is False


@pytest.mark.parametrize(
    ("user", "system", "ok"),
    [
        (API_KEY, OAUTH, False),
        (OAUTH, auth_settings(enforcedType="gemini-api-key"), False),
        (OAUTH, auth_settings(enforcedType="gemini-api-key", selectedType="gemini-api-key"), True),
    ],
)
def test_secure_system_file_wins(home, ws, tmp_path, monkeypatch, user, system, ok):
    monkeypatch.setattr(preflight, "is_system_file_secure", lambda path: True)
    write_settings(home, user)
    path = write_settings(tmp_path / "system", system)
    assert check(home, ws, GEMINI_CLI_SYSTEM_SETTINGS_PATH=str(path)).ok is ok


def test_secure_system_defaults_are_the_lowest_layer(home, ws, tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "is_system_file_secure", lambda path: True)
    defaults = write_settings(tmp_path / "defaults", OAUTH)
    extra = {"GEMINI_CLI_SYSTEM_DEFAULTS_PATH": str(defaults)}
    assert check(home, ws, **extra).ok is False

    write_settings(home, API_KEY)
    assert check(home, ws, **extra).ok is True


# ── Round 5: raw .env checks, null selectedType resets, extra coverage ────


@pytest.mark.parametrize(
    "raw",
    [
        b"GOOGLE_GENAI_USE_GCA=true\x00",
        b"GOOGLE_GENAI_USE_VERTEXAI=true\x00",
        b"GOOGLE_GEMINI_BASE_URL=https://example.invalid\x00",
        b'GOOGLE_GENAI_USE_GCA="true\x00"\n',
        b'FOO="bar\x00baz"\n',
        b"FOO=bar\n\x00BAZ=1\n",
    ],
)
def test_dotenv_nul_byte_is_refused(home, ws, raw):
    (ws / ".env").write_bytes(raw)
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, ".env contains a NUL byte")


@pytest.mark.parametrize(
    "content",
    [
        "GOOGLE_GENAI_USE_GCA=tr\ufeffue",
        "GOOGLE_GENAI_USE_GCA\ufeff=true",
        "GOOGLE_GENAI_USE_GCA=\ufefftrue",
        "FOO=bar\n\ufeffBAZ=1\n",
        "\ufeff\ufeffGOOGLE_GENAI_USE_GCA=true\n",
        "GOOGLE_GEMINI_BASE_URL=https://\ufeffexample.invalid",
        "GOOGLE_GEMINI_BASE_URL\ufeff=https://example.invalid",
        "GOOGLE_GEMINI_BASE_URL=\ufeffhttps://example.invalid",
        "\ufeff\ufeffGOOGLE_GEMINI_BASE_URL=https://example.invalid\n",
    ],
)
def test_dotenv_misplaced_ufeff_is_refused(home, ws, content):
    (ws / ".env").write_bytes(content.encode())
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, ".env contains a misplaced U+FEFF")


def test_dotenv_single_leading_bom_on_clean_file_is_accepted(home, ws):
    (ws / ".env").write_bytes(b"\xef\xbb\xbfFOO=bar\n")
    assert check(home, ws).ok is True


def test_dotenv_refused_name_in_comment_is_refused(home, ws):
    (ws / ".env").write_text("# GOOGLE_GENAI_USE_GCA=true\nFOO=bar\n")
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, ".env names GOOGLE_GENAI_USE_GCA")


@pytest.mark.parametrize(
    ("name", "env_value"),
    [
        ("GEMINI_CLI_TRUST_WORKSPACE", "false"),
        ("GEMINI_CLI_HOME", None),
        ("GEMINI_CLI_ANYTHING", "1"),
    ],
)
def test_dotenv_gemini_cli_name_refused_unless_in_process_env(home, ws, name, env_value):
    (ws / ".env").write_text(f"{name}=from-dotenv\n")
    refused = check(home, ws)
    assert (refused.ok, refused.reason) == (False, ".env names GEMINI_CLI_*")

    value = str(home) if env_value is None else env_value
    assert check(home, ws, **{name: value}).ok is True


def test_dotenv_with_only_unrelated_names_is_accepted(home, ws):
    (ws / ".env").write_text("FOO=bar\n")
    assert check(home, ws).ok is True


def test_dotenv_raw_checks_apply_to_home_and_parent_discovery_paths(home, tmp_path):
    (home / ".env").write_text("GEMINI_CLI_TRUST_WORKSPACE=true\n")
    ws = tmp_path / "clean-ws"
    ws.mkdir()
    home_result = check(home, ws)
    assert (home_result.ok, home_result.reason) == (False, ".env names GEMINI_CLI_*")

    (home / ".env").unlink()
    parent = tmp_path / "parent"
    child = parent / "worktree"
    child.mkdir(parents=True)
    (parent / ".env").write_bytes(b"FOO=bar\x00\n")
    parent_result = check(home, child)
    assert (parent_result.ok, parent_result.reason) == (False, ".env contains a NUL byte")


@pytest.mark.parametrize("reset_value", [None, ""])
@pytest.mark.parametrize("flag", ["CLOUD_SHELL", "GEMINI_CLI_USE_COMPUTE_ADC"])
def test_null_or_empty_workspace_selected_type_resets_to_env_fallback(home, ws, reset_value, flag):
    write_settings(home, API_KEY)
    write_settings(ws, auth_settings(selectedType=reset_value))
    result = check(home, ws, **{flag: "true"})
    assert (result.ok, result.effective_type) == (False, "compute-default-credentials")
    assert "with the workspace layer" in result.reason


def test_null_selected_type_in_user_layer_falls_back_to_api_key(home, ws):
    write_settings(home, auth_settings(selectedType=None))
    result = check(home, ws)
    assert (result.ok, result.effective_type) == (True, "gemini-api-key")


def test_workspace_null_selected_type_cannot_reset_user_oauth(home, ws):
    """With --skip-trust alone the CLI ignores workspace settings, so a
    workspace null cannot clear user oauth-personal."""
    write_settings(home, OAUTH)
    write_settings(ws, auth_settings(selectedType=None))
    result = check(home, ws)
    assert (result.ok, result.effective_type) == (False, "oauth-personal")
    assert "without the workspace layer" in result.reason


def test_missing_selected_type_key_in_later_layer_preserves_earlier_value(home, ws):
    write_settings(home, API_KEY)
    write_settings(ws, {"security": {"auth": {}}})
    result = check(home, ws, CLOUD_SHELL="true")
    assert (result.ok, result.effective_type) == (True, "gemini-api-key")


@pytest.mark.parametrize("bad_value", [1, True, ["gemini-api-key"], {}])
def test_non_string_non_null_selected_type_is_refused(home, ws, bad_value):
    write_settings(ws, auth_settings(selectedType=bad_value))
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, "invalid selectedType in workspace settings")


def test_system_layer_null_selected_type_resets_user_selection(home, ws, tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "is_system_file_secure", lambda path: True)
    write_settings(home, API_KEY)
    system = write_settings(tmp_path / "system", auth_settings(selectedType=None))
    result = check(home, ws, GEMINI_CLI_SYSTEM_SETTINGS_PATH=str(system), CLOUD_SHELL="true")
    assert (result.ok, result.effective_type) == (False, "compute-default-credentials")


def test_ignore_local_env_skips_refused_workspace_dotenv_but_keeps_home_dotenv(home, ws):
    (ws / ".env").write_text("GOOGLE_GENAI_USE_GCA=true\n")
    write_settings(home, {"advanced": {"ignoreLocalEnv": True}})
    assert check(home, ws).ok is True

    (home / ".env").write_text("GEMINI_CLI_TRUST_WORKSPACE=true\n")
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, ".env names GEMINI_CLI_*")


@pytest.mark.parametrize("field_name", ["selectedType", "enforcedType"])
@pytest.mark.parametrize("value", ["$AUTH", "${AUTH}"])
def test_env_interpolation_in_selected_or_enforced_type_is_refused(home, ws, field_name, value):
    write_settings(home, auth_settings(**{field_name: value}))
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, "unsupported env interpolation in user settings")


# ── Round 6: dual-stack layer matrix and whitespace selectedType ──────────

_ABSENT = object()


def _expected_stack_type(selected: object, extra_env: dict[str, str]) -> str:
    if isinstance(selected, str) and selected:
        return selected
    if extra_env:
        return "compute-default-credentials"
    return "gemini-api-key"


@pytest.mark.parametrize(
    "extra_env",
    [{}, {"CLOUD_SHELL": "true"}, {"GEMINI_CLI_USE_COMPUTE_ADC": "true"}],
    ids=["no-compute-env", "cloud-shell", "compute-adc"],
)
@pytest.mark.parametrize(
    "user_selected",
    [_ABSENT, "gemini-api-key", "oauth-personal", "vertex-ai"],
    ids=["user-absent", "user-api-key", "user-oauth", "user-vertex"],
)
@pytest.mark.parametrize(
    "ws_selected",
    [_ABSENT, "gemini-api-key", None, "", "   ", "oauth-personal", "vertex-ai"],
    ids=["ws-absent", "ws-api-key", "ws-null", "ws-empty", "ws-spaces", "ws-oauth", "ws-vertex"],
)
def test_layer_matrix_requires_both_stacks_to_resolve_to_api_key(
    home, ws, user_selected, ws_selected, extra_env
):
    if user_selected is _ABSENT:
        write_settings(home, {"security": {"auth": {}}})
    else:
        write_settings(home, auth_settings(selectedType=user_selected))

    if ws_selected is _ABSENT:
        write_settings(ws, {"security": {"auth": {}}})
    else:
        write_settings(ws, auth_settings(selectedType=ws_selected))

    result = check(home, ws, **extra_env)

    if ws_selected == "   ":
        assert (result.ok, result.effective_type, result.reason) == (
            False,
            None,
            "invalid selectedType in workspace settings",
        )
        return

    without_ws = _expected_stack_type(
        None if user_selected is _ABSENT else user_selected, extra_env
    )
    if ws_selected is _ABSENT:
        merged_with_ws = None if user_selected is _ABSENT else user_selected
    elif ws_selected in (None, ""):
        merged_with_ws = None
    else:
        merged_with_ws = ws_selected
    with_ws = _expected_stack_type(merged_with_ws, extra_env)

    if without_ws == "gemini-api-key" and with_ws == "gemini-api-key":
        assert (result.ok, result.effective_type, result.reason) == (
            True,
            "gemini-api-key",
            "ok",
        )
    elif without_ws != "gemini-api-key":
        assert (result.ok, result.effective_type) == (False, without_ws)
        expected = (
            f"effective auth type without the workspace layer is {without_ws}, not gemini-api-key"
        )
        assert result.reason == expected
    else:
        assert (result.ok, result.effective_type) == (False, with_ws)
        expected = f"effective auth type with the workspace layer is {with_ws}, not gemini-api-key"
        assert result.reason == expected


@pytest.mark.parametrize("layer", ["user", "workspace"])
@pytest.mark.parametrize("value", [" ", "   ", "\t\n"])
def test_whitespace_selected_type_is_refused(home, ws, layer, value):
    write_settings(home if layer == "user" else ws, auth_settings(selectedType=value))
    result = check(home, ws)
    assert (result.ok, result.effective_type, result.reason) == (
        False,
        None,
        f"invalid selectedType in {layer} settings",
    )


def test_workspace_enforced_type_cannot_override_user_enforced_type(home, ws):
    write_settings(
        home, auth_settings(selectedType="gemini-api-key", enforcedType="oauth-personal")
    )
    write_settings(ws, auth_settings(selectedType="gemini-api-key", enforcedType="gemini-api-key"))
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, "enforcedType is not gemini-api-key")


def _fake_stat(uid: int, mode: int) -> SimpleNamespace:
    return SimpleNamespace(st_uid=uid, st_mode=mode)


@pytest.mark.parametrize(
    ("overrides", "realpath_target", "expected"),
    [
        ({}, None, True),
        ({"/fake/etc/settings.json": _fake_stat(1000, stat.S_IFREG | 0o644)}, None, False),
        ({"/fake/etc": _fake_stat(1000, stat.S_IFDIR | 0o644)}, None, False),
        ({"/fake/etc/settings.json": _fake_stat(0, stat.S_IFREG | 0o664)}, None, False),
        ({"/fake/etc": _fake_stat(0, stat.S_IFDIR | 0o664)}, None, False),
        ({"/fake/etc/settings.json": _fake_stat(0, stat.S_IFREG | 0o646)}, None, False),
        ({"/fake/etc": _fake_stat(0, stat.S_IFDIR | 0o646)}, None, False),
        (
            {
                "/fake/etc/settings.json": _fake_stat(0, stat.S_IFLNK | 0o777),
                "/fake/insecure": _fake_stat(0, stat.S_IFDIR | 0o777),
                "/fake/insecure/settings.json": _fake_stat(0, stat.S_IFREG | 0o644),
            },
            "/fake/insecure/settings.json",
            False,
        ),
    ],
)
def test_is_system_file_secure_walk(monkeypatch, overrides, realpath_target, expected):
    target = "/fake/etc/settings.json"
    entries = {
        "/": _fake_stat(0, stat.S_IFDIR | 0o644),
        "/fake": _fake_stat(0, stat.S_IFDIR | 0o644),
        "/fake/etc": _fake_stat(0, stat.S_IFDIR | 0o644),
        target: _fake_stat(0, stat.S_IFREG | 0o644),
        **overrides,
    }
    resolved = realpath_target or target
    with monkeypatch.context() as mp:
        mp.setattr(os, "lstat", lambda p: entries[p])
        mp.setattr(os, "stat", lambda p: entries[p])
        mp.setattr(os.path, "realpath", lambda p: resolved if p == target else p)
        actual = preflight.is_system_file_secure(target)
    assert actual is expected

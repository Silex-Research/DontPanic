"""Issue #109 — unit tests for the Gemini auth preflight. tmp_path only."""

from __future__ import annotations

import os
from pathlib import Path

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


def test_workspace_overrides_user(home, ws):
    write_settings(home, OAUTH)
    write_settings(ws, API_KEY)
    assert check(home, ws).ok is True

    write_settings(home, API_KEY)
    write_settings(ws, OAUTH)
    assert check(home, ws).ok is False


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
    assert check(home, ws).ok is False


def test_dotenv_with_invalid_utf8_is_still_parsed(home, ws):
    (ws / ".env").write_bytes(b"X=\xff\nGOOGLE_GENAI_USE_GCA=true\n")
    assert check(home, ws).ok is False


def test_process_env_wins_over_dotenv(home, ws):
    (ws / ".env").write_text("GOOGLE_GENAI_USE_GCA=true\n")
    assert check(home, ws, GOOGLE_GENAI_USE_GCA="false").ok is True


def test_dotenv_search_starts_from_the_resolved_workspace(home, tmp_path):
    real = tmp_path / "parent" / "worktree"
    real.mkdir(parents=True)
    (real.parent / ".env").write_text("GOOGLE_GENAI_USE_GCA=true\n")
    link = tmp_path / "link"
    link.symlink_to(real)
    assert check(home, link).ok is False


def test_ignore_local_env_falls_through_to_the_home_dotenv(home, ws):
    (ws / ".env").write_text("UNRELATED=1\n")
    (home / ".env").write_text("GOOGLE_GENAI_USE_GCA=true\n")
    assert check(home, ws).ok is True

    write_settings(home, {"advanced": {"ignoreLocalEnv": True}})
    assert check(home, ws).ok is False


@pytest.mark.parametrize("key", preflight._DOTENV_REFUSED_KEYS)
def test_dotenv_that_relocates_settings_is_refused(home, ws, key):
    (ws / ".env").write_text(f"{key}=somewhere\n")
    result = check(home, ws)
    assert (result.ok, result.reason) == (False, f".env sets {key}")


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

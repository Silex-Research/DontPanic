"""M1 — reading the provider usage status file. Fixtures only."""

from __future__ import annotations

import json

import pytest

from dontpanic_orchestrate import usage_status
from dontpanic_orchestrate.effective_policy import PolicyConfigError, default_policy
from dontpanic_orchestrate.usage_status import USAGE_FILE_ENV, read_usage

from ._usage_fixtures import NOW, policy_for, use_fixture, write_usage


def _read(monkeypatch, name: str, policy=None):
    use_fixture(monkeypatch, name)
    return read_usage(policy or default_policy(), now=NOW)


def test_normal_file(monkeypatch):
    usage = _read(monkeypatch, "normal")
    assert {u.state for u in usage.values()} == {"ok"}
    assert (usage["claude"].percent, usage["codex"].percent) == (42.0, 12.5)
    gemini = usage["gemini"]
    assert (gemini.spend_usd_month, gemini.cap_usd, gemini.percent) == (63.2, 100.0, 63.2)


def test_stale_percent_is_kept_but_marked(monkeypatch):
    usage = _read(monkeypatch, "stale")
    assert {u.state for u in usage.values()} == {"stale"}
    assert usage["claude"].percent == 95


@pytest.mark.parametrize(
    ("name", "reason"), [("does_not_exist", "file_missing"), ("malformed", "bad_json")]
)
def test_missing_or_malformed_is_unknown_never_zero(monkeypatch, name, reason):
    usage = _read(monkeypatch, name)
    assert len(usage) == 5
    for entry in usage.values():
        assert (entry.state, entry.percent, entry.reason) == ("unknown", None, reason)


def test_missing_provider_is_unknown(monkeypatch):
    usage = _read(monkeypatch, "missing_provider")
    assert usage["claude"].state == "ok"
    assert (usage["codex"].state, usage["codex"].percent) == ("unknown", None)
    assert usage["codex"].reason == "provider_missing"


@pytest.mark.parametrize("value", ["42", True, -1, float("nan"), float("inf"), 10**400, None])
def test_bad_values_are_unknown(tmp_path, monkeypatch, value):
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": value}})
    entry = read_usage(default_policy())["claude"]
    assert (entry.state, entry.percent, entry.reason) == ("unknown", None, "bad_value")


@pytest.mark.parametrize(
    ("updated_at", "state", "reason"),
    [
        ("2026-12-07T21:09:00Z", "ok", None),
        ("2026-12-07T21:11:00Z", "stale", "future_timestamp"),
        ("2026-12-07T20:49:00Z", "stale", "stale"),
        ("2026-12-07T21:00:00", "unknown", "bad_timestamp"),  # no timezone
        ("yesterday", "unknown", "bad_timestamp"),
    ],
)
def test_timestamps(tmp_path, monkeypatch, updated_at, state, reason):
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": 1}}, updated_at=updated_at)
    entry = read_usage(default_policy(), now=NOW)["claude"]
    assert (entry.state, entry.reason) == (state, reason)


def test_staleness_window_is_configurable(tmp_path, monkeypatch):
    use_fixture(monkeypatch, "normal")
    policy = policy_for(tmp_path, {"usage": {"staleness_seconds": 60}})
    assert read_usage(policy, now=NOW)["claude"].state == "stale"


@pytest.mark.parametrize(
    ("cap", "spend", "percent"), [(None, 70, 70.0), (None, 85, 85.0), (250, 50, 20.0)]
)
def test_gemini_percent_is_spend_over_cap(tmp_path, monkeypatch, cap, spend, percent):
    block = {"providers": {"gemini": {"monthly_cap_usd": cap}}} if cap else None
    write_usage(tmp_path, monkeypatch, {"gemini": {"spend_usd_month": spend}})
    entry = read_usage(policy_for(tmp_path, block))["gemini"]
    assert (entry.percent, entry.cap_usd) == (percent, cap or 100.0)


def test_gemini_without_spend_is_unknown(tmp_path, monkeypatch):
    write_usage(tmp_path, monkeypatch, {"gemini": {"percent_used": 5}})
    entry = read_usage(default_policy())["gemini"]
    assert (entry.state, entry.percent, entry.reason) == ("unknown", None, "no_spend")


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"[]", "bad_schema"),
        (b'{"schema_version": 2, "providers": {}}', "bad_schema_version"),
        (b'{"schema_version": true, "providers": {}}', "bad_schema_version"),
        (b"\xff\xfe", "bad_json"),
        (b"[" * 200_000, "bad_json"),
        (b" " * (usage_status.MAX_FILE_BYTES + 1), "file_too_large"),
    ],
    ids=["list", "version", "bool-version", "binary", "deep", "huge"],
)
def test_reader_never_raises(tmp_path, monkeypatch, content, reason):
    path = tmp_path / "usage.json"
    path.write_bytes(content)
    monkeypatch.setenv(USAGE_FILE_ENV, str(path))
    assert read_usage(default_policy())["claude"].reason == reason


def test_directory_is_unreadable(tmp_path, monkeypatch):
    monkeypatch.setenv(USAGE_FILE_ENV, str(tmp_path))
    assert read_usage(default_policy())["claude"].reason == "file_unreadable"


def test_default_path_is_expanded_at_read_time(tmp_path, monkeypatch):
    monkeypatch.delenv(USAGE_FILE_ENV)
    monkeypatch.setenv("HOME", str(tmp_path))
    policy = default_policy()
    assert policy.usage_status_file == "~/silex/runner/usage.json"
    assert read_usage(policy)["claude"].reason == "file_missing"
    target = tmp_path / "silex" / "runner" / "usage.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps({"schema_version": 1, "providers": {}}))
    assert read_usage(policy)["claude"].reason == "provider_missing"


def test_configured_path(tmp_path, monkeypatch):
    monkeypatch.delenv(USAGE_FILE_ENV)
    target = tmp_path / "elsewhere.json"
    policy = policy_for(tmp_path, {"usage": {"status_file": str(target)}})
    assert usage_status.status_file(policy) == str(target)


@pytest.mark.parametrize(
    "block",
    [
        {"providers": {"openai": {}}},
        {"providers": {"claude": {"monthly_cap_usd": 5}}},
        {"providers": {"codex": {"allowed_roles": ["auditor"]}}},
        {"providers": {"claude": {"thresholds": {"prefer_next": 88}}}},
        {"providers": {"claude": {"api_key": "x"}}},
        {"preferences": {"roles": {"reviewer": ["openai"]}}},
        {"preferences": {"roles": {"auditor": ["openai", "openai"]}}},
        {"chains": {"gemini": ["grokbot"]}},
        {"gate_profile": "lenient"},
    ],
)
def test_invalid_usage_config_is_refused(tmp_path, block):
    with pytest.raises(PolicyConfigError):
        policy_for(tmp_path, block)


def test_thresholds_merge_across_layers(tmp_path):
    from dontpanic_orchestrate import global_config as gc

    gc.save_config(
        gc.GlobalConfig(
            executor_policy={"providers": {"claude": {"thresholds": {"no_new_work": 95}}}}
        )
    )
    policy = policy_for(
        tmp_path, {"providers": {"claude": {"thresholds": {"prefer_next": 88, "pause": 99}}}}
    )
    assert policy.thresholds_for("claude") == {"prefer_next": 88, "no_new_work": 95, "pause": 99}
    assert policy.thresholds_for("codex") == {"prefer_next": 70, "no_new_work": 85, "pause": 90}

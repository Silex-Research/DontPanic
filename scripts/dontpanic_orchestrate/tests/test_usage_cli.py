"""M1 — ``dontpanic usage`` and the usage section of ``roles show``."""

from __future__ import annotations

import json

import pytest

from dontpanic_orchestrate import cli

from ._usage_fixtures import use_fixture, write_usage


def _run(capsys, *argv) -> tuple[int, str, str]:
    code = cli._run_cli(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _providers(tmp_path, capsys) -> dict:
    code, out, _ = _run(capsys, "usage", "--project", str(tmp_path), "--json")
    assert code == 0
    return {p["name"]: p for p in json.loads(out)["providers"]}


def test_json_view(tmp_path, monkeypatch, capsys):
    write_usage(
        tmp_path,
        monkeypatch,
        {
            "claude": {"percent_used": 72},
            "codex": {"percent_used": 91},
            "gemini": {"spend_usd_month": 86},
            "grokbot": {"percent_used": 12},
        },
    )
    code, out, _ = _run(capsys, "usage", "--project", str(tmp_path), "--json")
    assert code == 0
    view = json.loads(out)
    assert set(view) >= {
        "status_file",
        "staleness_seconds",
        "gate_profile",
        "providers",
        "roles",
        "backup_chain",
        "preferences",
        "swap_rules",
        "limits",
    }
    providers = {p["name"]: p for p in view["providers"]}
    assert [providers[n]["level"] for n in ("claude", "codex", "gemini", "grokbot")] == [
        "prefer_next",
        "paused",
        "no_new_work",
        "normal",
    ]
    assert (providers["gemini"]["percent"], providers["gemini"]["cap_usd"]) == (86.0, 100.0)
    assert (providers["local"]["state"], providers["local"]["percent"]) == ("unknown", None)
    assert providers["grokbot"]["dispatchable"] is False
    assert providers["local"]["dispatchable"] is False
    implementer = next(r for r in view["roles"] if r["role"] == "implementer")
    assert implementer["name"] == "gemini"
    assert implementer["routing"][0]["family"] == "anthropic"
    assert view["backup_chain"]["gemini"]["backups"] == [{"name": "claude"}, {"name": "codex"}]


def test_text_view(tmp_path, monkeypatch, capsys):
    write_usage(
        tmp_path,
        monkeypatch,
        {"claude": {"percent_used": 42}, "gemini": {"spend_usd_month": 63.2}},
    )
    code, out, _ = _run(capsys, "usage", "--project", str(tmp_path))
    assert code == 0
    assert "claude: 42% used, normal [70/85/90]" in out
    assert "spend=$63.20 of $100.00/month" in out
    assert "codex: unknown (provider_missing)" in out
    assert "(read-only, never dispatched)" in out
    assert ">= pause: pause that provider" in out
    assert "[enforced for implementer]" in out


@pytest.mark.parametrize("fixture", ["does_not_exist", "malformed"])
def test_unknown_usage_exits_zero_and_never_shows_a_percent(tmp_path, monkeypatch, capsys, fixture):
    use_fixture(monkeypatch, fixture)
    code, out, _ = _run(capsys, "usage", "--project", str(tmp_path))
    assert code == 0
    assert "claude: unknown (" in out
    assert "% used" not in out
    assert {p["percent"] for p in _providers(tmp_path, capsys).values()} == {None}


def test_stale_usage_is_labelled(tmp_path, monkeypatch, capsys):
    write_usage(
        tmp_path,
        monkeypatch,
        {"claude": {"percent_used": 95}},
        updated_at="2020-01-01T00:00:00Z",
    )
    code, out, _ = _run(capsys, "usage", "--project", str(tmp_path))
    assert code == 0
    assert "claude: stale (last 95%, stale)" in out


def test_lane_option(tmp_path, capsys):
    project = tmp_path / ".dontpanic"
    project.mkdir()
    (project / "dontpanic.json").write_text(
        json.dumps(
            {"executor_policy": {"preferences": {"lanes": {"docs": {"auditor": ["openai"]}}}}}
        )
    )
    code, out, _ = _run(capsys, "usage", "--project", str(tmp_path), "--lane", "docs", "--json")
    assert code == 0
    auditor = next(r for r in json.loads(out)["roles"] if r["role"] == "auditor")
    # The pinned auditor is the only route; the preferred family is not one.
    assert [(c["family"], c["eligible"]) for c in auditor["routing"]] == [
        ("anthropic", True),
        ("openai", False),
    ]
    assert auditor["routing"][-1]["reason"] == "not in chain"


def test_bad_project_and_invalid_policy_exit_two(tmp_path, capsys):
    code, _, err = _run(capsys, "usage", "--project", str(tmp_path / "nope"))
    assert code == 2 and "could not resolve" in err
    project = tmp_path / ".dontpanic"
    project.mkdir()
    (project / "dontpanic.json").write_text(json.dumps({"executor_policy": {"typo": 1}}))
    code, _, err = _run(capsys, "usage", "--project", str(tmp_path))
    assert code == 2 and "invalid project executor_policy" in err


def test_roles_show_includes_usage(tmp_path, monkeypatch, capsys):
    write_usage(tmp_path, monkeypatch, {"claude": {"percent_used": 88}})
    code, out, _ = _run(capsys, "roles", "show", "--project", str(tmp_path))
    assert code == 0
    for expected in (
        "PROVIDER USAGE:",
        "claude: 88% used, no-new-work",
        "role holders and routing",
        "backup chain:",
        "swap rules",
        "model limits (informational, not enforced)",
    ):
        assert expected in out
    code, out, _ = _run(capsys, "roles", "show", "--project", str(tmp_path), "--json")
    usage = json.loads(out)["executor_policy"]["usage"]
    assert usage["providers"][0]["level"] == "no_new_work"


def test_usage_is_in_top_level_help(capsys):
    code, out, _ = _run(capsys, "--help")
    assert code == 0
    assert "Provider usage, swap rules and routing" in out

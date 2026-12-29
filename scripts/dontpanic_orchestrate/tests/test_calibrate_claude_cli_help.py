"""Regression: calibrate-claude --help must not crash on argparse %-format.

Python 3.14 validates help strings at add_argument time. Literal percent
signs (weekly%, session%) must be written as %% or argparse raises
ValueError: badly formed help string — the exact failure reported on a
fresh source install when running ``dontpanic calibrate-claude --help``.
"""

from __future__ import annotations

import pytest

from dontpanic_orchestrate import cli


def test_calibrate_claude_help_does_not_raise(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli._calibrate_claude_main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "--dashboard-pct" in out
    # Escaped %% must render as a single % for the operator.
    assert "weekly%" in out
    assert "session%" in out
    assert "100]" in out  # range (0, 100] may wrap across lines in help


def test_calibrate_claude_hints_quote_interpreter_with_spaces(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A venv path with spaces must stay one shell word in both hints."""
    import json
    import shlex
    from pathlib import Path

    from dontpanic_orchestrate import calibration_loader

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    # CALIBRATION_FILE is resolved at import time, so patch it directly.
    monkeypatch.setattr(
        calibration_loader, "CALIBRATION_FILE", tmp_path / ".jarvis" / "quota_calibration.json"
    )
    interpreter = "/tmp/my venv/bin/python"
    monkeypatch.setattr(cli.sys, "executable", interpreter)
    quoted = shlex.quote(interpreter) + " -m dontpanic_orchestrate.quota_check"

    assert cli._calibrate_claude_main(["--dashboard-pct", "10"]) == 2
    assert f"run `{quoted}` first" in capsys.readouterr().err

    state = tmp_path / ".jarvis" / "quota_state.json"
    state.parent.mkdir(parents=True)
    state.write_text(
        json.dumps(
            {"vendors": {"claude": {"windows": {"rolling_7d": {"observed_native": 1000}}}}}
        )
    )
    assert cli._calibrate_claude_main(["--dashboard-pct", "10"]) == 0
    assert f"Re-run `{quoted}`" in capsys.readouterr().out

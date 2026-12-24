"""pytest plugin for verify_checks.py: report what a test session executed.

pytest's exit code does not say this. It is 0 when every test was skipped, and
pytest.exit() can make it 0 at any moment. The report is written only when every
collected test ran to its end and nothing failed.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

import pytest

phases: defaultdict[str, dict[str, pytest.TestReport]] = defaultdict(dict)
started: set[str] = set()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--verify-report", type=Path, help="write what was executed to this file")


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_call(item: pytest.Item) -> None:
    started.add(item.nodeid)  # pytest stops before this for xfail(run=False)


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    # Subtests report a call too, before the one of their test, which replaces theirs.
    phases[report.nodeid][report.when] = report


def pytest_keyboard_interrupt() -> None:
    phases.clear()  # pytest.exit() ends up here too: no test counts as finished


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if exitstatus or session.testsfailed:
        return
    counts: Counter[str] = Counter()
    seconds: defaultdict[str, float] = defaultdict(float)
    for item in session.items:
        reports = phases[item.nodeid]
        call = reports.get("call")
        if "teardown" not in reports or (call is None and not reports["setup"].skipped):
            return
        if call and call.passed:
            counts["passed"] += 1
        elif item.nodeid in started and hasattr(call, "wasxfail"):
            counts["xfailed"] += 1
        else:
            counts["skipped"] += 1
        seconds[item.nodeid.partition("::")[0]] += sum(r.duration for r in reports.values())
    report = {"counts": counts, "seconds": seconds}
    session.config.getoption("verify_report").write_text(json.dumps(report), encoding="utf-8")

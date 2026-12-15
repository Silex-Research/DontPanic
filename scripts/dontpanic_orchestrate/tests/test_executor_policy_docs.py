"""M1 — docs/EXECUTOR_POLICY.md tables match the code."""

from __future__ import annotations

import re
from pathlib import Path

from dontpanic_orchestrate.config.executor_policy import DEFAULT_CHAINS
from dontpanic_orchestrate.failure_classes import CLASS_POLICY

DOC = Path(__file__).resolve().parents[3] / "docs" / "EXECUTOR_POLICY.md"


def _rows(heading: str) -> list[list[str]]:
    section = DOC.read_text().split(f"## {heading}\n", 1)[1].split("\n## ", 1)[0]
    rows = [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in section.splitlines()
        if line.startswith("|")
    ]
    return rows[2:]  # header + separator


def test_chain_table_matches_defaults():
    documented = {
        row[0].strip("`"): tuple(re.findall(r"`([^`]+)`", row[1])) for row in _rows("Backup chains")
    }
    assert documented == DEFAULT_CHAINS


def test_class_table_matches_policy():
    documented = {row[0].strip("`"): row[1:] for row in _rows("Failure classes")}
    yes = {True: "yes", False: "no"}
    assert documented == {
        code: [
            str(rule.retries)
            if rule.backoff_retries is None
            else f"{rule.retries} with `Retry-After`, else up to {rule.backoff_retries}",
            "reroute" if rule.eligible else "stop",
            yes[rule.lane_closed],
            yes[rule.operator_action_required],
        ]
        for code, rule in CLASS_POLICY.items()
    }

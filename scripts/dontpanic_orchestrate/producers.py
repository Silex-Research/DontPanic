"""Producer ledger (M1): who actually wrote the candidate under review.

``<plan_dir>/audit/producers-<feature_id>.jsonl`` is append-only and
cumulative across rounds and volleys, because audit envelope filenames are
overwritten on re-dispatch. Independence is judged from these rows rather than
from the configured implementer.

Provenance is ``absent`` (no M1 evidence; legacy behaviour applies),
``complete``, or ``incomplete`` (fail closed).

Known limit (v0): a supervisor crash after work lands but before the ledger
append leaves no row.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from dontpanic_orchestrate import plan_loader
from dontpanic_orchestrate.diagnostic_text import raw_digest
from dontpanic_orchestrate.executors.base import DispatchResult
from dontpanic_orchestrate.executors.result_builder import redact_secrets
from dontpanic_orchestrate.model_family import resolve_family, stored_model

_ENVELOPE_RE = re.compile(r"-implementer-(?:(?P<feature>F\d{3})-)?i\d+\.json$")
_LEDGER_RE = re.compile(r"^producers-(?P<feature>F\d{3})\.jsonl$")
UNATTRIBUTED = "unattributed"
"""Harness of a ledger row for a worktree change no producer can be named for.
Such a row makes provenance incomplete."""


class ProducerRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    plan_id: str
    feature_id: str
    iteration: int
    harness: str
    model: str | None = None
    requested_model: str | None = None
    family: str | None = None
    via_fallback: bool = False
    landed: bool = True
    recorded_at: str

    def envelope_block(self) -> dict[str, Any]:
        """The ``producer`` object of an implementer audit envelope."""
        return {
            "harness": self.harness,
            "model": self.model,
            "requested_model": self.requested_model,
            "family": self.family,
            "via_fallback": self.via_fallback,
            "landed": self.landed,
        }


@dataclass(frozen=True)
class Provenance:
    state: Literal["absent", "complete", "incomplete"]
    families: frozenset[str] = frozenset()
    has_fallback: bool = False
    problems: tuple[str, ...] = ()


def ledger_path(plan_dir: Path, feature_id: str) -> Path:
    return Path(plan_dir) / "audit" / f"producers-{feature_id}.jsonl"


def launch_failed(result: DispatchResult) -> bool:
    """The runner's launch failure: it returns a result, but no process existed."""
    proc = result.subprocess_result
    return (
        not result.success
        and proc is not None
        and proc.exit_code is None
        and not proc.timed_out
        and proc.pgid == 0
    )


def unattributed_mutation(result: DispatchResult) -> bool:
    """The tree changed, or may have, with no producer to name for it."""
    record = result.fallback or {}
    # A backup whose reported identity is excluded cannot be vouched for either.
    if record.get("unattributed_mutation") or record.get("identity_conflict"):
        return True
    if result.success:
        return False
    if launch_failed(result):
        if result.tree_state is None:
            return result.subprocess_result.worktree_changed is not False
        return result.tree_state != "unchanged"
    # A returned failure with no process at all, checked around the adapter call.
    return result.subprocess_result is None and result.tree_state not in (None, "unchanged")


def build_records(
    result: DispatchResult,
    *,
    harness: str,
    requested_model: str | None,
    plan_id: str,
    feature_id: str,
    families: Mapping[str, str] | None = None,
    env: Mapping[str, str] | None = None,
) -> list[ProducerRecord]:
    """Ledger rows for one implementer result. When the CLI reports a model of
    a different family than the one requested, both are recorded."""
    proc = result.subprocess_result
    # A failed run that may have touched the tree still counts as a producer;
    # a process that never launched does not (see unattributed_mutation).
    landed = bool(result.success or (result.fallback or {}).get("conflict_landed")) or (
        proc is not None
        and not launch_failed(result)
        and (
            getattr(proc, "worktree_changed", None) is not False
            or result.tree_state not in (None, "unchanged")
        )
    )
    recorded_at = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Families come from the original identity; only known model ids are stored.
    reported = result.identity_model
    # A backup with no verified identity gets no family from the request or the
    # harness default; a refused one that may have written is credited only with
    # what it reported.
    unverified = any(
        hop.get("reason") == "reported_identity_missing" or hop.get("identity_unverified")
        for hop in (result.fallback or {}).get("hops") or []
    )
    may_have_written = result.tree_state not in (None, "unchanged") or (
        proc is not None and proc.worktree_changed is not False
    )
    refused = bool((result.fallback or {}).get("identity_conflict"))
    requested = [] if refused and may_have_written else [requested_model]

    def row(model: str | None) -> ProducerRecord:
        return ProducerRecord(
            plan_id=plan_id,
            feature_id=feature_id,
            iteration=result.iteration,
            harness=harness,
            model=stored_model(model),
            requested_model=stored_model(requested_model),
            family=None if unverified else resolve_family(harness, model, families),
            via_fallback=bool(result.fallback and result.fallback.get("fallback_used")),
            landed=landed,
            recorded_at=recorded_at,
        )

    effective = row(reported or requested_model)
    # Every other family the run gave evidence of is a contributor too.
    seen = {effective.family}
    others: list[ProducerRecord] = []
    for model in [*requested, *result.identity_models] if reported else []:
        other = row(model)
        if other.family not in seen:
            seen.add(other.family)
            others.append(other)
    return [*others, effective]


def unattributed_record(*, plan_id: str, feature_id: str, iteration: int) -> ProducerRecord:
    return ProducerRecord(
        plan_id=plan_id,
        feature_id=feature_id,
        iteration=iteration,
        harness=UNATTRIBUTED,
        via_fallback=True,
        recorded_at=dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def append(plan_dir: Path, records: list[ProducerRecord]) -> None:
    for record in records:
        path = ledger_path(plan_dir, record.feature_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record.model_dump()) + "\n")


def _envelopes(audit_dir: Path, feature_id: str | None) -> list[tuple[Path, str | None]]:
    found: list[tuple[Path, str | None]] = []
    for path in sorted(audit_dir.glob("*-implementer-*.json")):
        match = _ENVELOPE_RE.search(path.name)
        if match is None:
            continue
        feature = match.group("feature")
        if feature_id is None or feature == feature_id:
            found.append((path, feature))
    return found


def _plan_id(plan_dir: Path) -> str | None:
    """The id dispatch stamps on ledger rows. None (so nothing matches) when
    ``plan.md`` exists but yields no id."""
    plan_md = plan_dir / "plan.md"
    if not plan_md.is_file():
        return plan_dir.resolve().name
    try:
        value = plan_loader._frontmatter(plan_md).get("id")
    except Exception:  # noqa: BLE001 -- any parse failure fails closed
        return None
    return value if isinstance(value, str) else None


def load_provenance(
    plan_dir: Path,
    feature_id: str | None = None,
    *,
    families: Mapping[str, str] | None = None,
) -> Provenance:
    """Cumulative provenance of one feature, or of every feature in the plan
    when ``feature_id`` is None."""
    audit_dir = Path(plan_dir) / "audit"
    ledgers: dict[str, Path] = {}
    if audit_dir.is_dir():
        for path in sorted(audit_dir.glob("producers-*.jsonl")):
            match = _LEDGER_RE.match(path.name)
            if match and feature_id in (None, match.group("feature")):
                ledgers[match.group("feature")] = path

    problems: list[str] = []
    envelopes: list[tuple[Path, str | None, dict | None]] = []
    for path, feature in _envelopes(audit_dir, feature_id) if audit_dir.is_dir() else []:
        try:
            data = json.loads(path.read_text())
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            data = None
        envelopes.append((path, feature, data if isinstance(data, dict) else None))

    if not ledgers and not any(data and "producer" in data for _, _, data in envelopes):
        return Provenance("absent")

    contributors: set[str] = set()
    has_fallback = False
    # A row is evidence only within the ledger that holds it.
    rows: dict[str, list[ProducerRecord]] = {}
    plan_id = _plan_id(Path(plan_dir))
    for ledger_feature, path in ledgers.items():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            problems.append(f"{path.name}: unreadable")
            continue
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            try:
                record = ProducerRecord.model_validate_json(line)
            except ValidationError:
                problems.append(f"{path.name}:{number}: invalid row")
                continue
            if record.plan_id != plan_id or record.feature_id != ledger_feature:
                problems.append(f"{path.name}:{number}: row belongs to another plan or feature")
                continue
            rows.setdefault(ledger_feature, []).append(record)
            if not record.landed:
                continue
            has_fallback = has_fallback or record.via_fallback
            if record.harness == UNATTRIBUTED:
                problems.append(f"{path.name}:{number}: worktree change with no known producer")
            elif record.family is None:
                problems.append(f"{path.name}:{number}: unknown family for {record.harness}")
            else:
                contributors.add(record.family)

    for path, feature, data in envelopes:
        if data is None:
            problems.append(f"{path.name}: unreadable implementer envelope")
            continue
        agent = data.get("agent")
        if not (isinstance(agent, str) and agent.strip()):
            problems.append(f"{path.name}: implementer envelope names no agent")
            continue
        if "producer" in data:
            if feature not in ledgers:
                problems.append(f"{path.name}: producer recorded but the ledger is missing")
            elif not any(
                row.iteration == data.get("iteration") and row.envelope_block() == data["producer"]
                for row in rows.get(feature, [])
            ):
                problems.append(f"{path.name}: no ledger row matches the recorded producer")
            continue
        # Work from before the ledger existed still counts.
        lines = data.get("validation_performed") or []
        model_version = data.get("model_version")
        if not isinstance(lines, list) or not isinstance(model_version, str | None):
            problems.append(f"{path.name}: malformed implementer envelope")
            continue
        has_fallback = has_fallback or any("fallback_used=yes" in str(line) for line in lines)
        family = resolve_family(agent, model_version, families)
        if family is None:
            problems.append(f"{path.name}: unknown family for {agent}")
        else:
            contributors.add(family)

    return Provenance(
        "incomplete" if problems else "complete",
        frozenset(contributors),
        has_fallback,
        tuple(problems),
    )


def independence_problem(
    prov: Provenance,
    harness: str,
    model: str | None,
    families: Mapping[str, str] | None = None,
) -> str | None:
    """Why this auditor cannot independently review the candidate, or None.
    The text gets logged, so secret shapes in model or agent names are removed."""
    if prov.state == "absent":
        return None
    if prov.state == "incomplete":
        problems = "; ".join(prov.problems[:3])
        return redact_secrets(f"producer provenance is incomplete: {problems}")
    family = resolve_family(harness, model, families)
    if family is None:
        # Neither the harness nor the model name is echoed: a reported identity
        # is provider text. A fixed reason and a fingerprint identify it.
        _, digest = raw_digest(f"{harness}\n{model}")
        return f"auditor family is unknown (identity sha256={digest})"
    if family in prov.families:
        return f"auditor family {family!r} contributed to the work under review"
    return None


__all__ = [
    "ProducerRecord",
    "Provenance",
    "UNATTRIBUTED",
    "append",
    "build_records",
    "independence_problem",
    "launch_failed",
    "ledger_path",
    "load_provenance",
    "unattributed_mutation",
    "unattributed_record",
]

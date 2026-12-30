"""T2a (issue #184): the human-seat permission engine and its shared vectors.

``fixtures/seat_policy_vectors.json`` holds hand-written expected results. These
tests check that the vectors agree with the matrix in ``docs/USE_CASES.md``, that
they cover it completely, that ``seat_policy.decide`` reproduces them, and that a
decision enforced through the real ``gate_pause`` functions clears exactly the
gates the vectors list.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import itertools
import json
from pathlib import Path

import pytest

from dontpanic_orchestrate import gate_pause, state_projection
from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models.state_snapshot_model import (
    StateSnapshot,
)
from dontpanic_orchestrate.seat_policy import (
    Action,
    Code,
    Decision,
    Identity,
    Plan,
    Role,
    Seat,
    decide,
)

VECTORS = json.loads(
    (Path(__file__).parent / "fixtures" / "seat_policy_vectors.json").read_text(encoding="utf-8")
)
USE_CASES = Path(__file__).resolve().parents[3] / "docs" / "USE_CASES.md"
PROJECT = "project-1"
SEAT_ROWS = VECTORS["seat_cases"]
GATE_CASES = VECTORS["gate_cases"]
DECLARED_GATES = ["pre_impl", "pre_merge"]


def _identity(name: str) -> Identity | None:
    raw = VECTORS["identities"][name]
    return Identity(**raw) if raw else None


def _seat(name: str) -> Seat | None:
    raw = VECTORS["seats"][name]
    return Seat(**{**raw, "gates": frozenset(map(tuple, raw["gates"]))}) if raw else None


def _plan(raw: dict | None, gate_state: str = "paused_on_pre_impl") -> Plan | None:
    return Plan(**raw, gate_state=VECTORS["gate_states"][gate_state]) if raw else None


def _decide_row(row: dict, action: str) -> Decision:
    return decide(
        action,
        identity=_identity(row["identity"]),
        seat=_seat(row["seat"]),
        project_id=PROJECT,
        plan=_plan(row["plan"]),
        gate="pre_impl" if action == "approve_gate" else None,
    )


def _decide_gate_case(case: dict) -> Decision:
    return decide(
        case["action"],
        identity=_identity(case["identity"]),
        seat=_seat(case["seat"]),
        project_id=PROJECT,
        plan=_plan(case["plan"], case["gate_state"]),
        gate=case["gate"],
        feature_id=case["feature_id"],
    )


def _row_id(row: dict) -> str:
    plan = row["plan"] or {}
    return f"{row['identity']}-{row['seat']}-{plan.get('plan_id')}-owner-{plan.get('owner_uid')}"


def _gate_case_id(case: dict) -> str:
    parts = (_row_id(case), case["gate_state"], case["action"], case["gate"], case["feature_id"])
    return "-".join(map(str, parts))


# ── the engine reproduces the vectors ─────────────────────────────────────────


@pytest.mark.parametrize("row", SEAT_ROWS, ids=_row_id)
def test_seat_vectors(row: dict) -> None:
    before = copy.deepcopy(VECTORS)
    decisions = {action: _decide_row(row, action) for action in row["expect"]}
    assert {action: d.code.value for action, d in decisions.items()} == row["expect"]
    assert decisions["read_state"].redact_level == row["redact_level"]
    assert all(d.redact_level is None for a, d in decisions.items() if a != "read_state")
    assert VECTORS == before, "decide changed one of its inputs"


@pytest.mark.parametrize("case", GATE_CASES, ids=_gate_case_id)
def test_gate_vectors_enforced_on_a_real_plan(case: dict, tmp_path: Path) -> None:
    """Enforce the decision the way T2b will, then read what the gate code recorded."""
    plan_id = case["plan"]["plan_id"]
    features = [{"id": "F001"}, {"id": "F002"}]
    (tmp_path / "features.json").write_text(json.dumps({"task_id": plan_id, "features": features}))
    state_path = gate_pause.gate_state_path(tmp_path)
    state_path.parent.mkdir()
    state_path.write_text(json.dumps(VECTORS["gate_states"][case["gate_state"]]))
    before = state_path.read_bytes()

    decision = _decide_gate_case(case)
    if decision:
        actor = VECTORS["identities"][case["identity"]]["uid"]
        if case["gate"] is None:
            gate_pause.resume_all(
                tmp_path, plan_id=plan_id, declared_gates=DECLARED_GATES, actor=actor
            )
        else:
            assert gate_pause.approve_gate(
                tmp_path,
                case["gate"],
                plan_id=plan_id,
                actor=actor,
                feature_id=case["feature_id"],
            ), "the gate code refused what the policy allowed"

    assert decision.code.value == case["expect"]
    if not decision:
        assert (case["clears"], case["credits"]) == ([], [])
        assert state_path.read_bytes() == before
    history = json.loads(state_path.read_text()).get("history", [])
    assert sorted(entry["gate"] for entry in history) == case["clears"]
    credited = [
        f["id"]
        for f in features
        if gate_pause.is_stage_completed(tmp_path, "pre_merge", feature_id=f["id"])
    ]
    assert credited == case["credits"]


def test_an_approver_can_clear_only_the_assigned_part_of_a_shared_pause(tmp_path: Path) -> None:
    """Three gates wait, two are assigned. The bulk resume is refused as a whole, and
    approving gate by gate leaves the third one waiting."""
    gate_pause.add_breaker(tmp_path, "breaker:budget_ceiling", plan_id="plan-1")
    gate_pause.add_defer(tmp_path, "defer:quota_threshold", plan_id="plan-1")
    gate_pause.record_pause(tmp_path, plan_id="plan-1", pause_gates=["pre_impl"], stage="pre_impl")
    waiting = gate_pause.evaluate(tmp_path, ["pre_impl"]).unmet
    assert sorted(waiting) == ["breaker:budget_ceiling", "defer:quota_threshold", "pre_impl"]

    def ask(action: str, gate: str | None) -> Decision:
        state = gate_pause.load_gate_state_compat(tmp_path).raw
        return decide(
            action,
            identity=_identity("a"),
            seat=_seat("a_approver_pre_impl_and_budget"),
            project_id=PROJECT,
            plan=Plan(PROJECT, "plan-1", "uid-b", state),
            gate=gate,
        )

    assert ask("resume", None).code is Code.ROLE_NOT_PERMITTED
    for gate in waiting:
        if ask("approve_gate", gate):
            assert gate_pause.approve_gate(tmp_path, gate, plan_id="plan-1", actor="uid-a")
    assert gate_pause.evaluate(tmp_path, ["pre_impl"]).unmet == ["defer:quota_threshold"]


# ── the vectors agree with the documented matrix and cover all of it ──────────


def _documented_matrix() -> dict[str, dict[str, str]]:
    lines = USE_CASES.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("| Role | Read state |"))
    table = itertools.takewhile(lambda line: line.startswith("|"), lines[start:])
    header, _, *rows = ([cell.strip() for cell in line.strip("|").split("|")] for line in table)
    return {
        cells[0].split("**")[1].lower(): dict(zip(header[1:], cells[1:], strict=True))
        for cells in rows
    }


def _codes_for(cell: str, *, owns: bool, assigned: bool) -> str:
    if cell == "✅ on plans they own":
        return "allowed" if owns else "not_plan_owner"
    if cell == "✅ on specific gates only":
        return "allowed" if assigned else "gate_not_assigned"
    if cell in ("✅", "✅ (projection only, redacted)"):
        return "allowed"
    assert cell in ("❌", "❌ (read-only)"), f"unknown cell in the documented matrix: {cell!r}"
    return "role_not_permitted"


def _active_rows() -> list[dict]:
    """The rows in which one of the two people uses their own seat on a plan here."""
    own_seats = {(who, f"{who}_{r.value}") for who in ("a", "b") for r in Role}
    return [
        row
        for row in SEAT_ROWS
        if (row["identity"], row["seat"]) in own_seats
        and (row["plan"] or {}).get("project_id") == PROJECT
    ]


def test_vectors_match_the_documented_matrix() -> None:
    matrix = _documented_matrix()
    assert set(matrix) == {r.value for r in Role}
    columns = {
        "Read state": "read_state",
        "Read evidence": "read_evidence",
        "Approve gates": "approve_gate",
        "Resume volley": "resume",
        "Dispatch": "dispatch",
    }
    for row in _active_rows():
        seat, plan = VECTORS["seats"][row["seat"]], row["plan"]
        cells = matrix[seat["role"]]
        assert set(cells) == {*columns, "Mutate plan content"}
        facts = {
            "owns": plan["owner_uid"] == seat["uid"],
            "assigned": [plan["plan_id"], "pre_impl"] in seat["gates"],
        }
        expect = {action: _codes_for(cells[col], **facts) for col, action in columns.items()}
        if cells["Mutate plan content"] == "✅ via PR":
            expect |= {"edit_plan": "pull_request_required", "edit_plan_via_pr": "allowed"}
        else:
            code = _codes_for(cells["Mutate plan content"], **facts)
            expect |= {"edit_plan": code, "edit_plan_via_pr": code}
        assert row["expect"] == expect, _row_id(row)
        redacted = cells["Read state"] == "✅ (projection only, redacted)"
        assert row["redact_level"] == ("public" if redacted else "operator")


def test_vectors_cover_every_combination() -> None:
    assert all(set(row["expect"]) == {a.value for a in Action} for row in SEAT_ROWS)
    covered = {
        (r["identity"], VECTORS["seats"][r["seat"]]["role"], *list(r["plan"].values())[1:])
        for r in _active_rows()
    }
    # Both people in every role, on both plans, before and after ownership is
    # exchanged, and on plans nobody owns.
    people, plans, owners = ("a", "b"), ("plan-1", "plan-2"), ("uid-a", "uid-b", None)
    assert covered == set(itertools.product(people, (r.value for r in Role), plans, owners))
    revoked = {s["role"] for s in VECTORS["seats"].values() if s and not s["active"]}
    assert revoked == {r.value for r in Role}
    used = {c for row in SEAT_ROWS for c in row["expect"].values()}
    used |= {case["expect"] for case in GATE_CASES}
    assert used == {c.value for c in Code} - {"unknown_action"}  # tested below


def test_gate_states_in_the_vectors_are_what_the_gate_code_writes(tmp_path: Path) -> None:
    def written(name: str, features: list[str | None], *, transients: bool) -> dict:
        plan_dir, stage = tmp_path / name, "pre_merge" if features[0] else "pre_impl"
        if transients:
            gate_pause.add_breaker(plan_dir, "breaker:budget_ceiling", plan_id="plan-1")
        if stage == "pre_impl":
            gate_pause.add_defer(plan_dir, "defer:quota_threshold", plan_id="plan-1")
        for feature in features:
            gate_pause.record_pause(
                plan_dir, plan_id="plan-1", pause_gates=[stage], stage=stage, feature_id=feature
            )
        state = json.loads(gate_pause.gate_state_path(plan_dir).read_text())
        return {k: v for k, v in state.items() if k in VECTORS["gate_states"][name]}

    states = VECTORS["gate_states"]
    for name, features, transients in (
        ("paused_on_pre_impl", [None], True),
        ("one_feature_on_pre_merge", ["F001"], False),
        ("two_features_on_pre_merge", ["F001", "F002"], True),
    ):
        assert written(name, features, transients=transients) == states[name]


# ── properties the vectors cannot state ───────────────────────────────────────


def test_the_policy_never_widens_the_existing_gate_rules(tmp_path: Path) -> None:
    """For someone whose seat permits everything, the answer on a named gate is
    exactly the answer of the public gate checks."""
    gates = ["pre_impl", "pre_merge", "on_escalation", "breaker:budget_ceiling"]
    for name, state in VECTORS["gate_states"].items():
        path = gate_pause.gate_state_path(tmp_path / name)
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(state))
        for gate, feature in itertools.product(gates, (None, "F001", "F002", "F003")):
            permitted = (
                gate_pause.is_gate_approval_eligible(tmp_path / name, gate)
                and gate_pause.approval_refusal(tmp_path / name, gate, feature) is None
            )
            for action in ("approve_gate", "resume"):
                decision = decide(
                    action,
                    identity=_identity("a"),
                    seat=_seat("a_operator"),
                    project_id=PROJECT,
                    plan=Plan(PROJECT, "plan-1", "uid-b", state),
                    gate=gate,
                    feature_id=feature,
                )
                assert decision.allowed == permitted, (name, gate, feature, action)


@pytest.mark.parametrize("role", list(Role))
def test_revocation_takes_effect_on_the_next_request(role: Role) -> None:
    row = {"identity": "a", "plan": {"project_id": PROJECT, "plan_id": "plan-1"}}
    row["plan"]["owner_uid"] = "uid-a"

    def codes(seat: str) -> dict[str, Code]:
        return {a.value: _decide_row({**row, "seat": seat}, a.value).code for a in Action}

    connected = codes(f"a_{role.value}")
    assert Code.ALLOWED in connected.values()
    assert set(codes(f"a_{role.value}_revoked").values()) == {Code.SEAT_REVOKED}
    assert codes(f"a_{role.value}") == connected  # the seat is given back


@pytest.mark.parametrize("action", ["", "READ_STATE", "grant_seat", "resume_all"])
def test_an_unknown_action_is_refused_for_every_role(action: str) -> None:
    for role in Role:
        row = {"identity": "a", "seat": f"a_{role.value}", "plan": SEAT_ROWS[0]["plan"]}
        assert _decide_row(row, action).code is Code.UNKNOWN_ACTION


@pytest.mark.parametrize("not_true", [None, 1, "true", "false"])
def test_only_true_counts_as_verified_or_active(not_true: object) -> None:
    identity, seat = _identity("a"), _seat("a_operator")
    unverified = dataclasses.replace(identity, verified=not_true)
    inactive = dataclasses.replace(seat, active=not_true)
    ask = {"action": "read_state", "project_id": PROJECT}
    assert decide(**ask, identity=unverified, seat=seat).code is Code.UNVERIFIED_IDENTITY
    assert decide(**ask, identity=identity, seat=inactive).code is Code.SEAT_REVOKED


def test_refusals_are_false_and_carry_no_private_data() -> None:
    assert {f.name for f in dataclasses.fields(Decision)} == {"code", "redact_level"}
    decisions = [_decide_row(row, action) for row in SEAT_ROWS for action in row["expect"]]
    decisions += [_decide_gate_case(case) for case in GATE_CASES]
    refusals = [d for d in decisions if d.code is not Code.ALLOWED]
    assert refusals and not any(refusals)
    assert not any(d.allowed for d in refusals)
    assert all(d.redact_level is None for d in refusals)
    private = ("uid-", "plan-", "project-", "F00", "pre_", "breaker", "defer", "superuser")
    for code in Code:
        assert Decision(code).reason.endswith(".")
        assert not [p for p in private if p in Decision(code).reason]


def test_the_observer_level_removes_private_state() -> None:
    """The level the policy gives an observer, applied by the real projection."""
    now, plan = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc), "2026-01-01-001-feat-x"
    at = {"plan_id": plan, "captured_at": now}
    snapshot = StateSnapshot(
        schema_version="1.0",
        captured_at=now,
        redact_level="full",
        streams={
            "plans": [],
            "gates": [
                {
                    "plan_id": plan,
                    "gate_name": "pre_impl",
                    "kind": "pre_impl",
                    "reason": "private",
                    "paused_at": now,
                }
            ],
            "inbox": [{**at, "event": "e", "event_id": "e1", "body": "private"}],
            "supervisors": [
                {"supervisor_id": "s1", "plan_id": plan, "started_at": now, "host": "private"}
            ],
            "quota": [],
            "decisions": [
                {"plan_id": plan, "decision_id": "D001", "ts": now, "title": "t", "body": "private"}
            ],
            "evidence_refs": [],
        },
    )

    def served(role: str) -> str:
        level = _decide_row({**SEAT_ROWS[0], "seat": f"a_{role}"}, "read_state").redact_level
        return state_projection.redact_to_level(snapshot, level).model_dump_json()

    assert served("reviewer").count("private") == 4
    assert "private" not in served("observer")

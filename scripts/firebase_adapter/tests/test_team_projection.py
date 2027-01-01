"""T2c journey from real gate files to the disposable adapter."""

import json

from dontpanic_orchestrate import gate_pause, seat_policy, state_projection
from dontpanic_orchestrate.tests.test_state_projection_f002 import _fingerprint_tree, _write_plan

from firebase_adapter.dontpanic_sync import SyncEngine
from firebase_adapter.firestore_stub import InMemoryFirestore

PROJECT = "demo-team"
PLAN = "2026-12-31-001-feat-team"
GATES = f"projects/{PROJECT}/gates"


def _paused(root):
    plan = _write_plan(
        root,
        PLAN,
        human_gates=["pre_merge"],
        decisions=[
            dict(id="D001", title="Review", by="uid-b", ts="2026-12-31T00:00:00Z", body="detail")
        ],
    )
    features = plan / "features.json"
    data = json.loads(features.read_text())
    data["features"].append({**data["features"][0], "id": "F002"})
    features.write_text(json.dumps(data))
    for feature in ("F001", "F002"):
        gate_pause.record_pause(
            plan, plan_id=PLAN, pause_gates=["pre_merge"], stage="pre_merge", feature_id=feature
        )
    return plan


def _snapshot(root):
    return state_projection.gather(
        root, include=["gates", "decisions"], redact_level="operator"
    ).model_dump(mode="json")


def test_two_features_one_gate_round_trip(tmp_path):
    plan = _paused(tmp_path)
    original = _fingerprint_tree(plan)
    snapshot = _snapshot(tmp_path)
    gates = snapshot["streams"]["gates"]
    assert [g["feature_id"] for g in gates] == ["F001", "F002"]
    assert {g["paused_at"] for g in gates} == {
        gate_pause.load_gate_state_compat(plan).raw["paused_at"]
    }
    assert original == _fingerprint_tree(plan)

    engine = SyncEngine(PROJECT)
    store = InMemoryFirestore()
    assert engine.sync_once(snapshot, store).sets == 3
    assert engine.sync_once(snapshot, store).skipped_unchanged == 3
    assert {g["feature_id"] for g in store.docs_at(GATES).values()} == {"F001", "F002"}

    def approve(uid, feature):
        identity = seat_policy.Identity(uid, verified=True)
        seat = seat_policy.Seat(uid, PROJECT, "approver", True, frozenset({(PLAN, "pre_merge")}))
        state = gate_pause.load_gate_state_compat(plan).raw
        target = seat_policy.Plan(PROJECT, PLAN, "uid-a", state, ["pre_merge"])
        decision = seat_policy.decide(
            "approve_gate",
            identity=identity,
            seat=seat,
            project_id=PROJECT,
            plan=target,
            gate="pre_merge",
            feature_id=feature,
        )
        return decision.allowed and gate_pause.approve_gate(
            plan,
            "pre_merge",
            plan_id=PLAN,
            actor=identity.uid,
            feature_id=feature,
        )

    assert approve("uid-a", "F002")
    assert not approve("uid-b", "F002")
    result = engine.sync_once(_snapshot(tmp_path), store)
    assert result.deletes == 1
    assert [g["feature_id"] for g in store.docs_at(GATES).values()] == ["F001"]
    assert approve("uid-b", "F001")
    assert engine.sync_once(_snapshot(tmp_path), store).deletes == 1
    assert not store.docs_at(GATES)
    history = state_projection.approval_history(plan, plan_id=PLAN)
    assert [(h["gate"], h["feature_id"], h["by"]) for h in history] == [
        ("pre_merge", "F002", "uid-a"),
        ("pre_merge", "F001", "uid-b"),
    ]
    assert [d["decision_id"] for d in store.docs_at(f"projects/{PROJECT}/decisions").values()] == [
        "D001"
    ]


def test_legacy_slot_and_transient_gates(tmp_path):
    plan = _paused(tmp_path)
    path = gate_pause.gate_state_path(plan)
    state = json.loads(path.read_text())
    state.pop("pending_stage_features")
    state.update(pending_feature_id="F002", active_breakers=["breaker:budget_ceiling"])
    path.write_text(json.dumps(state))
    gates = _snapshot(tmp_path)["streams"]["gates"]
    assert {(g["gate_name"], g["feature_id"]) for g in gates} == {
        ("breaker:budget_ceiling", None),
        ("pre_merge", "F002"),
    }
    assert gate_pause.approve_gate(plan, "breaker:budget_ceiling", plan_id=PLAN, actor="uid-b")
    gate_pause.resume_all(plan, plan_id=PLAN, declared_gates=["pre_merge"], actor="uid-a")
    assert [h["feature_id"] for h in state_projection.approval_history(plan, plan_id=PLAN)] == [
        None,
        "F002",
    ]


def test_same_time_same_actor_keeps_both_features(tmp_path, monkeypatch):
    plan = _paused(tmp_path)
    monkeypatch.setattr(gate_pause, "_now_iso", lambda: "2027-01-01T00:00:00Z")
    for feature in ("F001", "F002"):
        assert gate_pause.approve_gate(plan, "pre_merge", plan_id=PLAN, feature_id=feature)
    history = state_projection.approval_history(plan, plan_id=PLAN)
    assert [h["feature_id"] for h in history] == ["F001", "F002"]
    assert all(set(h) == {"plan_id", "gate", "feature_id", "ts", "by", "action"} for h in history)
    assert state_projection.approval_history(plan, plan_id="other") == []


def test_older_poll_cannot_restore_a_cleared_gate(tmp_path):
    plan = _paused(tmp_path)
    engine = SyncEngine(PROJECT)
    store = InMemoryFirestore()
    old = _snapshot(tmp_path)
    engine.sync_once(old, store)
    gate_pause.approve_gate(plan, "pre_merge", plan_id=PLAN, feature_id="F001")
    engine.sync_once(_snapshot(tmp_path), store)
    assert engine.sync_once(old, store).sets == 0
    assert [g["feature_id"] for g in store.docs_at(GATES).values()] == ["F002"]


def test_sync_distinguishes_plan_wide_and_feature_specific_rows():
    engine = SyncEngine(PROJECT)
    store = InMemoryFirestore()
    common = {"plan_id": PLAN, "gate_name": "pre_merge"}
    rows = [{**common, "feature_id": f} for f in (None, "F001", "F002")]
    snapshot = {"streams": {"gates": rows}}
    assert engine.sync_once(snapshot, store).sets == 3
    assert f"{PLAN}__pre_merge" in store.docs_at(GATES)
    assert engine.sync_once(snapshot, store).skipped_unchanged == 3


def test_sync_refuses_foreign_project_and_undated_replay(tmp_path):
    import pytest

    _paused(tmp_path)
    engine = SyncEngine(PROJECT)
    store = InMemoryFirestore()
    snapshot = _snapshot(tmp_path)
    with pytest.raises(ValueError, match="project mismatch"):
        engine.sync_once({**snapshot, "project_id": "demo-other"}, store)
    assert store.write_count() == 0
    engine.sync_once(snapshot, store)
    engine.sync_once({"streams": {"gates": []}}, store, owned_streams=("gates",))
    assert len(store.docs_at(GATES)) == 2

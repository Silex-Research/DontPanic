"""The shared queue follows active stages and the separate drift lifecycle."""

import json

from dontpanic_orchestrate import gate_pause, inbox, plan_drift, state_projection
from dontpanic_orchestrate.tests.test_state_projection_f002 import _write_plan

PLAN = "2026-12-31-002-feat-review"


def test_queue_excludes_future_stage_from_actions(tmp_path):
    plan = _write_plan(tmp_path, PLAN)
    gate_pause.record_pause(plan, plan_id=PLAN, pause_gates=["pre_impl"], stage="pre_impl")
    snapshot = state_projection.gather(tmp_path, include=["gates"])
    assert {row.gate_name: row.approval_required for row in snapshot.streams.gates} == {
        "pre_impl": True,
        "pre_merge": False,
    }


def test_drift_marker_and_acknowledgement_are_feature_scoped(tmp_path):
    plan = _write_plan(tmp_path, PLAN)
    marker = plan_drift.ack_marker_path(plan)
    marker.parent.mkdir(exist_ok=True)
    marker.write_text(
        json.dumps(
            {
                "plan_id": PLAN,
                "feature_id": "F001",
                "drift_class": "blocking_policy",
                "recorded_at": "2026-12-31T16:00:00Z",
            }
        )
    )
    snapshot = state_projection.gather(tmp_path, include=["gates"])
    drift = next(g for g in snapshot.streams.gates if g.gate_name.startswith("drift:"))
    assert drift.approval_required and drift.feature_id == "F001"
    cleared = plan_drift.acknowledge_blocking_drift(plan, plan_id=PLAN, actor="uid-b")
    inbox.append_event(
        plan,
        "plan_drift_acknowledged",
        plan_id=PLAN,
        drift_class=cleared["drift_class"],
        actor=cleared["acknowledged_by"],
        feature_id=cleared["feature_id"],
        body="private context",
    )
    assert drift not in state_projection.gather(tmp_path, include=["gates"]).streams.gates
    history = state_projection.approval_history(plan, plan_id=PLAN)
    assert len(history) == 1
    assert history[0]["gate"] == drift.gate_name
    assert history[0]["feature_id"] == "F001"
    assert history[0]["by"] == "uid-b"
    assert "private context" not in json.dumps(history)

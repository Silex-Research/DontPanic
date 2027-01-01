"""Real plan and gate files, injected human authority. No provider or worker calls."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from dontpanic_orchestrate import (
    cli,
    gate_pause,
    inbox,
    notify,
    plan_drift,
    projects_registry,
    seat_access,
)
from dontpanic_orchestrate import (
    mcp_server as mcp,
)
from dontpanic_orchestrate import (
    seat_policy as policy,
)
from dontpanic_orchestrate.tests import test_seat_policy as vectors
from dontpanic_orchestrate.tests.test_f002_mcp_server import _PLAN_ID, _write_plan

PROJECT = "demo-team"
A, B = "uid-a", "uid-b"


class Repository:
    def __init__(self):
        self.owner = A
        self.seats = {uid: policy.Seat(uid, PROJECT, "operator", True) for uid in (A, B)}
        self.identities = {uid: policy.Identity(uid, True) for uid in (A, B)}
        self.clears = []

    def get_seat(self, project_id, uid):
        assert project_id == PROJECT
        return self.seats.get(uid)

    def get_owner(self, project_id, plan_id):
        assert (project_id, plan_id) == (PROJECT, _PLAN_ID)
        return self.owner

    def grant(self, uid, role, gate="pre_merge"):
        self.seats[uid] = policy.Seat(uid, PROJECT, role, True, frozenset({(_PLAN_ID, gate)}))

    def verify_clear(self, request):
        self.clears.append(request)
        return True

    def session(self, uid):
        return seat_access.Session(
            project_id=PROJECT,
            uid=uid,
            resolve_identity=lambda: self.identities.get(uid),
            repository=self,
            verify_clear=self.verify_clear,
        )


@pytest.fixture
def shared(tmp_path, monkeypatch):
    monkeypatch.setenv("DONTPANIC_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(notify.DISABLE_ENV, "1")
    # Same plan id in two roots, the unrelated one first in registry order.
    for name in ("demo-other", PROJECT):
        repo = tmp_path / name
        path = _write_plan(repo)
        projects_registry.add_project(name, str(repo))
        (path / "evidence").mkdir()
        (path / "evidence" / "proof.md").write_text(name)
    return Repository(), path


def call(session, tool, **args):
    with seat_access.bind(session):
        return mcp.dispatch_tool(tool, args)


def command(session, *args):
    with seat_access.bind(session):
        return cli.main(list(args))


def pause(path, *features):
    for feature in features or [None]:
        stage = "pre_merge" if feature else "pre_impl"
        gate_pause.record_pause(
            path, plan_id=_PLAN_ID, pause_gates=[stage], stage=stage, feature_id=feature
        )


@pytest.mark.parametrize("row", vectors.SEAT_ROWS)
def test_assignment_vectors(row):
    repo = Repository()
    identity = vectors._identity(row["identity"])
    uid = identity.uid if identity else ""
    repo.identities[uid] = identity
    repo.seats[uid] = vectors._seat(row["seat"])
    repo.get_seat = lambda project_id, uid: repo.seats[uid]
    session = replace(repo.session(uid), project_id=vectors.PROJECT)
    for action, code in row["expect"].items():
        decision = session.decide(
            action, vectors._plan(row["plan"]), "pre_impl" if action == "approve_gate" else None
        )
        assert decision.code == code
        if action == "read_state":
            assert decision.redact_level == row["redact_level"]


@pytest.mark.parametrize("case", vectors.GATE_CASES)
def test_gate_vectors(case):
    identity = vectors._identity(case["identity"])
    repo = Repository()
    repo.get_seat = lambda project_id, uid: vectors._seat(case["seat"])
    session = replace(
        repo.session(identity.uid if identity else ""),
        project_id=vectors.PROJECT,
        resolve_identity=lambda: identity,
    )
    plan = vectors._plan(case["plan"], case["gate_state"])
    assert (
        session.decide(case["action"], plan, case["gate"], case["feature_id"]).code
        == case["expect"]
    )


@pytest.mark.parametrize("uid", [A, B])
@pytest.mark.parametrize("role", list(policy.Role))
def test_real_requests(shared, role, uid, monkeypatch):
    repo, path = shared
    repo.grant(uid, role)
    session = repo.session(uid)
    pause(path, "F001", "F002")
    observer = role == "observer"
    inbox.append_event(path, event="gate_hit", plan_id=_PLAN_ID, body="private-note")
    state = call(session, "state_snapshot", redact_level="full")
    assert state["redact_level"] == ("public" if observer else "operator")
    assert len(state["streams"]["plans"]) == 1
    stream = call(session, "state_stream")
    assert ("private-note" in json.dumps(stream)) is not observer
    if observer:
        for tool, args in [
            ("read_evidence", {"plan": _PLAN_ID, "file": "proof.md"}),
            ("validate_plan", {"plan": _PLAN_ID}),
            ("status", {}),
            ("capabilities.get_status", {}),
            ("list_projects", {}),
        ]:
            with pytest.raises(mcp.MCPError):
                call(session, tool, **args)
    else:
        assert call(session, "read_evidence", plan=_PLAN_ID, file="proof.md")["content"] == PROJECT
    dispatched = []

    def dispatch(**kwargs):
        dispatched.append(kwargs["plan_dir"])
        return SimpleNamespace(final_status="paused", rounds=0, reason="", audit_paths=[])

    monkeypatch.setattr(mcp.supervisor, "dispatch_volley", dispatch)
    can_run = role == "operator" or (role == "collaborator" and uid == A)
    for tool, args, allowed in [
        ("dispatch", {"feature": "F001"}, can_run),
        (
            "approve_gate",
            {"gate": "pre_merge", "feature_id": "F001"},
            can_run or role == "approver",
        ),
        ("resume", {"gate": "pre_merge", "feature_id": "F002"}, can_run),
    ]:
        if allowed:
            assert not call(session, tool, plan=_PLAN_ID, confirm=True, **args)["dry_run"]
        else:
            with pytest.raises(mcp.MCPError):
                call(session, tool, plan=_PLAN_ID, confirm=True, **args)
    assert dispatched == ([path] if can_run else [])
    events = gate_pause.load_gate_state_compat(path).raw.get("gate_events", [])
    assert [e["feature_id"] for e in events] == (
        ["F001", "F002"] if can_run else ["F001"] if role == "approver" else []
    )
    assert all(e["cleared_by"] == uid for e in events)


def test_reconnect_identity_and_project_scope(shared):
    repo, path = shared
    session = repo.session(B)
    other = path.parents[3] / "demo-other/docs/plans" / _PLAN_ID
    assert other.is_dir()
    for tool in ("validate_plan", "state_stream", "state_snapshot", "status", "dispatch"):
        with pytest.raises(mcp.MCPError):
            call(session, tool, plan=str(other))
    assert command(session, "approve", str(other), "pre_impl") == 2
    assert len(call(session, "list_projects")["projects"]) == 1
    repo.identities[B] = repo.identities[A]
    with pytest.raises(mcp.MCPError):
        call(session, "state_snapshot")
    repo.identities[B] = policy.Identity(B, True)
    repo.seats[B] = replace(repo.seats[B], active=False)
    with pytest.raises(mcp.MCPError):
        call(repo.session(B), "state_snapshot")
    del repo.seats[B]
    with pytest.raises(mcp.MCPError):
        call(session, "state_stream")


def test_authority_refusal_and_revocation_during_confirmation(shared, monkeypatch):
    repo, path = shared
    pause(path)
    session = repo.session(A)
    before = gate_pause.gate_state_path(path).read_bytes()

    def revoke(request):
        repo.seats[A] = replace(repo.seats[A], active=False)
        return True

    for verify in (lambda request: False, revoke):
        with pytest.raises(mcp.MCPError):
            call(
                replace(session, verify_clear=verify),
                "approve_gate",
                plan=_PLAN_ID,
                gate="pre_impl",
                confirm=True,
            )
        assert gate_pause.gate_state_path(path).read_bytes() == before
    repo.grant(A, "operator")

    def changed_owner(*args):
        repo.owner = B

    repo.grant(A, "collaborator")
    monkeypatch.setattr("dontpanic_orchestrate.brief_surfaces.load", changed_owner)
    assert command(session, "approve", _PLAN_ID, "pre_impl") == 2
    assert gate_pause.gate_state_path(path).read_bytes() == before


def test_concurrent_grants_are_serialized_and_bound(shared):
    repo, path = shared
    pause(path, "F001", "F002")

    def approve(uid):
        try:
            return call(
                repo.session(uid),
                "approve_gate",
                plan=_PLAN_ID,
                gate="pre_merge",
                feature_id="F001",
                confirm=True,
            )["result"]["changed"]
        except mcp.MCPError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(approve, [A, B])) == [False, True]
    assert gate_pause.pending_features(path) == ["F002"]
    assert len(gate_pause.load_gate_state_compat(path).raw["gate_events"]) == 1
    assert repo.clears[0].feature_id == "F001"
    assert repo.clears[0].project_id == PROJECT
    assert repo.clears[0].plan_id == _PLAN_ID


def test_cli_ownership_resume_and_dispatch(shared, monkeypatch):
    repo, path = shared
    pause(path)
    repo.grant(B, "collaborator")
    session = repo.session(B)
    for args in [
        ("approve", _PLAN_ID, "pre_impl"),
        ("resume", _PLAN_ID, "--all"),
        ("dispatch-from-plan", _PLAN_ID, "--confirm"),
        ("orchestrate", _PLAN_ID, "--confirm"),
        (_PLAN_ID,),
        (_PLAN_ID, "--volley"),
    ]:
        assert command(session, *args) == 2
    assert not gate_pause.is_gate_cleared(path, "pre_impl")
    repo.owner = B
    assert command(session, "resume", _PLAN_ID, "--gate", "pre_impl") == 0
    assert gate_pause.load_gate_state_compat(path).raw["history"][-1]["actor"] == B
    monkeypatch.setattr(mcp.supervisor, "dispatch_single_agent", lambda **kwargs: path)
    assert command(session, _PLAN_ID) == 0


def test_resume_is_explicit_and_gate_scoped(shared):
    repo, path = shared
    pause(path)
    repo.grant(B, "approver")
    with seat_access.bind(repo.session(B)):
        tools = mcp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert "resume" in [tool["name"] for tool in tools["result"]["tools"]]
        for tool, args in (
            ("approve_gate", {"gate": "pre_impl"}),
            ("resume", {"all": True}),
            ("resume", {"gate": "pre_impl"}),
        ):
            with pytest.raises(mcp.MCPError):
                mcp.dispatch_tool(tool, {"plan": _PLAN_ID, "confirm": True, **args})
    for args in (
        {},
        {"gate": "", "all": True},
        {"all": True, "gate": "pre_impl"},
        {"all": True, "feature_id": "F001"},
    ):
        with pytest.raises(mcp.MCPError):
            call(repo.session(A), "resume", plan=_PLAN_ID, confirm=True, **args)
    assert call(repo.session(A), "resume", plan=_PLAN_ID, all=True)["dry_run"]
    assert not gate_pause.is_gate_cleared(path, "pre_impl")
    assert call(repo.session(A), "resume", plan=_PLAN_ID, all=True, confirm=True)["result"][
        "changed"
    ]
    assert gate_pause.load_gate_state_compat(path).raw["history"][-1]["actor"] == A


def test_special_gate_routes(shared):
    repo, path = shared
    session = repo.session(B)
    report = plan_drift.DriftReport(
        plan_drift.DriftClass.BLOCKING_POLICY, changed_files=("plan.md",), changes=()
    )
    plan_drift.record_blocking_ack_required(
        path, plan_id=_PLAN_ID, feature_id="F001", report=report
    )
    repo.grant(B, "approver")
    assert command(session, "approve", _PLAN_ID, "drift") == 2
    assert plan_drift.is_blocking_ack_pending(path)
    repo.grant(B, "approver", "drift:blocking_policy")
    assert command(session, "approve", _PLAN_ID, "drift") == 0
    assert not plan_drift.is_blocking_ack_pending(path)
    repo.grant(B, "operator")
    child = "2026-05-03-004-feat-child"
    gate_pause.add_pre_resume_after_child(path, child, plan_id=_PLAN_ID)
    for gate in (
        "breaker:global_circuit_breaker",
        "on_escalation",
        f"pre_resume_after_child:{child}",
    ):
        with pytest.raises(mcp.MCPError):
            call(session, "approve_gate", plan=_PLAN_ID, gate=gate, confirm=True)
    assert gate_pause.active_pre_resume_after_children(path)


@pytest.mark.parametrize("case", vectors.SEQUENCE_CASES, ids=lambda c: c["name"])
def test_mcp_sequences(tmp_path, monkeypatch, case):
    from dontpanic_orchestrate.tests.test_gate_state_reconciliation_f001 import _make_plan

    monkeypatch.setenv("DONTPANIC_HOME", str(tmp_path / "home"))
    monkeypatch.setenv(notify.DISABLE_ENV, "1")
    repo = Repository()
    path = _make_plan(tmp_path, _PLAN_ID, case["plan"]["human_gates"])
    projects_registry.add_project(PROJECT, str(tmp_path))
    vectors._write_plan_state(path, {**case, "plan": {**case["plan"], "plan_id": _PLAN_ID}})
    for row in case["requests"]:
        seat = vectors._seat(row["seat"])
        repo.seats[seat.uid] = replace(
            seat,
            project_id=PROJECT,
            gates=frozenset((_PLAN_ID, g) for p, g in seat.gates if p == "plan-1"),
        )
        before = vectors._cleared(path, case)
        args = dict(plan=_PLAN_ID, gate=row["gate"], confirm=True)
        if row["expect"] == "allowed":
            assert call(repo.session(seat.uid), row["action"], **args)["result"]["changed"]
        else:
            with pytest.raises(mcp.MCPError) as exc:
                call(repo.session(seat.uid), row["action"], **args)
            assert exc.value.data["reason"] == row["expect"]
        assert [g for g in vectors._cleared(path, case) if g not in before] == row["clears"]


def test_child_return_needs_compliance_and_attribution(shared):
    from dontpanic_orchestrate import nested_orchestration as nested

    repo, path = shared
    child_id = "2026-05-03-004-feat-child"
    child = _write_plan(path.parents[2], child_id)
    gate = nested.pre_resume_gate_name(child_id)
    gate_pause.add_pre_resume_after_child(path, child_id, plan_id=_PLAN_ID)
    repo.grant(B, "approver", gate)
    session = repo.session(B)
    memo = nested.fan_in_memo_path(path, child_id)
    memo.write_text("## Return Condition\n\nstatus: satisfied\n")
    with pytest.raises(mcp.MCPError):
        call(session, "approve_gate", plan=_PLAN_ID, gate=gate, confirm=True)
    compliance = nested.child_compliance_side_car_path(child, child_id)
    compliance.parent.mkdir()
    compliance.write_text(json.dumps({"return_condition_status": "satisfied"}))
    assert command(session, "approve", _PLAN_ID, "pre_resume_after_child", "--child", child_id) == 0
    assert not gate_pause.active_pre_resume_after_children(path)
    assert gate_pause.load_gate_state_compat(path).raw["history"][-1]["actor"] == B


def test_shared_pause_and_attributed_decision(shared):
    repo, path = shared
    pause(path, "F001", "F002")
    repo.grant(B, "approver")
    # T2c owns the UI, sessions and leases. This consumer holds only fixture presence.
    sessions = {uid: repo.session(uid) for uid in (A, B)}

    def view():
        people = {}
        for uid, session in sessions.items():
            try:
                call(session, "state_snapshot", plan=_PLAN_ID)
            except mcp.MCPError:
                continue
            state = gate_pause.load_gate_state_compat(path).raw
            people[uid] = (gate_pause.pending_features(path), state.get("gate_events", []))
        return people

    assert view() == {uid: (["F001", "F002"], []) for uid in (A, B)}
    assert command(sessions[B], "approve", _PLAN_ID, "pre_merge", "--feature", "F002") == 0
    people = view()
    assert people[A] == people[B]
    pending, history = people[A]
    assert pending == ["F001"]
    assert [(e["cleared_by"], e["feature_id"]) for e in history] == [(B, "F002")]
    repo.seats.pop(B)
    sessions[B] = repo.session(B)
    assert view() == {A: people[A]}


def test_cli_confirm_rechecks_after_preflight(shared, monkeypatch):
    from dontpanic_orchestrate.tests.test_dispatch_from_plan import (
        _FakeVolleyResult,
        _seed_caps_ok,
        _seed_state_ok,
    )

    repo, path = shared
    repo.grant(A, "collaborator")
    session = repo.session(A)
    _seed_state_ok()
    _seed_caps_ok()
    calls = []

    def dispatch(**kwargs):
        calls.append(kwargs)
        return _FakeVolleyResult()

    monkeypatch.setattr(cli.supervisor, "dispatch_volley", dispatch)
    assert command(session, "dispatch-from-plan", _PLAN_ID, "--confirm") == 0
    assert calls[0]["plan_dir"] == path and calls[0]["direct_dispatch"] is False
    assert command(session, _PLAN_ID, "--volley", "--allow-depth", "4") == 2

    def revoke(**kwargs):
        repo.seats.pop(A)
        return "ok", "ready"

    monkeypatch.setattr(cli, "_compute_readiness", revoke)
    assert command(session, "orchestrate", _PLAN_ID, "--confirm") == 2
    assert len(calls) == 1


def test_scoped_rpc_batches_recheck_identity_and_reject_supplied_authority(shared):
    repo, path = shared
    session = repo.session(A)
    pause(path)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "approve_gate",
            "arguments": {"plan": _PLAN_ID, "gate": "pre_impl", "confirm": True},
        },
    }
    with seat_access.bind(session):
        for extra in (
            {"uid": A},
            {"role": "operator"},
            {"project_id": "demo-other"},
            {"confirm": "true"},
        ):
            params = {**request["params"], "arguments": {**request["params"]["arguments"], **extra}}
            assert "error" in mcp.handle_request({**request, "params": params})
        assert not gate_pause.is_gate_cleared(path, "pre_impl")
        first, second = mcp.handle_message([request, {**request, "id": 2}])
        assert json.loads(first["result"]["content"][0]["text"])["result"]["changed"]
        assert not json.loads(second["result"]["content"][0]["text"])["result"]["changed"]
        assert len(gate_pause.load_gate_state_compat(path).raw["gate_events"]) == 1
        repo.seats.clear()
        assert "error" in mcp.handle_request(request)
    assert seat_access.current() is None


def test_global_stop_survives_bulk_and_failed_reconciliation(shared):
    repo, path = shared
    pause(path)
    session = repo.session(A)
    state = gate_pause.gate_state_path(path)
    for extra in (
        {"active_breakers": ["breaker:global_circuit_breaker"]},
        {"cleared_gates": ["undeclared"]},
    ):
        state.write_text(json.dumps({"pending_stage": "pre_impl", **extra}))
        before = state.read_bytes()
        with pytest.raises(mcp.MCPError):
            call(session, "resume", plan=_PLAN_ID, all=True, confirm=True)
        assert state.read_bytes() == before

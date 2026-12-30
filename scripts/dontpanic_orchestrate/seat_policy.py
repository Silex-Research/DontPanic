"""T2a (issue #184): what each person sharing a project may do.

:func:`decide` answers one question: may this person, in this seat, take this
action now? It is pure. It reads no file, clock or network, keeps nothing between
calls and changes none of its inputs.

The six seats and their rights are the "Role / action policy matrix" in
``docs/USE_CASES.md``. The cases every enforcement point has to reproduce are in
``tests/fixtures/seat_policy_vectors.json``. Seats belong to people. They are
unrelated to the worker roles in :mod:`agent_surface`.

For callers:

- Look up the seat and the plan again for every request and every reconnect. A
  revoked seat is refused on the next call because nothing is remembered here.
- No seat means no access, also for reading. A viewer who is not signed in needs
  an observer seat under an identity the broker has verified.
- Serve state at ``Decision.redact_level``, whatever level the caller asked for.
- An allow is not the last check. Plan validation, gate reconciliation, the
  child-return memo and the supervisor's own pauses still run after it.
- Clear an approved gate with the function made for its kind: a ``drift:`` gate
  with ``plan_drift.acknowledge_blocking_drift``, a child-return gate with
  ``nested_orchestration.approve_pre_resume_after_child`` and any other gate with
  ``gate_pause.approve_gate``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from dontpanic_orchestrate import circuit_breakers, gate_pause, nested_orchestration


class Role(str, Enum):
    OPERATOR = "operator"
    COLLABORATOR = "collaborator"
    REVIEWER = "reviewer"
    APPROVER = "approver"
    AUDITOR = "auditor"
    OBSERVER = "observer"


class Action(str, Enum):
    READ_STATE = "read_state"
    READ_EVIDENCE = "read_evidence"
    APPROVE_GATE = "approve_gate"
    RESUME = "resume"
    DISPATCH = "dispatch"
    # Writing plan content directly, and proposing the same change in a pull
    # request, are two actions so that a caller about to write cannot mistake
    # "through a pull request" for permission.
    EDIT_PLAN = "edit_plan"
    EDIT_PLAN_VIA_PR = "edit_plan_via_pr"


class Code(str, Enum):
    ALLOWED = "allowed"
    UNVERIFIED_IDENTITY = "unverified_identity"
    NO_SEAT = "no_seat"
    SEAT_REVOKED = "seat_revoked"
    UNKNOWN_ROLE = "unknown_role"
    UNKNOWN_ACTION = "unknown_action"
    ROLE_NOT_PERMITTED = "role_not_permitted"
    PULL_REQUEST_REQUIRED = "pull_request_required"
    PLAN_NOT_IN_PROJECT = "plan_not_in_project"
    NOT_PLAN_OWNER = "not_plan_owner"
    GATE_REQUIRED = "gate_required"
    GATE_NOT_ASSIGNED = "gate_not_assigned"
    GATE_NOT_CLEARABLE = "gate_not_clearable"
    GATE_NOT_PENDING = "gate_not_pending"
    FEATURE_NOT_APPROVABLE = "feature_not_approvable"


# Fixed text: a refusal never names an owner, plan, gate, feature or other person.
_REASONS: dict[Code, str] = {
    Code.ALLOWED: "Allowed.",
    Code.UNVERIFIED_IDENTITY: "Sign in first.",
    Code.NO_SEAT: "You have no seat in this project.",
    Code.SEAT_REVOKED: "Your seat in this project was revoked.",
    Code.UNKNOWN_ROLE: "Your seat has a role this version does not know.",
    Code.UNKNOWN_ACTION: "This action is not known.",
    Code.ROLE_NOT_PERMITTED: "Your role does not permit this action.",
    Code.PULL_REQUEST_REQUIRED: "Propose plan changes in a pull request.",
    Code.PLAN_NOT_IN_PROJECT: "Name a plan in this project.",
    Code.NOT_PLAN_OWNER: "Your role permits this only on plans you own.",
    Code.GATE_REQUIRED: "Name the gate.",
    Code.GATE_NOT_ASSIGNED: "This gate is not assigned to you.",
    Code.GATE_NOT_CLEARABLE: "This gate cannot be cleared this way.",
    Code.GATE_NOT_PENDING: "The plan is not paused at this gate.",
    Code.FEATURE_NOT_APPROVABLE: "Name one feature that is paused at this gate.",
}


class _Scope(Enum):
    PROJECT = "every plan in the project"
    REDACTED = "every plan in the project, public redaction only"
    OWNED_PLANS = "plans this person owns"
    ASSIGNED_GATES = "gates assigned to this seat"


_READ_ALL = {Action.READ_STATE: _Scope.PROJECT, Action.READ_EVIDENCE: _Scope.PROJECT}

# An action that is absent is refused.
_PERMISSIONS: dict[str, dict[str, _Scope]] = {
    Role.OPERATOR: dict.fromkeys(Action, _Scope.PROJECT),
    Role.COLLABORATOR: {
        **_READ_ALL,
        Action.APPROVE_GATE: _Scope.OWNED_PLANS,
        Action.RESUME: _Scope.OWNED_PLANS,
        Action.DISPATCH: _Scope.OWNED_PLANS,
        Action.EDIT_PLAN_VIA_PR: _Scope.PROJECT,
    },
    Role.REVIEWER: _READ_ALL,
    Role.APPROVER: {**_READ_ALL, Action.APPROVE_GATE: _Scope.ASSIGNED_GATES},
    Role.AUDITOR: _READ_ALL,
    Role.OBSERVER: {Action.READ_STATE: _Scope.REDACTED},
}

_ACTIONS = frozenset(Action)
_GLOBAL_BREAKER_GATE = f"breaker:{circuit_breakers.BreakerKind.GLOBAL_CIRCUIT_BREAKER.value}"


@dataclass(frozen=True)
class Identity:
    """A person. ``verified`` is True only after the caller checked the sign-in."""

    uid: str
    verified: bool


@dataclass(frozen=True)
class Seat:
    """One person's assignment in one project. ``role`` may hold any stored text;
    a value outside :class:`Role` is refused. ``gates`` are the (plan id, gate)
    pairs assigned to an approver and give no other role any right."""

    uid: str
    project_id: str
    role: str
    active: bool
    gates: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class Plan:
    """The plan acted on. ``owner_uid`` is None when nobody owns it. ``gate_state``
    is the parsed ``audit/gate-state.json`` (``load_gate_state_compat().raw``);
    left out, the plan counts as not paused. ``human_gates`` is the plan's own list
    of declared gates, as the plan loader returns it; left out, the plan counts as
    declaring none. ``drift_gate`` is ``drift:<class>`` while a blocking plan drift
    waits for acknowledgement (``plan_drift.read_ack_marker``)."""

    project_id: str
    plan_id: str
    owner_uid: str | None
    gate_state: Mapping[str, Any] = field(default_factory=dict)
    human_gates: list[Any] | None = None
    drift_gate: str | None = None


@dataclass(frozen=True)
class Decision:
    """``redact_level`` is set only when reading state is allowed."""

    code: Code
    redact_level: str | None = None

    @property
    def allowed(self) -> bool:
        return self.code is Code.ALLOWED

    @property
    def reason(self) -> str:
        return _REASONS[self.code]

    def __bool__(self) -> bool:
        """A refusal is false, so ``if decide(...)`` cannot let one through."""
        return self.allowed


def _can_approve(plan: Plan, gate: str) -> bool:
    """The plan declares the gate, or it is one that the supervisor sets itself. If any
    other name were recorded as cleared, gate reconciliation would refuse every later
    command on the plan."""
    return (
        gate in gate_pause._stringify_gates(plan.human_gates)
        or gate_pause._is_synthetic_gate_name(gate)
        or gate == plan.drift_gate
    )


def _can_resume(state: dict[str, Any], human_gates: list[Any] | None, gate: str) -> bool:
    """The gates ``dontpanic resume --gate`` accepts. The plan declares the gate or it
    is active. A lifecycle gate must also be the one the plan is paused at now."""
    active = [*(state.get("active_breakers") or []), *(state.get("active_defers") or [])]
    if gate not in active and gate not in gate_pause._stringify_gates(human_gates):
        return False
    stage = gate_pause._stage_for_gate(gate)
    return stage is None or (
        stage in gate_pause._pending_lifecycle_stages(state)
        and gate not in gate_pause._coerce_cleared_gates(state.get("cleared_gates"))
    )


def _gate_rule_refusal(action: str, plan: Plan, gate: str, feature_id: str | None) -> Code | None:
    """The rules that already bind anyone clearing one named gate. They apply to
    every seat, the operator's included."""
    state = dict(plan.gate_state)
    if gate == _GLOBAL_BREAKER_GATE:
        return Code.GATE_NOT_CLEARABLE
    if action == Action.RESUME:
        if gate.startswith(nested_orchestration.PRE_RESUME_GATE_PREFIX):
            return Code.GATE_NOT_CLEARABLE
        if not _can_resume(state, plan.human_gates, gate):
            return Code.GATE_NOT_PENDING
    elif not _can_approve(plan, gate):
        return Code.GATE_NOT_PENDING
    if gate_pause._blocked_by_other_pending_stage(state, gate):
        return Code.GATE_NOT_PENDING
    stage = gate_pause._stage_for_gate(gate)
    if stage and gate_pause._per_feature_approval_refusal(state, stage, feature_id):
        return Code.FEATURE_NOT_APPROVABLE
    return None


def decide(
    action: str,
    *,
    identity: Identity | None,
    seat: Seat | None,
    project_id: str,
    plan: Plan | None = None,
    gate: str | None = None,
    feature_id: str | None = None,
) -> Decision:
    """Decide one request. Every action except reading state needs ``plan``.

    ``Action.RESUME`` with ``gate=None`` is the bulk resume, which clears every gate
    the plan is waiting on. Only seats that may approve all of a plan's gates hold
    it, so an approver is refused as a whole rather than given a part of it. A blank
    ``gate`` is refused, never read as a bulk resume.
    ``feature_id`` names the feature that a per-feature gate approval credits.
    """
    if identity is None or identity.verified is not True or not identity.uid:
        return Decision(Code.UNVERIFIED_IDENTITY)
    if seat is None or seat.uid != identity.uid or seat.project_id != project_id:
        return Decision(Code.NO_SEAT)
    if seat.active is not True:
        return Decision(Code.SEAT_REVOKED)
    permissions = _PERMISSIONS.get(seat.role)
    if permissions is None:
        return Decision(Code.UNKNOWN_ROLE)
    if action not in _ACTIONS:
        return Decision(Code.UNKNOWN_ACTION)
    scope = permissions.get(action)
    if scope is None:
        if action == Action.EDIT_PLAN and Action.EDIT_PLAN_VIA_PR in permissions:
            return Decision(Code.PULL_REQUEST_REQUIRED)
        return Decision(Code.ROLE_NOT_PERMITTED)

    if plan is None:
        if action != Action.READ_STATE:
            return Decision(Code.PLAN_NOT_IN_PROJECT)
    elif plan.project_id != project_id:
        return Decision(Code.PLAN_NOT_IN_PROJECT)
    if action == Action.READ_STATE:
        return Decision(Code.ALLOWED, "public" if scope is _Scope.REDACTED else "operator")

    if scope is _Scope.OWNED_PLANS and plan.owner_uid != identity.uid:
        return Decision(Code.NOT_PLAN_OWNER)
    names_a_gate = action == Action.APPROVE_GATE or (action == Action.RESUME and gate is not None)
    if names_a_gate and not gate:
        return Decision(Code.GATE_REQUIRED)
    if scope is _Scope.ASSIGNED_GATES and (plan.plan_id, gate) not in seat.gates:
        return Decision(Code.GATE_NOT_ASSIGNED)
    if names_a_gate:
        refusal = _gate_rule_refusal(action, plan, gate, feature_id)
        if refusal is not None:
            return Decision(refusal)
    return Decision(Code.ALLOWED)

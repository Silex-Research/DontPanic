"""Request-scoped adapters for T2a. Only trusted hosts bind team sessions.

The default is the standalone, Firebase-free local process. A team host binds
a session outside argument parsing and keeps the binding for the entire call
(or stdio connection). Neither CLI flags nor RPC fields can set or unset it.
The injected providers own authentication, freshness and clear verification.
No role, owner, proof or decision is cached here.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from dontpanic_orchestrate import (
    gate_pause,
    plan_drift,
    plan_loader,
    project_config,
    projects_registry,
)
from dontpanic_orchestrate import (
    seat_policy as policy,
)


class SeatRepository(Protocol):
    def get_seat(self, project_id: str, uid: str) -> policy.Seat | None: ...
    def get_owner(self, project_id: str, plan_id: str) -> str | None: ...


class Denied(Exception):
    def __init__(self, code: policy.Code = policy.Code.ROLE_NOT_PERMITTED):
        super().__init__(policy.Decision(code).reason)
        self.code = code


@dataclass(frozen=True)
class Request:
    uid: str
    project_id: str
    plan_id: str
    action: str
    gate: str | None
    feature_id: str | None
    feature_revision: str | None
    override: bool = False


@dataclass(frozen=True)
class Session:
    project_id: str
    uid: str
    resolve_identity: Callable[[], policy.Identity | None]
    repository: SeatRepository
    verify_clear: Callable[[Request], bool]

    def decide(
        self,
        action: str,
        plan: policy.Plan | None = None,
        gate: str | None = None,
        feature_id: str | None = None,
        *,
        override: bool = False,
    ) -> policy.Decision:
        identity = self.resolve_identity()
        if (
            not identity
            or identity.uid != self.uid
            or not self.uid.strip()
            or identity.verified is not True
        ):
            return policy.Decision(policy.Code.UNVERIFIED_IDENTITY)
        seat = self.repository.get_seat(self.project_id, self.uid)
        decision = policy.decide(
            action,
            identity=identity,
            seat=seat,
            project_id=self.project_id,
            plan=plan,
            gate=gate,
            feature_id=feature_id,
        )

        if decision and override and seat.role != policy.Role.OPERATOR:
            return policy.Decision(policy.Code.ROLE_NOT_PERMITTED)
        return decision

    def require(self, *args, **kwargs) -> policy.Decision:
        decision = self.decide(*args, **kwargs)
        if not decision:
            raise Denied(decision.code)
        return decision

    def root(self) -> Path:
        # Project keys are the existing registry names, never a plan's deployment target.
        entry = projects_registry.find_project(self.project_id)
        if not entry or entry.active is False:
            raise Denied(policy.Code.PLAN_NOT_IN_PROJECT)
        project = Path(entry.path).resolve()
        cfg = project_config.load_project_config(project)
        root = project / (cfg.plans_dir if cfg else project_config.DEFAULT_PLANS_DIR)
        if root.resolve() != root or not root.is_relative_to(project):
            raise Denied(policy.Code.PLAN_NOT_IN_PROJECT)
        return root

    def resolve(self, name: str) -> Path:
        root = self.root()
        path = root / name
        if (
            not name
            or path.parent != root
            or path.resolve() != path
            or not path.is_dir()
            or any(
                (path / item).is_symlink()
                for item in (
                    "plan.md",
                    "features.json",
                    "audit",
                    "audit/gate-state.json",
                    "audit/plan-drift-ack-required.json",
                    "evidence",
                    "INBOX.md",
                    "decisions.jsonl",
                )
            )
        ):
            raise Denied(policy.Code.PLAN_NOT_IN_PROJECT)
        return path

    def authorize(
        self,
        loaded: plan_loader.LoadedPlan,
        action: str,
        gate: str | None = None,
        feature_id: str | None = None,
        *,
        override: bool = False,
    ) -> Request:
        path = loaded.plan_dir
        if self.resolve(loaded.plan_id) != path:
            raise Denied(policy.Code.PLAN_NOT_IN_PROJECT)
        state = gate_pause.load_gate_state_compat(path).raw
        if state.get("plan_id") not in (None, loaded.plan_id):
            raise Denied(policy.Code.PLAN_NOT_IN_PROJECT)
        drift = None
        if gate == "drift" or (gate and gate.startswith(plan_drift.DRIFT_GATE_PREFIX)):
            marker = plan_drift.read_ack_marker(path)
            if (
                marker
                and not marker.get("acknowledged")
                and marker.get("drift_class")
                and marker.get("plan_id") == loaded.plan_id
            ):
                drift = plan_drift.DRIFT_GATE_PREFIX + marker["drift_class"]
                if gate == "drift":
                    gate = drift
                if feature_id is not None and feature_id != marker.get("feature_id"):
                    raise Denied(policy.Code.FEATURE_NOT_APPROVABLE)
                feature_id = marker.get("feature_id")
        if action == "resume" and gate is None:
            if "breaker:global_circuit_breaker" in (state.get("active_breakers") or []):
                raise Denied(policy.Code.GATE_NOT_CLEARABLE)
        bulk_merge = (
            action == "resume" and gate is None and state.get("pending_stage") == "pre_merge"
        )
        if (gate == "pre_merge" or bulk_merge) and feature_id is None:
            pending = gate_pause.pending_features(path)
            if len(pending) == 1:
                feature_id = pending[0]
        plan = policy.Plan(
            self.project_id,
            loaded.plan_id,
            self.repository.get_owner(self.project_id, loaded.plan_id),
            state,
            loaded.plan.human_gates,
            drift,
        )
        self.require(action, plan, gate, feature_id, override=override)
        if feature_id is not None and not any(f.id == feature_id for f in loaded.features.features):
            raise Denied(policy.Code.FEATURE_NOT_APPROVABLE)
        revision = (
            gate_pause.approval_binding(path, feature_id)["feature_revision"]
            if feature_id
            else None
        )
        if feature_id and not revision:
            raise Denied(policy.Code.FEATURE_NOT_APPROVABLE)
        return Request(
            self.uid, self.project_id, loaded.plan_id, action, gate, feature_id, revision, override
        )


_current: ContextVar[Session | None] = ContextVar("seat_session", default=None)


def current() -> Session | None:
    return _current.get()


@contextmanager
def bind(session: Session) -> Iterator[None]:
    if not isinstance(session, Session):
        raise Denied(policy.Code.UNVERIFIED_IDENTITY)
    token = _current.set(session)
    try:
        yield
    finally:
        _current.reset(token)


def check(
    loaded: plan_loader.LoadedPlan,
    action: str,
    gate: str | None = None,
    feature_id: str | None = None,
    *,
    override: bool = False,
) -> None:
    if session := current():
        session.authorize(loaded, action, gate, feature_id, override=override)


@contextmanager
def clearance(
    loaded: plan_loader.LoadedPlan,
    action: str,
    gate: str | None,
    feature_id: str | None = None,
    *,
    override: bool = False,
) -> Iterator[str]:
    """Serialize human clears on the existing plan directory, including across processes."""
    session = current()
    if not session:
        yield "operator"
        return

    import fcntl

    path = loaded.plan_dir
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)

        def fresh() -> Request:
            live = plan_loader.load(path)
            if live.plan_id != loaded.plan_id or live.plan.human_gates != loaded.plan.human_gates:
                raise Denied(policy.Code.GATE_NOT_PENDING)
            try:
                gate_pause.reconcile_gate_state(
                    path, plan_id=live.plan_id, declared_gates=live.plan.human_gates
                )
            except gate_pause.GateStateReconciliationError as exc:
                raise Denied(policy.Code.GATE_NOT_CLEARABLE) from exc
            return session.authorize(live, action, gate, feature_id, override=override)

        request = fresh()
        if session.verify_clear(request) is not True or request != fresh():
            raise Denied(policy.Code.GATE_NOT_CLEARABLE)
        yield request.uid
    finally:
        os.close(fd)

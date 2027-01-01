"""Offline WO-8 tools. One service per fake backend for its in-memory lifetime."""

from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timezone
from uuid import uuid4

from .contracts import PRINCIPALS, validate_arguments, validate_result
from .fake_backend import FakeBackend, Job
from .idempotency import IdempotencyStore
from .model_policy import AWAITING_AUDIT, AuditGate
from .oauth_boundary import Denied, require
from .private_records import MAX_BYTES, PrivateRecords
from .redaction import redact_text
from .usage_enforcement import USER_CAP, WEEK, Ledger, UsageDecision, UsageEnforcement

_TOOLS = {
    "ask",
    "new_project",
    "list_projects",
    "start_task",
    "task_status",
    "cancel_task",
    "my_usage",
}
_UNSCOPED = "0" * 32


def audit_step(gate: AuditGate | None, principal: str, job_id: str, job: Job) -> str:
    """The same answer for every view. The fake's own bits can block but never approve."""
    approved = (
        gate is not None
        and job.status == "done"
        and job.tests_passed is job.audit_passed is job.head_current is True
        and gate.approved(principal, job.thread["project"], job_id)
    )
    return "approved" if approved else AWAITING_AUDIT


class OrdinaryTools:
    """Use the fake's locked per-principal registry as the ownership table.

    EmergencyControlManager.emergency_check raises when stopped. A predicate
    returning True for stopped is also accepted. Only an AuditGate can approve a
    change, never tool arguments or the fake's pass bit alone. Without a gate
    every finished change stays paused for its audit.
    """

    def __init__(
        self,
        backend: FakeBackend,
        records: PrivateRecords,
        usage: UsageEnforcement,
        emergency_check: Callable[[str], bool | None],
        *,
        audit: AuditGate | None = None,
    ):
        require(isinstance(backend, FakeBackend) and callable(emergency_check))
        self._backend = backend
        self._records = records
        self._usage = usage
        self._check = emergency_check
        self._audit = audit
        self._replay = {p: IdempotencyStore() for p in PRINCIPALS}
        self._pending = {p: {} for p in PRINCIPALS}

    def call(self, principal: str, tool_name: str, args: dict) -> dict:
        require(type(principal) is str and principal in PRINCIPALS)
        # Discard exception context, which may contain private backend input.
        with suppress(Exception):
            require(type(tool_name) is str and tool_name in _TOOLS)
            args = validate_arguments(tool_name, args)
            require(all(type(v) is not str or v.isprintable() or v == "" for v in args.values()))
            if "prompt" in args:
                require(len(args["prompt"].encode()) <= MAX_BYTES)
            if "name" in args:
                name = args["name"]
                require("@" not in name and redact_text(name) == name)
            lane = self._backend._registries[principal]
            with lane.lock:
                stopped = self._check(principal)
                require(stopped is None or stopped is False)
                if "project_id" in args:
                    require(args["project_id"] in lane.projects)
                if "thread_id" in args:
                    thread = lane.threads.get(args["thread_id"])
                    require(thread is not None and thread["project"] == args["project_id"])
                if "job_id" in args:
                    require(args["job_id"] in lane.jobs)

                def execute():
                    return self._execute(principal, tool_name, args)

                if "idempotency_key" in args:
                    result = self._replay[principal].run(principal, tool_name, args, execute)
                    require(bool(result))
                else:
                    result = execute()
                return self._present(principal, tool_name, args, result)
        raise Denied()

    def _present(self, principal, name, args, result):
        """Apply the audit decision of this moment to every response, a replay included.

        The replay store keeps what the call did and what the job's own status was. Approval can
        come and go after that, so it is never stored.
        """
        if name in ("task_status", "cancel_task"):
            job = self._backend._registries[principal].jobs[args["job_id"]]
            step = audit_step(self._audit, principal, args["job_id"], job)
            if result["status"] == "done" and step == AWAITING_AUDIT:
                # The work is settled, but an unaudited change must not read as completed.
                result["status"] = "paused"
            if "step" in result:
                result["step"] = step
            validate_result(name, result)
        return result

    def _execute(self, principal, name, args):
        if name == "my_usage":
            result = self._allowance(principal)
            validate_result(name, result)
            return result

        reservation = None
        if name in ("ask", "start_task"):
            # One fake token costs one WO-6 basis point, including failed attempts.
            decision = self._usage.reserve(principal, uuid4().hex, 1, 1)
            require(decision.allowed and decision.reservation_id is not None)
            reservation = decision.reservation_id

        # Once admitted, even a settlement outage must not replay the effect.
        # WO-6 retains an unsettled estimate until it can be reconciled.
        try:
            try:
                result = self._run(principal, name, args, reservation)
            except Exception:
                if reservation:
                    self._usage.settle(reservation, 1, status="failed")
                raise
            if name == "ask":
                require(self._usage.settle(reservation, max(1, result["tokens"])).allowed)
            return result
        except Exception:
            if "idempotency_key" in args:
                return {}
            raise

    def _run(self, principal, name, args, reservation):
        payload = args.copy()
        payload.pop("idempotency_key", None)
        note = payload.pop("description", None)
        if reservation:
            self._records.store(
                principal,
                record_kind="prompt",
                project_id=args.get("project_id", _UNSCOPED),
                content=args["prompt"],
            )
            if name == "start_task":
                # The fake persists the first 80 characters as a thread title.
                payload["prompt"] = "Private task"

        result = self._backend.call(principal, name, payload)
        validate_result(name, result)
        if name == "ask":
            require(result["model"] == "fake-local")
        if name == "new_project" and note:
            pid = result["project_id"]
            try:
                self._records.store(
                    principal,
                    record_kind="project_note",
                    project_id=pid,
                    note_name="description",
                    content=note,
                )
            except Exception:
                # The registry lock still excludes readers of this new project.
                self._backend._registries[principal].projects.pop(pid)
                raise
        if name == "start_task":
            self._pending[principal][result["job_id"]] = reservation
        if name in ("task_status", "cancel_task"):
            self._observe(principal, args["job_id"], result["status"])
        return result

    def _observe(self, principal, job_id, status):
        """Settle a job's reservation once it has ended."""
        pending = self._pending[principal]
        if status in ("done", "cancelled", "failed") and job_id in pending:
            outcome = "completed" if status == "done" else "failed"
            require(self._usage.settle(pending[job_id], 1, status=outcome).allowed)
            del pending[job_id]

    def _allowance(self, principal):
        # WO-6 has no public read view. Use its validated rolling transaction
        # and non-committing admission check, without exposing plan totals.
        view = {}

        def read(state: Ledger):
            used, _ = state.totals(principal)
            end = min(
                (
                    e.settled_at + WEEK
                    for e in state.entries.values()
                    if e.principal == principal and e.settled_at is not None
                ),
                default=state.timestamp + WEEK,
            )
            view.update(
                cloud_tokens_used=used,
                cloud_cap=USER_CAP,
                remaining=max(0, USER_CAP - used),
                period_end=datetime.fromtimestamp(end, timezone.utc).isoformat(),
                local_gpu_minutes_used=self._backend._registries[principal].minutes,
            )
            if used >= self._usage._warning:
                view["reason"] = (
                    "Weekly allowance reached." if used >= USER_CAP else "Near weekly allowance."
                )
            return UsageDecision()

        require(self._usage._account(read).allowed)
        decision = self._usage._admit(principal, uuid4().hex, 1, 1, None, commit=False)
        require(decision.code != "accounting_unavailable")
        return dict(**view, cloud_available=decision.allowed)

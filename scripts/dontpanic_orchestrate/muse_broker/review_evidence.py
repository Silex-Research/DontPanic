"""Independent read-only audits of tested builds, never advisory worker results."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from threading import Lock

from .lane_idempotency import payload_digest
from .model_policy import AuditEvidence, AuditGate, CloudChoice
from .oauth_boundary import require
from .patch_stage import CheckResult, Tested
from .provider_adapters import Grant, ProviderAdapters, ReviewOrder, Task
from .usage_enforcement import CloudAttempt


@dataclass(frozen=True)
class _Record:
    grant: Grant
    evidence: AuditEvidence


class Reviews(AuditGate):
    """Private per-broker gate. Lost volatile records require new authorization.

    'tested' must read current worker state via the trusted scoped channel.
    No method accepts evidence, a verdict, an advisory job or caller-provided text.
    """

    def __init__(self, providers: ProviderAdapters, tested: Callable[[Task], Tested]):
        self._providers, self._tested = providers, tested
        self._controls = providers.controls
        self._records = {}
        self._lock = Lock()
        super().__init__(self._controls.policy, self._candidate_now, self._history)

    def _lookup(self, principal, job):
        with self._lock:
            return self._records.get((principal, job))

    def _history(self, principal, job):
        record = self._lookup(principal, job)
        return record.evidence if record else None

    def _candidate_now(self, principal, job):
        record = self._lookup(principal, job)
        return self._tested(record.grant.task).candidate if record else None

    def order(self, task: Task, attempt: CloudAttempt, *, fresh: CloudChoice | None = None):
        """Bind the separate grant before dispatch. H authenticates any renewed consent."""
        tested = self._tested(task)
        review = ReviewOrder(tested.candidate, tested.patch_id, tested.builder, fresh)
        return Grant(task, attempt, payload_digest({"context": tested.context}), review)

    def _payload(self, grant):
        tested = self._tested(grant.task)
        require(
            type(tested) is Tested
            and type(tested.checks) is CheckResult
            and tested.checks.tree_digest == tested.candidate.tree_digest
            and tested.checks.tests_passed is True
            and tested.checks.prescan_passed is True
        )
        require(
            grant.review
            == ReviewOrder(tested.candidate, tested.patch_id, tested.builder, grant.review.fresh)
        )
        payload = {"context": tested.context}
        require(payload_digest(payload) == grant.payload_hash)
        return payload, tested.checks

    def audit(self, grant: Grant, estimate_bps: int):
        require(type(grant.review) is ReviewOrder)
        payload, checks = self._payload(grant)
        turn = self._providers.reserve(grant, estimate_bps)
        answer = turn.execute(payload)
        task, order = grant.task, grant.review
        policy = self._providers.verified_policy(builder=order.builder, audit=True)
        evidence = AuditEvidence(
            policy.policy_version,
            policy.digest,
            order.candidate,
            order.builder,
            answer.receipt.execution,
            answer.result["verdict"],
            answer.receipt.read_only,
            checks.tests_passed,
            checks.prescan_passed,
        )
        with self._controls.fence(grant):
            self._payload(grant)
            self._providers._current(grant, policy)
            with self._lock:
                self._records[task.principal, task.job_id] = _Record(grant, evidence)

    def approved(self, principal: str, project_id: str, job_id: str) -> bool:
        try:
            self.use(principal, project_id, job_id, lambda _: None)
            return True
        except Exception:
            return False

    def use(self, principal, project_id, job_id, effect):
        """Check again at point of use. Any repository authority is independently required."""
        record = self._lookup(principal, job_id)
        require(record and record.grant.task.project_id == project_id)
        grant, evidence = record.grant, record.evidence
        policy = self._providers.verified_policy(builder=evidence.builder, audit=True)
        with self._controls.fence(grant):
            self._payload(grant)
            current = replace(self._controls.policy(), verified=policy.verified)
            self._providers._route(grant, current)
            require(current.independent_audit(grant.review.candidate, evidence))
            with self._lock:
                require(self._records.get((principal, job_id)) is record)
                return effect(evidence)

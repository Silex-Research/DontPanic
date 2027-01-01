"""Broker-only subscription turns. No endpoint, tool, settings or credential input.

H supplies authenticated jobs, queued attempts, protected storage and the two pinned
transports. Provider facts come from an independent verifier, never from model JSON,
connector flags, a catalog alias or a previous broker process.
"""

import secrets
import sqlite3
import threading
import unicodedata
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Protocol

from .contracts import COUNT, DIGEST, ID, NUMBER, _valid, choice, obj, validate_model_result
from .job_store import Plan, binding_digest
from .lane_idempotency import payload_digest
from .lane_protocol import _STEPS, decode_frame, encode_frame
from .lane_registry import LaneRegistry
from .local_scheduler import LocalScheduler
from .model_policy import (
    Candidate,
    CloudChoice,
    Execution,
    Model,
    ModelPolicy,
    ProviderProof,
    WorkRequest,
)
from .oauth_boundary import Denied, require
from .redaction import redact_text
from .usage_enforcement import CloudAttempt


@dataclass(frozen=True)
class Task:
    """Private broker projection of B's original grant, including inherited consent.

    A fallback keeps that exact plan and context. It gets its own job ID and
    must separately prove terminal failure and revocation of the original turn.
    """

    principal: str
    project_id: str
    job_id: str
    epoch: int
    plan: Plan
    work: WorkRequest = field(repr=False)
    fallback_from: str | None = None
    failure: str | None = None

    def route(self, policy: ModelPolicy, registry: LaneRegistry):
        p, plan = self.principal, self.plan
        lane = registry.binding(p)
        repo, profile = registry.project(p, self.project_id)
        require(
            repo is not None
            and _valid(self.job_id, ID)
            and _valid(self.epoch, COUNT)
            and _valid(plan.generation, DIGEST)
            and policy.enabled
            and policy.local["enabled"]
            and policy.digest == plan.policy_digest == lane.policy_digest
            and plan.binding_digest == binding_digest(registry, p, self.project_id)
            and self.work.principal == p
            and self.work.project == profile
            and self.work.tool == plan.tool == "start_task"
            and all(
                v is None or type(v) is bool for v in (plan.original_cloud, plan.requested_cloud)
            )
            and self.work.cloud.allowed is plan.effective_cloud
            and self.work.cloud.explicit is plan.explicit_cloud
            and (
                not plan.effective_cloud
                or (
                    plan.original_cloud is not False
                    and plan.requested_cloud is not False
                    and not profile.local_only
                )
            )
            and (not plan.explicit_cloud or plan.effective_cloud and plan.original_cloud is True)
        )
        first = policy.route(self.work)
        role = {"model_plan": "plan", "model_patch": "build", "model_audit": "advise"}
        require(
            first.allowed
            and (first.operation, first.feature, first.slot)
            == (plan.operation, plan.feature, plan.slot)
            and role[first.operation] == plan.role
            and plan.role in lane.roles
        )
        if self.fallback_from is None:
            require(self.failure is None)
            return first
        require(
            _valid(self.fallback_from, ID)
            and self.fallback_from != self.job_id
            and plan.explicit_cloud
            and type(self.failure) is str
        )
        decision = policy.escalate(self.work, self.failure, attempts=0)
        require(decision.allowed)
        return decision


@dataclass(frozen=True)
class ReviewOrder:
    """Issued only by the broker for the exact tested change.

    A non-null fresh choice requires a separately authenticated top-level request.
    Its idempotency key and the disclosure are checked against the grant by Controls.
    """

    candidate: Candidate
    patch_id: str
    builder: Execution
    fresh: CloudChoice | None = None


@dataclass(frozen=True)
class Grant:
    task: Task
    attempt: CloudAttempt
    payload_hash: str
    review: ReviewOrder | None = None


class Controls(Protocol):
    def policy(self) -> ModelPolicy: ...
    def current(self, subject: Task | Grant) -> bool:
        """Check exact issued grant, disclosure, expiry, exposure, stops, generation,
        epoch and current repo head. For fallback require a fenced failed local
        job, trusted reason and clean original base. For review compare the
        current tested subject and any fresh top-level consent. No client flags.
        """
        ...

    def renewal(self, grant: Grant) -> tuple[ReviewOrder, str]:
        """Look up a fresh top-level request by audit job, return exact subject and key hash."""
        ...

    def failed_local(self, principal: str, job_id: str) -> tuple[Task, str]:
        """Authenticated terminal outcome, after teardown, fencing and settlement."""
        ...

    def fence(self, subject: Task | Grant) -> AbstractContextManager:
        """Serialize a short final check/effect with revocation and repo changes."""
        ...

    def incident(self, principal: str, reason: str) -> None: ...


def _strings(value):
    if type(value) is str:
        yield value
    elif type(value) is dict:
        for child in value.values():
            yield from _strings(child)
    elif type(value) is list:
        for child in value:
            yield from _strings(child)


def clean(text: str, controls: Controls, principal: str) -> None:
    normalized = unicodedata.normalize("NFKC", text)
    if redact_text(normalized) != normalized or (
        "-----BEGIN " in normalized and "PRIVATE KEY-----" in normalized
    ):
        controls.incident(principal, "secret")
        raise Denied()


@dataclass(frozen=True)
class Contract:
    """The external verifier must authenticate every property of this connector."""

    provider: str
    connector_digest: str
    policy_digest: str
    challenge: str
    billing: str = "subscription_only"
    egress: str = "provider_only"
    capabilities: tuple = ()  # no tools, files, shell, discovery, settings or paid fallback
    isolation: str = "separate_credentials_no_worker_access"


@dataclass(frozen=True)
class Receipt:
    """Independent verification binds execution, scope, actual spend and both byte streams."""

    contract: Contract
    attempt: CloudAttempt
    request_hash: str
    response_hash: str
    execution: Execution
    family: str
    actual_bps: int
    output_tokens: int
    read_only: bool


@dataclass(frozen=True)
class Attestation:
    contract: Contract
    proof: ProviderProof
    family: str


class Verifier(Protocol):
    def confirm(self, contract: Contract) -> Attestation:
        """Verify fresh provider-origin immutable identity and pinned connector contract."""
        ...

    def receipt(self, contract: Contract, attempt: CloudAttempt) -> Receipt:
        """Authenticate provider execution out of band, including subscription billing."""
        ...


class Connector(Protocol):
    def run(self, frame: bytes, check: Callable[[], None]) -> bytes:
        """One bounded exchange. Check before send, on every tick and before return.
        The protected connector enforces shutdown and discards cancelled output.
        """
        ...


@dataclass(frozen=True)
class Endpoint:
    digest: str
    connector: Connector = field(repr=False)


@dataclass(frozen=True)
class Answer:
    grant: Grant
    receipt: Receipt
    frame: bytes = field(repr=False)

    @property
    def result(self):
        return decode_frame(self.frame)


_VERDICT = obj(finish=choice("stop"), tokens=NUMBER, verdict=choice("pass", "fail"))


class ProviderAdapters:
    """One instance per broker. Claims contain opaque identifiers only.

    Supply a dedicated protected SQLite connection. A unique origin claim fences
    retries, including a new fallback ID after restart. A lost broker keeps the
    ambiguous claim and C's reservation until independent reconciliation.
    """

    def __init__(
        self,
        registry: LaneRegistry,
        controls: Controls,
        scheduler: LocalScheduler,
        claims: sqlite3.Connection,
        verifier: Verifier,
        *,
        claude: Endpoint,
        codex: Endpoint,
    ):
        require(
            registry.scoped
            and claude.connector is not codex.connector
            and all(
                e.connector is not verifier and _valid(e.digest, DIGEST) for e in (claude, codex)
            )
        )
        self.registry, self.controls = registry, controls
        self._scheduler, self._db, self._verifier = scheduler, claims, verifier
        self._endpoints = dict(claude=claude, codex=codex)
        self._lock = threading.Lock()
        self._db.execute("""CREATE TABLE IF NOT EXISTS provider_claims(
            principal TEXT, job TEXT UNIQUE, origin TEXT, PRIMARY KEY(principal,origin))""")

    def _proof(self, policy, model):
        endpoint = self._endpoints[model.provider]
        contract = Contract(model.provider, endpoint.digest, policy.digest, secrets.token_hex(16))
        try:
            attestation = self._verifier.confirm(contract)
            require(
                type(attestation) is Attestation
                and attestation.contract == contract
                and attestation.family == model.family
            )
            proof = attestation.proof
            policy = policy.verify(proof)
            require(model.key in policy.verified and proof.model == model.model)
        except Exception:
            raise Denied() from None
        return policy, contract

    def refresh(self) -> ModelPolicy:
        """For startup and routing, independently open each proven subscription.
        Always start from closed, including when a caller retained a verified view.
        """
        policy = replace(self.controls.policy(), verified=frozenset())
        if not (policy.enabled and policy.local["enabled"] and not policy.unapproved):
            return policy
        for route in ("substantial_work", "independent_review"):
            model = policy.catalog[policy.routes[route]["model"]]
            try:
                policy, _ = self._proof(policy, model)
            except Denied:
                continue
        current = self.controls.policy()
        require(current.digest == policy.digest)
        return replace(current, verified=policy.verified)

    def verified_policy(self, *, builder: Execution | None = None, audit=False):
        """Never inherit proof bits, including from a prior process or scheduler."""
        policy = replace(self.controls.policy(), verified=frozenset())
        require(policy.enabled and policy.local["enabled"] and not policy.unapproved)
        if builder:
            model = policy.resolve(builder.model)
            require(model and exact(builder, model, builder.job_id))
            if not model.local:
                policy, _ = self._proof(policy, model)
        if audit:
            policy, _ = self._proof(
                policy, policy.catalog[policy.routes["independent_review"]["model"]]
            )
        return policy

    def _route(self, grant: Grant, policy):
        task, attempt, order = grant.task, grant.attempt, grant.review
        require(
            type(attempt) is CloudAttempt
            and attempt.principal == task.principal
            and _valid(attempt.job_id, ID)
            and _valid(attempt.attempt_id, ID)
            and _valid(attempt.turn, NUMBER)
            and _valid(grant.payload_hash, DIGEST)
        )
        builder = task.route(policy, self.registry)
        if task.fallback_from:
            original, reason = self.controls.failed_local(task.principal, task.fallback_from)
            require(
                original
                == replace(task, job_id=task.fallback_from, fallback_from=None, failure=None)
                and reason == task.failure
            )
        if order is None:
            require(
                task.plan.effective_cloud
                and builder.slot is None
                and attempt.job_id == task.job_id
                and grant.payload_hash == task.plan.payload_digest
                and attempt.purpose == ("fallback" if task.fallback_from else task.plan.role)
            )
            role, decision = task.plan.role, builder
        else:
            candidate = order.candidate
            require(
                type(order) is ReviewOrder
                and _valid(order.patch_id, ID)
                and attempt.job_id not in (task.job_id, task.fallback_from)
                and attempt.purpose == "audit"
                and builder.needs_audit
                and exact(order.builder, builder.model, task.job_id)
                and (
                    candidate.principal,
                    candidate.project_id,
                    candidate.job_id,
                    candidate.route,
                    candidate.base_digest,
                    candidate.head_sha,
                )
                == (
                    task.principal,
                    task.project_id,
                    task.job_id,
                    builder.feature,
                    task.plan.base_digest,
                    self.registry.binding(task.principal).pinned_commit,
                )
                and _valid(candidate.tree_digest, DIGEST)
                and _valid(candidate.candidate_digest, DIGEST)
                and "audit" in self.registry.binding(task.principal).roles
            )
            if order.fresh is not None:
                approved, request_key = self.controls.renewal(grant)
                require(
                    approved == order
                    and _valid(request_key, DIGEST)
                    and request_key != task.plan.request_key
                )
            if not task.plan.effective_cloud:
                require(
                    type(order.fresh) is CloudChoice
                    and order.fresh.allowed is True
                    and order.fresh.explicit is True
                )
            role = "audit"
            decision = policy.route_audit(
                task.work, order.builder.model, builder.feature, fresh=order.fresh
            )
        require(
            decision.allowed
            and decision.model.provider == attempt.provider
            and role in decision.model.roles
            and self.controls.current(grant) is True
        )
        return decision

    def _prepare(self, grant):
        order = grant.review
        require(self.controls.current(grant) is True)
        require(
            grant.task.plan.effective_cloud or (order and order.fresh == CloudChoice(True, True))
        )
        policy = self.verified_policy(builder=order.builder if order else None)
        route = "independent_review" if order else "substantial_work"
        model = policy.catalog[policy.routes[route]["model"]]
        policy, contract = self._proof(policy, model)
        decision = self._route(grant, policy)
        return policy, contract, decision

    def reserve(self, grant: Grant, estimate_bps: int):
        """Use at B redemption or at redemption of the separate linked broker grant.
        C has already queued the exact attempt. No content goes to a provider here.
        """
        policy, contract, decision = self._prepare(grant)
        attempt = grant.attempt
        origin = grant.task.fallback_from if attempt.purpose == "fallback" else attempt.job_id
        reservation = None
        try:
            with self._lock, self._db:
                self._db.execute("BEGIN IMMEDIATE")
                self._db.execute(
                    "INSERT INTO provider_claims VALUES(?,?,?)",
                    (attempt.principal, attempt.job_id, origin),
                )
                result = self._scheduler.reserve(
                    attempt.principal,
                    attempt.job_id,
                    attempt.turn,
                    estimate_bps,
                    stop_bps=policy.limits["usage"]["cloud_stop_bps"],
                    attempt=attempt,
                    adapter_subscription_compatible=True,
                )
                require(result.allowed and _valid(result.reservation_id, ID))
                reservation = result.reservation_id
        except Exception:
            if reservation:
                self._scheduler.settle(reservation, 0, status="failed")
            raise Denied() from None
        return ReservedTurn(self, grant, reservation, policy, contract, decision)

    def _current(self, grant, policy):
        current = replace(self.controls.policy(), verified=policy.verified)
        require(current.digest == policy.digest)
        self._route(grant, current)


def exact(run: Execution, model: Model, job_id: str):
    return type(run) is Execution and run == Execution(
        job_id, model.provider, model.model, model.revision
    )


class ReservedTurn:
    """Volatile one-use handle held by the broker, never sent to a worker."""

    def __init__(self, adapters, grant, reservation, policy, contract, decision):
        self._owner, self._grant, self._id = adapters, grant, reservation
        self._policy, self._contract, self._decision = policy, contract, decision
        self._once = threading.Lock()

    def cancel(self):
        require(self._once.acquire(False))
        require(self._owner._scheduler.settle(self._id, 0, status="failed").allowed)

    def execute(self, payload: dict) -> Answer:
        require(self._once.acquire(False))
        try:
            return self._execute(payload)
        except Exception:
            del payload  # Drop private transport exception context.
        raise Denied()

    def _execute(self, payload):
        owner, grant, attempt = self._owner, self._grant, self._grant.attempt
        scheduler, controls = owner._scheduler, owner.controls
        actual, success = 0, False

        def check():
            owner._current(grant, self._policy)
            require(scheduler.check_cloud(self._id, attempt).allowed)

        try:
            policy, contract, decision = owner._prepare(grant)
            require(
                decision == self._decision
                and contract.policy_digest == self._contract.policy_digest
            )
            model, op = decision.model, decision.operation
            payload = decode_frame(encode_frame(payload))
            require(_valid(payload, _STEPS[op]) and payload_digest(payload) == grant.payload_hash)
            clean(payload["context"], controls, attempt.principal)
            # No capabilities, job IDs, internal routing details or failed output on the wire.
            frame = encode_frame(
                dict(
                    nonce=contract.challenge,
                    model=model.model,
                    revision=model.revision,
                    role="audit" if grant.review else grant.task.plan.role,
                    payload=payload,
                )
            )
            cap = policy.limits["frame_bytes"]
            require(len(frame) - 4 <= cap)
            check()
            actual = None
            raw = owner._endpoints[attempt.provider].connector.run(frame, check)
            receipt = owner._verifier.receipt(contract, attempt)
            require(
                type(raw) is bytes
                and len(raw) - 4 <= cap
                and type(receipt) is Receipt
                and receipt.contract == contract
                and receipt.attempt == attempt
                and receipt.request_hash == sha256(frame).hexdigest()
                and receipt.response_hash == sha256(raw).hexdigest()
                and exact(receipt.execution, model, attempt.job_id)
                and receipt.family == model.family
                and receipt.read_only is True
                and _valid(receipt.actual_bps, COUNT)
            )
            actual = receipt.actual_bps
            check()
            result = decode_frame(raw)
            if grant.review:
                require(_valid(result, _VERDICT))
            else:
                validate_model_result(op, result, payload)
            require(
                _valid(receipt.output_tokens, NUMBER) and result["tokens"] == receipt.output_tokens
            )
            for item in _strings(result):
                clean(item, controls, attempt.principal)
            check()
            success = True
        finally:
            if actual is None:
                # Unknown spend or exit. Never refund or redispatch an ambiguous attempt.
                controls.incident(attempt.principal, "unverified_execution")
            else:
                status = "completed" if success else "failed"
                require(scheduler.settle(self._id, actual, status=status).allowed)
        with controls.fence(grant):
            owner._current(grant, policy)
            return Answer(grant, receipt, raw)

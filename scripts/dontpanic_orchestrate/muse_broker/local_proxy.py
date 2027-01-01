"""One protected binding, one scheduler lease, one offline inference.

The worker supplies only the existing worker-to-bot frame. Authority, route, measured
rendered token count and runtime come from trusted services, never from that frame.
The guest sees neither the capability nor any job, project or principal identifiers.
"""

import math
import secrets
import time
from dataclasses import dataclass, field
from threading import Lock
from typing import Protocol

from .contracts import MODEL_RESULTS, PRINCIPALS, validate_model_result
from .lane_idempotency import payload_digest
from .lane_protocol import decode_frame, encode_frame, validate_request, validate_response
from .model_policy import Execution, ModelPolicy

# Local-only subset of the route table. In particular there is no approving audit.
_ROUTES = {
    "model_infer": ("answer", "docs", ("fast",)),
    "model_plan": ("plan", "docs", ("fast", "code")),
    "model_patch": ("small_edit", "code", ("code",)),
    "model_audit": ("advisory_review", "review", ("code",)),
}


class Unavailable(Exception):
    """No provider details, inputs, capabilities or exception chains cross this boundary."""


def require(ok: bool) -> None:
    if ok is not True:
        raise Unavailable()


@dataclass(frozen=True, repr=False)
class Lease:
    """Trusted, single-use authorization from the scheduler, after peer and grant checks."""

    principal: str
    policy_digest: str
    project_id: str
    job_id: str
    request_id: str
    turn: int
    operation: str
    digest: str
    slot: str
    rendered_tokens: int
    deadline: float  # monotonic minimum of reservation, grant, window and job


@dataclass(frozen=True)
class Answer:
    frame: bytes = field(repr=False)
    execution: Execution = field(repr=False)


class Runtime(Protocol):
    def run(self, policy: ModelPolicy, lease: Lease, frame: bytes) -> bytes:
        """Return only after verified destruction and settlement, or raise."""
        ...

    def current(self, lease: Lease) -> bool:
        """Check the live binding, epoch, generation, exposure and authority at delivery."""
        ...


def runtime_spec(policy: ModelPolicy, slot: str) -> dict:
    require(policy.enabled and policy.local["enabled"] and not policy.unapproved)
    return image_spec(policy, slot)


def image_spec(policy: ModelPolicy, slot: str) -> dict:
    """Offline preparation can precede approval of the image's own digest."""
    transport = policy.transport
    require(slot in ("fast", "code") and transport["vsock_port"] == 5200)
    require(transport["guest_authority"] == "127.0.0.1:11434")
    model = policy.catalog[policy.local["slots"][slot]]
    require(model.revision is not None and None not in model.local.values())
    return dict(
        slot=slot,
        model=model.model,
        revision=model.revision,
        local=dict(model.local),
        profile=dict(policy.limits["profiles"][slot]),
        frame_bytes=policy.limits["frame_bytes"],
        connect_seconds=policy.limits["deadlines"]["connect_seconds"],
    )


class LocalProxy:
    """Construct inside the pinned per-binding proxy after authenticated IPC admission."""

    def __init__(self, principal: str, policy: ModelPolicy, lease: Lease, runtime: Runtime):
        self._lock = Lock()
        self._principal = principal
        self._policy = policy
        self._lease = lease
        self._runtime = runtime

    def execute(self, worker_frame: bytes) -> Answer:
        # Even a malformed turn consumes this instance. Durable replay exclusion
        # belongs to the scheduler's atomic claim, including across proxy restarts.
        if not self._lock.acquire(blocking=False):
            raise Unavailable()
        try:
            return self._execute(worker_frame)
        except Exception:
            # Raw transport exceptions may retain private data.
            del worker_frame
        raise Unavailable()

    def _execute(self, raw: bytes) -> Answer:
        policy, lease = self._policy, self._lease
        spec = runtime_spec(policy, lease.slot)
        require(self._principal in PRINCIPALS and self._principal == lease.principal)
        require(lease.policy_digest == policy.digest and len(raw) <= spec["frame_bytes"] + 4)
        request = decode_frame(raw)
        validate_request(request, "worker_to_bot")
        op, payload = request["operation"], request["payload"]
        require(op in MODEL_RESULTS and op == lease.operation)
        for key in ("request_id", "job_id", "project_id", "turn"):
            require(request[key] == getattr(lease, key))
        require(type(lease.turn) is int and payload_digest(payload) == lease.digest)
        feature, capability, slots = _ROUTES[op]
        require(feature in policy.bindings[lease.principal]["features"])
        require(lease.slot in slots and capability in policy.local["capabilities"])
        require(len(payload.get("prompt", "").encode()) <= 32768)
        profile = spec["profile"]
        room = profile["context_tokens"] - profile["output_tokens"] - profile["margin_tokens"]
        require(type(lease.rendered_tokens) is int and 0 < lease.rendered_tokens <= room)
        require(math.isfinite(lease.deadline) and time.monotonic() < lease.deadline)
        nonce = secrets.token_hex(16)
        frame = encode_frame(
            dict(nonce=nonce, operation=op, payload=payload, tokens=lease.rendered_tokens)
        )
        require(len(frame) <= spec["frame_bytes"] + 4)
        response = self._runtime.run(policy, lease, frame)
        require(len(response) <= spec["frame_bytes"] + 4)
        data = decode_frame(response)
        require(data.keys() == {"nonce", "result"} and data["nonce"] == nonce)
        result = data["result"]
        validate_model_result(op, result, payload)
        require(0 < result["tokens"] <= profile["output_tokens"])
        if op == "model_patch":
            edits, limit = result["replacements"], policy.limits["edit"]
            require(len(edits) <= limit["files"])
            require(sum(len(item["text"].encode()) for item in edits) <= limit["replacement_bytes"])
        envelope = dict(
            v=1,
            request_id=lease.request_id,
            job_id=lease.job_id,
            status="ok",
            result=result,
            error_code=None,
        )
        validate_response(envelope)
        answer = encode_frame(envelope)
        require(len(answer) <= spec["frame_bytes"] + 4)
        require(self._runtime.current(lease))
        require(time.monotonic() < lease.deadline)
        model = policy.catalog[policy.local["slots"][lease.slot]]
        return Answer(answer, Execution(lease.job_id, model.provider, model.model, model.revision))

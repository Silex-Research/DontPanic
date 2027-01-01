"""Offline single-frame contracts and independent admission at each lane boundary."""

import json
import math
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

from .contracts import (
    BOOL,
    ID,
    KEY,
    MODEL_RESULTS,
    NUMBER,
    PRINCIPALS,
    SHA,
    Rejected,
    _invalid_number,
    _parse_int,
    _unique,
    _valid,
    choice,
    obj,
    string,
    validate_model_result,
)
from .lane_idempotency import LaneIdempotency, payload_digest
from .lane_registry import LaneBinding, LaneRegistry, Repo
from .oauth_boundary import Denied, require

if TYPE_CHECKING:
    from .authz_service import AuthorizationService
    from .job_store import Plan

MAX_FRAME_BYTES = 128 * 1024
Direction = Literal["broker_to_worker", "worker_to_bot"]
_VERSION = {"type": "integer", "minimum": 1, "maximum": 1}
_COMMON = dict(v=_VERSION, request_id=ID, project_id=ID, job_id=ID, capability=string(16384))
_DIGEST = string(64, 64, pattern="[0-9a-f]{64}")
_CONTEXT = string(64000)
_BRANCH = string(128, pattern=r"[A-Za-z0-9_-]+")
_BROKER = {
    "start_task": obj(
        kind=choice("build", "plan", "audit"), prompt=string(20000), allow_cloud=BOOL
    ),
    "cancel_task": obj(),
    "get_task_status": obj(),
    "stage_manifest": obj(manifest_id=ID),
    "apply_patch": obj(patch_id=ID, base_digest=_DIGEST),
}
_BOT = {
    "model_infer": obj(prompt=string(20000)),
    "model_plan": obj(context=_CONTEXT),
    "model_patch": obj(base_digest=_DIGEST, context=_CONTEXT),
    "model_audit": obj(context=_CONTEXT),
    "repo_read": obj(commit_sha=SHA),
    "repo_branch_update": obj(branch=_BRANCH, commit_sha=SHA, patch_id=ID),
    "repo_create_pr": obj(branch=_BRANCH, title=string(256), body=string(8000, 0)),
}


_V2 = {"type": "integer", "minimum": 2, "maximum": 2}
_BOUND = dict(v=_V2, principal=choice(*PRINCIPALS), turn=NUMBER)
_START = {"plan": "model_plan", "build": "model_patch", "audit": "model_audit"}
_COMMANDS = {
    "start_infer": obj(prompt=string(8000)),
    "start_task": obj(
        ("base_digest",),
        kind=choice(*_START),
        prompt=string(20000),
        allow_cloud=BOOL,
        base_digest=_DIGEST,
    ),
    "stage_manifest": _BROKER["stage_manifest"],
    "apply_patch": _BROKER["apply_patch"],
}
_STEPS = {op: _BOT[op] for op in (*MODEL_RESULTS, "repo_read")}
_RECEIPTS = {
    "repo_read": obj(manifest_id=ID),
    "stage_manifest": obj(manifest_id=ID),
    "apply_patch": obj(patch_id=ID, base_digest=_DIGEST),
}


def _json_value(value: object, depth: int = 0) -> None:
    if depth > 64:
        raise Rejected("invalid_request")
    if type(value) is dict:
        for k, v in value.items():
            if type(k) is not str:
                raise Rejected("invalid_request")
            k.encode()
            _json_value(v, depth + 1)
    elif type(value) is list:
        for item in value:
            _json_value(item, depth + 1)
    elif type(value) is str:
        value.encode()
    elif type(value) is int:
        if abs(value) >= 10**20:
            raise Rejected("invalid_request")
    elif (
        value is not None
        and type(value) is not bool
        and not (type(value) is float and math.isfinite(value))
    ):
        raise Rejected("invalid_request")


def encode_frame(message: dict) -> bytes:
    try:
        if type(message) is not dict:
            raise Rejected("invalid_request")
        _json_value(message)
        raw = json.dumps(
            message, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode()
    except (ValueError, RecursionError):
        raise Rejected("invalid_request") from None
    if len(raw) > MAX_FRAME_BYTES:
        raise Rejected("payload_too_large")
    return len(raw).to_bytes(4, "big") + raw


def decode_frame(frame: bytes) -> dict:
    if type(frame) is not bytes or len(frame) < 4:
        raise Rejected("invalid_request")
    size = int.from_bytes(frame[:4], "big")
    if size > MAX_FRAME_BYTES:
        raise Rejected("payload_too_large")
    if not size or size != len(frame) - 4:
        raise Rejected("invalid_request")
    try:
        data = json.loads(
            frame[4:].decode(),
            object_pairs_hook=_unique,
            parse_int=_parse_int,
            parse_constant=_invalid_number,
        )
        if type(data) is not dict:
            raise Rejected("invalid_request")
        _json_value(data)
        return data
    except (ValueError, RecursionError):
        raise Rejected("invalid_request") from None


def validate_request(data: dict, direction: Direction) -> None:
    require(direction in ("broker_to_worker", "worker_to_bot"))
    broker = direction == "broker_to_worker"
    schemas = _BROKER if broker else _BOT
    op = data.get("operation") if type(data) is dict else None
    if type(data) is dict and data.get("v") == 2:
        schemas = _COMMANDS if broker else _STEPS
        if type(op) is not str or op not in schemas:
            raise Rejected("unknown_tool")
        fields = (
            dict(arguments=schemas[op], idempotency_key=KEY)
            if broker
            else dict(payload=schemas[op])
        )
        if not _valid(data, obj(**(_COMMON | _BOUND), operation=choice(op), **fields)):
            raise Rejected("invalid_arguments")
        if op == "start_task":
            args = data["arguments"]
            if (args["kind"] == "build") != ("base_digest" in args):
                raise Rejected("invalid_arguments")
        return
    if type(op) is not str or op not in schemas:
        raise Rejected("unknown_tool")
    fields = (
        dict(idempotency_key=KEY, arguments=schemas[op])
        if broker
        else dict(turn=NUMBER, payload=schemas[op])
    )
    if not _valid(data, obj(**_COMMON, operation=choice(op), **fields)):
        raise Rejected("invalid_arguments")


def validate_response(data: dict, request: dict | None = None) -> None:
    """V2 can only be decoded against the exact outbound request."""
    if request is not None and request["v"] == 2:
        op = request["operation"]
        fields = obj(
            **_BOUND,
            request_id=ID,
            job_id=ID,
            project_id=ID,
            operation=choice(op),
            status=choice("ok", "error"),
        )
        if (
            type(data) is not dict
            or data.keys() != fields["properties"].keys() | {"result", "error_code"}
            or not _valid({k: data[k] for k in fields["properties"]}, fields)
            or any(data[k] != request[k] for k in fields["properties"] if k != "status")
        ):
            raise Rejected("invalid_result")
        encode_frame(data)
        result = data["result"]
        if data["status"] == "error":
            if result is not None or data["error_code"] not in (
                "denied",
                "unavailable",
                "invalid_result",
                "cancelled",
                "timeout",
            ):
                raise Rejected("invalid_result")
            return
        if data["error_code"] is not None:
            raise Rejected("invalid_result")
        payload = request.get("arguments", request.get("payload"))
        if op in _RECEIPTS:
            if not _valid(result, _RECEIPTS[op]) or (op != "repo_read" and result != payload):
                raise Rejected("invalid_result")
        else:
            if op == "start_task":
                op = _START[payload["kind"]]
            elif op == "start_infer":
                op = "model_infer"
            validate_model_result(op, result, payload)
        return
    fields = obj(v=_VERSION, request_id=ID, job_id=ID, status=choice("ok", "error"))
    if (
        type(data) is not dict
        or data.keys() != fields["properties"].keys() | {"result", "error_code"}
        or not _valid({k: data[k] for k in fields["properties"]}, fields)
    ):
        raise Rejected("invalid_result")
    if data["status"] == "ok":
        if type(data["result"]) is not dict or data["error_code"] is not None:
            raise Rejected("invalid_result")
    elif data["result"] is not None or not _valid(data["error_code"], string(128)):
        raise Rejected("invalid_result")
    encode_frame(data)


def verify_peer_uid(observed: int, pinned: int) -> None:
    """Check the peer on either endpoint. Even matching UIDs require separate authorization."""
    require(type(observed) is type(pinned) is int and observed == pinned and pinned > 0)


@dataclass(frozen=True)
class Admission:
    direction: Direction
    lane: LaneBinding
    repo: Repo | None
    request: dict = field(repr=False)
    digest: str
    plan: "Plan | None" = None


Check = Callable[[Admission], bool]


def _check(hook: Check, admission: Admission) -> None:
    try:
        require(callable(hook) and hook(deepcopy(admission)) is True)
    except Exception:
        raise Denied() from None


class ProtocolDispatcher:
    """Pins and direction come from trusted endpoint configuration.

    Role checks must bind the operation to the pinned lane roles. Cloud and
    usage checks inspect the authorized job even for payloads without flags.
    Authorization checks run even on cache hits. Bot redemption consumes a
    single-use step only on a cache miss, immediately before execution.
    """

    def __init__(
        self,
        direction: Direction,
        registry: LaneRegistry,
        replay: LaneIdempotency | None,
        *,
        broker_uid: int,
        bot_uid: int,
        role: Check,
        cloud: Check,
        usage: Check,
        authorize: Check,
        redeem: Check | None = None,
        service: "AuthorizationService | None" = None,
        reserve: Callable | None = None,
    ):
        require(direction in ("broker_to_worker", "worker_to_bot"))
        require(isinstance(registry, LaneRegistry))
        if registry.scoped:
            require(service is not None and service.registry is registry and replay is None)
            uids = [broker_uid, bot_uid, *(registry.binding(p).uid for p in PRINCIPALS)]
            require(len(set(uids)) == len(uids))
        else:
            require(service is None and isinstance(replay, LaneIdempotency))
        self._service = service
        self._reserve = reserve
        verify_peer_uid(broker_uid, broker_uid)
        verify_peer_uid(bot_uid, bot_uid)
        self._direction = direction
        self._registry = registry
        self._replay = replay
        self._broker_uid = broker_uid
        self._bot_uid = bot_uid
        self._checks = (authorize, role, cloud, usage)
        self._redeem = redeem

    def dispatch(
        self,
        frame: bytes,
        *,
        principal: str,
        caller_uid: int,
        server_uid: int,
        execute: Callable[[Admission], dict],
    ) -> dict:
        require(callable(execute))
        request = decode_frame(frame)
        validate_request(request, self._direction)
        broker = self._direction == "broker_to_worker"
        lane = self._registry.binding(principal)
        verify_peer_uid(caller_uid, self._broker_uid if broker else lane.uid)
        verify_peer_uid(server_uid, lane.uid if broker else self._bot_uid)
        require((request["v"] == 2) == self._registry.scoped)
        if self._registry.scoped:
            require(request["principal"] == principal)
            repo, _ = self._registry.project(principal, request["project_id"])
            if repo is None:
                require(request["operation"] == ("start_infer" if broker else "model_infer"))
        else:
            repo = self._registry.resolve(principal, request["project_id"])
        payload = request["arguments" if broker else "payload"]
        admission = Admission(self._direction, lane, repo, request, payload_digest(payload))

        def guard() -> None:
            for check in self._checks:
                _check(check, admission)

        if self._service is not None:
            service = self._service
            admission = replace(admission, plan=service.route_frame(admission, len(frame) - 4))
            guard()
            cached = service.check_frame(admission)
            if cached is not None:
                validate_response(cached, request)
                return cached
            if not broker:
                service.check(
                    request["capability"],
                    request["operation"],
                    admission.digest,
                    sub=principal,
                    job_id=request["job_id"],
                    project_id=request["project_id"],
                    turn=request["turn"],
                    aud="kids-bot-" + principal,
                )
            # The transaction is finished before calling out, including on
            # the broker hop which can itself wait for a nested model turn.
            service.redeem(
                request["capability"], admission.digest, frame=admission, reserve=self._reserve
            )
            response = deepcopy(execute(deepcopy(admission)))
            validate_response(response, request)
            guard()
            service.commit_frame(admission, response)
            return response

        if not broker:
            require(callable(self._redeem))

        def invoke() -> dict:
            if not broker:
                _check(self._redeem, admission)
            response = execute(deepcopy(admission))
            validate_response(response)
            require(
                response["job_id"] == request["job_id"]
                and response["request_id"] == request["request_id"]
            )
            return response

        # Renewed credentials and transport correlation IDs do not change the work.
        key = request["idempotency_key"] if broker else request["request_id"]
        work = {k: v for k, v in request.items() if k not in ("capability", "request_id")}
        response = self._replay.run(principal, request["operation"], key, work, invoke, guard=guard)
        response["request_id"] = request["request_id"]
        validate_response(response)
        require(response["job_id"] == request["job_id"])
        return response

"""Offline WO-2 entry point.

dispatch(raw, principal=...) takes JSON with exactly tool, request_id and arguments.
Retries echo the current request_id and reuse the original result and job_id.
Invalid backend results also replay as fixed errors to avoid repeating effects.
Only validated correlation fields are returned. Missing fields are null on errors.
"""

import json
from copy import deepcopy

from .contracts import (
    MAX_BYTES,
    MESSAGES,
    PRINCIPALS,
    Rejected,
    parse,
    validate_arguments,
    validate_envelope,
    validate_result,
)
from .fake_backend import FakeBackend
from .idempotency import IdempotencyStore


class Dispatcher:
    def __init__(self, backend: FakeBackend | None = None, store: IdempotencyStore | None = None):
        self.backend = backend if backend is not None else FakeBackend()
        self.store = store if store is not None else IdempotencyStore()

    def dispatch(self, raw: bytes | str, *, principal: str) -> dict:
        response = dict(
            v=1,
            ok=False,
            status="error",
            request_id=None,
            tool=None,
            job_id=None,
            result=None,
            error=None,
        )
        try:
            if type(principal) is not str or principal not in PRINCIPALS:
                raise Rejected("invalid_principal")
            data = parse(raw)
            response["request_id"] = data["request_id"]
            name = validate_envelope(data)
            response["tool"] = name
            args = validate_arguments(name, data["arguments"])
            response["job_id"] = args.get("job_id")

            def execute():
                result = self.backend.call(principal, name, args.copy())
                # The backend has returned and may already have applied the mutation.
                try:
                    validate_result(name, result)
                    outcome = dict(
                        ok=True,
                        status="ok",
                        result=result,
                        job_id=result.get("job_id", response["job_id"]),
                    )
                    encoded = json.dumps(
                        response | outcome, ensure_ascii=False, separators=(",", ":")
                    )
                    if len(encoded.encode()) > MAX_BYTES:
                        raise Rejected("invalid_result")
                    return deepcopy(outcome)
                except Rejected as exc:
                    return {"error": {"code": exc.code, "message": MESSAGES[exc.code]}}

            if "idempotency_key" in args:
                return response | self.store.run(principal, name, args, execute)
            return response | execute()
        except Rejected as exc:
            code = exc.code
        except Exception:
            code = "internal_error"
        response["error"] = {"code": code, "message": MESSAGES[code]}
        return response

"""WO-2 tool registry and strict validation of its JSON Schema subset.

Request, project, thread, job and trace IDs encode 128 bits as 32 lowercase
hex digits. Only the fake uses deterministic IDs. Text is inert Unicode.
"""

import json
import re
from contextlib import suppress
from copy import deepcopy
from types import MappingProxyType

MAX_BYTES = 128 * 1024
PRINCIPALS = ("user-a", "user-b")
MESSAGES = MappingProxyType(
    {
        "invalid_principal": "Access denied.",
        "invalid_request": "Invalid request.",
        "payload_too_large": "Payload too large.",
        "duplicate_key": "Duplicate JSON key.",
        "unknown_tool": "Unknown tool.",
        "unknown_field": "Unknown field.",
        "invalid_arguments": "Invalid arguments.",
        "idempotency_capacity": "Idempotency capacity reached.",
        "idempotency_conflict": "Key already used for different arguments.",
        "not_found": "Resource not found.",
        "ambiguous_thread": "Multiple matches. Use a thread number.",
        "not_ready": "Result unavailable.",
        "invalid_result": "Invalid backend result.",
        "internal_error": "Operation failed.",
    }
)


class Rejected(Exception):
    def __init__(self, code):
        self.code = code if code in MESSAGES else "internal_error"
        super().__init__(MESSAGES[self.code])


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Rejected("duplicate_key")
    return obj


def _invalid_number(_):
    raise Rejected("invalid_request")


def _parse_int(literal):
    if len(literal.removeprefix("-")) > 20:
        raise Rejected("invalid_request")
    return int(literal)


def parse(raw: bytes | str) -> dict:
    """Decode a single bounded UTF-8 envelope. No contract field accepts floats."""
    if type(raw) not in (bytes, str):
        raise Rejected("invalid_request")
    try:
        if len(raw) > MAX_BYTES or (isinstance(raw, str) and len(raw.encode()) > MAX_BYTES):
            raise Rejected("payload_too_large")
        data = json.loads(
            raw.decode() if isinstance(raw, bytes) else raw,
            object_pairs_hook=_unique,
            parse_int=_parse_int,
            parse_constant=_invalid_number,
        )
    except (ValueError, RecursionError):
        raise Rejected("invalid_request") from None
    if type(data) is not dict or not _valid(data.get("request_id"), ID):
        raise Rejected("invalid_request")
    return data


def obj(optional=(), **properties):
    return {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
        "required": [k for k in properties if k not in optional],
    }


def string(limit, minimum=1, **constraints):
    return {"type": "string", "minLength": minimum, "maxLength": limit, **constraints}


def choice(*values):
    return {"type": "string", "enum": list(values)}


def array(items, minimum=None, maximum=None):
    limits = {"minItems": minimum, "maxItems": maximum}
    return {"type": "array", "items": items} | {k: v for k, v in limits.items() if v is not None}


ID = string(32, 32, pattern="^[0-9a-f]{32}$")
KEY = string(64, 8, pattern=r"^[A-Za-z0-9_-]+$(?![\s\S])")
CURSOR = string(128, pattern=r"^[A-Za-z0-9_-]+$(?![\s\S])")
SHA = string(40, 40, pattern="^[0-9a-f]{40}$")
DIGEST = string(64, 64, pattern="^[0-9a-f]{64}$")
BOOL = {"type": "boolean"}
COUNT = {"type": "integer", "minimum": 0, "maximum": 2**53 - 1}
NUMBER = {"type": "integer", "minimum": 1, "maximum": 2**31 - 1}
TEXT = string(128)
LINK = string(2048)
NAME = string(60)
PROJECT_KIND = choice("web_game", "roblox", "app", "other")
THREAD_STATUS = choice("active", "waiting_on_you", "done", "archived")
JOB_STATUS = choice("queued", "running", "done", "failed", "cancelled", "paused")
THREAD = dict(
    thread_id=ID,
    name=string(80),
    owner_role=TEXT,
    owner_model=TEXT,
    status=THREAD_STATUS,
    pr_url=LINK,
)
PROJECT = obj(
    ("last_shipped",),
    project_id=ID,
    name=NAME,
    kind=PROJECT_KIND,
    repo_url=LINK,
    open_prs=COUNT,
    last_shipped=TEXT,
)


def tool(description, inputs, outputs, *, read=False, action=False):
    return {
        "description": description,
        "inputSchema": inputs,
        "outputSchema": outputs,
        "annotations": {"readOnlyHint": read, "destructiveHint": action},
    }


# A preview belongs to a PR. Require exactly the selector for the chosen target.
SHARE_TARGETS = {"project": None, "thread": "thread_id", "pr": "pr_number", "preview": "pr_number"}
SHARE_INPUT = obj(
    ("thread_id", "pr_number", "revoke"),
    project_id=ID,
    what=choice(*SHARE_TARGETS),
    thread_id=ID,
    pr_number=NUMBER,
    revoke={**BOOL, "default": False},
    idempotency_key=KEY,
)


_TOOLS = {
    "ask": tool(
        "Answer a short question locally.",
        obj(("project_id",), prompt=string(8000), project_id=ID, idempotency_key=KEY),
        obj(answer=string(MAX_BYTES), model=TEXT, tokens=COUNT, trace_id=ID),
        read=True,
    ),
    "new_project": tool(
        "Create a private project.",
        obj(
            ("description",),
            name=NAME,
            kind=PROJECT_KIND,
            description=string(2000, 0),
            idempotency_key=KEY,
        ),
        obj(
            ("preview_base_url",),
            project_id=ID,
            repo_url=LINK,
            kind=PROJECT_KIND,
            preview_base_url=LINK,
        ),
    ),
    "list_projects": tool("List your projects.", obj(), obj(projects=array(PROJECT)), read=True),
    "start_task": tool(
        "Queue a task in a new or existing thread.",
        obj(
            ("thread_id", "allow_cloud"),
            project_id=ID,
            thread_id=ID,
            prompt=string(20000),
            kind=choice("design", "build", "research", "review"),
            allow_cloud={**BOOL, "default": True},
            idempotency_key=KEY,
        ),
        obj(job_id=ID, status=choice("queued"), estimate_tokens=COUNT, trace_id=ID),
    ),
    "list_threads": tool(
        "List your threads by project or status.",
        obj(("project_id", "status"), project_id=ID, status=THREAD_STATUS),
        obj(threads=array(obj(("pr_url",), **THREAD, number=NUMBER, project=ID, updated=TEXT))),
        read=True,
    ),
    "open_thread": tool(
        "Select a thread by number or name.",
        obj(("project_id",), project_id=ID, ref=string(80)),
        obj(
            ("pr_url", "preview_url"),
            **THREAD,
            brief=string(3000, 0),
            pending_decisions=array(string(3000)),
            preview_url=LINK,
            tokens_used=COUNT,
            dashboard_url=LINK,
        ),
        read=True,
    ),
    "export_thread": tool(
        "Export a thread to its own branch.",
        obj(
            ("include_transcript",),
            thread_id=ID,
            include_transcript={**BOOL, "default": True},
            idempotency_key=KEY,
        ),
        obj(branch=TEXT, files=array(string(512)), commit_sha=SHA, how_to_continue=string(4000)),
    ),
    "task_status": tool(
        "Check task progress.",
        obj(job_id=ID),
        obj(status=JOB_STATUS, step=TEXT, tokens_so_far=COUNT),
        read=True,
    ),
    "task_result": tool(
        "Read a page of a completed task.",
        obj(("cursor",), job_id=ID, cursor=CURSOR),
        obj(
            ("pr_url", "preview_url", "next_cursor"),
            summary=string(4000, 0),
            tests=obj(passed=COUNT, failed=COUNT, details_excerpt=string(4000, 0)),
            pr_url=LINK,
            preview_url=LINK,
            builder_model=TEXT,
            auditor_model=TEXT,
            audit_verdict=TEXT,
            next_cursor=CURSOR,
        ),
        read=True,
    ),
    "cancel_task": tool(
        "Stop your task.", obj(job_id=ID, idempotency_key=KEY), obj(status=JOB_STATUS)
    ),
    "ship": tool(
        "Merge an approved change into your project.",
        obj(project_id=ID, pr_number=NUMBER, idempotency_key=KEY),
        obj(("merge_sha", "reason"), merged=BOOL, merge_sha=SHA, reason=string(1000)),
        action=True,
    ),
    "share": tool(
        "Grant or revoke access. Supply thread_id for thread, pr_number for pr or preview, "
        "and neither for project.",
        SHARE_INPUT,
        obj(shared=BOOL, visible_to=array(TEXT)),
    ),
    "my_usage": tool(
        "Show your allowance.",
        obj(),
        obj(
            ("reason",),
            period_end=TEXT,
            local_gpu_minutes_used=COUNT,
            cloud_tokens_used=COUNT,
            cloud_cap=COUNT,
            remaining=COUNT,
            cloud_available=BOOL,
            reason=string(1000),
        ),
        read=True,
    ),
}


def list_tools() -> list[dict]:
    return deepcopy([{"name": name, **spec} for name, spec in _TOOLS.items()])


def _valid(value, schema):
    kind = schema["type"]
    if kind == "object":
        props = schema["properties"]
        return (
            type(value) is dict
            and value.keys() <= props.keys()
            and value.keys() >= set(schema["required"])
            and all(_valid(v, props[k]) for k, v in value.items())
        )
    if kind == "array":
        return (
            type(value) is list
            and schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value))
            and all(_valid(item, schema["items"]) for item in value)
        )
    if kind == "boolean":
        return type(value) is bool
    if kind == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
    if kind == "string" and type(value) is str:
        if "enum" in schema:
            return value in schema["enum"]
        return (
            schema["minLength"] <= len(value) <= schema["maxLength"]
            and not re.search(r"[\ud800-\udfff]", value)
            and ("pattern" not in schema or re.fullmatch(schema["pattern"], value) is not None)
        )
    return False


def validate_envelope(data):
    name = data.get("tool")
    if type(name) is not str:
        raise Rejected("invalid_request")
    if name not in _TOOLS:
        raise Rejected("unknown_tool")
    if data.keys() - {"tool", "request_id", "arguments"}:
        raise Rejected("unknown_field")
    if "arguments" not in data:
        raise Rejected("invalid_request")
    return name


def validate_arguments(name, args):
    schema = _TOOLS[name]["inputSchema"]
    if type(args) is dict and args.keys() - schema["properties"].keys():
        raise Rejected("unknown_field")
    if not _valid(args, schema):
        raise Rejected("invalid_arguments")
    if name == "share":
        selector = SHARE_TARGETS[args["what"]]
        expected = {selector} if selector else set()
        if args.keys() & {"thread_id", "pr_number"} != expected:
            raise Rejected("invalid_arguments")
    defaults = {k: v["default"] for k, v in schema["properties"].items() if "default" in v}
    return defaults | args


def validate_result(name, result):
    if not _valid(result, _TOOLS[name]["outputSchema"]):
        raise Rejected("invalid_result")


# What the bot-side proxy may hand on from one local model turn. Each schema is closed, so a
# tool call, a verdict or any other extra field is refused. A model that ran into its output
# limit has no "stop" to report, so a truncated reply is refused too.
EDIT_FILES = 2
EDIT_BYTES = 16 * 1024


def prose(limit, minimum=1):
    """Text without control characters, except tab and line breaks."""
    return string(limit, minimum, pattern=r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]*$")


def _model_result(**fields):
    return obj(finish=choice("stop"), tokens=COUNT, **fields)


MODEL_RESULTS = MappingProxyType(
    {
        "model_infer": _model_result(answer=prose(8000)),
        "model_plan": _model_result(summary=prose(4000), steps=array(prose(2000), 1, 32)),
        # The model names a file by the opaque handle it was given, never by a path.
        "model_patch": _model_result(
            base_digest=DIGEST,
            replacements=array(obj(file=ID, text=prose(EDIT_BYTES, 0)), 1, EDIT_FILES),
        ),
        # Advisory only. There is deliberately no field that could pass for a verdict.
        "model_audit": _model_result(
            standing=choice("advisory"),
            summary=prose(4000),
            findings=array(
                obj(
                    ("file", "line"),
                    severity=choice("high", "medium", "low"),
                    title=prose(200),
                    detail=prose(2000),
                    file=ID,
                    line=NUMBER,
                ),
                maximum=32,
            ),
        ),
    }
)


def validate_model_result(operation, result, payload):
    """Check a typed result against its operation and the payload that was sent."""
    if type(operation) is not str or operation not in MODEL_RESULTS:
        raise Rejected("unknown_tool")
    if not _valid(result, MODEL_RESULTS[operation]):
        raise Rejected("invalid_result")
    if operation == "model_patch":
        edits = result["replacements"]
        if (
            result["base_digest"] != payload["base_digest"]
            or len({edit["file"] for edit in edits}) != len(edits)
            or sum(len(edit["text"].encode()) for edit in edits) > EDIT_BYTES
        ):
            raise Rejected("invalid_result")


def parse_model_result(operation, raw: bytes, payload) -> dict:
    """Decode one untrusted reply. Every refusal reads the same and repeats nothing."""
    result = None
    # A decoding error holds the private reply, so leave its context before refusing.
    with suppress(Rejected, ValueError, RecursionError):
        if type(raw) is bytes and len(raw) <= MAX_BYTES:
            result = json.loads(
                raw.decode(),
                object_pairs_hook=_unique,
                parse_int=_parse_int,
                parse_constant=_invalid_number,
            )
    validate_model_result(operation, result, payload)
    return result

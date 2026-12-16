"""Stateless JSON-RPC for the probe's two tools."""

import json
from datetime import datetime, timezone

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
METHODS = ("initialize", "notifications/initialized", "ping", "tools/list", "tools/call")
TOOLS = [
    {
        "name": "ping",
        "description": "Return pong and the current UTC time.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "echo",
        "description": "Return text verbatim.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string", "minLength": 1, "maxLength": 128}},
            "required": ["text"],
            "additionalProperties": False,
        },
    },
]
ERRORS = {
    -32700: "Parse error",
    -32600: "Invalid Request",
    -32601: "Method not found",
    -32602: "Invalid params",
    -32603: "Internal error",
}


def error(code, request_id=None):
    status = 400 if code in (-32700, -32600) else 200
    return status, {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": ERRORS[code]},
    }


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def call(name, args):
    if name == "ping" and (args is None or args == {}):
        text = "pong " + utc_now()
    elif (
        name == "echo"
        and isinstance(args, dict)
        and args.keys() == {"text"}
        and isinstance(args["text"], str)
        and 1 <= len(args["text"]) <= 128
    ):
        text = args["text"]
    else:
        return {"isError": True, "content": [{"type": "text", "text": "Invalid tool arguments"}]}
    return {"content": [{"type": "text", "text": text}]}


def reject_constant(value):
    raise ValueError


def parse(body):
    return json.loads(body.decode("utf-8"), parse_constant=reject_constant)


def dispatch(message, versions=()):
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return error(-32600)
    method = message.get("method")
    if method != "initialize" and versions and (len(versions) != 1 or versions[0] not in VERSIONS):
        return 400, None
    request_id = message.get("id")
    if "id" in message and type(request_id) not in (int, str):
        return error(-32600)
    if "error" in message or "result" in message:
        if (
            "id" in message
            and "method" not in message
            and (("result" in message) != ("error" in message))
            and isinstance(message.get("result", message.get("error")), dict)
        ):
            return 202, None
        return error(-32600)
    params = message.get("params", {})
    if not isinstance(method, str) or not isinstance(params, dict):
        return error(-32600)
    if "id" not in message:
        return 202, None
    try:
        if method == "initialize":
            requested = params.get("protocolVersion")
            result = {
                "protocolVersion": requested if requested in VERSIONS else VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "muse-probe", "version": "1"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = params.get("name")
            if name not in ("ping", "echo"):
                return error(-32602, request_id)
            result = call(name, params.get("arguments", {}))
        else:
            return error(-32601, request_id)
    except Exception:
        return error(-32603, request_id)
    return 200, {"jsonrpc": "2.0", "id": request_id, "result": result}

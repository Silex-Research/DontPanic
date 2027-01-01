"""Guest-only one-shot handler. No network service is started by importing this file."""

import hashlib
import http.client
import json
import socket
from contextlib import closing
from copy import deepcopy

# This is a byte-identical copy of the standalone broker contracts module in the image.
import contracts as c

_PAYLOADS = {
    "model_infer": c.obj(prompt=c.string(20000)),
    "model_plan": c.obj(context=c.string(64000)),
    "model_patch": c.obj(base_digest=c.DIGEST, context=c.string(64000)),
    "model_audit": c.obj(context=c.string(64000)),
}
_OPS = {
    "fast": ("model_infer", "model_plan"),
    "code": ("model_plan", "model_patch", "model_audit"),
}
_TASK = {
    "model_infer": "Answer the question.",
    "model_plan": "Propose a plan with steps.",
    "model_patch": "Propose full replacements using only supplied file handles. Echo the base digest.",
    "model_audit": "Give advisory findings only.",
}


def check(ok):
    if not ok:
        raise ValueError()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def decode(raw, cap):
    check(type(raw) is bytes and 0 < len(raw) <= cap <= c.MAX_BYTES)
    data = json.loads(
        raw.decode(),
        object_pairs_hook=c._unique,
        parse_int=c._parse_int,
        parse_float=c._invalid_number,
        parse_constant=c._invalid_number,
    )
    check(type(data) is dict)
    return data


def read_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        part = stream.recv(size - len(data))
        check(part)
        data.extend(part)
    return bytes(data)


def send(stream, value, cap):
    raw = encode(value)
    check(len(raw) <= cap)
    stream.sendall(len(raw).to_bytes(4, "big") + raw)


def native_request(spec, request):
    op = request.get("operation")
    check(op in _OPS[spec["slot"]])
    check(
        c._valid(
            request,
            c.obj(nonce=c.ID, operation=c.choice(op), payload=_PAYLOADS[op], tokens=c.NUMBER),
        )
    )
    check(len(request["payload"].get("prompt", "").encode()) <= 32768)
    profile = spec["profile"]
    check(
        request["tokens"] + profile["output_tokens"] + profile["margin_tokens"]
        <= profile["context_tokens"]
    )
    # Generation cannot supply trusted completion metadata.
    schema = deepcopy(c.MODEL_RESULTS[op])
    for key in ("finish", "tokens"):
        del schema["properties"][key]
        schema["required"].remove(key)
    body = dict(
        model=spec["model"],
        stream=False,
        keep_alive=0,
        format=schema,
        messages=[
            {
                "role": "system",
                "content": _TASK[op]
                + " Return only JSON matching this schema: "
                + encode(schema).decode(),
            },
            {"role": "user", "content": encode(request["payload"]).decode()},
        ],
        options=dict(
            num_ctx=profile["context_tokens"],
            num_predict=profile["output_tokens"],
            num_thread=profile["vcpus"],
            num_gpu=0,
        ),
    )
    if spec["local"]["thinking"] == "off":
        body["think"] = False
    return body


def post(body, cap, timeout):
    # Direct numeric guest loopback only. No proxy discovery, redirects, retries or tools.
    with closing(http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)) as client:
        client.request(
            "POST", "/api/chat", body, {"Content-Type": "application/json", "Connection": "close"}
        )
        with client.getresponse() as response:
            check(response.status == 200)
            check(response.headers.get_content_type() == "application/json")
            check("Content-Encoding" not in response.headers)
            sizes = response.headers.get_all("Content-Length", [])
            transfer = response.headers.get_all("Transfer-Encoding", [])
            check(
                (
                    len(sizes) == 1
                    and not transfer
                    and sizes[0].isascii()
                    and sizes[0].isdecimal()
                    and 0 < int(sizes[0]) <= cap
                )
                or (not sizes and transfer == ["chunked"] and response.chunked)
            )
            raw = response.read(cap + 1)
            check(len(raw) <= cap and (not sizes or len(raw) == int(sizes[0])))
            return raw


def result(spec, request, raw):
    cap = spec["frame_bytes"]
    reply = decode(raw, cap)
    metrics = ("total_duration", "load_duration", "prompt_eval_duration", "eval_duration")
    schema = c.obj(
        (*metrics, "created_at"),
        model=c.choice(spec["model"]),
        created_at=c.TEXT,
        done=c.BOOL,
        done_reason=c.choice("stop"),
        eval_count=c.NUMBER,
        prompt_eval_count=c.NUMBER,
        message=c.obj(role=c.choice("assistant"), content=c.string(cap)),
        **dict.fromkeys(metrics, c.COUNT),
    )
    check(c._valid(reply, schema) and reply["done"] is True)
    check(reply["prompt_eval_count"] == request["tokens"])
    check(reply["eval_count"] <= spec["profile"]["output_tokens"])
    output = decode(reply["message"]["content"].encode(), cap)
    check(not {"finish", "tokens"}.intersection(output))
    output.update(finish="stop", tokens=reply["eval_count"])
    c.validate_model_result(request["operation"], output, request["payload"])
    return output


def one_turn(stream, spec, verify, count):
    """verify synchronizes with PID 1 before readiness, HTTP and the final write."""
    cap = spec["frame_bytes"]
    verify()
    send(stream, {"ready": hashlib.sha256(encode(spec)).hexdigest()}, cap)
    size = int.from_bytes(read_exact(stream, 4), "big")
    check(0 < size <= cap)
    request = decode(read_exact(stream, size), cap)
    native = native_request(spec, request)
    body = encode(native)
    check(len(body) <= cap)
    measured = count(body)
    check(type(measured) is int and measured == request["tokens"])
    verify()
    raw = post(body, cap, spec["profile"]["active_seconds"])
    output = result(spec, request, raw)
    verify()
    send(stream, {"nonce": request["nonce"], "result": output}, cap)


def serve(listener, spec, verify, count):
    with listener:
        stream, peer = listener.accept()
    with stream:
        check(peer[0] == socket.VMADDR_CID_HOST)
        stream.settimeout(spec["profile"]["active_seconds"])
        one_turn(stream, spec, verify, count)

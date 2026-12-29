"""JSON-RPC batch behavior for the default MCP protocol version."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2]))

from dontpanic_orchestrate import mcp_server  # noqa: E402


def _serve(*messages: object) -> list[object]:
    stdin = io.StringIO("".join(json.dumps(message) + "\n" for message in messages))
    stdout = io.StringIO()
    assert mcp_server.serve_stdio(stdin=stdin, stdout=stdout) == 0
    return [json.loads(line) for line in stdout.getvalue().splitlines()]


def _initialize() -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": 0,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "batch-test", "version": "1"},
        },
    }


def test_batch_line_returns_one_array_and_omits_notification_response():
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]

    output = _serve(_initialize(), batch)

    assert len(output) == 2
    batch_response = output[1]
    assert isinstance(batch_response, list)
    assert [response["id"] for response in batch_response] == [1, 2]
    assert all("result" in response for response in batch_response)

    direct_batch_response = mcp_server.handle_message(batch)
    assert isinstance(direct_batch_response, list)
    assert [response["id"] for response in direct_batch_response] == [1, 2]


def test_batch_of_only_notifications_produces_no_output_line():
    batch = [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    output = _serve(batch)

    assert output == []
    mcp_server.handle_message(batch)


# Each of these gets a result or an error when it carries an id.
_ANSWERABLE = [
    {"jsonrpc": "2.0", "method": "initialize"},
    {"jsonrpc": "2.0", "method": "tools/list"},
    {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "no_such_tool"}},
    {"jsonrpc": "2.0", "method": "tools/call", "params": {}},
    {"jsonrpc": "2.0", "method": "tools/call", "params": [1]},
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "method": "does/not/exist"},
]


@pytest.mark.parametrize("message", _ANSWERABLE, ids=lambda m: f"{m['method']}-{m.get('params')}")
def test_only_an_omitted_id_makes_a_notification(message: dict[str, object]):
    assert _serve(message) == []
    assert _serve([message]) == []

    # An explicit null id is a request, so it is answered.
    [[response]] = _serve([{**message, "id": None}])
    assert response["id"] is None
    assert ("result" in response) != ("error" in response)


def test_batch_of_every_notification_produces_no_output_line():
    assert mcp_server.handle_message(_ANSWERABLE) is None
    assert _serve(_ANSWERABLE) == []


def test_mixed_batch_answers_only_the_requests_in_order():
    requests = [{**message, "id": i} for i, message in enumerate(_ANSWERABLE)]
    batch = [item for pair in zip(_ANSWERABLE, requests, strict=True) for item in pair]

    [responses] = _serve(batch)

    assert [response["id"] for response in responses] == list(range(len(requests)))


def test_tool_call_notification_still_runs_the_tool(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(mcp_server, "dispatch_tool", lambda *call: calls.append(call) or {})
    params = {"name": "list_projects", "arguments": {}}

    assert _serve([{"jsonrpc": "2.0", "method": "tools/call", "params": params}]) == []
    assert calls == [("list_projects", {})]


@pytest.mark.parametrize("item", [{"foo": "boo"}, {"jsonrpc": "1.0", "method": "tools/list"}])
def test_malformed_item_without_id_is_an_invalid_request_not_a_notification(item: object):
    """JSON-RPC 2.0 section 7 answers ``{"foo": "boo"}`` with a null-id error."""
    [[response]] = _serve([item])
    assert response["id"] is None
    assert response["error"]["code"] == -32600


def test_empty_batch_returns_single_invalid_request_error_object():
    output = _serve([])

    assert len(output) == 1
    response = output[0]
    assert isinstance(response, dict)
    assert response["id"] is None
    assert response["error"]["code"] == -32600

    direct_response = mcp_server.handle_message([])
    assert isinstance(direct_response, dict)
    assert direct_response["id"] is None
    assert direct_response["error"]["code"] == -32600


def test_invalid_batch_item_returns_array_with_invalid_request_error():
    output = _serve([1])

    assert len(output) == 1
    response = output[0]
    assert isinstance(response, list)
    assert len(response) == 1
    assert response[0]["id"] is None
    assert response[0]["error"]["code"] == -32600

    direct_response = mcp_server.handle_message([1])
    assert isinstance(direct_response, list)
    assert len(direct_response) == 1
    assert direct_response[0]["id"] is None
    assert direct_response[0]["error"]["code"] == -32600


def test_initialize_in_batch_is_invalid_but_other_items_are_answered():
    batch = [
        {"jsonrpc": "2.0", "id": 3, "method": "initialize"},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/list"},
    ]

    output = _serve(_initialize(), batch)

    assert len(output) == 2
    batch_response = output[1]
    assert isinstance(batch_response, list)
    assert batch_response[0]["id"] == 3
    assert batch_response[0]["error"]["code"] == -32600
    assert batch_response[1]["id"] == 4
    assert "result" in batch_response[1]

    direct_batch_response = mcp_server.handle_message(batch)
    assert isinstance(direct_batch_response, list)
    assert direct_batch_response[0]["error"]["code"] == -32600
    assert "result" in direct_batch_response[1]


def test_single_request_still_returns_one_object():
    message = {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}

    direct = mcp_server.handle_message(message)
    assert isinstance(direct, dict)
    assert direct == mcp_server.handle_request(message)

    output = _serve(message)
    assert len(output) == 1
    assert isinstance(output[0], dict)
    assert output[0]["id"] == 9
    assert "result" in output[0]

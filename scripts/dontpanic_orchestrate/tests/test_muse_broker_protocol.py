"""Wire contracts and isolation of the standalone probe."""

import subprocess
import sys
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import __main__ as cli
from dontpanic_orchestrate.muse_broker import protocol as p


def rpc(method, **params):
    return p.dispatch({"jsonrpc": "2.0", "id": "tester", "method": method, "params": params})


@pytest.mark.parametrize("version", [*p.VERSIONS, "other"])
def test_handshake(version):
    status, data = rpc("initialize", protocolVersion=version)
    assert status == 200 and data["id"] == "tester"
    assert data["result"]["protocolVersion"] == (version if version in p.VERSIONS else "2025-11-25")
    assert data["result"]["capabilities"] == {"tools": {}}
    assert p.dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}) == (202, None)
    assert rpc("ping")[1]["result"] == {}
    assert p.dispatch([], [version]) == p.error(-32600)


@pytest.mark.parametrize(
    "fields",
    [
        {"method": "other"},
        {"id": 1, "result": {}},
        {"id": 1, "error": {"code": -1, "message": "other"}},
    ],
)
def test_no_reply(fields):
    assert p.dispatch({"jsonrpc": "2.0", **fields}) == (202, None)


def test_inventory():
    from dontpanic_orchestrate import mcp_server

    tools = rpc("tools/list")[1]["result"]["tools"]
    assert sorted(t["name"] for t in tools) == ["echo", "ping"]
    assert {t["name"] for t in tools}.isdisjoint(mcp_server.list_tool_names())
    assert all(t["inputSchema"]["additionalProperties"] is False for t in tools)


def test_import_isolation():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, dontpanic_orchestrate.muse_broker.__main__\n"
            "assert not any(n.split('.')[-1]=='mcp_server' for n in sys.modules)",
        ],
        check=True,
    )


@pytest.mark.parametrize("params", [{}, {"arguments": {}}, {"arguments": None}])
def test_ping(params):
    text = rpc("tools/call", name="ping", **params)[1]["result"]["content"][0]["text"]
    assert text.startswith("pong ")
    assert datetime.fromisoformat(text[5:]).utcoffset() == timedelta(0)


@pytest.mark.parametrize("text", [" ", "☃" * 128, "\n tester \t"])
def test_echo(text):
    assert rpc("tools/call", name="echo", arguments={"text": text})[1]["result"]["content"] == [
        {"type": "text", "text": text}
    ]


@pytest.mark.parametrize(
    "name,args",
    [
        ("ping", {"extra": 1}),
        ("ping", []),
        ("echo", None),
        ("echo", []),
        ("echo", {}),
        ("echo", {"text": 1}),
        ("echo", {"text": ""}),
        ("echo", {"text": "a" * 129}),
        ("echo", {"text": "tester", "extra": 1}),
    ],
)
def test_invalid_arguments(name, args):
    assert rpc("tools/call", name=name, arguments=args)[1]["result"]["isError"] is True


@pytest.mark.parametrize(
    "message",
    [{}, None, 1, [], {"jsonrpc": "2.0"}, {"jsonrpc": "2.0", "id": True, "method": "ping"}],
)
def test_invalid_request(message):
    assert p.dispatch(message) == p.error(-32600)


def test_errors(monkeypatch):
    assert rpc("other") == p.error(-32601, "tester")
    assert rpc("tools/call", name="other") == p.error(-32602, "tester")

    def fail():
        raise RuntimeError("private")

    monkeypatch.setattr(p, "utc_now", fail)
    assert rpc("tools/call", name="ping") == p.error(-32603, "tester")


def test_allowed_host(capsys):
    runner = Mock(side_effect=[FileNotFoundError(), Mock(stdout='{"Self":{"DNSName":"fixture."}}')])
    assert cli.main(["allowed-host"], runner=runner) == 0
    assert capsys.readouterr() == ("fixture\n", "")
    assert [call.args[0] for call in runner.call_args_list] == [
        ["/Applications/Tailscale.app/Contents/MacOS/Tailscale", "status", "--json"],
        ["tailscale", "status", "--json"],
    ]


@pytest.mark.parametrize(
    "result",
    [
        FileNotFoundError(),
        subprocess.CalledProcessError(1, "private"),
        subprocess.TimeoutExpired("private", 5),
        Mock(stdout='{"Self":{"DNSName":"private:8443"}}'),
        Mock(stdout="private"),
        Mock(stdout="{}"),
    ],
)
def test_allowed_host_unavailable(result, capsys):
    runner = Mock(side_effect=[result, result])
    assert cli.main(["allowed-host"], runner=runner) == 1
    assert capsys.readouterr() == ("", "Funnel hostname unavailable.\n")

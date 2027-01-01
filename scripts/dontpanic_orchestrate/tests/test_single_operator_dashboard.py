"""The single-operator dashboard from dashboard/functions/RUNBOOK.md, end to end.

It lives here and not beside the bridge's own tests because scripts/verify.sh
and CI run this directory only. Team seats must not break this setup unnoticed.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from firebase_adapter.tests.test_mcp_http_bridge import _free_port, _wait_port_open

from dontpanic_orchestrate import gate_pause, projects_registry
from dontpanic_orchestrate.tests.test_f002_mcp_server import _PLAN_ID, _write_plan

REPO_ROOT = Path(__file__).resolve().parents[3]

# The documented command looks up `dontpanic` on PATH. This one is the real CLI with the
# repository's mock workers, so a dispatch runs the real supervisor without a model call.
_DONTPANIC_WITH_MOCK_WORKERS = """
import os, sys
from pathlib import Path
from dontpanic_orchestrate import cli, smoke
from dontpanic_orchestrate.smoke.executors import MockClaudeExecutor, MockCodexExecutor

home = os.environ["DONTPANIC_HOME"]
with (
    smoke._isolated_supervisor_state(Path(home) / "state"),
    smoke._patched_agent_registry(MockClaudeExecutor(), MockCodexExecutor()),
):
    os.environ["DONTPANIC_HOME"] = home
    sys.exit(cli.main(sys.argv[1:]))
"""

# Only the Firebase SDK is replaced. Configuration comes from the environment, as deployed.
_FIREBASE_SDK = {
    "package.json": json.dumps(
        {
            "name": "firebase-functions",
            "type": "module",
            "exports": {
                "./v2": "./v2.js",
                "./v2/https": "./https.js",
                "./params": "./params.js",
            },
        }
    ),
    "v2.js": "export const setGlobalOptions = () => {};",
    "https.js": """
export class HttpsError extends Error {
  constructor(code, message, details) { super(message); Object.assign(this, {code, details}); }
}
export const onCall = (options, handler) => handler;
""",
    "params.js": """
export const defineString = (name, options) =>
  ({value: () => process.env[name] ?? options?.default ?? ''});
export const defineSecret = defineString;
""",
}

_CALL_FUNCTION = """
import * as functions from './index.js';
const [name, request] = process.argv.slice(2);
try {
  const {result} = await functions[name](JSON.parse(request));
  console.log(JSON.stringify(JSON.parse(result.content[0].text)));
} catch (error) {
  console.log(JSON.stringify({refused: error.code, details: error.details}));
}
"""


@pytest.mark.parametrize("sign_in", ["allowlist", "claim"])
def test_single_operator_setup_from_the_runbook(tmp_path, monkeypatch, sign_in):
    """RUNBOOK sections 2 and 3 with no team provider: the shipped Cloud Functions entry
    point, the documented bridge command, the real MCP server and real gate files."""
    node = shutil.which("node")
    if not node:
        pytest.skip("dashboard journey requires Node")
    monkeypatch.setenv("DONTPANIC_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JARVIS_NOTIFY_DISABLE", "1")
    project = tmp_path / "project"
    path = _write_plan(project)
    projects_registry.add_project("solo", str(project))

    functions = tmp_path / "functions"
    shutil.copytree(
        REPO_ROOT / "dashboard" / "functions",
        functions,
        ignore=shutil.ignore_patterns("node_modules", "tests"),
    )
    sdk = functions / "node_modules" / "firebase-functions"
    sdk.mkdir(parents=True)
    for name, content in _FIREBASE_SDK.items():
        (sdk / name).write_text(content)
    (functions / "call.mjs").write_text(_CALL_FUNCTION)

    cli = tmp_path / "bin" / "dontpanic"
    cli.parent.mkdir()
    (tmp_path / "dontpanic_cli.py").write_text(_DONTPANIC_WITH_MOCK_WORKERS)
    cli.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{tmp_path / "dontpanic_cli.py"}" "$@"\n')
    cli.chmod(0o755)

    port = _free_port()
    env = {
        **os.environ,
        "PATH": f"{cli.parent}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(REPO_ROOT / "scripts"),
        "DONTPANIC_MCP_TUNNEL_TOKEN": "fixture",
        "MCP_TUNNEL_TOKEN": "fixture",
        "MCP_TUNNEL_URL": f"http://127.0.0.1:{port}",
        "DONTPANIC_OPERATOR_UIDS": "uid-solo" if sign_in == "allowlist" else "",
    }
    operator = {"uid": "uid-solo", "token": {}}
    if sign_in == "claim":
        operator["token"]["dontpanic_role"] = "operator"

    def press(name, data, auth=operator):
        out = subprocess.run(  # noqa: S603 — fixed local fixture, no shell
            [
                node,
                "call.mjs",
                name,
                json.dumps({"auth": auth, "data": {"planId": _PLAN_ID, **data}}),
            ],
            cwd=functions,
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return json.loads(out.stdout)

    def press_as_operator(name, data):
        answer = press(name, data)
        assert "refused" not in answer, answer
        return answer["result"]

    drag = ("kanbanMoveCallable", {"currentColumn": "todo", "newColumn": "in_progress"})
    approve = ("approveGateCallable", {"gateName": "pre_merge"})
    dispatch = ("triggerDispatchCallable", {"featureId": "F001"})

    bridge = subprocess.Popen(  # noqa: S603 — the command from RUNBOOK section 3
        [
            sys.executable,
            "-m",
            "firebase_adapter.mcp_http_bridge",
            "serve",
            "--bind",
            f"127.0.0.1:{port}",
            "--token-env",
            "DONTPANIC_MCP_TUNNEL_TOKEN",
        ],
        cwd=project,
        env=env,
    )
    try:
        _wait_port_open("127.0.0.1", port, timeout=15)
        for action in (drag, approve, dispatch):
            assert (
                press(*action, {"uid": "uid-other", "token": {}})["refused"] == "permission-denied"
            )
            assert press(*action, None)["refused"] == "unauthenticated"
        assert not gate_pause.load_gate_state_compat(path).raw.get("history")

        assert press_as_operator(*drag)["final_status"] == "paused_on_gate"
        assert gate_pause.pending_features(path) == ["F001"]
        assert press_as_operator(*approve)["changed"]
        assert gate_pause.pending_features(path) == []
        assert press_as_operator(*dispatch)["final_status"] == "signed_off"
    finally:
        bridge.terminate()
        bridge.wait(timeout=10)

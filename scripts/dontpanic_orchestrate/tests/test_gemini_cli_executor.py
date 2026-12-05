"""Issue #109 — Gemini CLI executor, registry, defaults. Fake binary only."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from dontpanic_orchestrate import agent_surface
from dontpanic_orchestrate.config.resolvers import resolve_role
from dontpanic_orchestrate.config.worker_profiles import CAPABILITY_FLAGS, HARNESS_CAPABILITIES
from dontpanic_orchestrate.executors import (
    AGENT_REGISTRY,
    CodexCLIExecutor,
    DispatchTask,
    GeminiCLIExecutor,
    gemini_cli,
    get_executor,
)
from dontpanic_orchestrate.executors.base import check_forbidden_flags

FAKE_KEY = "TEST-GEMINI-KEY-DO-NOT-LEAK"

OK_PAYLOAD = {
    "response": "ok",
    "stats": {"models": {"gemini-4-neon": {"tokens": {"prompt": 11, "candidates": 7}}}},
}


def install_fake_cli(bin_dir: Path, name: str, runs: list[dict]) -> Path:
    """Write an executable ``name`` that plays ``runs`` in order (the last one
    repeats) and records each invocation to ``<name>.calls.jsonl``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    calls = bin_dir / f"{name}.calls.jsonl"
    script = bin_dir / name
    script.write_text(
        f"""#!{sys.executable}
import json, os, sys
runs = {runs!r}
calls = {str(calls)!r}
n = sum(1 for _ in open(calls)) if os.path.exists(calls) else 0
with open(calls, "a") as fh:
    fh.write(json.dumps({{"argv": sys.argv[1:], "has_key": "GEMINI_API_KEY" in os.environ}}) + "\\n")
run = runs[min(n, len(runs) - 1)]
key = os.environ.get("GEMINI_API_KEY", "")
sys.stdout.write(run.get("stdout", "").replace("@KEY@", key))
sys.stderr.write(run.get("stderr", "").replace("@KEY@", key))
sys.exit(run.get("exit", 0))
"""
    )
    script.chmod(0o755)
    return script


def calls_of(bin_dir: Path, name: str) -> list[dict]:
    path = bin_dir / f"{name}.calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def make_task(tmp_path: Path, **overrides) -> DispatchTask:
    fields = {
        "plan_id": "p",
        "plan_dir": tmp_path,
        "feature_id": "F001",
        "feature_description": "d",
        "feature_acceptance": "a",
        "feature_steps": [],
        "agent_role": "implementer",
        "permission_policy": "implementer",
    }
    fields.update(overrides)
    return DispatchTask(**fields)


@pytest.fixture
def bin_dir(tmp_path, monkeypatch) -> Path:
    """PATH holds only the fake bin dir, so no real model CLI is reachable."""
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", str(path))
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_KEY)
    return path


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def test_happy_path_argv_and_result(tmp_path, bin_dir):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))

    assert result.success is True
    assert result.summary == "ok"
    assert result.model_version == "gemini-4-neon"
    assert result.quota_consumed == {"tokens_in": 11, "tokens_out": 7}
    argv = calls_of(bin_dir, "gemini")[0]["argv"]
    assert _flag(argv, "--prompt").startswith("You are the implementer")
    assert _flag(argv, "--model") == "gemini-4-neon"
    assert _flag(argv, "--output-format") == "json"
    assert "--skip-trust" in argv
    assert _flag(argv, "--approval-mode") == "auto_edit"
    assert "yolo" not in argv and "--yolo" not in argv
    assert FAKE_KEY not in " ".join(argv)


@pytest.mark.parametrize(("policy", "mode"), [("auditor", "plan"), (None, None)])
def test_permission_policy_flags(tmp_path, bin_dir, policy, mode):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    GeminiCLIExecutor().dispatch(make_task(tmp_path, permission_policy=policy))
    argv = calls_of(bin_dir, "gemini")[0]["argv"]
    if mode is None:
        assert "--approval-mode" not in argv
    else:
        assert _flag(argv, "--approval-mode") == mode


def test_model_override_and_prompt_override(tmp_path, bin_dir):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    GeminiCLIExecutor().dispatch(
        make_task(tmp_path, model="gemini-x", extra_context={"prompt_override": "do it"})
    )
    argv = calls_of(bin_dir, "gemini")[0]["argv"]
    assert _flag(argv, "--model") == "gemini-x"
    assert _flag(argv, "--prompt") == "do it"


@pytest.mark.parametrize(
    "run",
    [
        {"stdout": json.dumps({"response": "echo @KEY@"})},
        {"stdout": "@KEY@ not json", "stderr": "GEMINI_API_KEY=@KEY@"},
        {"exit": 1, "stderr": "boom " + "x" * 700 + " GEMINI_API_KEY=@KEY@ @KEY@"},
        {"exit": 1, "stdout": json.dumps({"error": {"message": "bad key @KEY@"}})},
        {"stdout": json.dumps({"error": {"message": "AIzaSyPLANTEDVALUE1234 @KEY@"}})},
    ],
)
def test_planted_key_never_leaves_the_executor(tmp_path, bin_dir, capsys, caplog, run):
    install_fake_cli(bin_dir, "gemini", [run])
    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))
    captured = capsys.readouterr()
    everything = repr(result) + captured.out + captured.err + caplog.text
    assert FAKE_KEY not in everything
    assert "AIzaSyPLANTEDVALUE" not in everything


def test_missing_key(tmp_path, bin_dir, monkeypatch):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    monkeypatch.delenv("GEMINI_API_KEY")
    executor = GeminiCLIExecutor()
    assert executor.is_available() is False
    assert "set GEMINI_API_KEY" in executor.availability_hint()
    result = executor.dispatch(make_task(tmp_path))
    assert result.success is False
    assert "set GEMINI_API_KEY" in result.error
    assert calls_of(bin_dir, "gemini") == []


def test_missing_binary(tmp_path, bin_dir):
    executor = GeminiCLIExecutor()
    assert executor.is_available() is False
    result = executor.dispatch(make_task(tmp_path))
    assert result.success is False
    assert result.error == gemini_cli.MISSING_BINARY_ERROR


def test_forbidden_flag_still_rejected(tmp_path, bin_dir, monkeypatch):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    monkeypatch.setattr(gemini_cli, "_IMPLEMENTER_FLAGS", ("--dangerously-skip-permissions",))
    with pytest.raises(ValueError, match="forbidden flag"):
        GeminiCLIExecutor().dispatch(make_task(tmp_path))
    assert calls_of(bin_dir, "gemini") == []


def test_registry_and_capabilities():
    assert isinstance(get_executor("gemini"), GeminiCLIExecutor)
    assert HARNESS_CAPABILITIES["gemini"] == frozenset(CAPABILITY_FLAGS)
    assert GeminiCLIExecutor.capabilities == HARNESS_CAPABILITIES["gemini"]
    assert "gemini" not in agent_surface.known_operator_only_agents()
    assert AGENT_REGISTRY["codex"] is CodexCLIExecutor
    assert CodexCLIExecutor().agent_name == "codex"


@pytest.mark.parametrize(
    ("role", "expected"),
    [("implementer", "gemini"), ("auditor", "claude"), ("goal_auditor", "claude")],
)
def test_unconfigured_defaults(tmp_path, role, expected):
    assert resolve_role(tmp_path, role) == expected


def test_gemini_settings_enforces_api_key_auth():
    settings_path = Path(__file__).resolve().parents[3] / "gemini" / "settings.json"
    data = json.loads(settings_path.read_text())
    auth = data["security"]["auth"]
    assert auth["selectedType"] == "gemini-api-key"
    assert auth["enforcedType"] == "gemini-api-key"


def test_gemini_receives_empty_closed_stdin(tmp_path, bin_dir):
    record_file = tmp_path / "stdin_info.json"
    script = bin_dir / "gemini"
    script.write_text(
        f"""#!{sys.executable}
import json, os, stat, sys
data = sys.stdin.read()
info = {{
    "stdin_len": len(data),
    "stdin_is_pipe": stat.S_ISFIFO(os.fstat(0).st_mode),
}}
with open({str(record_file)!r}, "w") as fh:
    json.dump(info, fh)
sys.stdout.write({json.dumps(OK_PAYLOAD)!r})
"""
    )
    script.chmod(0o755)

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))
    assert result.success is True
    info = json.loads(record_file.read_text())
    assert info["stdin_len"] == 0
    assert info["stdin_is_pipe"] is True


def test_gemini_runs_in_task_cwd(tmp_path, bin_dir):
    work_dir = tmp_path / "worktree"
    work_dir.mkdir()
    cwd_file = tmp_path / "recorded_cwd.txt"
    script = bin_dir / "gemini"
    script.write_text(
        f"""#!{sys.executable}
import os, sys
with open({str(cwd_file)!r}, "w") as fh:
    fh.write(os.getcwd())
sys.stdout.write({json.dumps(OK_PAYLOAD)!r})
"""
    )
    script.chmod(0o755)

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path, cwd=work_dir))
    assert result.success is True
    assert Path(cwd_file.read_text()).resolve() == work_dir.resolve()


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["gemini", "--yolo"],
        ["gemini", "-y"],
        ["gemini", "--approval-mode", "yolo"],
        ["gemini", "--approval-mode=yolo"],
    ],
)
def test_check_forbidden_flags_rejects_gemini_yolo_variants(bad_argv):
    with pytest.raises(ValueError, match="forbidden flag in argv"):
        check_forbidden_flags(bad_argv)


@pytest.mark.parametrize(
    "bad_flags",
    [
        ("--yolo",),
        ("-y",),
        ("--approval-mode", "yolo"),
    ],
)
def test_gemini_executor_rejects_injected_yolo_flags(tmp_path, bin_dir, monkeypatch, bad_flags):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    monkeypatch.setattr(gemini_cli, "_IMPLEMENTER_FLAGS", bad_flags)
    with pytest.raises(ValueError, match="forbidden flag"):
        GeminiCLIExecutor().dispatch(make_task(tmp_path))
    assert calls_of(bin_dir, "gemini") == []


def test_check_forbidden_flags_allows_normal_gemini_implementer_and_auditor_argv(tmp_path, bin_dir):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    executor = GeminiCLIExecutor()
    assert executor.dispatch(make_task(tmp_path, permission_policy="implementer")).success is True
    assert executor.dispatch(make_task(tmp_path, permission_policy="auditor")).success is True
    calls = calls_of(bin_dir, "gemini")
    assert len(calls) == 2
    for call in calls:
        check_forbidden_flags(["gemini", *call["argv"]])


def test_model_version_from_cli_stats_is_redacted(tmp_path, bin_dir):
    payload = {"response": "ok", "stats": {"models": {"@KEY@": {"tokens": {"prompt": 1}}}}}
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(payload)}])
    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))
    assert result.success is True
    assert FAKE_KEY not in result.model_version
    assert FAKE_KEY not in repr(result)


@pytest.mark.parametrize("explicit_env", [False, True])
def test_child_env_forces_api_key_auth(tmp_path, bin_dir, monkeypatch, explicit_env):
    monkeypatch.setenv("GEMINI_DEFAULT_AUTH_TYPE", "oauth-personal")
    record = tmp_path / "auth.json"
    script = bin_dir / "gemini"
    script.write_text(
        f"""#!{sys.executable}
import json, os, sys
info = {{
    "auth_type": os.environ.get("GEMINI_DEFAULT_AUTH_TYPE"),
    "has_key": "GEMINI_API_KEY" in os.environ,
}}
with open({str(record)!r}, "w") as fh:
    json.dump(info, fh)
sys.stdout.write({json.dumps(OK_PAYLOAD)!r})
"""
    )
    script.chmod(0o755)
    env = {"PATH": str(bin_dir), "GEMINI_API_KEY": FAKE_KEY} if explicit_env else {}

    assert GeminiCLIExecutor().dispatch(make_task(tmp_path, subprocess_env=env)).success
    assert json.loads(record.read_text()) == {"auth_type": "gemini-api-key", "has_key": True}


@pytest.mark.parametrize(
    "bad_flags",
    [
        ["--YOLO"],
        [" --yolo "],
        ["--yolo=true"],
        ["-Y"],
        ["--approval-mode", "YOLO"],
        ["--approval-mode= yolo"],
        ["--approval_mode=yolo"],
        ["--approvalMode=Yolo"],
    ],
)
def test_forbidden_flag_spellings_are_rejected(bad_flags):
    with pytest.raises(ValueError, match="forbidden flag in argv"):
        check_forbidden_flags(["gemini", *bad_flags])


@pytest.mark.parametrize(
    "argv",
    [
        ["claude", "-p", "say why yolo is bad", "--permission-mode", "acceptEdits"],
        ["codex", "--ask-for-approval", "never", "--sandbox", "read-only", "exec", "--json", "p"],
        ["ollama", "run", "llama3", "--approval-mode is a flag; do not use -y"],
        ["gemini", "--prompt", "yes", "--approval-mode", "auto_edit"],
    ],
)
def test_forbidden_flag_check_allows_legitimate_argv(argv):
    check_forbidden_flags(argv)

"""Issue #109 — Gemini CLI executor, registry, defaults. Fake binary only."""

from __future__ import annotations

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from dontpanic_orchestrate import agent_surface, subprocess_runner
from dontpanic_orchestrate.config.resolvers import resolve_role
from dontpanic_orchestrate.config.worker_profiles import CAPABILITY_FLAGS, HARNESS_CAPABILITIES
from dontpanic_orchestrate.executors import (
    AGENT_REGISTRY,
    CodexCLIExecutor,
    DispatchTask,
    GeminiCLIExecutor,
    gemini_auth_preflight,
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


@pytest.fixture(autouse=True)
def clean_gemini_home(tmp_path, monkeypatch) -> Path:
    """Empty HOME, cwd and system path under tmp, so the auth preflight never
    reads the developer's real settings or ``.env`` files."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    for name in list(os.environ):
        if name.startswith(("GEMINI_", "GOOGLE_")) or name == "CLOUD_SHELL":
            monkeypatch.delenv(name)
    absent = str(tmp_path / "no-system" / "settings.json")
    for module in (gemini_auth_preflight, gemini_cli):
        monkeypatch.setattr(module, "default_system_settings_path", lambda: absent)
    return home


def write_settings(root: Path, content) -> Path:
    """Write ``<root>/.gemini/settings.json``; non-strings are dumped as JSON."""
    path = root / ".gemini" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def auth_settings(**auth) -> dict:
    return {"security": {"auth": auth}}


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


def test_gemini_reference_settings_selects_api_key_auth():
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


@pytest.mark.parametrize(
    "value",
    [True, False, float("nan"), float("inf"), float("-inf"), 1e999, "7", None, [1], {"n": 1}],
)
def test_as_int_rejects_bool_non_finite_and_non_numeric(value):
    assert gemini_cli._as_int(value) == 0


@pytest.mark.parametrize(("value", "expected"), [(0, 0), (12, 12), (12.9, 12), (3.0, 3)])
def test_as_int_keeps_finite_numbers(value, expected):
    result = gemini_cli._as_int(value)
    assert result == expected
    assert type(result) is int


@pytest.mark.parametrize("raw", ["1e999", "-1e999", "NaN", "Infinity", "-Infinity", "true"])
def test_hostile_token_stats_do_not_crash_dispatch(tmp_path, bin_dir, raw):
    # Raw JSON text: json.loads turns 1e999 into inf and accepts NaN / Infinity.
    stdout = (
        '{"response": "ok", "stats": {"models": {"gemini-x": {"tokens": '
        f'{{"prompt": {raw}, "candidates": 4}}}}}}}}}}'
    )
    assert json.loads(stdout)["stats"]["models"]["gemini-x"]["tokens"]["candidates"] == 4
    install_fake_cli(bin_dir, "gemini", [{"stdout": stdout}])
    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))
    assert result.success is True
    assert result.quota_consumed["tokens_in"] == 0
    assert result.quota_consumed["tokens_out"] == 4


def _install_settings_recording_gemini(
    bin_dir: Path,
    record: Path,
    *,
    exit_code: int = 0,
    sleep_seconds: float = 0.0,
    stdout: str = "",
    stderr: str = "",
) -> Path:
    script = bin_dir / "gemini"
    script.write_text(
        f"""#!{sys.executable}
import json, os, stat, sys, time
path = os.environ.get("GEMINI_CLI_SYSTEM_SETTINGS_PATH")
exists = bool(path and os.path.isfile(path))
text = open(path, encoding="utf-8").read() if exists else ""
parsed = json.loads(text) if text else None
auth = (parsed or {{}}).get("security", {{}}).get("auth", {{}})
key = os.environ.get("GEMINI_API_KEY", "")
info = {{
    "settings_path": path,
    "file_exists": exists,
    "parsed": parsed,
    "selected_type": auth.get("selectedType"),
    "enforced_type": auth.get("enforcedType"),
    "contains_key": ({FAKE_KEY!r} in text) or bool(key and key in text),
    "file_mode": stat.S_IMODE(os.lstat(path).st_mode) if exists else None,
    "dir_mode": stat.S_IMODE(os.lstat(os.path.dirname(path)).st_mode) if exists else None,
    "has_default_auth_type_env": "GEMINI_DEFAULT_AUTH_TYPE" in os.environ,
    "has_key": "GEMINI_API_KEY" in os.environ,
    "has_trust_workspace": "GEMINI_CLI_TRUST_WORKSPACE" in os.environ,
    "trust_workspace": os.environ.get("GEMINI_CLI_TRUST_WORKSPACE"),
    "argv": sys.argv[1:],
}}
with open({str(record)!r}, "w", encoding="utf-8") as fh:
    json.dump(info, fh)
if {sleep_seconds!r} > 0:
    time.sleep({sleep_seconds!r})
sys.stdout.write({stdout!r})
sys.stderr.write({stderr!r})
sys.exit({exit_code!r})
"""
    )
    script.chmod(0o755)
    return script


@pytest.mark.parametrize("explicit_env", [False, True])
def test_dispatch_passes_best_effort_private_system_settings(
    tmp_path, bin_dir, monkeypatch, explicit_env
):
    """The real CLI skips this user-owned temp file (not root-owned); the
    preflight enforces auth. This only checks what the child is handed."""
    parent_env_before = dict(os.environ)

    record = tmp_path / "settings_info.json"
    _install_settings_recording_gemini(bin_dir, record, stdout=json.dumps(OK_PAYLOAD))
    env = {"PATH": str(bin_dir), "GEMINI_API_KEY": FAKE_KEY} if explicit_env else {}

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path, subprocess_env=env))

    assert result.success is True
    info = json.loads(record.read_text(encoding="utf-8"))
    assert info["settings_path"]
    assert info["file_exists"] is True
    assert info["parsed"] == {
        "security": {"auth": {"selectedType": "gemini-api-key", "enforcedType": "gemini-api-key"}}
    }
    assert info["selected_type"] == "gemini-api-key"
    assert info["enforced_type"] == "gemini-api-key"
    assert info["contains_key"] is False
    assert info["file_mode"] == 0o600
    assert info["dir_mode"] == 0o700
    assert info["has_default_auth_type_env"] is False
    assert info["has_key"] is True
    assert info["has_trust_workspace"] is False
    assert info["trust_workspace"] is None

    settings_file = Path(info["settings_path"])
    assert not settings_file.exists()
    assert not settings_file.parent.exists()
    assert dict(os.environ) == parent_env_before
    assert "GEMINI_CLI_SYSTEM_SETTINGS_PATH" not in os.environ


def test_system_settings_cleaned_up_after_nonzero_exit(tmp_path, bin_dir, monkeypatch):
    parent_env_before = dict(os.environ)

    record = tmp_path / "settings_nonzero.json"
    _install_settings_recording_gemini(bin_dir, record, exit_code=41, stderr="auth error")

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))

    assert result.success is False
    info = json.loads(record.read_text(encoding="utf-8"))
    assert info["file_exists"] is True
    settings_file = Path(info["settings_path"])
    assert not settings_file.exists()
    assert not settings_file.parent.exists()
    assert dict(os.environ) == parent_env_before


def test_system_settings_cleaned_up_after_timeout(tmp_path, bin_dir, monkeypatch):
    monkeypatch.setattr(subprocess_runner, "MIN_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(subprocess_runner, "MIN_GRACE_SECONDS", 1)
    monkeypatch.setenv(subprocess_runner.TIMEOUT_ENV, "1")
    monkeypatch.setenv(subprocess_runner.GRACE_ENV, "1")
    parent_env_before = dict(os.environ)

    record = tmp_path / "settings_timeout.json"
    _install_settings_recording_gemini(bin_dir, record, sleep_seconds=20.0)

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))

    assert result.success is False
    assert result.subprocess_result is not None
    assert result.subprocess_result.timed_out is True
    info = json.loads(record.read_text(encoding="utf-8"))
    assert info["file_exists"] is True
    settings_file = Path(info["settings_path"])
    assert not settings_file.exists()
    assert not settings_file.parent.exists()
    assert dict(os.environ) == parent_env_before


def test_system_settings_cleaned_up_after_exception(tmp_path, bin_dir, monkeypatch):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    observed: list[Path] = []

    def _boom(argv, *, input_data="", env=None, cwd=None):
        settings_path = Path(env[gemini_cli.SYSTEM_SETTINGS_ENV])
        assert settings_path.is_file()
        observed.append(settings_path)
        raise RuntimeError("subprocess crashed")

    monkeypatch.setattr(gemini_cli, "run_subprocess", _boom)

    with pytest.raises(RuntimeError, match="subprocess crashed"):
        GeminiCLIExecutor().dispatch(make_task(tmp_path))

    assert len(observed) == 1
    assert not observed[0].exists()
    assert not observed[0].parent.exists()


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


# ── Round 4: auth preflight on the dispatch path ──────────────────────────


def _spy_subprocess(monkeypatch) -> list[str]:
    events: list[str] = []
    real = gemini_cli.run_subprocess

    def _run(*args, **kwargs):
        events.append("subprocess")
        return real(*args, **kwargs)

    monkeypatch.setattr(gemini_cli, "run_subprocess", _run)
    return events


@pytest.mark.parametrize("layer", ["user", "workspace"])
def test_oauth_settings_refuse_before_the_cli_starts(
    tmp_path, bin_dir, clean_gemini_home, monkeypatch, capsys, layer
):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    work_dir = tmp_path / "worktree"
    work_dir.mkdir()
    root = clean_gemini_home if layer == "user" else work_dir
    write_settings(root, auth_settings(selectedType="oauth-personal"))
    events = _spy_subprocess(monkeypatch)
    monkeypatch.setattr(gemini_cli.tempfile, "mkdtemp", lambda **_kw: pytest.fail("temp dir"))

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path, cwd=work_dir))

    assert result.success is False
    assert result.error.startswith(gemini_cli.AUTH_PREFLIGHT_ERROR_PREFIX)
    assert events == []
    assert calls_of(bin_dir, "gemini") == []
    out = capsys.readouterr().out
    assert out.count("[gemini-auth-preflight] REFUSED") == 1
    assert FAKE_KEY not in out + repr(result)


def test_preflight_runs_once_per_dispatch_before_the_subprocess(tmp_path, bin_dir, monkeypatch):
    install_fake_cli(bin_dir, "gemini", [{"stdout": json.dumps(OK_PAYLOAD)}])
    events = _spy_subprocess(monkeypatch)
    real_check = gemini_cli.check_gemini_auth
    seen: list[tuple[str, str]] = []

    def _check(env, workspace):
        seen.append((env["GEMINI_API_KEY"], workspace))
        events.append("preflight")
        return real_check(env, workspace)

    monkeypatch.setattr(gemini_cli, "check_gemini_auth", _check)
    env = {"PATH": str(bin_dir), "GEMINI_API_KEY": "task-env-key"}
    task = make_task(tmp_path, cwd=tmp_path, subprocess_env=env)

    assert GeminiCLIExecutor().dispatch(task).success is True
    assert events == ["preflight", "subprocess"]
    assert GeminiCLIExecutor().dispatch(task).success is True
    assert events == ["preflight", "subprocess"] * 2
    assert seen == [("task-env-key", str(tmp_path))] * 2


def test_operator_system_settings_path_is_preserved(tmp_path, bin_dir, monkeypatch, capsys):
    record = tmp_path / "info.json"
    _install_settings_recording_gemini(bin_dir, record, stdout=json.dumps(OK_PAYLOAD))
    theirs = write_settings(tmp_path / "operator", {})
    monkeypatch.setenv(gemini_cli.SYSTEM_SETTINGS_ENV, str(theirs))
    monkeypatch.setattr(gemini_cli.tempfile, "mkdtemp", lambda **_kw: pytest.fail("temp dir"))

    assert GeminiCLIExecutor().dispatch(make_task(tmp_path)).success is True

    info = json.loads(record.read_text())
    assert info["settings_path"] == str(theirs)
    assert info["has_trust_workspace"] is False
    assert info["trust_workspace"] is None
    assert theirs.is_file()
    out = capsys.readouterr().out
    assert "[gemini-auth-preflight] keeping operator GEMINI_CLI_SYSTEM_SETTINGS_PATH" in out


def test_dispatch_does_not_inject_trust_workspace_env(tmp_path, bin_dir):
    assert not hasattr(gemini_cli, "TRUST_WORKSPACE_ENV")
    assert "GEMINI_CLI_TRUST_WORKSPACE" not in os.environ
    record = tmp_path / "env_info.json"
    _install_settings_recording_gemini(bin_dir, record, stdout=json.dumps(OK_PAYLOAD))

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path))

    assert result.success is True
    info = json.loads(record.read_text(encoding="utf-8"))
    assert info["has_trust_workspace"] is False
    assert info["trust_workspace"] is None
    assert "--skip-trust" in info["argv"]


@pytest.mark.parametrize("value", ["false", "true"])
@pytest.mark.parametrize("explicit_env", [False, True])
def test_operator_trust_workspace_env_passes_through_unchanged(
    tmp_path, bin_dir, clean_gemini_home, monkeypatch, value, explicit_env
):
    record = tmp_path / "trust_info.json"
    _install_settings_recording_gemini(bin_dir, record, stdout=json.dumps(OK_PAYLOAD))
    if explicit_env:
        env = {
            "HOME": str(clean_gemini_home),
            "PATH": str(bin_dir),
            "GEMINI_API_KEY": FAKE_KEY,
            "GEMINI_CLI_TRUST_WORKSPACE": value,
        }
    else:
        monkeypatch.setenv("GEMINI_CLI_TRUST_WORKSPACE", value)
        env = {}

    result = GeminiCLIExecutor().dispatch(make_task(tmp_path, subprocess_env=env))

    assert result.success is True
    info = json.loads(record.read_text(encoding="utf-8"))
    assert info["has_trust_workspace"] is True
    assert info["trust_workspace"] == value


def test_existing_system_file_is_not_hidden_from_the_cli(tmp_path, bin_dir, monkeypatch):
    record = tmp_path / "info.json"
    _install_settings_recording_gemini(bin_dir, record, stdout=json.dumps(OK_PAYLOAD))
    system_file = write_settings(tmp_path / "system", {})
    for module in (gemini_auth_preflight, gemini_cli):
        monkeypatch.setattr(module, "default_system_settings_path", lambda: str(system_file))

    assert GeminiCLIExecutor().dispatch(make_task(tmp_path)).success is True
    assert json.loads(record.read_text())["settings_path"] is None


def test_each_dispatch_gets_its_own_settings_path(tmp_path, bin_dir):
    log = tmp_path / "paths.log"
    script = bin_dir / "gemini"
    script.write_text(
        f"""#!{sys.executable}
import os, sys, time
with open({str(log)!r}, "a") as fh:
    print(os.environ["GEMINI_CLI_SYSTEM_SETTINGS_PATH"], file=fh)
time.sleep(0.2)
sys.stdout.write({json.dumps(OK_PAYLOAD)!r})
"""
    )
    script.chmod(0o755)
    executor = GeminiCLIExecutor()
    task = make_task(tmp_path)

    results = [executor.dispatch(task), executor.dispatch(task)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results += list(pool.map(executor.dispatch, [task] * 4))

    assert [r.success for r in results] == [True] * 6
    paths = log.read_text().splitlines()
    assert len(set(paths)) == len(paths) == 6
    assert not any(Path(path).parent.exists() for path in paths)

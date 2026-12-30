"""scripts/verify.sh: what it runs, and that it fails when it should.

The end-to-end tests copy the real scripts into a small throwaway repo with
stub checks, so they exercise the real entry point without running the suite
from inside itself.
"""

from __future__ import annotations

import errno
import fcntl
import importlib.util
import itertools
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from dontpanic_orchestrate.tests._fixture_git import disable_fixture_signing
from dontpanic_orchestrate.tests._timing import SUBPROCESS_SECONDS, wait_until

REPO_ROOT = Path(__file__).resolve().parents[3]
VERIFY = REPO_ROOT / "scripts" / "verify.sh"
TESTS = "scripts/dontpanic_orchestrate/tests"

_spec = importlib.util.spec_from_file_location(
    "verify_checks", REPO_ROOT / "scripts" / "verify_checks.py"
)
assert _spec and _spec.loader
verify = importlib.util.module_from_spec(_spec)
sys.modules["verify_checks"] = verify  # dataclasses look the module up by name
_spec.loader.exec_module(verify)


# ── the script itself ──────────────────────────────────────────────────────


def test_syntax_mode_and_help():
    subprocess.run(["bash", "-n", str(VERIFY)], check=True, timeout=SUBPROCESS_SECONDS)
    assert os.access(VERIFY, os.X_OK)
    proc = subprocess.run(
        [str(VERIFY), "--help"], capture_output=True, text=True, timeout=SUBPROCESS_SECONDS
    )
    assert proc.returncode == 0, proc.stderr
    for option in ("--fast", "--shards", "--json"):
        assert option in proc.stdout


@pytest.mark.parametrize("args", [["--shards", "0"], ["--shards", "x"], ["--nope"]])
def test_bad_usage_exits_2(args, capsys):
    with pytest.raises(SystemExit) as stop:
        verify.parse_args(args)
    assert stop.value.code == 2


def test_full_mode_covers_the_gating_ci_steps():
    """If a gating step in ci.yml changes, this harness has to change with it."""
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    source = (REPO_ROOT / "scripts" / "verify_checks.py").read_text(encoding="utf-8")
    assert verify.SCHEMA_IMPORTS in ci
    assert f"PYTHONPATH={verify.SCHEMAS}" in ci
    assert f"PYTHONPATH=scripts pytest {verify.TESTS}/ -q" in ci
    assert "python scripts/dontpanic_doctor.py --skip-auth" in ci
    assert "bash scripts/run-eval-suite.sh regression" in ci
    assert "python3 scripts/sanitization_check.py" in ci
    assert "bash -n scripts/bootstrap.sh" in ci
    assert '"bash", "-n", "scripts/bootstrap.sh"' in source
    for script in ("dontpanic_doctor.py", "run-eval-suite.sh", "sanitization_check.py"):
        assert f'"scripts/{script}"' in source


# ── sharding and selection ─────────────────────────────────────────────────


@pytest.mark.parametrize("count", [1, 3, 8, 5000])
def test_every_test_file_lands_in_exactly_one_shard(count):
    files = verify.test_files()
    assert f"{TESTS}/{Path(__file__).name}" in files
    shards = verify.make_shards(files, count, verify.load_timings())
    assert Counter(f for shard in shards for f in shard) == Counter(files)
    assert all(shards) and len(shards) <= count


def test_files_are_found_by_both_names_pytest_collects(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    (tmp_path / TESTS / "nested").mkdir(parents=True)
    found = ["b_test.py", "nested/a_test.py", "test_c.py", "test_d_test.py"]  # the last by both
    for name in (*found, "helper.py", "latest.py", "conftest.py"):
        (tmp_path / TESTS / name).write_text("")
    assert verify.test_files() == [f"{TESTS}/{name}" for name in found]


def test_shards_are_balanced_by_recorded_time():
    timings = {"slow": 9.0, "a": 3.0, "b": 3.0, "c": 3.0}
    assert verify.make_shards(timings, 2, timings) == [["slow"], ["a", "b", "c"]]


def test_shards_without_timings_have_equal_file_counts():
    files = [f"test_{i:02}.py" for i in range(10)]
    assert sorted(map(len, verify.make_shards(files, 4, {}))) == [2, 2, 3, 3]


@pytest.mark.parametrize("content", [None, "not json", "[1]", '{"a": "x"}'])
def test_an_unusable_timings_file_is_ignored(tmp_path, monkeypatch, content):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    if content is not None:
        (tmp_path / "scripts").mkdir()
        (tmp_path / verify.TIMINGS).write_text(content)
    assert verify.load_timings() == {}


def test_fast_mode_leaves_out_only_slow_unrelated_files(tmp_path, monkeypatch):
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    contents = {
        "test_quick.py": "",
        "test_unrecorded.py": "",
        "test_slow_related.py": "from pkg import widget\n",
        "test_slow_edited.py": "",
        "test_slow_other.py": "import widgets\n",
    }
    for name, text in contents.items():
        (tmp_path / name).write_text(text)
    timings = {name: 5.0 for name in contents if "slow" in name} | {"test_quick.py": 0.5}
    chosen, note = verify.fast_tests(
        sorted(contents), timings, ["src/widget.py", "test_slow_edited.py"]
    )
    assert set(contents) - set(chosen) == {"test_slow_other.py"}
    assert "1 slow left to full mode" in note


# ── end to end, in a throwaway repo ────────────────────────────────────────


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    files = {
        f"{TESTS}/test_one.py": "def test_one():\n    assert True\n",
        f"{TESTS}/test_two.py": "def test_two():\n    assert True\n",
        f"{TESTS}/test_slow.py": "def test_slow():\n    assert True\n",
        "scripts/verify_timings.json": json.dumps({f"{TESTS}/test_slow.py": 60}),
        "scripts/dontpanic_doctor.py": "import sys\n\nassert sys.argv[1:] == ['--skip-auth']\n",
        "scripts/run-eval-suite.sh": '[ "$1" = regression ]\n',
        "scripts/sanitization_check.py": "",
        "scripts/bootstrap.sh": "exit 1\n",  # only its syntax is checked
        # Two problems that are already on the base branch.
        "scripts/legacy.py": "import os\nx = {  'a':1 }\n",
        ".gitignore": "__pycache__/\n.ruff_cache/\n",
        "pyproject.toml": '[tool.ruff.lint]\nselect = ["F"]\n',
    }
    for name in ("plan", "features", "audit", "environments", "signoff"):
        files[f"claude/shared/schemas/v1.0/models/{name}_model.py"] = ""
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
    for name in ("verify.sh", "verify_checks.py"):
        shutil.copy2(REPO_ROOT / "scripts" / name, root / "scripts" / name)

    subprocess.run(["git", "init", "-q", str(root)], check=True)
    disable_fixture_signing(root)
    for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
        subprocess.run(["git", "-C", str(root), "config", key, value], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True
    )
    return root


@pytest.fixture
def command_env(tmp_path):
    """PATH finds this interpreter as python3, and HOME holds no timing tool."""
    shim = tmp_path / "bin" / "python3"
    shim.parent.mkdir()
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    shim.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SILEX_", "VERIFY_"))}
    env["PATH"] = f"{shim.parent}{os.pathsep}{env['PATH']}"
    env["HOME"] = str(tmp_path / "home")
    env["TMPDIR"] = str(tmp_path / "tmp")  # verify.sh keeps its logs there
    (tmp_path / "tmp").mkdir()
    return env


@pytest.fixture
def run(repo, command_env, tmp_path):
    def _run(*args: str, **env: str):
        report = tmp_path / "out" / "report.json"
        proc = subprocess.run(
            [str(repo / "scripts" / "verify.sh"), "--shards", "2", "--json", str(report), *args],
            cwd=tmp_path,  # not the repo root: the script has to find it
            env={**command_env, **env},
            capture_output=True,
            text=True,
            timeout=SUBPROCESS_SECONDS,
        )
        data = json.loads(report.read_text())
        assert data["exit_code"] == proc.returncode
        return proc, data, {c["name"]: c["exit_code"] for c in data["checks"]}

    return _run


def _timing_tool(path: Path, exit_code: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'#!/bin/sh\necho "$@" >> "{path}.calls"\nexit {exit_code}\n')
    path.chmod(0o755)
    return path


BROKEN = 'def test_it():\n    assert 0, "it-is-broken"\n'


def test_full_run_passes_and_reports_every_check(run, repo, tmp_path):
    tool = _timing_tool(tmp_path / "phase-time")
    proc, data, codes = run(
        SILEX_PHASE_TIME_BIN=str(tool), SILEX_PHASE_ISSUE="151", SILEX_PHASE_ROUND="2"
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert codes == dict.fromkeys(
        [
            "ruff check",
            "ruff format --check",
            "bootstrap syntax",
            "schema-imports",
            "doctor --skip-auth",
            "eval regression",
            "sanitization",
            "pytest 1/2",
            "pytest 2/2",
        ],
        0,
    )
    for check in data["checks"]:
        line = next(li for li in proc.stdout.splitlines() if check["name"] in li)
        assert "PASS" in line and "exit 0" in line
        assert check["duration_s"] >= 0
    assert "verify (full): PASS" in proc.stdout and "9 of 9" in proc.stdout

    recorded = Path(f"{tool}.calls").read_text().split()
    duration = recorded.pop(recorded.index("--duration") + 1)
    assert float(duration) > 0
    assert " ".join(recorded) == (
        "record --repo DontPanic --issue 151 --round 2 --phase verify --duration --exit-code 0"
    )
    left = subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True
    )
    assert left.stdout == "", "verify.sh left files in the repo"


@pytest.mark.parametrize(
    ("text", "code", "output"),
    [
        pytest.param(BROKEN, 1, "it-is-broken", id="a test fails"),
        pytest.param("", 5, "no tests ran", id="no tests in the shard"),
    ],
)
def test_one_failing_shard_fails_the_run_and_the_rest_still_runs(run, repo, text, code, output):
    (repo / TESTS / "test_slow.py").write_text(text)  # its recorded time gives it its own shard
    proc, _, codes = run()
    assert proc.returncode == 1
    assert sorted(c for name, c in codes.items() if "pytest" in name) == [0, code]
    assert [c for name, c in codes.items() if "pytest" not in name] == [0] * 7
    assert output in proc.stdout and "verify (full): FAIL" in proc.stdout


@pytest.mark.parametrize(
    "env", [{"PYTEST_ADDOPTS": "--collect-only"}, {"PYTEST_PLUGINS": "no_such_plugin"}], ids=str
)
def test_inherited_pytest_options_are_ignored(run, repo, env):
    """The first would make a failing shard pass, the second a passing one fail."""
    (repo / TESTS / "test_two.py").write_text(BROKEN)
    proc, _, codes = run("--fast", **env)
    assert proc.returncode == 1
    assert sorted(code for name, code in codes.items() if "pytest" in name) == [0, 1]
    assert "it-is-broken" in proc.stdout


@pytest.mark.parametrize(
    "switch",
    ["DONTPANIC_SNAPSHOT_UPDATE", "DONTPANIC_REGEN_FIXTURES", "DONTPANIC_REGEN_CHANNELS"],
)
def test_inherited_regeneration_switches_are_ignored(run, repo, switch):
    """With one set, a test rewrites its committed expectation and then agrees with it."""
    expected = repo / TESTS / "expected.txt"
    expected.write_text("old")
    (repo / TESTS / "test_two.py").write_text(
        "import os\nimport pathlib\n\n\ndef test_two():\n"
        '    expected = pathlib.Path(__file__).with_name("expected.txt")\n'
        f'    if os.environ.get("{switch}"):\n'
        '        expected.write_text("new")\n'
        '    assert expected.read_text() == "new"\n'
    )
    proc, _, codes = run("--fast", **{switch: "1"})
    assert expected.read_text() == "old", "the gate rewrote a committed expectation"
    assert proc.returncode == 1
    assert sorted(code for name, code in codes.items() if "pytest" in name) == [0, 1]


def test_other_variables_with_regen_in_their_name_are_kept(monkeypatch):
    monkeypatch.setenv("OTHER_REGEN_KEY", "1")
    kept = verify.check_env().get("OTHER_REGEN_KEY")
    assert kept == "1"


@pytest.mark.parametrize(
    ("path", "text", "check"),
    [
        ("scripts/bootstrap.sh", "if true; then\n", "bootstrap syntax"),
        ("scripts/dontpanic_doctor.py", "raise SystemExit(3)\n", "doctor --skip-auth"),
        ("scripts/run-eval-suite.sh", "exit 4\n", "eval regression"),
        ("scripts/sanitization_check.py", "raise SystemExit(5)\n", "sanitization"),
        (
            "claude/shared/schemas/v1.0/models/plan_model.py",
            "raise ImportError\n",
            "schema-imports",
        ),
    ],
)
def test_any_failing_ci_check_fails_the_run(run, repo, path, text, check):
    (repo / path).write_text(text)
    proc, _, codes = run()
    assert proc.returncode == 1
    assert [name for name, code in codes.items() if code] == [check]


def test_ruff_fails_on_new_problems_only(run, repo):
    legacy = repo / "scripts" / "legacy.py"
    legacy.write_text(legacy.read_text() + "y = 1\n")
    proc, _, codes = run("--fast")
    assert proc.returncode == 0, proc.stdout
    assert "1 older finding(s)" in proc.stdout and "1 already unformatted" in proc.stdout

    legacy.write_text("import sys\n" + legacy.read_text())
    (repo / "scripts" / "new.py").write_text("x = {  'a':1 }\n")  # untracked counts too
    proc, _, codes = run("--fast")
    assert proc.returncode == 1
    assert [name for name, code in codes.items() if code] == ["ruff check", "ruff format --check"]
    assert "scripts/legacy.py:1: F401" in proc.stdout
    assert "1 new, 1 older finding(s)" in proc.stdout
    assert "scripts/new.py: run `ruff format" in proc.stdout
    assert "scripts/legacy.py: run `ruff format" not in proc.stdout


def test_ruff_fails_when_a_legacy_file_swaps_one_problem_for_another(run, repo):
    """As many findings as before, and the file was never formatted: still new."""
    legacy = repo / "scripts" / "legacy.py"
    legacy.write_text(legacy.read_text().replace("import os", "import re") + "y = {  'b':2 }\n")
    proc, _, codes = run("--fast")
    assert proc.returncode == 1
    assert [name for name, code in codes.items() if code] == ["ruff check", "ruff format --check"]
    assert "scripts/legacy.py:1: F401" in proc.stdout
    # Line 3 is new. Line 2 needs a blank line after the import this change edits.
    assert "scripts/legacy.py: run `ruff format scripts/legacy.py` (line 2, 3)" in proc.stdout


@pytest.fixture
def compare(repo, monkeypatch):
    """Commit one text, replace it with another, and compare the two."""
    monkeypatch.setattr(verify, "ROOT", repo)

    def _compare(before: str, after: str, path: str = "scripts/legacy.py"):
        (repo / "scripts" / "legacy.py").write_text(before)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-qam", "before", "--allow-empty"], check=True
        )
        if path != "scripts/legacy.py":
            subprocess.run(["git", "-C", str(repo), "mv", "scripts/legacy.py", path], check=True)
        (repo / path).write_text(after)
        changed = verify.changed_files("HEAD")
        assert changed == {path: "scripts/legacy.py"}
        return changed[path]

    return _compare


FUNCTION = "def f():\n    return 1\n"

# Two lines are fixed at the top, and the same two are added at the bottom. The
# longest run of equal text pairs those, but git shows them as removed and added.
BAD_PAIR = "x  = 1\nprint(missing)\n"
MOVED_BEFORE = f"{BAD_PAIR}a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n"
MOVED_AFTER = f"x = 1\nprint(x)\na = 1\nb = 20\nc = 3\nd = 40\ne = 5\n{BAD_PAIR}"


@pytest.mark.parametrize(
    ("before", "after", "new", "older"),
    [
        pytest.param("print(old)\n", "print(new)\n", ["1 F821"], 0, id="same line"),
        pytest.param(
            "a = 1\nprint(old)\nb = 2\nc = 3\n",
            "a = 1\nb = 2\nc = 3\nprint(new)\n",
            ["4 F821"],
            0,
            id="one fixed, one added elsewhere",
        ),
        pytest.param(
            "x = 1\nprint(x, y)\n",
            "y = 1\nprint(x, y)\n",
            ["2 F821"],
            0,
            id="other name, same line",
        ),
        pytest.param(
            "print(gone)\n",
            "print(gone)\nprint(gone)\n",
            ["2 F821"],
            1,
            id="an identical second one",
        ),
        pytest.param(
            "import os\n\nprint(os)\n",
            "import os\n",
            ["1 F401"],
            0,
            id="caused by a line elsewhere",
        ),
        pytest.param("print(gone)\n", "print(gone, 1)\n", ["1 F821"], 0, id="on an edited line"),
        pytest.param(
            "import os\nprint(gone)\n",
            "a = 1\nimport os\nb = 2\nprint(gone)\nc = 3\n",
            [],
            2,
            id="untouched, on other line numbers",
        ),
        pytest.param(
            f"{FUNCTION}{FUNCTION}",
            f"a = 1\n{FUNCTION}{FUNCTION}",
            [],
            1,
            id="untouched, message names a line that moved",
        ),
        pytest.param(MOVED_BEFORE, MOVED_AFTER, ["9 F821"], 0, id="fixed, then added elsewhere"),
    ],
)
def test_lint_exempts_only_findings_on_untouched_lines(compare, before, after, new, older):
    old_path = compare(before, after)
    findings, count = verify.new_findings("scripts/legacy.py", "HEAD", old_path)
    assert [f"{f['location']['row']} {f['code']}" for f in findings] == new
    assert count == older


def test_lint_finding_covers_every_line_of_its_range(compare, repo):
    """An unsorted import block is one finding, reported on its first line."""
    (repo / "pyproject.toml").write_text('[tool.ruff.lint]\nselect = ["I"]\n')
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "config"], check=True)
    before = "import sys\nimport os\n\nx = 1\n"
    old_path = compare(before, before.replace("x = 1", "x = 2"))
    assert verify.new_findings("scripts/legacy.py", "HEAD", old_path)[1] == 1
    old_path = compare(before, before.replace("import os", "import os\nimport abc"))
    assert [f["code"] for f in verify.new_findings("scripts/legacy.py", "HEAD", old_path)[0]] == [
        "I001"
    ]


LEGACY = "x = {  'a':1 }\n"
CROWDED = "def f():\n    return 1\n\ndef g():\n    return 2\n"  # one blank line, not two
WRAPPED = 'x = "a" + \\\n"""\nb\n"""\n'  # formatting adds parentheses: two separate edits


@pytest.mark.parametrize(
    ("before", "after", "rows"),
    [
        pytest.param(
            f"{LEGACY}a = 1\nb = 2\n",
            f"{LEGACY}a = 1\ny = {{  'b':2 }}\nb = 2\n",
            [3],
            id="line added in a legacy file",
        ),
        pytest.param(
            f"{LEGACY}a = 1\n", f"{LEGACY}a  =  1\n", [2], id="line edited in a legacy file"
        ),
        pytest.param(LEGACY, LEGACY.replace("1", "2"), [1], id="legacy line edited, not formatted"),
        pytest.param(LEGACY, 'x = {"a": 2}\n', [], id="legacy line edited and formatted"),
        pytest.param("a = 1\n", LEGACY, [1], id="formatted file"),
        pytest.param(
            f"{LEGACY}\n\ndef f():\n    return 1\n\n\na = 1\n",
            f"{LEGACY}\n\ndef f():\n    return 1\n\na = 1\n",
            [7],
            id="blank line removed in a legacy file",
        ),
        pytest.param(
            f"{LEGACY}# fmt: off\ny = {{  'b':2 }}\n",
            f"{LEGACY}y = {{  'b':2 }}\n",
            [2],
            id="formatter switched back on",
        ),
        pytest.param(
            LEGACY, f"a = 1\n{LEGACY}b = 2\n", [], id="untouched line, good lines around it"
        ),
        pytest.param(
            LEGACY * 3,
            f"{LEGACY}a = 1\n{LEGACY}b = 2\n",
            [],
            id="good lines between untouched ones",
        ),
        pytest.param(
            LEGACY * 3,
            f"{LEGACY}{LEGACY.replace('1', '2')}{LEGACY}",
            [2],
            id="one of several edited",
        ),
        pytest.param(CROWDED, f"a = 1\n\n\n{CROWDED}", [], id="untouched spacing"),
        pytest.param(
            CROWDED,
            CROWDED.replace("\n\n", "\n\n\ndef new():\n    return 3\n\n\n"),
            [],
            id="good function added where the spacing was wrong",
        ),
        pytest.param(
            CROWDED,
            CROWDED.replace("\n\n", "\n\ndef new():\n    return 3\n\n"),
            [3, 7],
            id="crowded function added where the spacing was wrong",
        ),
        pytest.param(
            WRAPPED, f"{WRAPPED}a = 1\n", [], id="untouched statement that needs two edits"
        ),
        pytest.param(
            WRAPPED,
            WRAPPED.replace('b\n"""', 'b\n""".strip()'),
            [1, 4],
            id="half of a statement that needs two edits",
        ),
        pytest.param(MOVED_BEFORE, MOVED_AFTER, [8], id="fixed, then added elsewhere"),
        pytest.param("x  = 1\n#bad\n", "x = 1\n#bad\n", [], id="untouched comment below a fix"),
        pytest.param("x  = 1\n#bad\n", "x  = 1\n#worse\n", [2], id="comment edited"),
        pytest.param(
            "if a:\n    x  = 1\nelse :\n    x = 2\n",
            "if a:\n    x = 1\nelse :\n    x = 2\n",
            [],
            id="untouched else below a fix",
        ),
        pytest.param(
            f'"""\nDoc.\n"""\na = 1\nb = 2\n{LEGACY}',
            f'"""\nDoc.\n"""\n\na = 1\nb = 2\n{LEGACY}',
            [],
            id="blank line added after a docstring",
        ),
    ],
)
def test_format_exempts_only_untouched_lines(compare, before, after, rows):
    old_path = compare(before, after)
    assert verify.new_format_rows("scripts/legacy.py", "HEAD", old_path)[0] == rows


# The new lines are 2 and 3 by default. Without the indent heuristic they are 3 and 4.
SLID_BEFORE = "def f():\n    print( gone )\n    return 1\n"
SLID_AFTER = "def f():\n    print( gone )\n    gone = 1\n    print( gone )\n    return 1\n"


@pytest.mark.parametrize(
    ("config", "attributes", "env"),
    [
        ({}, "", {}),
        ({"diff.indentHeuristic": "true"}, "", {}),
        ({"diff.indentHeuristic": "false"}, "", {}),
        ({"diff.algorithm": "histogram"}, "", {}),
        ({"diff.algorithm": "patience"}, "", {}),
        ({"diff.context": "9"}, "", {}),
        ({"diff.interHunkContext": "9"}, "", {}),
        ({"diff.external": "false"}, "", {}),
        ({"color.ui": "always"}, "", {}),
        ({"core.attributesFile": ".gitattributes"}, "*.py -diff\n", {}),
        ({}, "* -diff\n", {}),
        ({"diff.custom.textconv": "echo"}, "* diff=custom\n", {}),
        ({"diff.custom.algorithm": "histogram"}, "* diff=custom\n", {}),
        ({}, "", {"GIT_EXTERNAL_DIFF": "false"}),
        (
            {},
            "",
            {
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "diff.indentHeuristic",
                "GIT_CONFIG_VALUE_0": "false",
                "GIT_CONFIG_KEY_1": "diff.algorithm",
                "GIT_CONFIG_VALUE_1": "histogram",
            },
        ),
    ],
    ids=str,
)
def test_git_settings_do_not_change_what_is_exempt(
    compare, repo, monkeypatch, config, attributes, env
):
    old_path = compare(f"{MOVED_BEFORE}\n\n{SLID_BEFORE}", f"{MOVED_AFTER}\n\n{SLID_AFTER}")
    for key, value in config.items():
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True)
    (repo / ".gitattributes").write_text(attributes)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    # Even a temporary directory inside the repository does not pick them up.
    monkeypatch.setattr(tempfile, "tempdir", str(repo))
    findings, older = verify.new_findings("scripts/legacy.py", "HEAD", old_path)
    assert [f"{f['location']['row']} {f['code']}" for f in findings] == ["9 F821", "13 F821"]
    assert older == 0
    assert verify.new_format_rows("scripts/legacy.py", "HEAD", old_path) == ([8, 13], True)


@pytest.mark.parametrize("script", ["exit 128", "exit 1"])
def test_a_failing_git_diff_is_an_error(tmp_path, monkeypatch, script):
    """Not a file without changes, in which every problem would be exempt."""
    (tmp_path / "git").write_text(f"#!/bin/sh\n{script}\n")
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(RuntimeError, match="git diff failed"):
        verify._line_map(b"a\n", b"b\n")


@pytest.mark.parametrize(("stored", "checked_out"), [("\n", "\r\n"), ("\r\n", "\n")])
def test_line_endings_of_the_checkout_do_not_matter(compare, stored, checked_out):
    before = f"{LEGACY}print(gone)\n"
    after = f"{before}a = 1\nprint(new)\nb  = 1\n"
    old_path = compare(before.replace("\n", stored), after.replace("\n", checked_out))
    findings, older = verify.new_findings("scripts/legacy.py", "HEAD", old_path)
    assert [f["location"]["row"] for f in findings] == [4] and older == 1
    assert verify.new_format_rows("scripts/legacy.py", "HEAD", old_path) == ([5], True)


def test_one_line_with_another_ending_is_the_only_new_problem(compare):
    before = f"{LEGACY}print(gone)\n"
    old_path = compare(before, f"{before}a = 1\r\n")
    assert verify.new_findings("scripts/legacy.py", "HEAD", old_path) == ([], 1)
    assert verify.new_format_rows("scripts/legacy.py", "HEAD", old_path) == ([3], True)


def test_a_file_that_git_takes_for_binary_is_compared_by_line(compare):
    old_path = compare("# \0\nprint(gone)\n", "# \0\na = 1\nprint(gone)\nprint(new)\n")
    findings, older = verify.new_findings("scripts/legacy.py", "HEAD", old_path)
    assert [f["location"]["row"] for f in findings] == [4] and older == 1


def test_a_lone_carriage_return_exempts_nothing(compare):
    """Ruff ends a line there and git does not, so their line numbers differ."""
    before = "s = 1\ry = 2\nprint(gone)\n"
    old_path = compare(before, f"{before}a = 1\n")
    findings, older = verify.new_findings("scripts/legacy.py", "HEAD", old_path)
    assert [f["location"]["row"] for f in findings] == [3] and older == 0


def test_a_renamed_file_keeps_its_older_problems(compare):
    before = f"import os\n\n{LEGACY}" + "".join(f"a{i} = {i}\n" for i in range(20))
    path = "scripts/renamed.py"
    old_path = compare(before, f"{before}print(new)\nz  =  1\n", path)
    findings, older = verify.new_findings(path, "HEAD", old_path)
    assert [f["code"] for f in findings] == ["F821"] and older == 1
    assert verify.new_format_rows(path, "HEAD", old_path) == ([25], True)


@pytest.mark.parametrize(("key", "value"), [("diff.renameLimit", "1"), ("diff.renames", "false")])
def test_git_settings_do_not_change_which_files_are_renamed(repo, monkeypatch, key, value):
    monkeypatch.setattr(verify, "ROOT", repo)
    git = ["git", "-C", str(repo)]
    texts = {name: "".join(f"{name}{i} = {i}\n" for i in range(20)) for name in "ab"}
    for name, text in texts.items():
        (repo / f"{name}.py").write_text(text)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "two files"], check=True)
    for name, text in texts.items():
        subprocess.run([*git, "mv", f"{name}.py", f"new_{name}.py"], check=True)
        (repo / f"new_{name}.py").write_text(f"{text}z = 1\n")
    subprocess.run([*git, "config", key, value], check=True)
    assert verify.changed_files("HEAD") == {"new_a.py": "a.py", "new_b.py": "b.py"}


@pytest.mark.parametrize("mode", [[], ["--fast"]])
def test_no_test_files_fails_the_run(run, repo, mode):
    for path in (repo / TESTS).glob("test_*.py"):
        path.unlink()
    proc, _, codes = run(*mode)
    assert proc.returncode == 1
    assert [name for name, code in codes.items() if code] == ["pytest"]
    assert "no test files to run" in proc.stdout and "FAIL" in proc.stdout


@pytest.mark.parametrize("mode", [[], ["--fast"]])
def test_a_failing_file_with_the_other_test_name_fails_the_run(run, repo, mode):
    (repo / TESTS / "broken_test.py").write_text(BROKEN)
    proc, _, codes = run(*mode)
    assert proc.returncode == 1
    assert sorted(code for name, code in codes.items() if "pytest" in name) == [0, 1]
    assert "it-is-broken" in proc.stdout


def test_an_unknown_base_fails_instead_of_skipping_lint(run):
    proc, _, codes = run("--fast", VERIFY_BASE="origin/gone")
    assert proc.returncode == 1
    assert codes["ruff check"] == codes["ruff format --check"] == 1
    assert "cannot find origin/gone" in proc.stdout


@pytest.mark.parametrize("mode", [[], ["--fast"]])
def test_a_failure_to_list_the_changed_files_is_reported(run, repo, mode):
    """Git still finds the base, but not what changed since. The other checks go on."""
    (repo / ".git" / "index").write_bytes(b"corrupt")
    proc, data, codes = run(*mode)
    assert proc.returncode == 1 and data["passed"] is False
    failed = [name for name, code in codes.items() if code]
    assert failed == ["changed files", "ruff check", "ruff format --check"]
    assert codes["pytest 1/2"] == codes["pytest 2/2"] == 0
    assert "index file" in proc.stdout, "what git said is missing"
    assert f"verify ({data['mode']}): FAIL" in proc.stdout
    assert ("changed files unknown" in proc.stdout) == bool(mode)
    assert "Traceback" not in proc.stderr


def test_fast_mode_runs_lint_and_a_subset(run):
    proc, data, codes = run("--fast")
    assert proc.returncode == 0, proc.stdout
    assert data["mode"] == "fast"
    assert set(codes) == {"ruff check", "ruff format --check", "pytest 1/2", "pytest 2/2"}
    assert "2 of 3 test files" in proc.stdout


@pytest.mark.parametrize("kind", ["fails", "not executable", "missing"])
def test_the_timing_hook_never_changes_the_result(run, tmp_path, kind):
    tool = tmp_path / "phase-time"
    if kind != "missing":
        _timing_tool(tool, exit_code=9)
    if kind == "not executable":
        tool.chmod(0o644)
    default = _timing_tool(tmp_path / "home" / "silex" / "forge" / "bin" / "silex-phase-time")
    proc, _, _ = run("--fast", SILEX_PHASE_TIME_BIN=str(tool))
    assert proc.returncode == 0, proc.stdout
    assert "phase" not in proc.stdout + proc.stderr
    # An unusable override falls back to the default location.
    assert Path(f"{tool}.calls").exists() == (kind == "fails")
    assert Path(f"{default}.calls").exists() == (kind != "fails")


def _process(running: Path, name: str, body: str = "") -> str:
    """Code of a process that holds a lock on ``running/name`` for as long as it lives.

    After ``body`` it stays until that directory is gone. A test can so tell whether it
    lives, and end it, without its process id, which may belong to another one by then.
    """
    return (
        "import fcntl, pathlib, signal, subprocess, sys, time\n"
        f"running = pathlib.Path({str(running)!r})\n"
        f"lock = (running / {name!r}).open('w')\n"
        "fcntl.flock(lock, fcntl.LOCK_EX)\n"
        f"{body}"
        "print('ready', file=lock, flush=True)\n"
        "end = time.monotonic() + 600\n"
        "while running.exists() and time.monotonic() < end: time.sleep(0.05)\n"
    )


def _starts(running: Path, name: str, body: str = "") -> str:
    """Code that starts such a process and goes on when it is ready."""
    return (
        "import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {_process(running, name, body)!r}])\n"
        f"ready = pathlib.Path({str(running / name)!r})\n"
        "while not ready.exists() or not ready.stat().st_size: time.sleep(0.02)\n"
    )


IGNORES_SIGTERM = "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"


@pytest.fixture
def running(tmp_path):
    """Where those locks are. What is left of the processes ends with the directory."""
    path = tmp_path / "running"
    path.mkdir()
    yield path
    if path.exists():
        path.rename(tmp_path / "ended")


def _ready(running: Path) -> set[str]:
    return {path.name for path in running.iterdir() if path.stat().st_size}


def _alive(running: Path) -> set[str]:
    alive = set()
    for path in running.iterdir():
        with path.open() as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                alive.add(path.name)
    return alive


def _start_verify(repo: Path, env: dict[str, str], handler: signal.Handlers) -> subprocess.Popen:
    """Children inherit ignored signals, and a test run in the background has some."""

    def set_signals() -> None:
        for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGQUIT, signal.SIGCHLD):
            signal.signal(signum, handler)

    return subprocess.Popen(
        [str(repo / "scripts" / "verify.sh"), "--fast"],
        env=env,
        stdout=subprocess.DEVNULL,
        preexec_fn=set_signals,
    )


@pytest.mark.parametrize(
    ("signum", "exit_code", "stubborn"),
    [
        pytest.param(signal.SIGTERM, 143, False, id="terminated"),
        pytest.param(signal.SIGINT, -signal.SIGINT, False, id="interrupted"),
        pytest.param(signal.SIGHUP, 129, False, id="terminal closed"),
        pytest.param(signal.SIGQUIT, 131, False, id="quit"),
        pytest.param(signal.SIGTERM, 143, True, id="child ignores SIGTERM, more signals"),
    ],
)
def test_stopping_verify_stops_everything_its_shards_started(
    repo, command_env, running, signum, exit_code, stubborn
):
    body = _starts(running, "child", IGNORES_SIGTERM if stubborn else "")
    (repo / TESTS / "test_one.py").write_text(_process(running, "shard", body))
    proc = _start_verify(repo, command_env, signal.SIG_DFL)
    try:
        wait_until(lambda: _ready(running) == {"shard", "child"}, "the shard never started")
        proc.send_signal(signum)
        if stubborn:
            # The shard is gone and its child is not: verify.sh is waiting for the child.
            wait_until(lambda: _alive(running) == {"child"}, "the shard was not stopped")
            for another in (signal.SIGINT, signum, signal.SIGQUIT):
                proc.send_signal(another)
        assert proc.wait(SUBPROCESS_SECONDS) == exit_code
        assert _alive(running) == set(), "verify.sh ended before what it started"
    finally:
        proc.kill()


def test_signals_ignored_from_the_start_stay_ignored(repo, command_env, running):
    """nohup and shells that run a job in the background start it that way.

    Except for SIGCHLD: with that ignored, the exit codes of the shards would be lost.
    """
    (repo / TESTS / "test_one.py").write_text(_process(running, "shard") + "def test_one(): pass\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-qam", "not for lint"], check=True)
    proc = _start_verify(repo, {**command_env, "VERIFY_BASE": "HEAD"}, signal.SIG_IGN)
    try:
        wait_until(lambda: _ready(running) == {"shard"}, "the shard never started")
        for signum in (signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
            proc.send_signal(signum)
        running.rename(running.with_name("ended"))  # the shard can finish now
        assert proc.wait(SUBPROCESS_SECONDS) == 0
    finally:
        proc.kill()


# ── how a job is cleaned up ────────────────────────────────────────────────


@pytest.fixture(params=["waitid", "kqueue"])
def observer(request, monkeypatch):
    """The two ways to see that a job has ended: macOS has no waitid before Python 3.13."""
    if not hasattr(os if request.param == "waitid" else select, request.param):
        pytest.skip(f"no {request.param} here")
    if request.param == "kqueue":
        monkeypatch.delattr(os, "waitid", raising=False)
    return request.param


def _taken(pid: int) -> bool:
    """Whether a process has this id. One that has ended keeps it until it is reaped."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Signals(list):
    """Each signal sent to a group, and whether the id of its leader was still taken."""

    send = staticmethod(os.killpg)

    def killpg(self, group: int, signum: int) -> None:
        self.append((signum, _taken(group)))
        self.send(group, signum)

    def deadly(self) -> list[tuple[int, bool]]:
        return [(signum, taken) for signum, taken in self if signum]


BOTH_WHILE_TAKEN = [(signal.SIGTERM, True), (signal.SIGKILL, True)]


@pytest.fixture
def signals(monkeypatch):
    """Record them. A test can replace ``send``."""
    signals = Signals()
    monkeypatch.setattr(os, "killpg", signals.killpg)
    monkeypatch.setattr(verify, "FINISHED_SECONDS", 0.3)
    return signals


@pytest.fixture
def hasty(monkeypatch):
    """For cleanups that cannot succeed. Others need the time on a busy machine."""
    monkeypatch.setattr(verify, "STOP_SECONDS", 0.3)


@pytest.fixture
def commands(tmp_path):
    """Run Python code as jobs. Returns their results by name."""

    def _commands(**jobs: str) -> dict[str, verify.Result]:
        run = verify.Run(tmp_path)
        run.commands([(k, [sys.executable, "-c", v], dict(os.environ)) for k, v in jobs.items()])
        return {result.name: result for result in run.results}

    return _commands


@pytest.fixture
def unconfirmed(tmp_path, capsys):
    """Check that a job failed because of its cleanup, and that verify.sh says so. The job
    prints its id first."""

    def _unconfirmed(result: verify.Result, reason: str) -> None:
        group = Path(result.log).read_text().split()[0]
        assert result.exit_code != 0
        assert f"process group {group} not confirmed: " in result.detail
        assert reason in result.detail
        line = rf"FAIL  {result.name} .*{re.escape(result.detail)}"
        assert re.search(line, capsys.readouterr().out)
        assert (tmp_path / "tmp").exists(), "something may still use it"

    return _unconfirmed


PRINTS_ID = "import os; print(os.getpid(), flush=True)\n"


def _handle_signals() -> dict[int, object]:
    """Handle them as verify.sh does when it starts."""
    verify.busy = False
    verify.cancelled.clear()
    return {signum: signal.signal(signum, verify.stop) for signum in verify.STOP_SIGNALS}


@pytest.fixture
def stoppable():
    before = _handle_signals()
    yield
    _handle_signals()
    for signum, handler in before.items():
        signal.signal(signum, handler)


def test_a_job_is_seen_to_end_without_being_reaped(observer):
    with subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE) as proc:
        job = verify.Job("job", proc, Path(), 0.0)
        assert job.ask(verify.ended) is False
        proc.stdin.write(b"\n")
        proc.stdin.flush()
        wait_until(lambda: job.ask(verify.ended), "the job was never seen to end")
        assert job.ask(verify.ended) is True  # it had ended before this look began
        assert job.failure == ""
        assert os.waitpid(proc.pid, os.WNOHANG) == (proc.pid, 0)
        proc.returncode = 0


def test_a_job_that_the_system_reaps_is_never_seen_to_end(observer):
    """It is lost. kqueue can tell that it ends just before that, when it still has its id."""
    before = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        for _ in range(30):
            proc = subprocess.Popen(["true"])
            with pytest.raises(ChildProcessError):
                while not verify.ended(proc.pid):
                    pass
            proc.returncode = 0
    finally:
        signal.signal(signal.SIGCHLD, before)


def test_jobs_that_end_at_once_are_not_missed(tmp_path, observer, signals, monkeypatch):
    monkeypatch.setattr(verify, "FINISHED_SECONDS", 0)
    run = verify.Run(tmp_path)
    run.commands([(f"job {i}", ["sh", "-c", f"exit {i % 2}"], {}) for i in range(30)])
    assert {r.name: (r.exit_code, r.detail) for r in run.results} == {
        f"job {i}": (i % 2, "") for i in range(30)
    }


def test_an_ignored_sigchld_does_not_lose_exit_codes(commands, observer, signals):
    """The system would reap the jobs, and other processes could get their ids."""
    before = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    try:
        results = commands(good="", bad="raise SystemExit(3)", killed="import os; os.abort()")
    finally:
        signal.signal(signal.SIGCHLD, before)
    codes = {name: (result.exit_code, result.detail) for name, result in results.items()}
    assert codes == {"good": (0, ""), "bad": (3, ""), "killed": (-signal.SIGABRT, "")}
    assert signals.deadly() == BOTH_WHILE_TAKEN * 3


def test_a_finished_job_leaves_no_process_behind(
    tmp_path, commands, running, observer, monkeypatch
):
    monkeypatch.setattr(verify, "FINISHED_SECONDS", verify.STOP_SECONDS)
    says_so = "signal.signal(signal.SIGTERM, lambda *_: sys.exit(print('cleaned up', file=lock)))\n"
    child = says_so + _starts(running, "grandchild")
    results = commands(job=_starts(running, "child", child) + "sys.exit(3)")
    assert _alive(running) == set()
    assert _ready(running) == {"child", "grandchild"}
    assert "cleaned up" in (running / "child").read_text()
    assert (results["job"].exit_code, results["job"].detail) == (3, "")
    assert not (tmp_path / "tmp").exists()


def test_a_process_that_ignores_sigterm_is_killed_before_its_job_is_reaped(
    commands, running, observer, signals
):
    results = commands(job=_starts(running, "child", IGNORES_SIGTERM))
    assert _alive(running) == set()
    assert (results["job"].exit_code, results["job"].detail) == (0, "")
    assert signals.deadly() == BOTH_WHILE_TAKEN
    assert signals[-1] == (0, False)


@pytest.mark.usefixtures("hasty")
def test_a_group_that_got_the_id_of_a_reaped_job_is_not_signaled(commands, observer, signals):
    def send(group, signum):
        if _taken(group):
            os_killpg(group, signum)

    os_killpg, signals.send = signals.send, send  # once the job is reaped, all signals succeed
    result = commands(job="")["job"]
    assert signals.deadly() == BOTH_WHILE_TAKEN
    assert (0, False) in signals
    assert result.exit_code == 1 and result.detail.endswith("still visible")


@pytest.mark.parametrize("error", [None, PermissionError(errno.EPERM, "")], ids=["Linux", "macOS"])
def test_a_group_of_zombies_is_gone_once_its_job_is_reaped(commands, observer, signals, error):
    """Until then, signals to it succeed on Linux and fail on macOS."""

    def send(group, signum):
        if not _taken(group):
            raise OSError(errno.ESRCH, "")
        if error:
            raise error

    signals.send = send
    result = commands(job="")["job"]
    assert (result.exit_code, result.detail) == (0, "")
    # EPERM is reason enough to stop waiting, but not to leave out SIGKILL.
    assert signals.deadly() == BOTH_WHILE_TAKEN
    assert signals.count((0, True)) == 1 or not error


def _refuse(*_):
    raise OSError(errno.EPERM, "")


def _reaped_by_something_else(pid, _options):
    os_waitpid(pid, 0)
    raise ChildProcessError


def _no_such_process(*_):
    raise OSError(errno.ESRCH, "")


def _too_many_open_files(*_):
    raise OSError(errno.EMFILE, "Too many open files")


os_waitpid, os_waitid = os.waitpid, getattr(os, "waitid", None)


@pytest.mark.usefixtures("hasty")
@pytest.mark.parametrize(
    ("owner", "name", "broken", "reason"),
    [
        pytest.param(Signals, "send", _refuse, "PermissionError", id="not permitted"),
        pytest.param(Signals, "send", lambda *_: None, "still visible", id="no effect"),
        pytest.param(os, "waitpid", lambda *_: (0, 0), "has not ended", id="not reaped in time"),
        pytest.param(os, "waitpid", _reaped_by_something_else, "ChildProcess", id="not its child"),
        pytest.param(os, "waitpid", _no_such_process, "ProcessLookupError", id="no such process"),
    ],
)
def test_a_job_fails_when_its_cleanup_cannot_be_confirmed(
    commands, observer, signals, monkeypatch, unconfirmed, owner, name, broken, reason
):
    monkeypatch.setattr(owner, name, staticmethod(broken) if owner is Signals else broken)
    unconfirmed(commands(job=PRINTS_ID)["job"], reason)


@pytest.mark.parametrize(
    ("at", "code"),
    [
        pytest.param("waitpid", errno.EIO, id="waitpid EIO"),
        pytest.param("waitpid", errno.ECHILD, id="waitpid ECHILD"),
        pytest.param("waitpid", errno.ESRCH, id="waitpid ESRCH"),
        pytest.param((0, False), errno.EIO, id="killpg EIO"),
        # Like EPERM, which is normal for killpg, EACCES is a PermissionError.
        pytest.param((0, False), errno.EACCES, id="killpg EACCES"),
        pytest.param((0, True), errno.EACCES, id="killpg EACCES before reaping"),
        pytest.param((signal.SIGTERM, True), errno.EACCES, id="SIGTERM EACCES"),
        pytest.param((signal.SIGKILL, True), errno.EACCES, id="SIGKILL EACCES"),
    ],
)
def test_one_unexpected_error_during_the_cleanup_of_a_job_fails_it(
    commands, running, observer, signals, monkeypatch, unconfirmed, at, code
):
    """Even though everything after the error shows that the cleanup worked.

    ``at``: the call that fails once. For killpg, the signal and whether the job still has its id.
    """
    errors = [OSError(code, os.strerror(code))]

    def waitpid(pid, options):
        if errors:
            raise errors.pop()
        return os_waitpid(pid, options)

    def send(group, signum):
        if errors and (signum, _taken(group)) == at:
            raise errors.pop()
        os_killpg(group, signum)

    os_killpg = signals.send
    if at == "waitpid":
        monkeypatch.setattr(os, "waitpid", waitpid)
    else:
        signals.send = send
    result = commands(job=PRINTS_ID + _starts(running, "child"))["job"]
    assert not errors and _alive(running) == set()
    assert signals.deadly() == BOTH_WHILE_TAKEN and signals[-1] == (0, False)
    unconfirmed(result, os.strerror(code))


@pytest.fixture
def clock(monkeypatch):
    """The time that verify_checks.py sees. It moves only when a test moves it."""
    clock = SimpleNamespace(now=1000.0, monotonic=lambda: clock.now, sleep=time.sleep)
    monkeypatch.setattr(verify, "time", clock)
    return clock


@pytest.mark.parametrize("before", [None, OSError(errno.EPERM, "")], ids=["visible", "EPERM"])
@pytest.mark.parametrize(
    ("gone_after", "look_takes", "in_time"),
    [
        pytest.param(verify.STOP_SECONDS - 1, 0, True, id="in time"),
        pytest.param(verify.STOP_SECONDS, 0, False, id="gone too late"),
        pytest.param(0, verify.STOP_SECONDS, False, id="seen too late"),
    ],
)
def test_a_group_must_be_seen_to_be_gone_before_the_deadline(
    tmp_path, commands, signals, clock, unconfirmed, before, gone_after, look_takes, in_time
):
    """After its job is reaped, which takes no time here, a group can stay for a while."""
    start = clock.now

    def sleep(seconds):
        time.sleep(0.001)
        if (0, False) in signals:  # reaped
            clock.now += seconds

    def send(group, _signum):
        if _taken(group):
            raise OSError(errno.EPERM, "")  # it has ended
        gone = clock.now >= start + gone_after
        clock.now += look_takes
        if gone:
            raise OSError(errno.ESRCH, "")
        if before:
            raise before

    clock.sleep, signals.send = sleep, send
    result = commands(job=PRINTS_ID)["job"]
    if in_time:
        assert (result.exit_code, result.detail) == (0, "")
        assert not (tmp_path / "tmp").exists()
    else:
        unconfirmed(result, "after the deadline")


def test_a_job_that_cannot_be_observed_is_stopped_and_fails(
    commands, running, signals, monkeypatch
):
    monkeypatch.delattr(os, "waitid", raising=False)
    monkeypatch.setattr(select, "kqueue", _too_many_open_files, raising=False)
    monkeypatch.setattr(select, "kevent", lambda *_, **__: None, raising=False)
    for constant in ("KQ_FILTER_PROC", "KQ_NOTE_EXIT"):
        monkeypatch.setattr(select, constant, 0, raising=False)
    result = commands(job=_process(running, "job"))["job"]
    assert _alive(running) == set()
    assert result.exit_code < 0 and "Too many open files" in result.detail


needs_waitid = pytest.mark.skipif(not os_waitid, reason="needs waitid")


@needs_waitid
@pytest.mark.parametrize("code", [errno.ENOSYS, errno.EIO], ids=["ENOSYS", "EIO"])
@pytest.mark.parametrize("ended", [False, True], ids=["running", "ended"])
def test_a_job_is_stopped_and_fails_when_waitid_stops_working(
    commands, running, signals, monkeypatch, unconfirmed, ended, code
):
    """Only ECHILD tells that something else has reaped the job."""

    def waitid(*args):
        if _ready(running) and (seen or not ended):
            raise OSError(code, os.strerror(code))
        look = os_waitid(*args)
        if look:
            seen.append(look)
        return look

    seen = []
    monkeypatch.setattr(os, "waitid", waitid)
    child = _starts(running, "child", IGNORES_SIGTERM)
    job = child if ended else _process(running, "job", child)
    result = commands(job=PRINTS_ID + job)["job"]
    assert "child" in _ready(running) and _alive(running) == set()
    assert signals.deadly() == BOTH_WHILE_TAKEN and signals[-1] == (0, False)
    unconfirmed(result, os.strerror(code))


@pytest.mark.usefixtures("hasty")
def test_a_job_that_something_else_reaped_is_not_signaled(
    commands, observer, signals, monkeypatch, unconfirmed
):
    def ended(pid):
        if not reaped:
            reaped.append(os_waitpid(pid, 0))
        return look(pid)

    reaped, look = [], verify.ended
    monkeypatch.setattr(verify, "ended", ended)
    signals.send = _no_such_process  # so nothing gets a signal if this test fails
    result = commands(job=PRINTS_ID)["job"]
    assert signals.deadly() == []
    unconfirmed(result, "ended() raised ChildProcessError")


@pytest.mark.usefixtures("hasty")
@pytest.mark.parametrize(("at", "sent"), [(1, []), (2, []), (3, BOTH_WHILE_TAKEN[:1])])
def test_a_job_that_was_lost_once_is_not_signaled_again(
    commands, observer, signals, monkeypatch, unconfirmed, at, sent
):
    """``at``: which of the looks at the job after it has ended is the first after something else
    reaped it. Later ones find a child again, as if another one had got the id."""

    def ended(pid):
        if reaped:
            return True
        seen = look(pid)
        if seen and next(looks) == at:
            reaped.append(os_waitpid(pid, 0))
            return look(pid)
        return seen

    reaped, look, looks = [], verify.ended, itertools.count(1)
    monkeypatch.setattr(verify, "ended", ended)
    signals.send = _no_such_process  # so nothing gets a signal if this test fails
    result = commands(job=PRINTS_ID)["job"]
    assert signals.deadly() == sent
    unconfirmed(result, "ended() raised ChildProcessError")


STARTS_A_GROUP = """
import subprocess, sys
pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE}
other = subprocess.Popen([sys.argv[1]], start_new_session=True, **pipes)
if sys.argv[1] == "true":
    other.stdout.read()  # until it ends
print(other.pid, flush=True)
sys.stdin.read()
print(other.poll())
"""


@pytest.mark.usefixtures("hasty")
@pytest.mark.parametrize(("command", "code"), [("cat", "None"), ("true", "0")])
def test_a_group_that_got_the_id_of_a_lost_job_is_not_signaled(
    tmp_path, observer, signals, command, code
):
    """Its leader, which still runs or has ended, is a child of another process."""
    argv = [sys.executable, "-c", STARTS_A_GROUP, command]
    pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE}
    with subprocess.Popen(argv, text=True, **pipes) as parent:
        lost = SimpleNamespace(pid=int(parent.stdout.readline()), returncode=None)
        run = verify.Run(tmp_path)
        run.finish([verify.Job("job", lost, tmp_path / "log", 0.0)])
        assert parent.communicate()[0].strip() == code, "it got a signal"
    assert signals.deadly() == []
    [result] = run.results
    assert result.exit_code == 1 and "ended() raised ChildProcessError" in result.detail


def test_a_signal_while_a_job_starts_still_stops_it(commands, running, monkeypatch, stoppable):
    started = []

    def popen(*args, **kwargs):
        started.append(start(*args, **kwargs))
        signal.raise_signal(signal.SIGTERM)  # verify has no reference to the job yet
        signal.raise_signal(signal.SIGINT)
        return started[-1]

    start = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", popen)
    with pytest.raises(SystemExit) as stop:
        commands(job=_process(running, "job"), next="")
    assert stop.value.code == 143
    [job] = started
    assert job.returncode is not None, "the job outlived verify.sh"


def test_the_first_signal_decides_the_exit_code_however_late_it_comes(
    tmp_path, signals, stoppable, monkeypatch
):
    """It comes during the cleanup or, in later rounds, at one of the lines after that.
    Once it is noted, another signal comes at each line after the cleanup."""

    def trace(frame, event, _arg):
        if frame.f_code.co_filename != verify.__file__:
            return None
        if event == "line":
            if cleaned:
                lines.append(frame.f_lineno)
            if sent and cleaned:
                signal.raise_signal(signal.SIGHUP)
            elif not sent and (len(lines) == at if at else frame.f_code.co_name == "finish"):
                sent.append(signal.SIGTERM)
                signal.raise_signal(signal.SIGTERM)
        return trace

    monkeypatch.setattr(verify.shutil, "rmtree", lambda *_, **__: cleaned.append(True))
    before, at, sent = sys.gettrace(), 0, [signal.SIGTERM]
    while sent:
        _handle_signals()
        cleaned, sent, lines, code = [], [], [], None
        sys.settrace(trace)
        try:
            verify.Run(tmp_path).commands([("job", ["true"], dict(os.environ))])
        except SystemExit as stop:
            code = stop.code
        finally:
            sys.settrace(before)
        assert cleaned and code == (143 if sent else None), lines
        at += 1
    assert at > 2, "no signal came after the cleanup"


def _start_two(run: verify.Run, running: Path) -> None:
    """Start a job, and then one with a command that is not valid."""
    job = [sys.executable, "-c", _process(running, "job")]
    run.commands([("job", job, dict(os.environ)), ("bad", ["\0"], {})])


def test_a_signal_during_the_cleanup_after_an_error_does_not_cut_it_short(
    tmp_path, running, signals, stoppable
):
    def send(group, signum):
        signal.raise_signal(signal.SIGTERM)
        os_killpg(group, signum)

    os_killpg, signals.send = signals.send, send
    with pytest.raises(SystemExit) as stop:
        _start_two(verify.Run(tmp_path), running)
    assert stop.value.code == 143 and isinstance(stop.value.__context__, ValueError)
    assert _alive(running) == set()
    assert signals.deadly() == BOTH_WHILE_TAKEN and signals[-1] == (0, False)


@pytest.mark.usefixtures("hasty")
@pytest.mark.parametrize("interrupted", [True, False], ids=["after an error", "job finished"])
def test_a_signal_just_before_a_failed_cleanup_is_reported_does_not_hide_it(
    tmp_path, running, signals, stoppable, monkeypatch, capsys, interrupted
):
    def add(result):
        signal.raise_signal(signal.SIGHUP)
        report(result)

    run = verify.Run(tmp_path)
    report = run.add
    monkeypatch.setattr(run, "add", add)
    signals.send = lambda *_: None
    with pytest.raises(SystemExit) as stop:
        if interrupted:
            _start_two(run, running)
        else:
            run.commands([("job", ["true"], dict(os.environ)), ("next", ["true"], {})])
    assert stop.value.code == 129
    assert run.results[0].name == "job" and run.results[0].exit_code == 1
    assert re.search(r"FAIL  job .*process group \d+ not confirmed", capsys.readouterr().out)


@pytest.mark.usefixtures("hasty")
def test_a_signal_takes_effect_when_the_report_cannot_be_printed(
    tmp_path, running, signals, stoppable, monkeypatch
):
    def add(_result):
        signal.raise_signal(signal.SIGTERM)
        raise BrokenPipeError

    run = verify.Run(tmp_path)
    monkeypatch.setattr(run, "add", add)
    signals.send = lambda *_: None
    with pytest.raises(SystemExit) as stop:
        _start_two(run, running)
    assert stop.value.code == 143


def test_a_failed_cleanup_does_not_keep_other_jobs_from_theirs(
    tmp_path, running, signals, monkeypatch, capsys
):
    """The error that led to the cleanup is raised after it."""
    monkeypatch.setattr(verify, "STOP_SECONDS", 2)

    def send(group, signum):
        refused.setdefault("group", group)
        if group == refused["group"]:
            raise OSError(errno.EPERM, "")
        os_killpg(group, signum)

    refused = {}
    os_killpg, signals.send = signals.send, send
    jobs = [
        (name, [sys.executable, "-c", _process(running, name)], dict(os.environ))
        for name in ("first", "second")
    ]
    with pytest.raises(ValueError, match="null byte"):
        verify.Run(tmp_path).commands([*jobs, ("bad", ["\0"], {})])
    assert "second" not in _alive(running)
    [line] = capsys.readouterr().out.splitlines()
    assert "FAIL  first" in line and f"process group {refused['group']} not confirmed" in line

"""scripts/verify.sh: what it runs, and that it fails when it should.

The end-to-end tests copy the real scripts into a small throwaway repo with
stub checks, so they exercise the real entry point without running the suite
from inside itself.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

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


@pytest.mark.parametrize(
    "args", [["--shards", "0"], ["--shards", "x"], ["--nope"], ["--fast", "--update-timings"]]
)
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
    for name in ("verify.sh", "verify_checks.py", "verify_pytest.py"):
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


def test_one_failing_shard_fails_the_run_and_the_rest_still_runs(run, repo):
    (repo / TESTS / "test_two.py").write_text('def test_two():\n    assert 0, "broken-two"\n')
    proc, _, codes = run()
    assert proc.returncode == 1
    assert sorted(code for name, code in codes.items() if "pytest" in name) == [0, 1]
    assert [c for name, c in codes.items() if "pytest" not in name] == [0] * 7
    assert "broken-two" in proc.stdout and "verify (full): FAIL" in proc.stdout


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


@pytest.mark.parametrize(
    "env", [{"PYTEST_ADDOPTS": "--collect-only"}, {"PYTEST_PLUGINS": "no_such_plugin"}]
)
def test_inherited_pytest_options_are_ignored(run, env):
    proc, _, _ = run("--fast", **env)
    assert proc.returncode == 0, proc.stdout
    assert proc.stdout.count("1 passed") == 2


NO_REPORT = "no report of a complete, passing session"
VALID = '{"counts": {"passed": 1}, "seconds": {"test_one.py": 0.1}}'


@pytest.mark.parametrize(
    ("report", "code", "detail"),
    [
        pytest.param(None, 1, NO_REPORT, id="missing"),
        pytest.param("", 1, NO_REPORT, id="empty"),
        pytest.param(VALID[:-9], 1, NO_REPORT, id="cut off"),
        pytest.param("[]", 1, NO_REPORT, id="another shape"),
        pytest.param('{"counts": {"passed": 1}}', 1, NO_REPORT, id="incomplete"),
        pytest.param(VALID.replace("1}", "null}"), 1, NO_REPORT, id="no number"),
        pytest.param('{"counts": {}, "seconds": {}}', 1, NO_REPORT, id="no tests"),
        pytest.param(VALID.replace("passed", "skipped"), 1, "1 skipped: no test", id="skipped"),
        pytest.param(VALID, 0, "1 passed", id="one test executed"),
    ],
)
def test_a_shard_needs_a_valid_report(tmp_path, monkeypatch, report, code, detail):
    """Even when pytest itself exits 0."""
    write = "" if report is None else f"printf '%s' '{report}' > \"${{arg#--verify-report=}}\""
    fake = tmp_path / "python"
    fake.write_text(
        f"#!/bin/sh\nfor arg; do case $arg in --verify-report=*) {write} ;; esac; done\n"
    )
    fake.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(fake))
    run = verify.Run(tmp_path)
    verify.run_pytest(run, ["test_one.py"], 1)
    assert [(r.name, r.exit_code) for r in run.results] == [("pytest 1/1", code)]
    assert run.results[0].detail.startswith(detail)


@pytest.fixture
def shard(tmp_path, monkeypatch):
    """Run one shard of real pytest over one test file."""
    monkeypatch.setattr(verify, "ROOT", tmp_path)
    (tmp_path / "scripts").mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "verify_pytest.py", tmp_path / "scripts")

    def _shard(text: str) -> tuple[int, str]:
        (tmp_path / "test_it.py").write_text(f"import pytest, unittest\n{text}")
        run = verify.Run(tmp_path)
        verify.run_pytest(run, ["test_it.py"], 1)
        return run.results[0].exit_code, run.results[0].detail

    return _shard


FIRST = "def test_first(): pass\n"
EXIT = "pytest.exit('stop', returncode=0)\n"
FIXTURE = "@pytest.fixture\ndef fixture(request):\n    "
SKIPPED = "1 skipped: no test was executed"


@pytest.mark.parametrize(
    ("text", "code", "detail"),
    [
        pytest.param(FIRST, 0, "1 passed", id="pass"),
        pytest.param(f"{FIRST}def test_it(): pytest.skip()", 0, "1 passed, 1 skipped", id="mixed"),
        pytest.param("def test_it(): pytest.skip()", 1, SKIPPED, id="skip in the body"),
        pytest.param("@pytest.mark.skip\ndef test_it(): pass", 1, SKIPPED, id="skip mark"),
        pytest.param("@pytest.mark.xfail\ndef test_it(): assert 0", 0, "1 xfailed", id="xfail"),
        pytest.param("@pytest.mark.xfail\ndef test_it(): pass", 0, "1 passed", id="xpass"),
        pytest.param(
            "@pytest.mark.xfail(strict=True)\ndef test_it(): pass",
            1,
            "pytest failed",
            id="strict xpass",
        ),
        pytest.param(
            "@pytest.mark.xfail(run=False)\ndef test_it(): assert 0",
            1,
            SKIPPED,
            id="xfail not run",
        ),
        pytest.param(
            f"{FIXTURE}request.applymarker(pytest.mark.xfail(run=False))\n"
            "def test_it(fixture): assert 0",
            1,
            SKIPPED,
            id="xfail not run, marked by a fixture",
        ),
        pytest.param(
            f"{FIXTURE}assert 0\n@pytest.mark.xfail\ndef test_it(fixture): pass",
            1,
            SKIPPED,
            id="xfail in setup",
        ),
        pytest.param(
            "class TestIt(unittest.TestCase):\n    def test_it(self):\n"
            "        for i in range(3):\n            with self.subTest(i): pass",
            0,
            "1 passed",
            id="subtests",
        ),
        pytest.param(
            f"{FIXTURE}yield\n    assert 0\ndef test_it(fixture): pass",
            1,
            "pytest failed",
            id="teardown fails",
        ),
        pytest.param(f"{FIRST}def test_it(): {EXIT}", 1, NO_REPORT, id="exit in the body"),
        pytest.param(
            f"{FIXTURE}{EXIT}def test_it(fixture): pass", 1, NO_REPORT, id="exit in setup"
        ),
        pytest.param(
            f"{FIXTURE}yield\n    {EXIT}def test_it(fixture): pass",
            1,
            NO_REPORT,
            id="exit in teardown",
        ),
        pytest.param(
            f"def test_first(): assert 0\ndef test_it(): {EXIT}",
            1,
            NO_REPORT,
            id="exit after a failure",
        ),
        pytest.param(f"{FIRST}{EXIT}", 2, "pytest failed", id="exit while collecting"),
        pytest.param(
            f"{FIRST}def test_it():\n    import os\n    os._exit(0)",
            1,
            NO_REPORT,
            id="process ends",
        ),
    ],
)
def test_a_shard_passes_only_when_its_tests_were_executed(shard, text, code, detail):
    assert shard(text) == (code, detail)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("conftest.py", f"import pytest\ndef pytest_runtest_logfinish(): {EXIT}"),
        ("pytest.ini", "[pytest]\naddopts = --collect-only\n"),
        ("pytest.ini", "[pytest]\naddopts = --setup-only\n"),
    ],
    ids=["exit after the last test", "collect only", "setup only"],
)
def test_a_shard_fails_when_its_session_is_cut_short(shard, tmp_path, name, text):
    (tmp_path / name).write_text(text)
    assert shard(FIRST) == (1, NO_REPORT)


def test_update_timings_records_setup_call_and_teardown(run, repo):
    path = f"{TESTS}/test_one.py"
    (repo / path).write_text(
        "import time\n\nimport pytest\n\n\n@pytest.fixture\ndef slow():\n    time.sleep(0.1)\n"
        "    yield\n    time.sleep(0.1)\n\n\ndef test_one(slow):\n    time.sleep(0.1)\n"
    )
    proc, _, _ = run("--update-timings")
    assert proc.returncode == 0, proc.stdout
    assert json.loads((repo / verify.TIMINGS).read_text())[path] >= 0.3


def test_an_unknown_base_fails_instead_of_skipping_lint(run):
    proc, _, codes = run("--fast", VERIFY_BASE="origin/gone")
    assert proc.returncode == 1
    assert codes["ruff check"] == codes["ruff format --check"] == 1
    assert "cannot find origin/gone" in proc.stdout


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


def test_stopping_verify_stops_its_shards(repo, command_env, tmp_path):
    pid_file = tmp_path / "shard.pid"
    (repo / TESTS / "test_one.py").write_text(
        "import os\nimport pathlib\nimport time\n\n\ndef test_one():\n"
        f"    pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
        "    time.sleep(600)\n"
    )
    proc = subprocess.Popen(
        [str(repo / "scripts" / "verify.sh"), "--fast"], env=command_env, stdout=subprocess.DEVNULL
    )
    try:
        wait_until(lambda: pid_file.exists() and pid_file.read_text(), "shard never started")
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(SUBPROCESS_SECONDS) == 143
    finally:
        proc.kill()

    def gone() -> bool:
        try:
            os.kill(int(pid_file.read_text()), 0)
        except ProcessLookupError:
            return True
        return False

    wait_until(gone, "the shard outlived verify.sh")

"""The checks behind scripts/verify.sh. Standard library only.

Two modes:

  full (default)  ruff, the pytest suite in parallel shards, and the other
                  gating steps of .github/workflows/ci.yml
  --fast          ruff, plus every test file that is quick or that is related
                  to a file changed since origin/main

Ruff is a gate on new problems. The tree carries many older findings and
unformatted files, so each changed file is compared with its version at the
merge base, line by line. A problem that was already there, on lines this change
leaves alone, is counted and does not fail. Any other problem fails.

Exit code: 0 when every check passed, 1 when any failed, 2 for bad usage.
"""

from __future__ import annotations

import argparse
import ast
import ctypes
import difflib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import warnings
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = "scripts/dontpanic_orchestrate/tests"
SCHEMAS = "claude/shared/schemas/v1.0"
TIMINGS = "scripts/verify_timings.json"
"""Seconds per test file, edited by hand. They balance the shards and tell --fast
which files are slow. They never decide whether a check passes."""

SLOW_SECONDS = 1.0
"""--fast leaves out files recorded as slower than this, unless related."""
UNRECORDED_SECONDS = 0.1
"""Assumed cost of a file with no recorded timing."""
MAX_DEFAULT_SHARDS = 8
STOP_SECONDS = 5.0
"""How long processes get to end after SIGTERM, before SIGKILL."""

# Same statement as the "Pydantic schema imports" step in ci.yml.
SCHEMA_IMPORTS = (
    "from models import plan_model, features_model, audit_model, "
    "environments_model, signoff_model; print('schema models import OK')"
)


@dataclass
class Result:
    name: str
    exit_code: int
    duration_s: float
    log: str
    detail: str = ""


# ── changed files ──────────────────────────────────────────────────────────


def git_bytes(*args: str) -> bytes:
    return subprocess.run(  # noqa: S603  # fixed git argv, shell=False
        ["git", *args],  # noqa: S607  # git from PATH, as everywhere in this repo
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout


def git(*args: str) -> str:
    return git_bytes(*args).decode("utf-8", "replace")


def merge_base(ref: str) -> str | None:
    """The commit this branch grew from, or None when ``ref`` is unknown."""
    try:
        return git("merge-base", ref, "HEAD").strip()
    except subprocess.CalledProcessError:
        return None


def changed_files(base: str) -> dict[str, str | None]:
    """Changed path -> its path at ``base`` (None when it is new).

    Covers commits, staged and unstaged edits, and untracked files. Deleted
    files appear under their old name, because tests may still refer to them.
    """
    changed: dict[str, str | None] = {}
    # -l0: look for renames however many files there are, whatever diff.renameLimit says.
    fields = iter(git("diff", "--name-status", "-M", "-l0", "-z", base).split("\0"))
    for status in fields:
        if not status:
            continue
        path = next(fields)
        if status[0] in "RC":
            changed[next(fields)] = path
        else:
            changed[path] = None if status[0] == "A" else path
    for path in git("ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        if path:
            changed.setdefault(path, None)
    return changed


# ── ruff ───────────────────────────────────────────────────────────────────


def ruff_command() -> list[str] | None:
    beside = Path(sys.executable).parent / "ruff"
    found = str(beside) if beside.is_file() else shutil.which("ruff")
    return [found] if found else None


def _ruff(args: list[str], stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    ruff = ruff_command()
    if ruff is None:
        raise RuntimeError("ruff not found; install the dev extra (see CONTRIBUTING.md)")
    proc = subprocess.run(  # noqa: S603  # fixed ruff argv, shell=False
        [*ruff, *args], cwd=ROOT, input=stdin, capture_output=True, check=False
    )
    if proc.returncode not in (0, 1):
        raise RuntimeError(proc.stderr.decode("utf-8", "replace").strip())
    return proc


def _findings(path: str, content: bytes | None = None) -> list[dict]:
    source = [path] if content is None else ["--stdin-filename", path, "-"]
    proc = _ruff(["check", "--force-exclude", "--output-format", "json", *source], content)
    return json.loads(proc.stdout or b"[]")


def _formatted(path: str, content: bytes) -> bytes:
    """What ``ruff format`` makes of ``content``. An excluded file stays as it is."""
    return _ruff(["format", "--force-exclude", "--stdin-filename", path, "-"], content).stdout


def _lines(content: bytes) -> list[bytes]:
    return content.splitlines(keepends=True)


HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", re.MULTILINE)


def _at_base(base: str, old_path: str, now: bytes) -> bytes:
    """The file at ``base``, with the line endings of ``now`` if those are all the same.

    A checkout can have other line endings than the repository.
    """
    old = git_bytes("cat-file", "blob", f"{base}:{old_path}")
    endings = set(re.findall(rb"\r?\n", now))
    return re.sub(rb"\r?\n", endings.pop(), old) if len(endings) == 1 else old


def _diff(old: bytes, now: bytes) -> bytes:
    """What ``git diff`` shows by default, whatever the settings on this machine.

    It runs outside any repository and with an environment of its own, so no
    configuration, attributes or GIT_* variable can change the hunks.
    """
    with tempfile.TemporaryDirectory() as name:
        directory = Path(name).resolve()
        (directory / "now").write_bytes(now)
        proc = subprocess.run(
            ["git", "diff", "--no-index", "--text", "-U0", "--", "-", "now"],  # noqa: S607
            cwd=directory,
            env={
                "PATH": os.environ.get("PATH", os.defpath),
                "HOME": str(directory),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_ATTR_NOSYSTEM": "1",
                "GIT_CEILING_DIRECTORIES": str(directory.parent),
            },
            input=old,
            capture_output=True,
            check=False,
        )
    # Exit code 1 means there are differences, but git uses it for some errors too.
    if proc.returncode != int(bool(proc.stdout)):
        raise RuntimeError(f"git diff failed: {proc.stderr.decode('utf-8', 'replace').strip()}")
    return proc.stdout


def _line_map(old: bytes, now: bytes) -> dict[int, int]:
    """Index in ``old`` -> index in ``now``, for the lines outside every git diff hunk.

    A line that git shows as added has no counterpart, even when the same text was
    removed somewhere else. The positions just before the first line and just after
    the last also match.
    """
    if any(line.endswith(b"\r") for line in _lines(old) + _lines(now)):
        return {}  # git does not end a line at a lone CR, so its line numbers differ
    lines, start, offset = {-1: -1}, 0, 0
    for match in HUNK.finditer(_diff(old, now)):
        at, removed, added = (int(n) if n else 1 for n in match.groups())
        # With nothing removed, git names the line before the new ones.
        stop = at - 1 if removed else at
        lines.update((i, i + offset) for i in range(start, stop))
        start = stop + removed
        offset += added - removed
    lines.update((i, i + offset) for i in range(start, len(_lines(old)) + 1))
    return lines


def _untouched(lines: dict[int, int], first: int, last: int) -> int | None:
    """Where lines ``first`` to ``last`` start on the other side of a line map.

    None when any of them changed, or when lines were added or removed between them.
    """
    start = lines.get(first)
    if start is None or any(lines.get(i) != start + i - first for i in range(first, last + 1)):
        return None
    return start


def new_findings(path: str, base: str, old_path: str | None) -> tuple[list[dict], int]:
    """(findings that count against this change, number that were there before).

    A finding was there before when the change leaves every line it covers alone
    and ``base`` has the same finding on the same lines.
    """
    now = _findings(path)
    if not now or old_path is None:
        return now, 0

    def rows(finding: dict) -> tuple[int, int]:
        start, end = finding["location"], finding["end_location"]
        first, last = start["row"] - 1, end["row"] - 1
        # A range that ends at the start of a line does not cover that line.
        return first, last - 1 if last > first and end["column"] == 1 else last

    def identity(finding: dict, first: int | None, count: int) -> tuple:
        # Some messages name another line, which moves when the file is edited.
        message = re.sub(r"\bline \d+", "line", finding["message"])
        return finding["code"], message, first, count, finding["location"]["column"]

    content = (ROOT / path).read_bytes()
    old = _at_base(base, old_path, content)
    before: Counter[tuple] = Counter()
    for finding in _findings(old_path, old):
        first, last = rows(finding)
        before[identity(finding, first, last - first)] += 1

    to_base = {new: old for old, new in _line_map(old, content).items()}
    new = []
    for finding in now:
        first, last = rows(finding)
        key = identity(finding, _untouched(to_base, first, last), last - first)
        if before[key]:
            before[key] -= 1
        else:
            new.append(finding)
    return new, len(now) - len(new)


Edit = tuple[int, int, list[bytes]]
"""Replace lines ``start`` up to ``stop`` with these lines."""


def _statement_lines(lines: list[bytes]) -> list[int | None]:
    """The line each statement starts on, None for one that starts mid-line."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # such as an invalid escape in the file
        nodes = [n for n in ast.walk(ast.parse(b"".join(lines))) if isinstance(n, ast.stmt)]
    rows = [(node.lineno - 1, node.col_offset) for node in nodes]
    return [None if lines[row][:column].strip() else row for row, column in rows]


def _format_edits(path: str, lines: list[bytes]) -> list[Edit]:
    """The edits that format the file, none of them longer than one statement.

    A diff joins neighbouring edits into one. A line where only spacing or quotes
    change, such as a comment, is an edit of its own. Formatting keeps the
    statements, so they show where to split the rest.
    """
    fixed = _lines(_formatted(path, b"".join(lines)))
    if fixed == lines:
        return []
    try:
        pairs = zip(_statement_lines(lines), _statement_lines(fixed), strict=True)
        starts = sorted((i, j) for i, j in pairs if i is not None and j is not None)
    except (SyntaxError, ValueError):
        starts = []  # syntax newer than this Python: longer edits, so a stricter check
    edits = []
    quotes = bytes.maketrans(b"'", b'"')
    texts = ([line.translate(quotes, b" \t\r\n") for line in side] for side in (lines, fixed))
    matcher = difflib.SequenceMatcher(None, *texts, autojunk=False)
    for tag, start, stop, a, b in matcher.get_opcodes():
        if tag == "equal":
            cuts = list(zip(range(start, stop), range(a, b), strict=True))
        else:
            cuts = [(i, j) for i, j in starts if start <= i < stop and a <= j < b]
        for i, j in [*cuts, (stop, b)]:
            if lines[start:i] != fixed[a:j]:
                edits.append((start, i, fixed[a:j]))
            start, a = i, j
    return edits


def _reach(lines: list[bytes], edit: Edit) -> tuple[int, int]:
    """First and last line that must be untouched for ``edit`` to still apply.

    Normally the lines it replaces. An edit to the blank lines between two
    statements depends on both, so it reaches to the nearest line with text.
    """
    start, stop, fixed = edit

    def blanks(block: list[bytes]) -> int:
        return next((n for n, line in enumerate(block) if line.strip()), len(block))

    first, last, old = start, stop - 1, lines[start:stop]
    if not old or blanks(old) != blanks(fixed):
        first -= 1
        while first >= 0 and not lines[first].strip():
            first -= 1
    if blanks(old[::-1]) != blanks(fixed[::-1]):
        last += 1
        while last < len(lines) and not lines[last].strip():
            last += 1
    return first, last


def new_format_rows(path: str, base: str, old_path: str | None) -> tuple[list[int], bool]:
    """(line numbers where this change is not formatted, whether older ones exist).

    Takes the edits that would format the file at ``base`` and applies those whose
    lines this change leaves alone. What ``ruff format`` still wants to edit after
    that comes from this change.
    """
    content = (ROOT / path).read_bytes()
    lines = _lines(content)
    edits = _format_edits(path, lines)
    if not edits or old_path is None:
        return [start + 1 for start, _, _ in edits], False

    before = _at_base(base, old_path, content)
    old, moved = _lines(before), _line_map(before, content)
    merged, rows = list(lines), list(range(1, len(lines) + 1))
    for edit in reversed(_format_edits(old_path, old)):  # last first, to keep positions valid
        start, stop, fixed = edit
        first, last = _reach(old, edit)
        to = _untouched(moved, first, last)
        if to is not None:
            at = to + start - first
            merged[at : at + stop - start] = fixed
            rows[at : at + stop - start] = [at + 1] * len(fixed)
    try:
        left = _format_edits(path, merged)
    except RuntimeError:
        # The change touches a statement whose formatting needs several edits, and
        # some of them without the rest are not valid Python.
        left, rows = edits, list(range(1, len(lines) + 1))
    # An edit after the last line is reported on the last line.
    return sorted({rows[min(start, len(rows) - 1)] for start, _, _ in left}), True


def _python_files(changed: dict[str, str | None]) -> list[str]:
    return sorted(p for p in changed if p.endswith((".py", ".pyi")) and (ROOT / p).is_file())


def ruff_check(base: str, changed: dict[str, str | None]) -> tuple[int, str, str]:
    lines, older, files = [], 0, _python_files(changed)
    for path in files:
        new, old = new_findings(path, base, changed[path])
        older += old
        for f in new:
            lines.append(f"{path}:{f['location']['row']}: {f['code']} {f['message']}")
    detail = f"{len(files)} changed file(s), {len(lines)} new, {older} older finding(s)"
    return int(bool(lines)), "\n".join(lines), detail


def ruff_format(base: str, changed: dict[str, str | None]) -> tuple[int, str, str]:
    lines, older, files = [], 0, _python_files(changed)
    for path in files:
        rows, old = new_format_rows(path, base, changed[path])
        if rows:
            where = ", ".join(map(str, rows))
            lines.append(f"{path}: run `ruff format {path}` (line {where})")
        elif old:
            older += 1
    detail = f"{len(files)} changed file(s), {len(lines)} to format, {older} already unformatted"
    return int(bool(lines)), "\n".join(lines), detail


# ── tests: selection, sharding, timings ────────────────────────────────────


def test_files() -> list[str]:
    return sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / TESTS).rglob("test_*.py"))


def load_timings() -> dict[str, float]:
    """Recorded seconds per test file. Without a usable file every test file
    counts the same, which makes the shards equal in number of files."""
    try:
        data = json.loads((ROOT / TIMINGS).read_text(encoding="utf-8"))
        return {str(path): float(seconds) for path, seconds in data.items()}
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def make_shards(files: Iterable[str], count: int, timings: dict[str, float]) -> list[list[str]]:
    """Split files so shards take about equally long. Each file lands in exactly
    one shard; there are no empty shards."""
    files = sorted(set(files))
    shards: list[list[str]] = [[] for _ in range(max(1, min(count, len(files))))]
    loads = [0.0] * len(shards)

    def cost(path: str) -> float:
        return timings.get(path, UNRECORDED_SECONDS)

    for path in sorted(files, key=lambda p: (-cost(p), p)):
        lightest = loads.index(min(loads))
        shards[lightest].append(path)
        loads[lightest] += cost(path)
    return [sorted(shard) for shard in shards if shard]


def related_tests(files: Iterable[str], changed: Iterable[str]) -> set[str]:
    """Test files that changed, or that mention a changed file by name.

    Python modules are matched by module name, anything else by file name. It
    is a text search: it does not follow imports from module to module.
    """
    changed = set(changed)
    names = {
        Path(path).stem if path.endswith(".py") else Path(path).name
        for path in changed
        if Path(path).stem != "__init__"
    }
    if not names:
        return set()
    mention = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(names))) + r")(?!\w)")
    return {
        path
        for path in files
        if path in changed or mention.search((ROOT / path).read_text("utf-8", "replace"))
    }


def fast_tests(
    files: list[str], timings: dict[str, float], changed: Iterable[str]
) -> tuple[list[str], str]:
    slow = {path for path in files if timings.get(path, 0) > SLOW_SECONDS}
    related = slow & related_tests(slow, changed)
    chosen = [path for path in files if path not in slow or path in related]
    note = (
        f"{len(chosen)} of {len(files)} test files: {len(files) - len(slow)} quick, "
        f"{len(related)} slow but related; {len(slow - related)} slow left to full mode"
    )
    return chosen, note


# ── running ────────────────────────────────────────────────────────────────


def check_env(**extra: str) -> dict[str, str]:
    env = dict(os.environ)
    # CI puts the virtualenv first on PATH; tests and scripts look up python there.
    env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", os.defpath)
    # A process start can stall for longer than the doctor's 30s default when
    # other builds saturate the machine. A hung validator still times out.
    env.setdefault("DONTPANIC_DOCTOR_VALIDATOR_TIMEOUT", "180")
    # Options meant for another pytest run, such as --collect-only, can skip tests.
    # With a regeneration switch on, tests rewrite the files they should compare with.
    for name in list(env):
        if name.startswith("DONTPANIC_REGEN_") or name in (
            "PYTEST_ADDOPTS",
            "PYTEST_PLUGINS",
            "DONTPANIC_SNAPSHOT_UPDATE",
        ):
            del env[name]
    env.update(extra)
    return env


STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def stop(signum: int, _frame: object) -> None:
    """Signal handler: exit through the cleanup code, which stops the running jobs.

    They are in sessions of their own, so nothing else does: Ctrl-C, Ctrl-\\ and a closing
    terminal reach only this process. A second signal must not cut the cleanup short.
    """
    for other in STOP_SIGNALS:
        signal.signal(other, signal.SIG_IGN)
    if signum == signal.SIGINT:
        raise KeyboardInterrupt
    sys.exit(128 + signum)


@contextmanager
def signals_held() -> Iterator[None]:
    """Let a signal that stops this process wait until the block is done."""
    held: list[int] = []
    before = {
        signum: signal.signal(signum, lambda number, _: held.append(number))
        for signum in STOP_SIGNALS
    }
    try:
        yield
    finally:
        for signum, handler in before.items():
            signal.signal(signum, handler)
        for signum in held:
            signal.raise_signal(signum)


def processes() -> dict[int, tuple[int, int, bool]]:
    """Process id -> (parent, process group, whether it still runs) of every process.

    One that has ended keeps its id until its parent collects its exit code. Read from
    the system, because macOS sandboxes refuse to start ``ps``.
    """
    found = {}
    if sys.platform == "darwin":
        libproc = ctypes.CDLL(None)
        pids = (ctypes.c_int * 100_000)()  # macOS has no higher process ids
        info = (ctypes.c_uint32 * 16)()  # struct proc_bsdshortinfo: id, parent, group, state
        for pid in pids[: libproc.proc_listallpids(pids, ctypes.sizeof(pids))]:
            # 13: PROC_PIDT_SHORTBSDINFO. 1: include ended processes. State 5: SZOMB.
            size = libproc.proc_pidinfo(pid, 13, ctypes.c_uint64(1), info, ctypes.sizeof(info))
            if size == ctypes.sizeof(info):
                found[pid] = (info[1], info[2], info[3] != 5)
    else:
        for path in Path("/proc").glob("[0-9]*/stat"):
            with suppress(OSError):  # its exit code was collected since
                fields = path.read_text("utf-8", "replace").rpartition(")")[2].split()
                found[int(path.parent.name)] = (int(fields[1]), int(fields[2]), fields[0] != "Z")
    if os.getpid() not in found:
        raise RuntimeError("cannot list the running processes")
    return found


def _signal_group(group: int, signum: int) -> None:
    """A failure needs no answer here: what still runs in the end is reported."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(group, signum)


def _pause(groups: set[int]) -> set[int]:
    """Pause these process groups and those their processes started, at any depth.

    A paused process starts nothing new and collects no exit code, so the ids of the
    groups returned stay taken until their parents continue.
    """
    paused: set[int] = set()
    while groups:
        for group in groups:
            _signal_group(group, signal.SIGSTOP)
        paused |= groups
        table = processes()
        members = {pid for pid, (_, group, _) in table.items() if group in paused}
        groups = {group for parent, group, _ in table.values() if parent in members} - paused
    return paused


def stop_jobs(jobs: list[subprocess.Popen]) -> list[int]:
    """Stop these jobs and what they started, and wait until it has ended. Returns the
    ids of the processes that still run all the same.

    A job's id is also its group's, and stays taken until its exit code is collected.
    That comes last. A process in another group is found through its parent, so not
    when that has ended before.
    """
    own = {job.pid for job in jobs}
    watched: set[int] = set()
    left: list[int] = []
    for signum in (signal.SIGTERM, signal.SIGKILL):
        groups = _pause(own)
        watched |= groups
        # Other groups get no time to clean up: without their parents, nothing keeps
        # their ids from being used again.
        for group in groups - own:
            _signal_group(group, signal.SIGKILL)
        for group in own:
            _signal_group(group, signum)
            _signal_group(group, signal.SIGCONT)
        deadline = time.monotonic() + STOP_SECONDS
        while left := [
            p for p, (_, group, runs) in processes().items() if runs and group in watched
        ]:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.02)
        else:
            break
    for job in jobs:
        if job.pid not in left:
            job.wait()
    return left


class Run:
    """Runs checks, prints one line for each as it finishes, keeps the results."""

    def __init__(self, logs: Path) -> None:
        self.logs = logs
        self.tmp = logs / "tmp"
        self.results: list[Result] = []

    def _log(self, name: str) -> Path:
        return self.logs / (re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-") + ".log")

    def _tmpdir(self) -> str:
        """A temp directory for one command. The smoke scenarios fail on any
        leftover directory they find in TMPDIR, so commands that run at the same
        time, here or in another checkout, must not share it."""
        self.tmp.mkdir(exist_ok=True)
        return tempfile.mkdtemp(prefix="", dir=self.tmp)

    def add(self, result: Result) -> None:
        self.results.append(result)
        status = "PASS" if result.exit_code == 0 else "FAIL"
        print(
            f"  {status}  {result.name:<24} {result.duration_s:>7.1f}s  "
            f"exit {result.exit_code}  {result.detail}".rstrip(),
            flush=True,
        )

    def call(self, name: str, check: Callable[[], tuple[int, str, str]]) -> None:
        """Run a check written in Python."""
        started = time.monotonic()
        try:
            code, output, detail = check()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            code, output, detail = 1, f"{type(exc).__name__}: {exc}", "could not run"
        log = self._log(name)
        log.write_text(output + "\n", encoding="utf-8")
        self.add(Result(name, code, time.monotonic() - started, str(log), detail))

    def commands(self, jobs: list[tuple[str, list[str], dict[str, str]]]) -> None:
        """Start every job at once and record each as it finishes.

        Each job leads a process group. What it started and left running is stopped
        with it, whether it finishes or this process is told to stop. A job fails when
        that does not work.
        """
        processes()  # when this does not work, fail before there is anything to stop
        running: dict[str, tuple[subprocess.Popen, Path, float]] = {}
        try:
            for name, argv, env in jobs:
                log, started = self._log(name), time.monotonic()
                # A signal between the start of a job and its entry in ``running``
                # would leave it out of the cleanup.
                with log.open("wb") as out, signals_held():
                    try:
                        proc = subprocess.Popen(  # noqa: S603  # argv built here, shell=False
                            argv,
                            cwd=ROOT,
                            env={**env, "TMPDIR": self._tmpdir()},
                            stdin=subprocess.DEVNULL,
                            stdout=out,
                            stderr=subprocess.STDOUT,
                            start_new_session=True,
                        )
                    except OSError as exc:
                        out.write(f"could not start: {exc}\n".encode())
                        self.add(Result(name, 127, 0.0, str(log), "could not start"))
                        continue
                    running[name] = (proc, log, started)
            while running:
                table = processes()
                for name, (proc, log, started) in list(running.items()):
                    if table[proc.pid][2]:
                        continue
                    with signals_held():
                        left = stop_jobs([proc])
                        del running[name]
                    code = proc.returncode or int(bool(left))
                    detail = f"still running: process {', '.join(map(str, left))}" if left else ""
                    self.add(Result(name, code, time.monotonic() - started, str(log), detail))
                time.sleep(0.05)
        finally:
            left = stop_jobs([proc for proc, _, _ in running.values()])
            if left:
                print(
                    f"verify: still running: process {', '.join(map(str, left))}", file=sys.stderr
                )
            shutil.rmtree(self.tmp, ignore_errors=True)


def run_pytest(run: Run, files: list[str], shards: int) -> None:
    """Run the files in parallel shards. pytest's exit code is the result of a
    shard: 0 passes, and it is 5 when a shard has no tests."""
    if not files:
        # No shards would mean no failures, so say it: nothing was tested.
        nothing = f"no test files to run; looked for test_*.py under {TESTS}"
        run.call("pytest", lambda: (1, nothing, "no test files"))
        return
    groups = make_shards(files, shards, load_timings())
    pytest = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    env = check_env(PYTHONPATH="scripts")
    total = len(groups)
    run.commands([(f"pytest {i}/{total}", [*pytest, *g], env) for i, g in enumerate(groups, 1)])


def ci_checks(run: Run) -> None:
    """The gating steps of ci.yml other than pytest."""
    jobs = [
        ("bootstrap syntax", ["bash", "-n", "scripts/bootstrap.sh"], check_env()),
        (
            "schema-imports",
            [sys.executable, "-c", SCHEMA_IMPORTS],
            check_env(PYTHONPATH=SCHEMAS),
        ),
        (
            "doctor --skip-auth",
            [sys.executable, "scripts/dontpanic_doctor.py", "--skip-auth"],
            check_env(),
        ),
        (
            "eval regression",
            ["bash", "scripts/run-eval-suite.sh", "regression"],
            check_env(PYTHONPATH="scripts"),
        ),
        (
            "sanitization",
            [sys.executable, "scripts/sanitization_check.py"],
            check_env(),
        ),
    ]
    for job in jobs:
        run.commands([job])


# ── optional phase timing ──────────────────────────────────────────────────


def record_phase(duration_s: float, exit_code: int) -> None:
    """Report the run to a local phase-timing tool, when there is one.

    Never prints, never raises, never affects the exit code.
    """
    candidates = [
        os.environ.get("SILEX_PHASE_TIME_BIN", ""),
        os.path.expanduser("~/silex/forge/bin/silex-phase-time"),
    ]
    tool = next((c for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), None)
    if tool is None:
        return
    try:
        issue = os.environ.get("SILEX_PHASE_ISSUE")
        if not issue:
            branch = git("rev-parse", "--abbrev-ref", "HEAD").strip()
            number = re.match(r"\d+", branch.rpartition("/")[2])
            issue = number.group() if number else "0"
        subprocess.run(  # noqa: S603  # operator-chosen tool, fixed argv, shell=False
            [
                tool,
                "record",
                *("--repo", "DontPanic"),
                *("--issue", issue),
                *("--round", os.environ.get("SILEX_PHASE_ROUND") or "1"),
                *("--phase", "verify"),
                *("--duration", f"{duration_s:.1f}"),
                *("--exit-code", str(exit_code)),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


# ── entry point ────────────────────────────────────────────────────────────


def default_shards() -> int:
    return max(1, min(MAX_DEFAULT_SHARDS, (os.cpu_count() or 2) // 2))


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="verify.sh",
        description="Run DontPanic's local checks. The default is the full gate.",
        epilog="VERIFY_BASE names the ref changes are compared with (default origin/main).",
    )
    parser.add_argument(
        "--fast",
        action="store_true",
        help="lint, plus the test files that are quick or related to your changes",
    )
    parser.add_argument(
        "--shards",
        type=_positive,
        default=default_shards(),
        metavar="N",
        help="parallel pytest processes (default here: %(default)s)",
    )
    parser.add_argument("--json", type=Path, metavar="PATH", help="write the results as JSON")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    json_path = args.json.absolute() if args.json else None
    mode = "fast" if args.fast else "full"
    started = time.monotonic()
    logs = Path(tempfile.mkdtemp(prefix="dontpanic-verify-"))
    run = Run(logs)
    print(f"verify ({mode}): up to {args.shards} pytest shard(s), logs in {logs}", flush=True)

    ref = os.environ.get("VERIFY_BASE") or "origin/main"
    base = merge_base(ref)
    changed = changed_files(base) if base else {}

    def against_base(
        check: Callable[[str, dict[str, str | None]], tuple[int, str, str]],
    ) -> tuple[int, str, str]:
        if base is None:
            raise RuntimeError(f"cannot find {ref}; fetch it or set VERIFY_BASE=<ref>")
        return check(base, changed)

    run.call("ruff check", lambda: against_base(ruff_check))
    run.call("ruff format --check", lambda: against_base(ruff_format))

    files = test_files()
    if args.fast:
        files, note = fast_tests(files, load_timings(), changed)
        print(f"        {note}", flush=True)
    else:
        ci_checks(run)
    run_pytest(run, files, args.shards)

    duration = time.monotonic() - started
    failed = [r for r in run.results if r.exit_code != 0]
    exit_code = int(bool(failed))
    for result in failed:
        output = Path(result.log).read_text(encoding="utf-8", errors="replace").splitlines()
        print(f"\n── {result.name} (exit {result.exit_code}): end of {result.log}")
        print("\n".join(output[-40:]))
    print(
        f"\nverify ({mode}): {'FAIL' if failed else 'PASS'} in {duration:.1f}s, "
        f"{len(run.results) - len(failed)} of {len(run.results)} checks passed"
        + (f"; failed: {', '.join(r.name for r in failed)}" if failed else "")
    )
    if args.fast:
        print(
            "Not run in --fast: bootstrap syntax, schema imports, doctor, "
            "regression evals, sanitization."
        )

    if json_path:
        payload = {
            "mode": mode,
            "passed": not failed,
            "exit_code": exit_code,
            "duration_s": round(duration, 3),
            "base": base,
            "checks": [{**asdict(r), "duration_s": round(r.duration_s, 3)} for r in run.results],
        }
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    record_phase(duration, exit_code)
    return exit_code


if __name__ == "__main__":
    for number in STOP_SIGNALS:
        # nohup and background jobs start with some of these ignored. Keep that.
        if number == signal.SIGTERM or signal.getsignal(number) != signal.SIG_IGN:
            signal.signal(number, stop)
    sys.exit(main())

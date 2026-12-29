"""Strict, public-safe case format and late base resolution."""

import json
import os
import re
import subprocess
from pathlib import Path

DEFAULT = Path(__file__).with_name("fixtures") / "cases.json"
SOURCES = {"sentinel_changes_requested", "followup_issue", "post_merge_fix"}
SHA = re.compile("[a-fA-F0-9]{40}")
LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*")
# Deliberately finite name list, not named entity recognition.
PRIVATE = re.compile(
    r"@|[/\\](?:users|home)[/\\]|~/|https?://|[\x00-\x1f]"
    r"|\b(?:alice|bob|charlie|jane|john|doe|anthony|smith|woz)\b"
    r"|gh[pousr]_|github_pat_|\bsk-(?:ant-|proj-|[\w-]{8})|xox[baprs]-|AKIA[A-Z0-9]{16}"
    r"|AIza[\w-]{20}|eyJ[\w-]+\.|PRIVATE KEY|bearer\s+|(?:token|secret|password|api[_-]?key)\s*[:=]"
    r"|\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b",
    re.I,
)


def check(ok, message):
    if not ok:
        raise ValueError(message)


ROOT = Path(__file__).resolve().parents[3]


def checkout_roots():
    # Read linked-worktree metadata directly so dry runs launch no commands.
    yield ROOT
    marker = ROOT / ".git"
    if marker.is_file():
        gitdir = ROOT / marker.read_text().strip().removeprefix("gitdir: ")
        common = gitdir / "commondir"
        if common.is_file():
            yield (gitdir / common.read_text().strip()).resolve().parent


def external(path):
    out = Path(path).resolve()
    for root in checkout_roots():
        check(
            not out.is_relative_to(root)
            and not any(
                parent.exists() and parent.samefile(root) for parent in (out, *out.parents)
            ),
            "path must be outside the repo",
        )
    return out


def check_blocklist(data):
    configured = os.environ.get("AUDITOR_EVAL_BLOCKLIST")
    if configured is None:
        return
    try:
        raw = Path(configured)
        external(raw.absolute().parent)
        path = external(raw)
        check(path.is_file(), "invalid blocklist")
        for candidate in {raw.absolute(), path}:
            if any((parent / ".git").exists() for parent in candidate.parents):
                tracked = subprocess.check_output(  # noqa: S603
                    ["git", "--literal-pathspecs", "ls-files", "-z", "--", candidate.name],  # noqa: S607
                    cwd=candidate.parent,
                    stderr=subprocess.DEVNULL,
                )
                check(not tracked, "blocklist must be untracked")
        words = path.read_text(encoding="utf-8-sig").split()
    except (OSError, UnicodeError, subprocess.SubprocessError, RuntimeError):
        raise ValueError("cannot verify or read blocklist") from None
    if not words:
        raise ValueError("empty blocklist")
    blocked = re.compile(r"(?<![^\W_])(?:" + "|".join(map(re.escape, words)) + r")(?![^\W_])", re.I)

    def visit(value):
        if isinstance(value, dict):
            for item in value.values():
                visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, str):
            check(not blocked.search(value), "sensitive text")

    visit(data)


def text(value, pattern=None):
    check(
        isinstance(value, str) and value.strip() and not PRIVATE.search(value),
        "empty or sensitive text",
    )
    check(pattern is None or pattern.fullmatch(value), "invalid field format")
    return value


def items(value):
    check(isinstance(value, list) and value, "expected nonempty list")
    return value


def fields(record, keys):
    check(isinstance(record, dict) and set(record) == set(keys.split()), "unknown or missing field")


def unique(record, seen):
    key = text(record["id"], LABEL).casefold()
    check(key not in seen, "duplicate id")
    seen.add(key)


def validate(cases):
    check_blocklist(cases)
    ids = set()
    for case in items(cases):
        fields(case, "id repo pr kind source base_sha prefix_sha known_bugs")
        unique(case, ids)
        check(
            case["id"].casefold() not in {"run.json", "score.json", "score.md"}, "reserved case id"
        )
        text(case["repo"], REPO)
        check(type(case["pr"]) is int and case["pr"] > 0, "invalid PR")
        text(case["kind"], LABEL)
        check(text(case["source"]) in SOURCES, "invalid source")
        if case["base_sha"] != "RESOLVE":
            text(case["base_sha"], SHA)
        text(case["prefix_sha"], SHA)
        bugs = set()
        for bug in items(case["known_bugs"]):
            fields(bug, "id summary files keywords severity")
            unique(bug, bugs)
            text(bug["severity"], LABEL)
            summary = text(bug["summary"])
            check(
                len(summary) <= 240 and not re.search(r"[.!?]\s+\S", summary),
                "expected one short sentence",
            )
            for path in items(bug["files"]):
                check(
                    not {"", ".", ".."}.intersection(text(path).split("/")) and "\\" not in path,
                    "invalid path",
                )
            for group in items(bug["keywords"]):
                for word in items(group):
                    text(word)
    return cases


def load_cases(path=DEFAULT):
    return validate(json.loads(Path(path).read_text(encoding="utf-8")))


def resolve_base(case, pull):
    base = case["base_sha"]
    return text(pull["base"]["sha"] if base == "RESOLVE" else base, SHA)

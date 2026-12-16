"""Strict, public-safe case format and late base resolution."""

import json
import re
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

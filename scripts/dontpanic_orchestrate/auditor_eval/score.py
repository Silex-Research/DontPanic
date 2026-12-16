"""Deterministic recall over exactly the cases selected for a run."""

import json
import re
from pathlib import Path

from .cases import LABEL, check, text
from .replay import external


def matches(term, output):
    return re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", output, re.I) is not None


def caught(bug, output):
    return all(any(matches(word, output) for word in group) for group in bug["keywords"])


def counts():
    return {"caught": 0, "missed": 0, "file_mentioned": 0}


def score(cases, out):
    out = external(out)
    run = json.loads((out / "run.json").read_bytes())
    lookup = {c["id"]: c for c in cases}
    results = {}
    lines = [
        "# Auditor recall",
        "",
        "| Auditor | Kind | Caught | Missed | file_mentioned | Total | Recall |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for name in run["auditors"]:
        text(name, LABEL)
        bugs = []
        failed = []
        kinds = {}
        totals = counts()
        subtotal = counts()
        for key, identity in run["cases"].items():
            c = lookup.get(key)
            check(
                c and identity == [c["repo"], c["pr"], c["base_sha"], c["prefix_sha"]],
                "case mismatch",
            )
            folder = out / key / name
            if (folder.parent / ".fetch-error.json").exists() and not folder.exists():
                failed.append(key)
                output = ""
            else:
                rc = json.loads((folder / "meta.json").read_bytes())["rc"]
                output = (folder / "stdout").read_bytes().decode(errors="replace")
                if rc:
                    failed.append(key)
                    output = ""
            rows = [kinds.setdefault(c["kind"], counts()), totals]
            if c["source"] != "followup_issue":
                rows.append(subtotal)
            for bug in c["known_bugs"]:
                status = "caught" if caught(bug, output) else "missed"
                mentioned = any(matches(Path(p).name, output) for p in bug["files"])
                bugs.append(
                    dict(
                        case=key,
                        bug=bug["id"],
                        severity=bug["severity"],
                        status=status,
                        file_mentioned=mentioned,
                    )
                )
                for row in rows:
                    row[status] += 1
                    row["file_mentioned"] += int(mentioned)
        for kind, row in [
            *sorted(kinds.items()),
            ("Excluding followups", subtotal),
            ("**Total**", totals),
        ]:
            row["total"] = row["caught"] + row["missed"]
            row["recall"] = row["caught"] / row["total"] if row["total"] else None
            recall = f"{row['recall']:.1%}" if row["total"] else "N/A"
            lines.append(
                f"| {name} | {kind} | {row['caught']} | {row['missed']} | {row['file_mentioned']} | {row['total']} | {recall} |"
            )
        results[name] = dict(
            bugs=bugs,
            by_kind=kinds,
            totals=totals,
            excluding_followups=subtotal,
            failed_cases=failed,
        )
    for name, result in results.items():
        if result["failed_cases"]:
            lines.append(f"\nFailed for {name} — " + ", ".join(result["failed_cases"]))
    for filename, body in [
        ("score.json", json.dumps(results, indent=2)),
        ("score.md", "\n".join(lines)),
    ]:
        path = out / filename
        check(not path.is_symlink(), "unsafe report path")
        path.write_text(body + "\n", encoding="utf-8")
    return results

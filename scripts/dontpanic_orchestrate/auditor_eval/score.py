"""Recorded adjudication and secondary keyword hints for a selected run."""

import json
import re
from datetime import datetime
from pathlib import Path

from .cases import LABEL, check, check_blocklist, external, fields, items, text
from .replay import save

HEADLINE = "Adjudicated (headline)"
HINT = "Keyword hint (secondary)"
UNJUDGED = "no adjudication recorded; keyword results are a hint only"


def matches(term, output):
    return re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", output, re.I) is not None


def caught(bug, output):
    return all(any(matches(word, output) for word in group) for group in bug["keywords"])


def load_adjudication(path, expected):
    data = json.loads(external(path).read_bytes())
    check_blocklist(data)
    fields(data, "adjudicator adjudicated_at method entries")
    entries = data.pop("entries")
    for value in data.values():
        text(value)
    timestamp = data["adjudicated_at"]
    if timestamp.endswith("Z"):  # Python 3.10 needs an explicit UTC offset.
        timestamp = timestamp[:-1] + "+00:00"
    try:
        datetime.fromisoformat(timestamp)
    except ValueError:
        raise ValueError("adjudicated_at must be ISO 8601") from None
    decisions = {}
    for entry in items(entries):
        fields(entry, "case bug auditor verdict reason")
        key = tuple(text(entry[k], LABEL) for k in ("case", "bug", "auditor"))
        check(key in expected, "unexpected adjudication")
        check(key not in decisions, "duplicate adjudication")
        check(entry["verdict"] in ("caught", "missed"), "invalid verdict")
        decisions[key] = dict(verdict=entry["verdict"], reason=text(entry["reason"]))
    check(decisions.keys() == expected, "incomplete adjudication")
    return data, decisions


def summarize(bugs, field, lines):
    hint = field == "keyword_hint"
    extra = " file_mentioned |" if hint else ""
    lines.extend(
        [
            "",
            f"| Auditor | Kind | Caught | Missed | Total | Recall |{extra}",
            "|---|---|---:|---:|---:|---:|" + ("---:|" if hint else ""),
        ]
    )

    def counts():
        row = dict(caught=0, missed=0)
        if hint:
            row["file_mentioned"] = 0
        return row

    results = {}
    for name, entries in bugs.items():
        kinds = {}
        totals = counts()
        subtotal = counts()
        for entry in entries:
            rows = [kinds.setdefault(entry["kind"], counts()), totals]
            if not entry["followup"]:
                rows.append(subtotal)
            for row in rows:
                row[entry[field]] += 1
                if hint:
                    row["file_mentioned"] += int(entry["file_mentioned"])
        for kind, row in [
            *sorted(kinds.items()),
            ("Excluding followups", subtotal),
            ("**Total**", totals),
        ]:
            total = row["caught"] + row["missed"]
            row["total"] = total
            row["recall"] = row["caught"] / total if total else None
            recall = f"{row['recall']:.1%}" if total else "N/A"
            extra = f" {row['file_mentioned']} |" if hint else ""
            lines.append(
                f"| {name} | {kind} | {row['caught']} | {row['missed']} | {total} | {recall} |{extra}"
            )
        results[name] = dict(by_kind=kinds, totals=totals, excluding_followups=subtotal)
    return results


def score(cases, out, *, adjudication=None, write_template=None):
    out = external(out)
    run = json.loads((out / "run.json").read_bytes())
    lookup = {c["id"]: c for c in cases}
    auditors = [text(name, LABEL) for name in run["auditors"]]
    selected = []
    for key, identity in run["cases"].items():
        c = lookup.get(key)
        check(
            c and identity == [c["repo"], c["pr"], c["base_sha"], c["prefix_sha"]],
            "case mismatch",
        )
        selected.append(c)
    expected = [
        (c["id"], bug["id"], name) for c in selected for bug in c["known_bugs"] for name in auditors
    ]
    if write_template is not None:
        check(adjudication is None, "choose template or adjudication")
        entries = [dict(case=k, bug=b, auditor=a, verdict="", reason="") for k, b, a in expected]
        save(
            external(write_template),
            dict(adjudicator="", adjudicated_at="", method="", entries=entries),
        )
        return

    headline = {"label": HEADLINE}
    lines = ["# Auditor recall", "", f"## {HEADLINE}", ""]
    decisions = {}
    if adjudication is None:
        headline["message"] = UNJUDGED
        lines.append(UNJUDGED)
    else:
        metadata, decisions = load_adjudication(adjudication, set(expected))
        headline.update(metadata)
        lines.extend(
            [
                f"- Adjudicator: {metadata['adjudicator']}",
                f"- Adjudicated at: {metadata['adjudicated_at']}",
                f"- Method: {metadata['method']}",
            ]
        )

    bugs = {}
    diagnostics = {}
    for name in auditors:
        bugs[name] = []
        issues = {"fetch_errors": [], "nonzero": [], "capped": [], "truncated": []}
        for c in selected:
            key = c["id"]
            folder = out / key / name
            fetch_error = (folder.parent / ".fetch-error.json").exists() and not folder.exists()
            if fetch_error:
                issues["fetch_errors"].append(key)
                output = ""
            else:
                meta = json.loads((folder / "meta.json").read_bytes())
                output = (folder / "stdout").read_bytes().decode(errors="replace")
                if meta["rc"]:
                    issues["nonzero"].append(key)
                if meta.get("output_truncated", meta["rc"] == 125):
                    issues["capped"].append(key)
                if meta.get("truncated"):
                    issues["truncated"].append(key)
            for bug in c["known_bugs"]:
                decision = decisions.get((key, bug["id"], name), {})
                check(
                    not fetch_error or decision.get("verdict") != "caught",
                    "fetch error must be missed",
                )
                bugs[name].append(
                    dict(
                        case=key,
                        bug=bug["id"],
                        kind=c["kind"],
                        severity=bug["severity"],
                        followup=c["source"] == "followup_issue",
                        **decision,
                        keyword_hint="caught" if caught(bug, output) else "missed",
                        file_mentioned=any(matches(Path(p).name, output) for p in bug["files"]),
                    )
                )
        diagnostics[name] = {k: dict(count=len(v), cases=v) for k, v in issues.items()}

    if adjudication is not None:
        headline["auditors"] = summarize(bugs, "verdict", lines)
    lines.extend(["", f"## {HINT}"])
    hint = dict(label=HINT, auditors=summarize(bugs, "keyword_hint", lines))
    lines.extend(["", "## Run diagnostics", ""])
    for name, issues in diagnostics.items():
        for category, detail in issues.items():
            lines.append(
                f"- {name} {category} ({detail['count']}): "
                + (", ".join(detail["cases"]) or "none")
            )
    results = dict(headline=headline, keyword_hint=hint, diagnostics=diagnostics, bugs=bugs)
    for filename, body in [
        ("score.json", json.dumps(results, indent=2)),
        ("score.md", "\n".join(lines)),
    ]:
        path = out / filename
        check(not path.is_symlink(), "unsafe report path")
        path.write_text(body + "\n", encoding="utf-8")
    return results

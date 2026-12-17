"""Recorded adjudication and secondary keyword hints for a selected run."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .cases import LABEL, check, check_blocklist, external, fields, items, text
from .replay import CANDIDATES, canonical, save, sha

HEADLINE = "Adjudicated (headline)"
PROVISIONAL = "Provisional adjudication (not the headline)"
HINT = "Keyword hint (secondary)"
UNJUDGED = "no adjudication recorded; keyword results are a hint only"
LEGACY = "legacy run without pinned prompts and output hashes; keyword results are a hint only"
MIN_KIND_SAMPLE = 3
FAMILIES = {
    "anthropic": "anthropic",
    "claude": "anthropic",
    "fable": "anthropic",
    "opus": "anthropic",
    "sonnet": "anthropic",
    "haiku": "anthropic",
    "openai": "openai",
    "codex": "openai",
    "astra": "openai",
    "chatgpt": "openai",
    "gpt": "openai",
    "o1": "openai",
    "o3": "openai",
    "o4": "openai",
    "gemini": "google",
    "google": "google",
    "gemma": "google",
    "grok": "xai",
    "xai": "xai",
    "llama": "meta",
    "meta": "meta",
    "mistral": "mistral",
    "deepseek": "deepseek",
    "qwen": "alibaba",
    "kimi": "moonshot",
    "moonshot": "moonshot",
}
MODEL_WORDS = {"model", "bot", "agent", "ai", "llm", "assistant"} | set(FAMILIES)


def matches(term, output):
    return re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", output, re.I) is not None


def caught(bug, output):
    return all(any(matches(word, output) for word in group) for group in bug["keywords"])


def as_utc(value):
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


CONFIRM_FIELDS = (
    "adjudicator judge_kind judge_model judge_family adjudicated_at method binding entries"
    " false_alarms"
)


def confirmation_sha256(review):
    """Hash the run binding, judge fields, verdicts and false alarms a person confirms."""
    return sha(canonical({k: review[k] for k in CONFIRM_FIELDS.split()}))


def words_of(value):
    return set(re.findall(r"[a-z0-9]+", value.casefold()))


def family(value):
    words = re.findall(r"[a-z0-9]+", value.casefold())
    found = {
        fam
        for w in words
        for token, fam in FAMILIES.items()
        if w == token or (w.startswith(token) and w[len(token) : len(token) + 1].isdigit())
    }
    found |= {f for f in FAMILIES.values() if f in words}
    return found


def timestamp(value):
    if value.endswith("Z"):  # Python 3.10 needs an explicit UTC offset.
        value = value[:-1] + "+00:00"
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("timestamps must be ISO 8601") from None


def run_binding(out, run, selected, auditors):
    """Hash the run manifest, pinned prompts and every saved output."""
    legacy = "fixture_sha256" not in run
    outputs = {}
    prompts = {}
    for c in selected:
        pinned = out / c["id"] / "prompt.json"
        if pinned.is_file():
            record = json.loads(pinned.read_bytes())
            payload = (out / c["id"] / "prompt.txt").read_bytes()
            check(sha(payload) == record["prompt_sha256"], "pinned prompt changed")
            prompts[c["id"]] = record["prompt_sha256"]
        for name in auditors:
            folder = out / c["id"] / name
            if not folder.exists():
                continue
            meta = json.loads((folder / "meta.json").read_bytes())
            digest = sha((folder / "stdout").read_bytes())
            if "stdout_sha256" in meta:
                check(digest == meta["stdout_sha256"], "saved output changed since the run")
                check(
                    meta.get("prompt_sha256") == prompts.get(c["id"]),
                    "auditor saw a prompt other than the pinned prompt",
                )
            else:
                legacy = True
            outputs[f"{c['id']}/{name}"] = dict(
                stdout=digest, meta=sha((folder / "meta.json").read_bytes())
            )
    binding = dict(
        run_sha256=sha(canonical(run)),
        fixture_sha256=run.get("fixture_sha256"),
        prompts=prompts,
        outputs=outputs,
    )
    return legacy, binding


def load_adjudication(path, expected, pairs, run, auditors, binding):
    data = json.loads(external(path).read_bytes())
    check_blocklist(data)
    fields(
        data,
        "adjudicator judge_kind judge_model judge_family person_confirmed "
        "adjudicated_at method binding entries false_alarms",
    )
    entries = data.pop("entries")
    alarms = data.pop("false_alarms")
    bound = data.pop("binding")
    confirmed = data.pop("person_confirmed")
    check(data["judge_kind"] in ("person", "model"), "judge_kind must be person or model")
    for value in data.values():
        text(value)
    timestamp(data["adjudicated_at"])

    # The judge must not be a measured auditor or a declared candidate auditor.
    excluded = {a.casefold() for a in auditors} | set(run.get("candidates", CANDIDATES))
    excluded_families = set()
    for name in excluded:
        excluded_families |= family(name)
        if name in CANDIDATES:
            excluded_families.add(CANDIDATES[name]["family"])
    judge = " ".join([data["adjudicator"], data["judge_model"], data["judge_family"]])
    check(
        not (words_of(judge) & excluded),
        "judge is a measured or declared candidate auditor",
    )
    # Identity is self-declared, so every judge field is checked against candidate families.
    check(
        not (family(judge) & excluded_families),
        "judge model family matches a measured or declared candidate auditor",
    )
    if data["judge_kind"] == "model":
        check(
            data["judge_family"].casefold() not in ("person", "human", "none", "unknown", "other"),
            "model judge must name its model family",
        )
    else:
        check(data["judge_family"].casefold() in ("person", "human"), "person judge_family")
        check(data["judge_model"].casefold() == "none", "person judge_model must be none")
        check(
            not (words_of(data["adjudicator"]) & MODEL_WORDS) and not family(data["adjudicator"]),
            "person judge identifier names a model, bot or agent",
        )

    if confirmed is not None:
        fields(confirmed, "by confirmed_at verdicts_sha256")
        for value in confirmed.values():
            text(value)
        timestamp(confirmed["confirmed_at"])
        judged_at = data["adjudicated_at"].replace("Z", "+00:00")
        confirmed_at = confirmed["confirmed_at"].replace("Z", "+00:00")
        check(
            as_utc(confirmed_at) >= as_utc(judged_at),
            "confirmation must not predate the adjudication",
        )
        check(
            confirmed["by"].strip().casefold() != data["adjudicator"].strip().casefold(),
            "confirmation must come from someone other than the judge",
        )
        check(
            confirmed["verdicts_sha256"]
            == confirmation_sha256(dict(data, binding=bound, entries=entries, false_alarms=alarms)),
            "verdicts changed after confirmation",
        )
        by = words_of(confirmed["by"])
        check(
            not (by & excluded)
            and not (family(confirmed["by"]) & excluded_families)
            and not (by & MODEL_WORDS)
            and not family(confirmed["by"]),
            "confirmation must come from a person",
        )
    check(isinstance(bound, dict), "binding must be an object")
    check(bound == binding, "adjudication is not bound to this run and its saved outputs")

    decisions = {}
    for entry in items(entries):
        fields(entry, "case bug auditor verdict reason")
        key = tuple(text(entry[k], LABEL) for k in ("case", "bug", "auditor"))
        check(key in expected, "unexpected adjudication")
        check(key not in decisions, "duplicate adjudication")
        check(entry["verdict"] in ("caught", "missed"), "invalid verdict")
        decisions[key] = dict(verdict=entry["verdict"], reason=text(entry["reason"]))
    check(decisions.keys() == expected, "incomplete adjudication")

    false_alarms = {}
    for entry in items(alarms):
        fields(entry, "case auditor count")
        key = (text(entry["case"], LABEL), text(entry["auditor"], LABEL))
        check(key in pairs, "unexpected false alarm entry")
        check(key not in false_alarms, "duplicate false alarm entry")
        check(type(entry["count"]) is int and entry["count"] >= 0, "invalid false alarm count")
        false_alarms[key] = entry["count"]
    check(false_alarms.keys() == pairs, "incomplete false alarm entries")
    data["person_confirmed"] = confirmed
    return data, decisions, false_alarms


def summarize(bugs, field, lines, valid_only):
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
        excluded = 0
        for entry in entries:
            if valid_only and not entry["valid_trial"]:
                excluded += 1
                continue
            rows = [kinds.setdefault(entry["kind"], counts()), totals]
            if not entry["followup"]:
                rows.append(subtotal)
            for row in rows:
                row[entry[field]] += 1
                if hint:
                    row["file_mentioned"] += int(entry["file_mentioned"])
        rows = [*sorted(kinds.items()), ("Excluding followups", subtotal), ("**Total**", totals)]
        for kind, row in rows:
            total = row["caught"] + row["missed"]
            row["total"] = total
            row["recall"] = row["caught"] / total if total else None
            small = total < MIN_KIND_SAMPLE
            row["sufficient_sample"] = not small
            recall = f"{row['recall']:.1%}" if total else "N/A"
            if small and total:
                recall = f"insufficient sample (n={total})"
            extra = f" {row['file_mentioned']} |" if hint else ""
            lines.append(
                f"| {name} | {kind} | {row['caught']} | {row['missed']} | {total} | {recall} |{extra}"
            )
        results[name] = dict(
            by_kind=kinds,
            totals=totals,
            excluding_followups=subtotal,
            excluded_invalid_trials=excluded,
        )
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
    legacy, binding = run_binding(out, run, selected, auditors)
    if not legacy:
        check(
            binding["fixture_sha256"] == sha(canonical(selected)),
            "fixture changed since the run",
        )
    expected = [
        (c["id"], bug["id"], name) for c in selected for bug in c["known_bugs"] for name in auditors
    ]
    pairs = {(c["id"], name) for c in selected for name in auditors}
    if write_template is not None:
        check(adjudication is None, "choose template or adjudication")
        check(not legacy, "legacy run cannot be bound; rerun replay with this version")
        entries = [dict(case=k, bug=b, auditor=a, verdict="", reason="") for k, b, a in expected]
        save(
            external(write_template),
            dict(
                adjudicator="",
                judge_kind="",
                judge_model="",
                judge_family="",
                person_confirmed=None,
                adjudicated_at="",
                method="",
                binding=binding,
                entries=entries,
                false_alarms=[dict(case=c, auditor=a, count=None) for c, a in sorted(pairs)],
            ),
        )
        return

    headline = {"label": HEADLINE}
    lines = ["# Auditor recall", "", f"## {HEADLINE}", ""]
    decisions = {}
    false_alarms = {}
    counted = False
    if adjudication is None or legacy:
        headline["message"] = LEGACY if legacy else UNJUDGED
        lines.append(headline["message"])
        check(adjudication is None or not legacy, LEGACY)
    else:
        metadata, decisions, false_alarms = load_adjudication(
            adjudication, set(expected), pairs, run, auditors, binding
        )
        confirmed = metadata["person_confirmed"]
        counted = confirmed is not None
        if not counted:
            headline["label"] = PROVISIONAL
            lines[2] = f"## {PROVISIONAL}"
            lines.append(
                "No person has confirmed these verdicts, "
                "so these numbers are provisional and must not drive role choice."
            )
            lines.append("")
        headline.update(metadata)
        headline["binding"] = binding
        lines.extend(
            [
                f"- Adjudicator: {metadata['adjudicator']}",
                f"- Judge: {metadata['judge_kind']}, {metadata['judge_model']}, "
                f"family {metadata['judge_family']}",
                "- Person confirmed: "
                + (f"{confirmed['by']} at {confirmed['confirmed_at']}" if confirmed else "no"),
                f"- Adjudicated at: {metadata['adjudicated_at']}",
                f"- Method: {metadata['method']}",
                f"- Bound run sha256: {binding['run_sha256']}",
            ]
        )

    bugs = {}
    diagnostics = {}
    traces = {}
    for name in auditors:
        bugs[name] = []
        issues = {
            "fetch_errors": [],
            "nonzero": [],
            "capped": [],
            "truncated": [],
            "tool_use": [],
            "unparsed_trace": [],
            "model_mismatch": [],
        }
        traces[name] = {}
        for c in selected:
            key = c["id"]
            folder = out / key / name
            fetch_error = (folder.parent / ".fetch-error.json").exists() and not folder.exists()
            valid = not fetch_error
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
                trace = meta.get("tool_trace")
                mismatch = False
                if trace is not None:
                    traces[name][key] = trace
                    if trace["tool_events"]:
                        issues["tool_use"].append(key)
                    if trace["format"] != "json-events":
                        issues["unparsed_trace"].append(key)
                    expected_model = CANDIDATES.get(name.casefold(), {}).get("model")
                    mismatch = any(m != expected_model for m in trace.get("models", []))
                    if mismatch:
                        issues["model_mismatch"].append(key)
                    if trace.get("review_text"):
                        output = trace["review_text"]
                valid = not (
                    meta["rc"]
                    or meta.get("output_truncated", meta["rc"] == 125)
                    or meta.get("truncated")
                    or mismatch
                    or (
                        trace is not None
                        and (
                            trace["tool_events"]
                            or trace["format"] != "json-events"
                            or not trace.get("review_text", "").strip()
                        )
                    )
                )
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
                        valid_trial=bool(valid),
                        **decision,
                        keyword_hint="caught" if caught(bug, output) else "missed",
                        file_mentioned=any(matches(Path(p).name, output) for p in bug["files"]),
                    )
                )
        diagnostics[name] = {k: dict(count=len(v), cases=v) for k, v in issues.items()}

    if decisions:
        summary = summarize(bugs, "verdict", lines, valid_only=True)
        headline["auditors"] = summary
        headline["counts_as_headline"] = counted
        lines.extend(["", "Headline recall counts valid trials only.", "", "### False alarms", ""])
        alarms = {}
        valid_cases = {
            name: {b["case"] for b in entries if b["valid_trial"]} for name, entries in bugs.items()
        }
        for name in auditors:
            total = sum(
                v for (c, a), v in false_alarms.items() if a == name and c in valid_cases[name]
            )
            alarms[name] = total
            lines.append(
                f"- {name}: {total} reported findings that match no known bug (valid trials only)"
            )
        lines.extend(["", "### Valid trials", ""])
        for name in auditors:
            excluded = summary[name]["excluded_invalid_trials"]
            lines.append(
                f"- {name}: {len(valid_cases[name])} valid trials, "
                f"{excluded} bugs excluded from the headline"
            )
        headline["false_alarms"] = alarms
    lines.extend(["", f"## {HINT}"])
    hint = dict(label=HINT, auditors=summarize(bugs, "keyword_hint", lines, valid_only=False))
    lines.extend(["", "## Run diagnostics", ""])
    for name, issues in diagnostics.items():
        for category, detail in issues.items():
            lines.append(
                f"- {name} {category} ({detail['count']}): "
                + (", ".join(detail["cases"]) or "none")
            )
    results = dict(
        headline=headline,
        keyword_hint=hint,
        diagnostics=diagnostics,
        tool_traces=traces,
        bugs=bugs,
    )
    for filename, body in [
        ("score.json", json.dumps(results, indent=2)),
        ("score.md", "\n".join(lines)),
    ]:
        path = out / filename
        check(not path.is_symlink(), "unsafe report path")
        path.write_text(body + "\n", encoding="utf-8")
    return results

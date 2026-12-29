"""Offline tests. No network, installed auditor or live credential required."""

import fcntl
import json
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from dontpanic_orchestrate.auditor_eval.__main__ import main
from dontpanic_orchestrate.auditor_eval.cases import ROOT, external, load_cases, validate
from dontpanic_orchestrate.auditor_eval.collect import collect
from dontpanic_orchestrate.auditor_eval.replay import (
    commands,
    execute,
    profile,
    prompt,
    replay,
)
from dontpanic_orchestrate.auditor_eval.score import caught, confirmation_sha256, score

REAL_REPLAY = replay


def replay(*args, **kwargs):
    kwargs.setdefault("usage_reader", lambda name: dict(LOW_USAGE))
    return REAL_REPLAY(*args, **kwargs)


SHA = "a" * 40


FABLE = 'claude -p --verbose --model claude-fable-5-2 --tools "" --strict-mcp-config'
FABLE += " --restricted --output-format stream-json"
ASTRA = "codex exec -c 'web_search=\"disabled\"' -m gpt-6.3-astra --disable shell_tool --disable unified_exec"
ASTRA += " --disable view_image --disable apps --disable browser_use --disable computer_use"
ASTRA += " --disable multi_agent --disable plugins --disable image_generation --disable hooks"
ASTRA += " --ignore-user-config --json -"
PROFILE = {"fable": FABLE, "astra": ASTRA}
LOW_USAGE = {
    "source": "test",
    "used_percent": 0,
    "resets_at": 4102444800,
    "recorded_at": datetime.now(timezone.utc).isoformat(),
}


def events(name, text):
    """Wrap review text in the JSON event stream the auditor profile requires."""
    if name == "fable":
        lines = [
            {
                "type": "system",
                "subtype": "init",
                "tools": [],
                "mcp_servers": [],
                "model": "claude-fable-5-2",
            },
            {"type": "result", "result": text},
        ]
    else:
        lines = [
            {"type": "thread.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": text}},
        ]
    return "\n".join(json.dumps(line) for line in lines) + "\n"


def cli_name(argv):
    return "fable" if Path(argv[0]).name == "claude" else "astra"


def spec(name, command=None, marker=None):
    base = command or PROFILE.get(name, FABLE)
    return f"{name}={base}" + (f" {marker}" if marker else "")


@pytest.fixture
def case():
    return load_cases()[0]


def test_fixture():
    cases = load_cases()
    assert 6 <= len(cases) <= 10
    assert all(c["base_sha"] != "RESOLVE" for c in cases)
    assert 2 <= sum(c["source"] == "post_merge_fix" for c in cases) <= 3
    follow = [c for c in cases if c["source"] == "followup_issue"]
    assert {c["pr"] for c in follow} == {106, 120, 231}
    assert all(b["severity"] == "followup" for c in follow for b in c["known_bugs"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("extra", 1),
        ("base_sha", "f" * 39),
        ("prefix_sha", "RESOLVE"),
        ("prefix_sha", "z" * 40),
        ("pr", True),
        ("repo", "../name"),
        ("id", "../x"),
        ("source", "unknown"),
        ("known_bugs", []),
    ],
)
def test_invalid_case(case, field, value):
    case[field] = value
    with pytest.raises(ValueError):
        validate([case])


@pytest.mark.parametrize(
    "field,value",
    [
        ("extra", 1),
        ("files", ["/Users/example/file"]),
        ("summary", "Jane Doe"),
        ("summary", "a@example.org"),
        ("keywords", [["ghp_" + "a" * 36]]),
        ("keywords", [[]]),
        ("files", ["../file"]),
        ("summary", "Two. Sentences."),
    ],
)
def test_invalid_bug(case, field, value):
    case["known_bugs"][0][field] = value
    with pytest.raises(ValueError):
        validate([case])


def test_match():
    bug = {"files": ["src/a.py", "src/b.py"], "keywords": [["one", "two"], ["three"]]}
    assert not caught(bug, "B.PY:42")
    assert not caught(bug, "someone three")
    assert not caught(bug, "two threes")
    assert caught(bug, "THREE and Two")
    assert not caught(bug, "one two")
    assert not caught(bug, "src/")


PARAPHRASES = {
    "auth-mode": "An API key is required but the CLI can still use OAuth.",
    "trusted-fields": "Users can forge isVerified and followerCount.",
    "history-id": "History IDs collide for repeat visits to the same restaurant.",
    "stale-tap": "A pending tap causes a review prompt on the next launch.",
    "lost-prompt": "The review prompt gets used up with no active scene.",
    "test-discovery": "The save conflict test is not part of admin npm test.",
    "functions-discovery": "In functions, npm test finds no test files.",
    "log-item": "Deep links expose itemId in info logs.",
    "route-gate": "Notifications navigate without the onboarding/auth check.",
    "rating-provenance": "Fake ratings are labeled as Google Places.",
    "dropped-import-ids": "Polling discards importedIDs on completion.",
}


@pytest.mark.parametrize(
    "bug", [bug for case in load_cases() for bug in case["known_bugs"]], ids=lambda b: b["id"]
)
def test_finding(bug):
    assert caught(bug, bug["summary"])
    assert caught(bug, PARAPHRASES[bug["id"]])
    if bug["id"] == "lost-prompt":
        assert caught(bug, "Version marked as prompted without an active scene for requestReview.")


def forbidden(*args, **kwargs):
    pytest.fail("unexpected command")


@pytest.mark.parametrize("usage", [70, 71, -1, float("nan")])
def test_gate(case, tmp_path, usage):
    with pytest.raises(ValueError, match="usage-pct"):
        replay(
            [case],
            commands([spec("astra")]),
            tmp_path / "run",
            usage_pct=usage,
            runner=forbidden,
            run=forbidden,
        )
    assert not (tmp_path / "run").exists()


def test_dry(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    out = tmp_path / "run"
    main(
        [
            "replay",
            "--dry-run",
            "--out",
            str(out),
            "--auditor",
            spec("astra"),
            "--cases",
            "glam-85,spindine-29",
            "--max-cases",
            "1",
        ]
    )
    plan = capsys.readouterr().out
    assert "glam-85" in plan and "spindine" not in plan and not out.exists()


def test_paths(tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(ROOT, target_is_directory=True)
    for path in [ROOT, ROOT / "sub", alias / "out"]:
        with pytest.raises(ValueError, match="outside"):
            external(path)
    with pytest.raises(ValueError):
        commands(["../escape=x"])


def test_collect():
    def fake(args):
        assert args[:3] == ["api", "--paginate", "--slurp"]
        url = args[-1]
        if "/issues?" in url:
            return [[dict(number=7, body="Follow-ups from bot's review of #1")]]
        if "/reviews?" in url:
            if "/1/" not in url:
                return [[]]
            review = dict(
                id=4, state="CHANGES_REQUESTED", user={"login": "BOT"}, commit_id="b" * 40
            )
            return [
                [
                    review,
                    dict(review, state="APPROVED"),
                    dict(review, user={"login": "other"}),
                    dict(review, commit_id=None),
                ]
            ]
        first = dict(number=1, title="First", merged_at="2025-01", head={"sha": SHA})
        return [
            [first],
            [
                dict(first, number=2, merged_at="2025-02", body="Fixes a bug introduced by #1"),
                dict(
                    first, number=4, merged_at="2025-03", title="fix(admin): polling", body="See #1"
                ),
                dict(first, number=5, merged_at="2025-04", title="See #1"),
                dict(first, number=3, merged_at=None, title="Fix regression in #1"),
            ],
        ]

    drafts = collect(["Org/Repo"], "bot", fake)
    assert len(drafts) == 4
    assert {c["source"]: c["prefix_sha"] for c in drafts} == {
        "followup_issue": SHA,
        "post_merge_fix": SHA,
        "sentinel_changes_requested": "b" * 40,
    }
    assert all(c["pr"] == 1 and not c["known_bugs"] for c in drafts)


def test_replay_score(case, tmp_path):
    case["base_sha"] = "RESOLVE"
    bug = case["known_bugs"][0]

    def fake(args):
        root = f"repos/{case['repo']}"
        if args == ["api", f"{root}/pulls/{case['pr']}"]:
            return dict(base={"sha": SHA}, title="Title here", body="private notes")
        assert args == ["api", f"{root}/compare/{SHA}...{case['prefix_sha']}"]
        return {"files": [{"filename": "sample", "patch": "+change" + "é" * 100}]}

    def audit(argv, payload, timeout, folder, limit):
        assert timeout == 2
        s = payload.decode()
        assert "Title here" in s and "+change" in s and "[diff truncated]" in s
        assert len(payload.split(b"Diff:\n")[1].split(b"\n[diff truncated]")[0]) <= 25
        assert bug["summary"] not in s and "private notes" not in s and bug["id"] not in s
        hit = " ".join(group[0] for group in bug["keywords"])
        review = "No bugs found in " + bug["files"][0] if Path(argv[0]).name == "codex" else hit
        (folder / "stdout").write_text(events(cli_name(argv), review))
        (folder / "stderr").write_text(hit)
        return int(argv[-1] == "fail"), False

    auditors = commands(
        [
            spec("fable"),
            spec("astra"),
        ]
    )
    replay(
        [case], auditors, tmp_path, usage_pct=69, runner=fake, run=audit, max_bytes=25, timeout=2
    )
    folder = tmp_path / case["id"] / "fable"
    meta = json.loads((folder / "meta.json").read_bytes())
    assert meta["bytes"] == len((folder / "stdout").read_bytes()) and meta["duration"] >= 0
    assert meta["truncated"] and meta["base_sha"] == SHA
    result = score([case], tmp_path)
    assert result == json.loads((tmp_path / "score.json").read_bytes())
    hints = result["keyword_hint"]["auditors"]
    assert hints["fable"]["by_kind"][case["kind"]]["recall"] == 1
    assert result["bugs"]["astra"][0]["keyword_hint"] == "missed"
    assert result["bugs"]["astra"][0]["file_mentioned"]
    assert hints["astra"]["totals"]["file_mentioned"] == 1
    assert result["diagnostics"]["fable"]["truncated"]["cases"] == [case["id"]]
    assert "auditors" not in result["headline"]
    md = (tmp_path / "score.md").read_text()
    assert "fable truncated (1): " + case["id"] in md
    assert "no adjudication recorded; keyword results are a hint only" in md
    assert "100.0%" not in md.split("Keyword hint (secondary)")[0]
    assert hints["fable"]["totals"]["recall"] == 1
    assert (
        "| fable | **Total** | 1 | 0 | 1 | insufficient sample (n=1) |"
        in (tmp_path / "score.md").read_text()
    )


def test_pinned_base(case, tmp_path):
    case["base_sha"] = SHA

    def fake(args):
        if "/pulls/" in args[-1]:
            return {"title": "Pinned", "base": {"sha": "c" * 40}}
        assert args[-1].endswith(f"/compare/{SHA}...{case['prefix_sha']}")
        return {"files": [{"filename": "x", "patch": "+ok"}]}

    auditors = commands([spec("astra")])
    replay([case], auditors, tmp_path, usage_pct=0, runner=fake)
    replay([case], auditors, tmp_path, usage_pct=0, runner=forbidden, run=forbidden)
    with pytest.raises(ValueError, match="empty output"):
        replay(
            [case],
            commands([spec("fable")]),
            tmp_path,
            usage_pct=0,
            runner=forbidden,
        )


def test_doc_counts():
    cases = load_cases()
    bugs = sum(len(c["known_bugs"]) for c in cases)
    doc = (ROOT / "docs/AUDITOR_EVAL.md").read_text()
    assert f"{bugs} bugs across {len(cases)} PRs" in doc


# Compact samples of terms present in the historical patches, including
# combinations that previously gave credit for echoing the prompt.
PATCH_TERMS = {
    "dontpanic-112": "oauth API key API-key GEMINI_API_KEY still bypass instead of",
    "glam-85": "can modify write set",
    "spindine-89": "history restaurant restaurantID selection",
    "spindine-29": "pending userdefaults review prompt requestReview foregroundActive recordPromptShown mark",
    "spindine-106": "saveConflict save conflict not run",
    "dontpanic-120": "functions vitest",
    "glam-231": "log info notification notifications deep link onboarding auth",
    "spindine-90": "ratingSource provenance google_places synthetic",
    "spindine-59": "importedIDs missing pipeline",
}


@pytest.mark.parametrize("entry", load_cases(), ids=lambda c: c["id"])
def test_blind(entry, tmp_path):
    bugs = entry["known_bugs"]
    files = [
        {"filename": f, "patch": "+" + PATCH_TERMS[entry["id"]]} for b in bugs for f in b["files"]
    ]

    def fake(args):
        if "/pulls/" in args[-1]:
            return {"title": "Review changes", "body": json.dumps(bugs)}
        return {"files": files}

    def audit(argv, payload, timeout, folder, limit):
        assert payload == prompt("Review changes", files, 100000)[0]
        review = payload.decode()
        for bug in bugs:
            assert bug["summary"] not in review and bug["id"] not in review
            assert not caught(bug, review)
            for path in bug["files"]:
                assert not caught(bug, "No bugs found in " + Path(path).name)
        (folder / "stdout").write_text(events(cli_name(argv), payload.decode()))
        (folder / "stderr").touch()
        return 0, False

    replay([entry], commands([spec("astra")]), tmp_path, usage_pct=0, runner=fake, run=audit)
    result = score([entry], tmp_path)["keyword_hint"]["auditors"]["astra"]
    assert result["totals"]["caught"] == 0
    assert result["totals"]["file_mentioned"] == len(bugs)
    assert result["excluding_followups"]["total"] == (
        0 if entry["source"] == "followup_issue" else len(bugs)
    )


def test_common_dir(tmp_path, monkeypatch):
    root = tmp_path / "linked"
    root.mkdir()
    main = tmp_path / "main"
    gitdir = main / ".git/worktrees/linked"
    gitdir.mkdir(parents=True)
    (root / ".git").write_text(f"gitdir: {gitdir}")
    (gitdir / "commondir").write_text("../..")
    monkeypatch.setitem(external.__globals__, "ROOT", root)
    with pytest.raises(ValueError, match="outside"):
        external(main / "results")


def fake_gh(args):
    if "/pulls/" in args[-1]:
        return {"title": "Title"}
    return {"files": [{"filename": "sample", "patch": "+change"}]}


def test_fetch_resume(tmp_path):
    cases = load_cases()[:2]
    auditors = commands([spec("astra")])

    def flaky(args):
        if "/pulls/112" in args[-1]:
            raise subprocess.CalledProcessError(1, ["gh"])
        return fake_gh(args)

    replay(cases, auditors, tmp_path, usage_pct=0, runner=flaky)
    assert score(cases, tmp_path)["diagnostics"]["astra"]["fetch_errors"]["cases"] == [
        cases[0]["id"]
    ]

    path = tmp_path / "review.json"
    score(cases, tmp_path, write_template=path)
    review = json.loads(path.read_bytes())
    review.update(
        adjudicator="panel-1",
        judge_kind="person",
        judge_model="none",
        judge_family="person",
        adjudicated_at="2026-01-01",
        method="manual",
    )
    for alarm in review["false_alarms"]:
        alarm["count"] = 0
    for entry in review["entries"]:
        entry.update(verdict="missed", reason="No finding.")
    confirm(review)
    path.write_text(json.dumps(review))
    result = score(cases, tmp_path, adjudication=path)
    assert result["bugs"]["astra"][0]["keyword_hint"] == "missed"
    review["entries"][0]["verdict"] = "caught"
    confirm(review)
    path.write_text(json.dumps(review))
    with pytest.raises(ValueError, match="fetch error"):
        score(cases, tmp_path, adjudication=path)

    def retry(args):
        assert cases[0]["repo"] in args[-1]
        return fake_gh(args)

    replay(cases, auditors, tmp_path, usage_pct=0, runner=retry)
    assert score(cases, tmp_path)["diagnostics"]["astra"]["fetch_errors"]["cases"] == []


@pytest.mark.parametrize("fd", [1, 2])
def test_cap(case, tmp_path, fd):
    code = f"import os,time; os.write({3 - fd},b'x'); os.write({fd},b'a'*2000000); time.sleep(10)"
    replay(
        [case],
        commands([spec("astra")]),
        tmp_path,
        usage_pct=0,
        runner=fake_gh,
        run=lambda argv, *rest: execute([sys.executable, "-c", code], *rest),
        max_output_bytes=8192,
        timeout=3,
    )
    folder = tmp_path / case["id"] / "astra"
    meta = json.loads((folder / "meta.json").read_bytes())
    assert meta["rc"] == 125 and meta["output_truncated"]
    assert meta["bytes"] + meta["stderr_bytes"] == 8192
    assert sum((folder / f).stat().st_size for f in ("stdout", "stderr")) == 8192


@pytest.mark.parametrize("size", [8192, 8193, 9000, 16384, 60000, 65537])
def test_immediate_exit(tmp_path, size):
    code = f"import sys; sys.stdout.buffer.write(b'x' * {size})"
    result = execute([sys.executable, "-c", code], b"", 3, tmp_path, 8192)
    assert result == ((0, False) if size == 8192 else (125, True))
    assert (tmp_path / "stdout").read_bytes() == b"x" * 8192


@pytest.mark.parametrize("size", [8192, 8193])
def test_group_permission_race(tmp_path, monkeypatch, size):
    attempts = []

    def denied(pid, sig):
        attempts.append(pid)
        raise PermissionError

    monkeypatch.setattr("os.killpg", denied)
    code = f"import sys; sys.stdout.buffer.write(b'x' * {size})"
    result = execute([sys.executable, "-c", code], b"", 3, tmp_path, 8192)
    assert result == ((0, False) if size == 8192 else (125, True))
    assert attempts


@pytest.mark.parametrize("normal_exit", [False, True])
def test_group_cleanup(tmp_path, normal_exit):
    # A live grandchild holds this lock. Zombies release it even on CI without an init reaper.
    lock = tmp_path / "lock"
    child = "import fcntl,sys,time; f=open(sys.argv[1],'w'); fcntl.flock(f,2); print('locked',flush=True); time.sleep(10)"
    parent = "import subprocess,sys; subprocess.run([sys.executable,'-c',*sys.argv[1:]])"
    if normal_exit:
        # Wait for the lock, then exit without leaving either auditor pipe open.
        parent = (
            "import subprocess as sp,sys; "
            "p=sp.Popen([sys.executable,'-c',*sys.argv[1:]],stdout=sp.PIPE,stderr=sp.DEVNULL); "
            "print(p.stdout.readline().decode().strip())"
        )
    result = execute([sys.executable, "-c", parent, child, str(lock)], b"review", 1, tmp_path, 8192)
    assert result == (0 if normal_exit else 124, False)
    assert (tmp_path / "stdout").read_text().strip() == "locked"
    with lock.open() as stream:
        for _ in range(100):
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                time.sleep(0.01)
    pytest.fail("grandchild survived group cleanup")


@pytest.fixture
def judged(tmp_path):
    cases = load_cases()
    keywords = " ".join(
        word for c in cases for b in c["known_bugs"] for group in b["keywords"] for word in group
    )
    outputs = {
        "fable": keywords + "\nNo issues found.",
        "astra": "Two history rows use identical identities.",
    }

    def audit(argv, payload, timeout, folder, limit):
        name = "fable" if Path(argv[0]).name == "claude" else "astra"
        (folder / "stdout").write_text(events(name, outputs[name]))
        (folder / "stderr").touch()
        return (125, True) if name == "fable" else (0, False)

    replay(
        cases,
        commands([spec("fable"), spec("astra")]),
        tmp_path,
        usage_pct=0,
        runner=fake_gh,
        run=audit,
    )
    path = tmp_path / "review.json"
    main(["score", "--out", str(tmp_path), "--write-template", str(path)])
    data = json.loads(path.read_bytes())
    assert len(data["entries"]) == 22
    data.update(
        adjudicator="review-panel-1",
        judge_kind="person",
        judge_model="none",
        judge_family="person",
        adjudicated_at="2026-01-01",
        method="manual review",
    )
    for e in data["entries"]:
        assert e["verdict"] == e["reason"] == ""
        if e["auditor"] == "astra" and e["bug"] == "history-id":
            e.update(verdict="caught", reason="Identifies repeated row identity.")
        else:
            e.update(verdict="missed", reason="No finding for this bug.")
    for e in data["false_alarms"]:
        assert e["count"] is None
        e["count"] = 2 if e["auditor"] == "fable" else 0
    confirm(data)
    return path, data


def test_headline(judged, tmp_path):
    path, data = judged
    data["adjudicated_at"] = "2026-01-01T12:30:00Z"
    confirm(data)
    path.write_text(json.dumps(data))
    main(["score", "--out", str(tmp_path), "--adjudication", str(path)])
    result = json.loads((tmp_path / "score.json").read_bytes())
    md = (tmp_path / "score.md").read_text()
    first, second = md.split("## Keyword hint (secondary)")
    assert "## Adjudicated (headline)" in first and data["adjudicator"] in first
    assert data["adjudicated_at"] in first and data["method"] in first
    # fable trials were capped, so they are invalid and excluded from the headline.
    assert "| fable | **Total** | 0 | 0 | 0 | N/A |" in first
    assert "| astra | **Total** | 1 | 10 | 11 | 9.1% |" in first
    assert "| fable | **Total** | 11 | 0 | 11 | 100.0% |" in second
    assert "fable capped (9)" in second
    assert "- fable: 0 reported findings that match no known bug (valid trials only)" in first
    assert list(result)[:2] == ["headline", "keyword_hint"]
    assert result["headline"]["label"] == "Adjudicated (headline)"
    assert result["headline"]["counts_as_headline"] is True
    assert result["keyword_hint"]["label"] == "Keyword hint (secondary)"
    assert result["headline"]["adjudicator"] == data["adjudicator"]
    humans = result["headline"]["auditors"]
    assert humans["fable"]["totals"]["caught"] == 0
    assert humans["fable"]["excluded_invalid_trials"] == 11
    assert humans["astra"]["excluding_followups"]["caught"] == 1
    assert result["keyword_hint"]["auditors"]["fable"]["totals"]["caught"] == 11
    assert result["diagnostics"]["fable"]["capped"]["count"] == 9
    for name in ("fable", "astra"):
        bug = next(b for b in result["bugs"][name] if b["bug"] == "history-id")
        assert bug["reason"]
        assert bug["verdict"] == ("caught" if name == "astra" else "missed")
        assert bug["keyword_hint"] == ("missed" if name == "astra" else "caught")


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["entries"].pop(),
        lambda d: d["entries"].append(d["entries"][0]),
        lambda d: d["entries"][0].update(auditor="absent"),
        lambda d: d["entries"][0].update(verdict="maybe"),
        lambda d: d["entries"][0].update(reason="  "),
        lambda d: d.pop("adjudicator"),
        lambda d: d.update(adjudicator=" "),
        lambda d: d.update(adjudicated_at="not a date"),
        lambda d: d.update(adjudicated_at="2026-02-30T12:00:00Z"),
        lambda d: d.update(adjudicator="bad\nvalue"),
        lambda d: d.update(method="bad\tvalue"),
        lambda d: d["entries"][0].update(reason="bad\nvalue"),
    ],
)
def test_invalid_adjudication(judged, tmp_path, change):
    path, data = judged
    change(data)
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        score(load_cases(), tmp_path, adjudication=path)
    assert not (tmp_path / "score.json").exists()


@pytest.mark.parametrize("contents", ["", "  \n", "\ufeff\n"])
def test_empty_blocklist(tmp_path, monkeypatch, case, contents):
    block = tmp_path / "blocked"
    block.write_text(contents, encoding="utf-8")
    monkeypatch.setenv("AUDITOR_EVAL_BLOCKLIST", str(block))
    with pytest.raises(ValueError, match="^empty blocklist$"):
        validate([case])


@pytest.mark.parametrize("summary", ["Contains ZZQPLIX.", "zzqplix_x", "x_zzqplix"])
def test_blocklist_boundaries(tmp_path, monkeypatch, case, summary):
    block = tmp_path / "blocked"
    block.write_text("Zzqplix", encoding="utf-8-sig")
    monkeypatch.setenv("AUDITOR_EVAL_BLOCKLIST", str(block))
    case["known_bugs"][0]["summary"] = summary
    with pytest.raises(ValueError, match="sensitive text"):
        validate([case])


def test_private_words(judged, tmp_path, monkeypatch, case):
    path, data = judged
    block = tmp_path / "blocked"
    block.write_text("Zzqplix\nVvqblorp\n")
    monkeypatch.setenv("AUDITOR_EVAL_BLOCKLIST", str(block))
    bug = case["known_bugs"][0]
    bug["summary"] = "Prefixzzqplix"
    validate([case])
    bug["summary"] = "Contains ZZQPLIX."
    with pytest.raises(ValueError) as err:
        validate([case])
    assert "zzqplix" not in str(err.value).lower()
    for obj, key in [(data, "method"), (data, "adjudicator"), (data["entries"][0], "reason")]:
        old = obj[key]
        obj[key] = "(vvQblorp)"
        path.write_text(json.dumps(data))
        with pytest.raises(ValueError) as err:
            score(load_cases(), tmp_path, adjudication=path)
        assert "vvqblorp" not in str(err.value).lower()
        obj[key] = old


def test_external_files(tmp_path, monkeypatch, case):
    alias = tmp_path / "alias"
    alias.symlink_to(ROOT / "docs/AUDITOR_EVAL.md")
    monkeypatch.setenv("AUDITOR_EVAL_BLOCKLIST", str(alias))
    with pytest.raises(ValueError, match="outside"):
        validate([case])
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    block = tmp_path / "words"
    block.write_text("Zzqplix")
    subprocess.run(["git", "add", "words"], cwd=tmp_path, check=True)
    monkeypatch.setenv("AUDITOR_EVAL_BLOCKLIST", str(block))
    with pytest.raises(ValueError, match="untracked"):
        validate([case])


def test_template_protection(judged, tmp_path, monkeypatch):
    path, _ = judged
    cases = load_cases()
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        score(cases, tmp_path, write_template=path)
    assert path.read_bytes() == before
    root = tmp_path / "checkout"
    root.mkdir()
    monkeypatch.setitem(external.__globals__, "ROOT", root)
    with pytest.raises(ValueError, match="outside"):
        score(cases, tmp_path, write_template=root / "review.json")
    assert not list(root.iterdir())


def confirm(data, by="owner-review", at="2026-01-02"):
    """Attach a person confirmation bound to the current verdicts."""
    digest = confirmation_sha256(data)
    data["person_confirmed"] = dict(by=by, confirmed_at=at, verdicts_sha256=digest)
    return data


def fill(path, **judge):
    data = json.loads(path.read_bytes())
    data.update(
        adjudicator="review-panel-1",
        judge_kind="person",
        judge_model="none",
        judge_family="person",
        adjudicated_at="2026-01-01",
        method="manual review",
    )
    data.update(judge)
    for e in data["entries"]:
        e.update(verdict="missed", reason="No finding.")
    for e in data["false_alarms"]:
        e["count"] = 0
    if "person_confirmed" not in judge:
        confirm(data)
    elif isinstance(data["person_confirmed"], dict) and not data["person_confirmed"].get(
        "verdicts_sha256"
    ):
        data["person_confirmed"]["verdicts_sha256"] = confirmation_sha256(data)
    path.write_text(json.dumps(data))
    return data


def fresh(tmp_path, truncated_cases=()):
    def fake(args):
        if "/pulls/" in args[-1]:
            return {"title": "Title " + args[-1]}
        return {"files": [{"filename": "sample", "patch": "+change"}]}

    def audit(argv, payload, timeout, folder, limit):
        (folder / "stdout").write_text(events("astra", "No bugs found."))
        (folder / "stderr").touch()
        return 0, False

    cases = load_cases()
    replay(cases, commands([spec("astra")]), tmp_path, runner=fake, run=audit)
    path = tmp_path / "review.json"
    score(cases, tmp_path, write_template=path)
    return cases, path


# Finding 1 (high): judge independence, person confirmation and run binding.


def test_judge_cannot_be_candidate(tmp_path):
    cases, path = fresh(tmp_path)
    for judge in (
        dict(adjudicator="fable (independent judge)"),
        dict(judge_kind="model", judge_model="claude-fable-5-2", judge_family="anthropic"),
        dict(judge_kind="model", judge_model="reviewer-x", judge_family="Anthropic"),
        dict(judge_kind="model", judge_model="gpt-6.3-astra", judge_family="openai"),
        dict(judge_kind="model", judge_model="astra", judge_family="other"),
    ):
        fill(path, **judge)
        with pytest.raises(ValueError, match="candidate|measured"):
            score(cases, tmp_path, adjudication=path)


def test_unconfirmed_model_is_provisional(tmp_path):
    cases, path = fresh(tmp_path)
    fill(
        path,
        judge_kind="model",
        judge_model="reviewer-x",
        judge_family="other-lab",
        person_confirmed=None,
    )
    result = score(cases, tmp_path, adjudication=path)
    assert result["headline"]["counts_as_headline"] is False
    assert result["headline"]["label"].startswith("Provisional")
    assert "Provisional adjudication (not the headline)" in (tmp_path / "score.md").read_text()
    fill(
        path,
        judge_kind="model",
        judge_model="reviewer-x",
        judge_family="other-lab",
        person_confirmed=dict(by="owner-review", confirmed_at="2026-01-02", verdicts_sha256=""),
    )
    result = score(cases, tmp_path, adjudication=path)
    assert result["headline"]["counts_as_headline"] is True
    assert result["headline"]["label"] == "Adjudicated (headline)"


def test_binding_detects_changed_output_or_run(judged, tmp_path):
    path, data = judged
    path.write_text(json.dumps(data))
    out = tmp_path / "spindine-89" / "astra" / "stdout"
    before = out.read_bytes()
    out.write_bytes(before + b" edited")
    with pytest.raises(ValueError, match="changed since the run"):
        score(load_cases(), tmp_path, adjudication=path)
    out.write_bytes(before)
    data["binding"]["run_sha256"] = "0" * 64
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="not bound|changed after confirmation"):
        score(load_cases(), tmp_path, adjudication=path)


def test_fixture_change_detected(judged, tmp_path):
    path, data = judged
    path.write_text(json.dumps(data))
    cases = load_cases()
    cases[2]["known_bugs"][0]["summary"] = "Edited summary"
    with pytest.raises(ValueError, match="fixture changed"):
        score(cases, tmp_path, adjudication=path)


# Finding 2 (medium): blindness enforced outside the prompt.


def test_profiles_required():
    for bad in (
        "other=" + ASTRA,
        "astra=codex exec -m gpt-6.3-astra --sandbox read-only --json -",
        "fable=claude -p --model claude-fable-5-2 --output-format stream-json",
        'fable=claude -p --model claude-opus --tools "" --strict-mcp-config --restricted'
        " --output-format stream-json",
        "astra=" + ASTRA + " --add-dir /Users",
        "astra=python -m something",
    ):
        name, _, cmd = bad.partition("=")
        with pytest.raises(ValueError):
            profile(name, shlex.split(cmd))
    assert profile("astra", commands([spec("astra")])["astra"])["family"] == "openai"
    assert profile("fable", commands([spec("fable")])["fable"])["family"] == "anthropic"


def test_child_env_allowlist(tmp_path, monkeypatch):
    monkeypatch.setenv("AUDITOR_EVAL_SECRET_PROBE", "leak")
    monkeypatch.setenv("GH_TOKEN", "leak")
    code = "import os,json; print(json.dumps(sorted(os.environ)))"
    assert execute([sys.executable, "-c", code], b"", 5, tmp_path, 65536) == (0, False)
    names = json.loads((tmp_path / "stdout").read_text())
    assert "AUDITOR_EVAL_SECRET_PROBE" not in names and "GH_TOKEN" not in names
    isolation = json.loads((tmp_path / ".isolation.json").read_bytes())
    assert set(isolation["env_allowlist"]) <= set(names)


def test_tool_trace_recorded():
    from dontpanic_orchestrate.auditor_eval.replay import tool_trace

    codex = b'{"type":"item.completed","item":{"type":"command_execution"}}\n'
    codex += b'{"type":"item.completed","item":{"type":"agent_message","text":"ok"}}\n'
    assert tool_trace("astra", codex)["tool_events"] == ["command_execution"]
    claude = b'{"type":"system","subtype":"init","tools":[],"mcp_servers":[]}\n'
    claude += b'{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Read"}]}}\n'
    assert tool_trace("fable", claude)["tool_events"] == ["Read"]
    assert tool_trace("astra", b"plain text")["format"] == "unparsed"


# Finding 3 (medium): usage and model limits are measured, not self-reported.


def test_usage_measured(case, tmp_path):
    auditors = commands([spec("astra")])
    with pytest.raises(ValueError, match="cannot verify"):
        REAL_REPLAY([case], commands([spec("fable")]), tmp_path / "f", runner=forbidden)
    with pytest.raises(ValueError, match="at or above"):
        replay(
            [case],
            auditors,
            tmp_path / "h",
            runner=forbidden,
            usage_reader=lambda name: dict(LOW_USAGE, used_percent=70),
        )
    assert not (tmp_path / "h").exists()

    def audit(argv, payload, timeout, folder, limit):
        (folder / "stdout").write_text(events(cli_name(argv), "x"))
        (folder / "stderr").touch()
        return 0, False

    replay([case], auditors, tmp_path / "ok", runner=fake_gh, run=audit)
    run = json.loads((tmp_path / "ok" / "run.json").read_bytes())
    assert run["usage"]["measured"]["astra"]["used_percent"] == 0
    assert run["profiles"]["astra"]["model"] == "gpt-6.3-astra"
    assert run["candidates"] == ["astra", "fable"]


# Finding 4 (medium): resume pins prompt, title, fixture.


def test_resume_reuses_pinned_prompt(tmp_path):
    cases = load_cases()[:1]
    seen = []
    titles = iter(["First title", "Changed title"])

    def fake(args):
        if "/pulls/" in args[-1]:
            return {"title": next(titles)}
        return {"files": [{"filename": "sample", "patch": "+change"}]}

    def audit(argv, payload, timeout, folder, limit):
        seen.append(payload)
        (folder / "stdout").write_text(events(cli_name(argv), "x"))
        (folder / "stderr").touch()
        return 0, False

    replay(cases, commands([spec("fable")]), tmp_path, runner=fake, run=audit)
    replay(
        cases, commands([spec("fable"), spec("astra")]), tmp_path / "two", runner=fake, run=audit
    )
    shutil.rmtree(tmp_path / "two" / cases[0]["id"] / "astra")
    replay(
        cases,
        commands([spec("fable"), spec("astra")]),
        tmp_path / "two",
        runner=forbidden,
        run=audit,
    )
    assert len(seen) == 4 and seen[1] == seen[2] == seen[3]
    assert b"Changed title" in seen[3] and b"First title" not in seen[3]
    pinned = tmp_path / "two" / cases[0]["id"] / "prompt.txt"
    pinned.write_bytes(b"tampered")
    shutil.rmtree(tmp_path / "two" / cases[0]["id"] / "astra")
    with pytest.raises(ValueError, match="pinned prompt changed"):
        replay(cases, commands([spec("fable"), spec("astra")]), tmp_path / "two", run=audit)


# Finding 5 (medium): headline counts valid trials only.


def test_invalid_trials_excluded(judged, tmp_path):
    path, data = judged
    for e in data["entries"]:
        if e["auditor"] == "fable":
            e["verdict"] = "caught"
    confirm(data)
    path.write_text(json.dumps(data))
    result = score(load_cases(), tmp_path, adjudication=path)
    fable = result["headline"]["auditors"]["fable"]
    assert fable["totals"]["total"] == 0 and fable["excluded_invalid_trials"] == 11
    assert all(not b["valid_trial"] for b in result["bugs"]["fable"])


# Finding 6 (medium): false alarms counted and small per-kind samples flagged.


def test_false_alarms_required(judged, tmp_path):
    path, data = judged
    data["false_alarms"][0]["count"] = None
    data["person_confirmed"] = None
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="false alarm"):
        score(load_cases(), tmp_path, adjudication=path)


def test_small_kind_sample(judged, tmp_path):
    path, data = judged
    path.write_text(json.dumps(data))
    score(load_cases(), tmp_path, adjudication=path)
    md = (tmp_path / "score.md").read_text()
    first = md.split("## Keyword hint (secondary)")[0]
    assert "| astra | python | 0 | 1 | 1 | insufficient sample (n=1) |" in first


# Fable audit follow-ups.


def test_judge_bypasses_rejected(tmp_path):
    cases, path = fresh(tmp_path)
    for judge in (
        dict(judge_kind="person", judge_model="claude-fable-5-2"),
        dict(adjudicator="claude-fable-5-2"),
        dict(judge_kind="model", judge_model="opus-5-5", judge_family="other"),
        dict(judge_kind="model", judge_model="chatgpt-x", judge_family="other"),
        dict(judge_kind="model", judge_model="reviewer-x", judge_family="other"),
        dict(adjudicator="review-bot", judge_kind="person"),
    ):
        fill(path, **judge)
        with pytest.raises(ValueError):
            score(cases, tmp_path, adjudication=path)
    for by in ("claude-fable-5-2", "review-bot", "astra"):
        fill(
            path,
            judge_kind="model",
            judge_model="reviewer-x",
            judge_family="other-lab",
            person_confirmed=dict(by=by, confirmed_at="2026-01-02", verdicts_sha256=""),
        )
        with pytest.raises(ValueError, match="person"):
            score(cases, tmp_path, adjudication=path)


def test_exact_profile_allowlist():
    import shlex as sh

    for bad in (
        "astra=" + ASTRA + " -s danger-full-access",
        "astra=" + ASTRA + " -cweb_search=live",
        "astra=" + ASTRA + " --enable shell_tool",
        "astra=" + ASTRA + " -p myprof",
        "astra=" + ASTRA + " -C/Users",
        "fable=" + FABLE + " --fallback-model opus",
        "fable=" + FABLE + " --continue",
        "fable=" + FABLE + " --resume",
        "fable=" + FABLE.replace(" --verbose", ""),
        "fable=/tmp/evil/claude" + FABLE[len("claude") :],
    ):
        name, _, cmd = bad.partition("=")
        with pytest.raises(ValueError):
            profile(name, sh.split(cmd))


def test_meta_change_breaks_binding(judged, tmp_path):
    path, data = judged
    path.write_text(json.dumps(data))
    meta = tmp_path / "spindine-89" / "astra" / "meta.json"
    record = json.loads(meta.read_bytes())
    record["rc"] = 1
    meta.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="not bound"):
        score(load_cases(), tmp_path, adjudication=path)


def test_stale_usage_refused(case, tmp_path):
    with pytest.raises(ValueError, match="stale"):
        replay(
            [case],
            commands([spec("astra")]),
            tmp_path / "s",
            runner=forbidden,
            usage_reader=lambda name: dict(LOW_USAGE, used_percent=1, resets_at=1),
        )


def test_interrupted_prompt_recovers(tmp_path):
    cases = load_cases()[:1]

    def audit(argv, payload, timeout, folder, limit):
        (folder / "stdout").write_text(events(cli_name(argv), "x"))
        (folder / "stderr").touch()
        return 0, False

    replay(cases, commands([spec("astra")]), tmp_path, runner=fake_gh, run=audit)
    directory = tmp_path / cases[0]["id"]
    shutil.rmtree(directory / "astra")
    (directory / "prompt.json").unlink()
    replay(cases, commands([spec("astra")]), tmp_path, runner=fake_gh, run=audit)
    assert (directory / "prompt.json").is_file() and (directory / "astra").is_dir()


def test_json_output_keyword_hint(case, tmp_path):
    bug = case["known_bugs"][0]
    words = "\n".join(group[0] for group in bug["keywords"])

    def audit(argv, payload, timeout, folder, limit):
        (folder / "stdout").write_text(events("astra", words))
        (folder / "stderr").touch()
        return 0, False

    replay([case], commands([spec("astra")]), tmp_path, runner=fake_gh, run=audit)
    result = score([case], tmp_path)
    assert result["bugs"]["astra"][0]["keyword_hint"] == "caught"


needs_sandbox = pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").exists(),
    reason="sandbox-exec is macOS only",
)


@needs_sandbox
def test_sandbox_denies_sibling_checkouts(tmp_path):
    sibling = Path("/private/tmp")
    target = next((p for p in sibling.iterdir() if p.is_dir()), None)
    if target is None:
        pytest.skip("no sibling directory")
    folder = tmp_path / "out" / "case" / "stage"
    folder.mkdir(parents=True)
    rc, _ = execute(["/bin/ls", str(target)], b"", 5, folder, 65536)
    assert rc != 0 and b"not permitted" in (folder / "stderr").read_bytes()


# Manual --usage-pct override for Fable (no local Claude usage record).


def no_local_usage(name):
    return None


def quiet(argv, payload, timeout, folder, limit):
    (folder / "stdout").write_text(events(cli_name(argv), "No bugs found."))
    (folder / "stderr").touch()
    return 0, False


def test_fable_override_accepts_below_70(case, tmp_path):
    REAL_REPLAY(
        [case],
        commands([spec("fable")]),
        tmp_path,
        usage_pct=30,
        runner=fake_gh,
        run=quiet,
        usage_reader=no_local_usage,
    )
    usage = json.loads((tmp_path / "run.json").read_bytes())["usage"]
    fable = usage["measured"]["fable"]
    assert fable["source"] == "manual-override" and fable["flag"] == "--usage-pct"
    assert fable["used_percent"] == 30 and usage["operator_reported_pct"] == 30


@pytest.mark.parametrize("usage", [70, 85, -1, float("nan")])
def test_fable_override_rejects_bad_values(case, tmp_path, usage):
    with pytest.raises(ValueError, match="usage-pct|override"):
        REAL_REPLAY(
            [case],
            commands([spec("fable")]),
            tmp_path / "f",
            usage_pct=usage,
            runner=forbidden,
            run=forbidden,
            usage_reader=no_local_usage,
        )
    assert not (tmp_path / "f").exists()


def test_fable_requires_override_when_unreadable(case, tmp_path):
    with pytest.raises(ValueError, match="requires a manual --usage-pct override"):
        REAL_REPLAY(
            [case],
            commands([spec("fable")]),
            tmp_path / "f",
            runner=forbidden,
            run=forbidden,
            usage_reader=no_local_usage,
        )
    assert not (tmp_path / "f").exists()


def test_override_does_not_bypass_astra(case, tmp_path):
    with pytest.raises(ValueError, match="cannot verify astra"):
        REAL_REPLAY(
            [case],
            commands([spec("fable"), spec("astra")]),
            tmp_path / "a",
            usage_pct=10,
            runner=forbidden,
            run=forbidden,
            usage_reader=no_local_usage,
        )
    with pytest.raises(ValueError, match="at or above"):
        REAL_REPLAY(
            [case],
            commands([spec("astra")]),
            tmp_path / "b",
            usage_pct=10,
            runner=forbidden,
            run=forbidden,
            usage_reader=lambda name: dict(LOW_USAGE, used_percent=75),
        )
    REAL_REPLAY(
        [case],
        commands([spec("fable"), spec("astra")]),
        tmp_path / "c",
        usage_pct=10,
        runner=fake_gh,
        run=quiet,
        usage_reader=lambda name: None if name == "fable" else dict(LOW_USAGE),
    )
    measured = json.loads((tmp_path / "c" / "run.json").read_bytes())["usage"]["measured"]
    assert measured["fable"]["source"] == "manual-override"
    assert measured["astra"]["source"] == "test"


def test_empty_review_invalid(case, tmp_path):
    def audit(argv, payload, timeout, folder, limit):
        (folder / "stdout").write_text('{"type":"thread.started"}\n{"type":"turn.failed"}\n')
        (folder / "stderr").touch()
        return 0, False

    replay([case], commands([spec("astra")]), tmp_path, runner=fake_gh, run=audit)
    result = score([case], tmp_path)
    assert all(not b["valid_trial"] for b in result["bugs"]["astra"])


def test_resume_records_fresh_usage(case, tmp_path):
    auditors = commands([spec("astra")])
    replay([case], auditors, tmp_path, runner=fake_gh, run=quiet)
    before = (tmp_path / "run.json").read_bytes()
    replay(
        [case],
        auditors,
        tmp_path,
        runner=forbidden,
        run=forbidden,
        usage_reader=lambda name: dict(LOW_USAGE, used_percent=5),
    )
    readings = json.loads((tmp_path / "usage-readings.json").read_bytes())
    assert len(readings) == 1 and readings[0]["measured"]["astra"]["used_percent"] == 5
    assert (tmp_path / "run.json").read_bytes() == before


# Final audit follow-ups.


def test_documented_commands_accepted():
    doc = (ROOT / "docs/AUDITOR_EVAL.md").read_text()
    specs = []
    for line in doc.splitlines():
        line = line.strip().removesuffix("\\").strip()
        if line.startswith("--auditor "):
            specs.append(shlex.split(line)[1])
    assert len(specs) == 2
    parsed = commands(specs)
    assert set(parsed) == {"fable", "astra"}
    for name, argv in parsed.items():
        profile(name, argv)


def test_confirmation_hash_command(judged, tmp_path, capsys):
    path, data = judged
    path.write_text(json.dumps(data))
    main(["score", "--out", str(tmp_path), "--confirmation-hash", str(path)])
    assert capsys.readouterr().out.strip() == data["person_confirmed"]["verdicts_sha256"]


def test_model_confirmer_names_rejected(tmp_path):
    cases, path = fresh(tmp_path)
    for by in ("grok5", "gemini3-pro", "kimi-k2"):
        fill(path, person_confirmed=dict(by=by, confirmed_at="2026-01-02", verdicts_sha256=""))
        with pytest.raises(ValueError, match="person"):
            score(cases, tmp_path, adjudication=path)
    for judge in ("grok5", "gemini3-pro"):
        fill(path, adjudicator=judge)
        with pytest.raises(ValueError):
            score(cases, tmp_path, adjudication=path)


def test_confirmation_bound_to_judge_fields(judged, tmp_path):
    path, data = judged
    data["method"] = "changed method after confirmation"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="changed after confirmation"):
        score(load_cases(), tmp_path, adjudication=path)

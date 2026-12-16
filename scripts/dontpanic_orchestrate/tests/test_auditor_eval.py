"""Offline tests. No network, installed auditor or live credential required."""

import fcntl
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dontpanic_orchestrate.auditor_eval.__main__ import main
from dontpanic_orchestrate.auditor_eval.cases import load_cases, validate
from dontpanic_orchestrate.auditor_eval.collect import collect
from dontpanic_orchestrate.auditor_eval.replay import (
    ROOT,
    commands,
    execute,
    external,
    prompt,
    replay,
)
from dontpanic_orchestrate.auditor_eval.score import caught, score

SHA = "a" * 40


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


@pytest.mark.parametrize("usage", [None, 70, 71, -1, float("nan")])
def test_gate(case, tmp_path, usage):
    with pytest.raises(ValueError, match="usage-pct"):
        replay(
            [case],
            {"a": ["cmd"]},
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
            "a=unknown",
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
        assert timeout == 2 and argv[1:] == ["a b", ";"]
        s = payload.decode()
        assert "Title here" in s and "+change" in s and "[diff truncated]" in s
        assert len(payload.split(b"Diff:\n")[1].split(b"\n[diff truncated]")[0]) <= 25
        assert bug["summary"] not in s and "private notes" not in s and bug["id"] not in s
        hit = " ".join(group[0] for group in bug["keywords"])
        review = "No bugs found in " + bug["files"][0] if argv[0] == "miss" else hit
        (folder / "stdout").write_text(review)
        (folder / "stderr").write_text(hit)
        return int(argv[0] == "fail"), False

    auditors = commands([f'{name}={name} "a b" ;' for name in ("hit", "miss", "fail")])
    replay(
        [case], auditors, tmp_path, usage_pct=69, runner=fake, run=audit, max_bytes=25, timeout=2
    )
    folder = tmp_path / case["id"] / "hit"
    meta = json.loads((folder / "meta.json").read_bytes())
    assert meta["bytes"] == len((folder / "stdout").read_bytes()) and meta["duration"] >= 0
    assert meta["truncated"] and meta["base_sha"] == SHA
    result = score([case], tmp_path)
    assert result == json.loads((tmp_path / "score.json").read_bytes())
    assert result["hit"]["by_kind"][case["kind"]]["recall"] == 1
    assert result["miss"]["bugs"][0]["status"] == "missed"
    assert result["miss"]["bugs"][0]["file_mentioned"]
    assert result["miss"]["totals"]["file_mentioned"] == 1
    assert result["fail"]["totals"]["missed"] == 1
    assert "100.0%" in (tmp_path / "score.md").read_text()


def test_pinned_base(case, tmp_path):
    case["base_sha"] = SHA

    def fake(args):
        if "/pulls/" in args[-1]:
            return {"title": "Pinned", "base": {"sha": "c" * 40}}
        assert args[-1].endswith(f"/compare/{SHA}...{case['prefix_sha']}")
        return {"files": [{"filename": "x", "patch": "+ok"}]}

    auditors = {"one": [sys.executable, "-c", "pass"]}
    replay([case], auditors, tmp_path, usage_pct=0, runner=fake)
    replay([case], auditors, tmp_path, usage_pct=0, runner=forbidden, run=forbidden)
    with pytest.raises(ValueError, match="empty output"):
        replay([case], {"one": ["changed"]}, tmp_path, usage_pct=0, runner=forbidden)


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
        (folder / "stdout").write_bytes(payload)
        (folder / "stderr").touch()
        return 0, False

    replay([entry], {"echo": ["echo"]}, tmp_path, usage_pct=0, runner=fake, run=audit)
    result = score([entry], tmp_path)["echo"]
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
    auditors = {"one": [sys.executable, "-c", "pass"]}

    def flaky(args):
        if "/pulls/112" in args[-1]:
            raise subprocess.CalledProcessError(1, ["gh"])
        return fake_gh(args)

    replay(cases, auditors, tmp_path, usage_pct=0, runner=flaky)
    assert score(cases, tmp_path)["one"]["failed_cases"] == [cases[0]["id"]]

    def retry(args):
        assert cases[0]["repo"] in args[-1]
        return fake_gh(args)

    replay(cases, auditors, tmp_path, usage_pct=0, runner=retry)
    assert score(cases, tmp_path)["one"]["failed_cases"] == []


@pytest.mark.parametrize("fd", [1, 2])
def test_cap(case, tmp_path, fd):
    code = f"import os,time; os.write({3 - fd},b'x'); os.write({fd},b'a'*2000000); time.sleep(10)"
    replay(
        [case],
        {"a": [sys.executable, "-c", code]},
        tmp_path,
        usage_pct=0,
        runner=fake_gh,
        max_output_bytes=8192,
        timeout=3,
    )
    folder = tmp_path / case["id"] / "a"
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

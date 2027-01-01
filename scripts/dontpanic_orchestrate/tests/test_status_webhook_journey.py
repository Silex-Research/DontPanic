"""A real plan through the CLI, with a status receiver listening (#183).

``plan lock``, ``dispatch-from-plan``, ``approve`` and ``resume`` run as an
operator runs them. Only the two agent CLIs are replaced, by scripted
executors. The receiver is on 127.0.0.1; nothing is sent anywhere else.
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from dontpanic_orchestrate import (
    cli,
    closeout,
    inbox,
    notify,
    notify_webhook,
    plan_drift,
    signoff_writer,
    supervisor,
)
from dontpanic_orchestrate.executors import AGENT_REGISTRY
from dontpanic_orchestrate.executors.claude_cli import ClaudeCLIExecutor
from dontpanic_orchestrate.executors.codex_cli import CodexCLIExecutor
from dontpanic_orchestrate.tests import test_dp003_signoff_integrity as evidence
from dontpanic_orchestrate.tests._fixture_git import disable_fixture_signing
from dontpanic_orchestrate.tests._status_receiver import (
    DRIP,
    HANG,
    LOSE_ACK,
    SAFE_RECORD,
    Receiver,
    assert_clean,
    configure,
    receiver,
    unused_url,
    write_probe,
)
from dontpanic_orchestrate.tests._timing import WAIT_SECONDS, wait_until
from dontpanic_orchestrate.tests.test_dispatch_from_plan import _seed_caps_ok, _seed_state_ok
from dontpanic_orchestrate.tests.test_lifecycle_staged_gates import _make_plan, _ScriptedExecutor

PLAN_ID = "2026-12-30-902-infra-status-webhook"
DESCRIPTION = "Private description of the work."
UPFRONT = {"event_type": "gate_paused", "stage": "upfront", "gates": ["on_escalation"]}
PRE_MERGE = {"event_type": "gate_paused", "stage": "pre_merge", "gates": ["pre_merge"]}
SIGNED_OFF = {
    "event_type": "signoff_complete",
    "signoff_scope": "feature",
    "final_status": "signed_off",
}
EVENTS = [
    UPFRONT | {"feature_id": "F001"},
    UPFRONT | {"feature_id": "F001"},
    PRE_MERGE | {"feature_id": "F001"},
    SIGNED_OFF | {"feature_id": "F001"},
    PRE_MERGE | {"feature_id": "F002"},
    SIGNED_OFF | {"feature_id": "F002"},
]


@pytest.fixture(autouse=True)
def _operator(monkeypatch: pytest.MonkeyPatch) -> None:
    """Working quotas, scripted agents and no other notification channel."""
    monkeypatch.setattr(notify, "_binary_path", lambda: None)
    monkeypatch.setenv("DONTPANIC_DISCORD_DISABLE", "1")
    monkeypatch.setenv("DONTPANIC_BUZZ_DISABLE", "1")
    monkeypatch.delenv("JARVIS_NOTIFY_DISABLE", raising=False)
    monkeypatch.delenv(notify_webhook.DISABLE_ENV, raising=False)
    monkeypatch.delenv("DONTPANIC_NOTIFY_LEVEL", raising=False)
    monkeypatch.delenv("JARVIS_NOTIFY_LEVEL", raising=False)
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(notify_webhook, "ATTEMPT_WAITS", (0.0, 0.01, 0.01))
    monkeypatch.setattr(notify_webhook, "ATTEMPT_TIMEOUT_SECONDS", WAIT_SECONDS)
    monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", WAIT_SECONDS)
    _seed_caps_ok()
    _seed_state_ok()
    for agent in ("claude", "codex"):
        AGENT_REGISTRY[agent] = lambda agent=agent: _ScriptedExecutor(agent, order=[])


class Project:
    """A git repository with one locked and committed two-feature plan."""

    def __init__(
        self, root: Path, monkeypatch: pytest.MonkeyPatch, verification: str | None = None
    ) -> None:
        self.root = root
        self.plan = _make_plan(root, PLAN_ID, ["pre_impl", "on_escalation", "pre_merge"])
        if verification:
            path = self.plan / "plan.md"
            block = f"verification:\n  command: {json.dumps(verification)}\nlinks:\n"
            path.write_text(path.read_text().replace("links:\n", block, 1))
        path = self.plan / "features.json"
        data = json.loads(path.read_text())
        first = data["features"][0] | {"description": DESCRIPTION}
        data["features"] = [first, first | {"id": "F002"}]
        path.write_text(json.dumps(data, indent=2) + "\n")
        monkeypatch.chdir(root)
        self.git("init")
        disable_fixture_signing(root)
        assert cli.main(["plan", "lock", str(self.plan)]) == 0
        self.git("add", ".")
        self.git("commit", "-m", "Lock the plan")

    def git(self, *args: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(
            ["git", "-C", str(self.root), *identity, *args], check=True, capture_output=True
        )

    def dispatch(self, feature: str) -> int:
        return cli.main(["dispatch-from-plan", str(self.plan), "--feature", feature, "--confirm"])

    def walk(self) -> list[int]:
        """Two features from first pause to signoff. Returns the exit codes."""
        plan = str(self.plan)
        return [
            self.dispatch("F001"),
            self.dispatch("F001"),  # nobody approved: a second, separate pause
            cli.main(["approve", plan, "on_escalation"]),
            self.dispatch("F001"),
            cli.main(["approve", plan, "pre_merge", "--feature", "F001"]),
            self.dispatch("F001"),
            self.dispatch("F002"),
            cli.main(["resume", plan, "--gate", "pre_merge"]),
            self.dispatch("F002"),
        ]

    def evidence(self) -> dict[str, str]:
        """Every file under the plan directory, without what a clock decides."""
        return {
            str(path.relative_to(self.plan)): self.steady(path.read_text())
            for path in sorted(self.plan.rglob("*"))
            if path.is_file()
        }

    def steady(self, text: str) -> str:
        text = text.replace(str(self.root), "<root>")
        return re.sub(
            r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)"  # times
            r"|\b\d{10}\.\d+\b"  # modification times
            r"|\b([0-9a-f]{64}|[0-9a-f]{40})\b"  # digests of files that hold times
            r"|(?<=/jarvis-exec-)\S+",  # temporary directory names
            "<varies>",
            text,
        )

    def signoffs(self) -> list[str]:
        """Features whose own durable signoff says success."""
        return [
            feature
            for feature in ("F001", "F002")
            if (path := signoff_writer.feature_signoff_path(self.plan, PLAN_ID, feature)).is_file()
            and json.loads(path.read_text())["signoff"] is True
        ]

    def inbox_says(self) -> list[dict[str, Any]]:
        """The events INBOX.md implies, written like webhook payloads."""
        said = []
        for entry in inbox.read_events(self.plan):
            head = entry.headers
            if entry.event == "gate_hit":
                gates = head["unmet_gates"].split(",")
                stage = head.get("stage", "upfront")
                said.append({"event_type": "gate_paused", "stage": stage, "gates": gates})
            elif entry.event == "volley_terminal" and head["final_status"] == "signed_off":
                said.append(dict(SIGNED_OFF))
            else:
                continue
            said[-1] |= {"feature_id": head["feature_id"], "at": entry.timestamp}
        return said


def _facts(body: dict[str, Any], plan_id: str = PLAN_ID) -> dict[str, Any]:
    fixed = {"schema_version", "event_id", "occurred_at", "plan_id"}
    assert body["schema_version"] == "1.0" and body["plan_id"] == plan_id
    return {k: v for k, v in body.items() if k not in fixed}


def test_receiver_gets_each_pause_and_signoff_once_and_after_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = Project(tmp_path / "work", monkeypatch)
    with receiver() as hook:
        hook.observe = lambda body: (len(project.inbox_says()), project.signoffs())
        configure(monkeypatch, hook.url)
        assert project.walk() == [3, 3, 0, 3, 0, 0, 3, 0, 0]

    assert [_facts(body) for body in hook.bodies] == EVENTS
    # The second pause on the same gate is an occurrence of its own.
    assert len({body["event_id"] for body in hook.bodies}) == len(EVENTS)

    # The same events in the same order as INBOX.md, each recorded there first.
    said = project.inbox_says()
    times = [entry.pop("at") for entry in said]
    assert said == EVENTS
    for body, time in zip(hook.bodies, times, strict=True):
        assert time[:19] <= body["occurred_at"][:19]

    # INBOX.md had the event, and the signoff was on disk, before the receiver
    # heard of either.
    assert [request["observed"] for request in hook.requests] == [
        (1, []),
        (2, []),
        (3, []),
        (4, ["F001"]),
        (5, ["F001"]),
        (6, ["F001", "F002"]),
    ]
    # Every feature is signed off, but the plan is still open.
    assert "\nstatus: active\n" in (project.plan / "plan.md").read_text()

    sent = b"".join(request["raw"] for request in hook.requests).decode()
    for private in (
        str(tmp_path),
        "INBOX",
        "dontpanic",
        "approve",
        DESCRIPTION,
        "target",
        "claude",
    ):
        assert private not in sent
    assert "[notify_webhook]" not in capsys.readouterr().err


class Walked(NamedTuple):
    codes: list[int]
    evidence: dict[str, str]
    stdout: str


def _walk(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[Walked, str]:
    project = Project(root, monkeypatch)
    capsys.readouterr()
    codes = project.walk()
    out, err = capsys.readouterr()
    return Walked(codes, project.evidence(), project.steady(out)), err


_disabled: list[Walked] = []


def _with_the_sink_disabled(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Walked:
    """The walk every other one is compared with. Taken once, it is slow."""
    if not _disabled:
        with receiver() as hook, monkeypatch.context() as env:
            configure(env, hook.url)
            env.setenv(notify_webhook.DISABLE_ENV, "1")
            walked, err = _walk(root, monkeypatch, capsys)
        assert hook.requests == []
        assert "[notify_webhook]" not in err
        assert walked.codes == [3, 3, 0, 3, 0, 0, 3, 0, 0]
        _disabled.append(walked)
    return _disabled[0]


def _resend(hook: Receiver) -> None:
    """Deliver everything a second time, as a proxy between the two might."""
    for request in list(hook.requests):
        urllib.request.urlopen(  # noqa: S310 — the loopback receiver above.
            urllib.request.Request(  # noqa: S310
                hook.url, data=request["raw"], headers={"Idempotency-Key": request["key"]}
            ),
            timeout=WAIT_SECONDS,
        ).close()


@pytest.mark.parametrize(
    ("answers", "attempts", "processed"),
    [
        pytest.param((LOSE_ACK, 204), 2, True, id="lost-acknowledgement"),
        pytest.param((503, 429, 204), 3, True, id="transient-failures"),
        pytest.param((410,), 1, False, id="permanent-rejection"),
        pytest.param((500, 500, 500), 3, False, id="failing-every-time"),
        pytest.param((HANG, HANG, HANG), 3, False, id="timeout"),
        pytest.param(None, 0, False, id="unavailable-receiver"),
    ],
)
def test_no_delivery_outcome_changes_the_verdict_or_the_evidence(
    answers: tuple[int | str, ...] | None,
    attempts: int,
    processed: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline = _with_the_sink_disabled(tmp_path / "off" / "work", monkeypatch, capsys)
    if HANG in (answers or ()):
        monkeypatch.setattr(notify_webhook, "ATTEMPT_TIMEOUT_SECONDS", 0.1)
    with receiver(*(answers or ()) * len(EVENTS)) as hook:
        configure(monkeypatch, hook.url if answers else unused_url())
        walked, err = _walk(tmp_path / "on" / "work", monkeypatch, capsys)
        wait_until(lambda: len(hook.requests) >= attempts * len(EVENTS), "attempts went missing")
        keys = [request["key"] for request in hook.requests]
        if processed:
            _resend(hook)

    assert_clean(err)
    assert_clean(walked.stdout)
    for text in walked.evidence.values():
        assert_clean(text)
    assert walked == baseline
    assert len(keys) == attempts * len(EVENTS)
    assert all(len(set(keys[i : i + attempts])) == 1 for i in range(0, len(keys), attempts or 1))
    assert [_facts(body) for body in hook.processed.values()] == (EVENTS if processed else [])
    assert err.count("[notify_webhook]") == (0 if processed else len(EVENTS))


def test_a_signoff_that_was_not_written_is_never_announced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = Project(tmp_path / "work", monkeypatch)
    plan = str(project.plan)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        project.dispatch("F001")
        cli.main(["approve", plan, "on_escalation"])
        project.dispatch("F001")
        cli.main(["approve", plan, "pre_merge", "--feature", "F001"])

        # A file sits where the writer needs a directory.
        obstacle = project.plan / "audit" / "feature-signoffs"
        obstacle.write_text("")
        assert project.dispatch("F001") == 3
        assert project.signoffs() == []
        terminal = inbox.latest_event(project.plan, "volley_terminal")
        assert terminal is not None and terminal.headers["final_status"] == "blocked"
        assert [b["event_type"] for b in hook.bodies] == ["gate_paused", "gate_paused"]

        obstacle.unlink()
        assert project.dispatch("F001") == 0
        assert project.signoffs() == ["F001"]
    assert _facts(hook.bodies[-1]) == SIGNED_OFF | {"feature_id": "F001"}
    assert len(hook.bodies) == 3


def test_the_url_stays_out_of_child_processes_and_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The verification output is kept as evidence and shown to the auditor."""
    probe = write_probe(tmp_path, monkeypatch)
    command = shlex.join([sys.executable, str(probe)])
    project = Project(tmp_path / "work", monkeypatch, command)
    agents = {name: _ScriptedExecutor(name, order=[]) for name in ("claude", "codex")}
    for name, agent in agents.items():
        monkeypatch.setitem(AGENT_REGISTRY, name, lambda agent=agent: agent)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        codes = project.walk()
    out, err = capsys.readouterr()
    assert_clean(out + err)
    assert codes == [3, 3, 0, 3, 0, 0, 3, 0, 0]
    assert [_facts(body) for body in hook.bodies] == EVENTS
    for text in project.evidence().values():
        assert_clean(text)
    printed = (project.plan / "evidence" / "regression-0-supervisor.txt").read_text()
    expected = f"$ {command}\n{json.dumps(SAFE_RECORD)}\n"
    assert printed == expected
    for name, executor in (("claude", ClaudeCLIExecutor()), ("codex", CodexCLIExecutor())):
        tasks = agents[name].dispatches
        assert len(tasks) > 0
        for task in tasks:
            prompt = executor._build_prompt(task)
            assert_clean(prompt)
            if name == "codex":
                assert expected in prompt


def test_a_mocked_smoke_run_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert cli.main(["smoke"]) == 0
    assert hook.requests == []


def _finalize(plan: Path, feature: str = "F001") -> int:
    return cli.main(["finalize", str(plan), "--feature", feature])


def test_finalize_announces_only_the_repaired_feature_after_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = Project(tmp_path / "work", monkeypatch)
    plan = project.plan
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert project.dispatch("F001") == 3
        assert cli.main(["approve", str(plan), "on_escalation"]) == 0
        assert project.dispatch("F001") == 3
        assert cli.main(["approve", str(plan), "pre_merge", "--feature", "F001"]) == 0
        assert project.signoffs() == []
        # The approval changed gate state. Model a current dispatch baseline.
        plan_drift.record_baseline(plan)
        monkeypatch.setattr(supervisor, "dispatch_volley", lambda *a, **kw: pytest.fail("paid run"))
        hook.observe = lambda body: (project.signoffs(), (plan / "features.json").read_bytes())
        before = project.inbox_says()
        assert _finalize(plan) == 0
        saved = (plan / "features.json").read_bytes()
        assert [f["passes"] for f in json.loads(saved)["features"]] == [True, False]
        assert project.inbox_says() == before
        # A changed passes flag is drift until the next current baseline.
        assert _finalize(plan) == 6
        plan_drift.record_baseline(plan)
        assert _finalize(plan) == 0
        assert "already finalized" in capsys.readouterr().out

    assert [_facts(body) for body in hook.bodies] == [EVENTS[0], EVENTS[2], EVENTS[3]]
    assert hook.requests[-1]["observed"] == (["F001"], saved)
    assert (plan / "features.json").read_bytes() == saved


def _ready(root: Path) -> Path:
    plan = evidence._make_plan(root, PLAN_ID)
    evidence._write_envelopes(plan, PLAN_ID)
    evidence._clear_pre_merge(plan, PLAN_ID)
    plan_drift.record_baseline(plan)
    return plan


def test_finalize_redacts_identifiers_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        notify_webhook.notify_finalized_signoff("private plan", "private/feature")
    (body,) = hook.bodies
    assert body["plan_id"] == body["feature_id"] == "[REDACTED]"
    assert "private" not in hook.requests[0]["raw"].decode()


@pytest.mark.parametrize(
    ("answers", "attempts", "processed"),
    [
        ((LOSE_ACK, 429, 204), 3, True),
        ((503, 503, 503), 3, False),
        ((410,), 1, False),
        ((DRIP,), 1, False),
    ],
)
def test_finalize_delivery_preserves_verdict_and_feature_state(
    answers: tuple[int | str, ...],
    attempts: int,
    processed: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _ready(tmp_path / "on")
    control = tmp_path / "off" / PLAN_ID
    shutil.copytree(plan, control)
    now = signoff_writer._now()
    monkeypatch.setattr(signoff_writer, "_now", lambda: now)
    assert _finalize(control) == 0
    capsys.readouterr()
    if DRIP in answers:
        monkeypatch.setattr(notify_webhook, "DEADLINE_SECONDS", 1.0)
    with receiver(*answers) as hook:
        configure(monkeypatch, hook.url)
        assert _finalize(plan) == 0

    out, err = capsys.readouterr()
    assert_clean(out + err)
    assert err.count("[notify_webhook]") == int(not processed)
    assert "INBOX.md" not in err
    if DRIP in answers:
        assert "not confirmed: no answer" in err
    assert len(hook.requests) == attempts
    body = hook.bodies[0]
    assert _facts(body) == SIGNED_OFF | {"feature_id": "F001"}
    assert re.fullmatch(r"[a-f0-9]{32}", body["event_id"])
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", body["occurred_at"])
    assert {r["key"] for r in hook.requests} == {body["event_id"]}
    assert len({r["raw"] for r in hook.requests}) == 1
    assert list(hook.processed.values()) == ([body] if processed else [])
    assert (plan / "features.json").read_bytes() == (control / "features.json").read_bytes()
    assert evidence._r10_tree(plan) == evidence._r10_tree(control)


@pytest.mark.parametrize(
    "setting", [notify_webhook.DISABLE_ENV, "JARVIS_NOTIFY_DISABLE", "DONTPANIC_NOTIFY_LEVEL"]
)
def test_finalize_honors_notification_controls(
    setting: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _ready(tmp_path)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        monkeypatch.setenv(setting, "quiet" if setting == "DONTPANIC_NOTIFY_LEVEL" else "1")
        assert _finalize(plan) == 0
    assert evidence._passes(plan)
    assert hook.requests == []


def test_existing_signoff_with_only_a_local_state_correction_is_silent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _ready(tmp_path)
    auditor = plan / "audit" / "codex-auditor-F001-i0.json"
    signoff = evidence._write_valid_signoff(plan, PLAN_ID, auditor)
    before = signoff.read_bytes()
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert _finalize(plan) == 0
    assert evidence._passes(plan)
    assert signoff.read_bytes() == before
    assert hook.requests == []


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("not_signed_off", 3),
        ("pre_merge_uncleared", 4),
        ("plan_drift", 6),
        ("signoff_unreadable", 9),
        ("signoff_stale", 12),
        ("child_not_satisfied", 15),
    ],
)
def test_finalize_refusal_sends_nothing(
    reason: str,
    code: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    if reason == "child_not_satisfied":
        plan = evidence._make_child(tmp_path, memo_status="blocked")
    else:
        plan = evidence._make_plan(tmp_path, PLAN_ID)
    auditor = evidence._write_envelopes(plan, plan.name)
    if reason != "pre_merge_uncleared":
        evidence._clear_pre_merge(plan, plan.name)
    plan_drift.record_baseline(plan)
    if reason == "not_signed_off":
        auditor.write_text(
            json.dumps(json.loads(auditor.read_text()) | {"audit_status": "needs_changes"})
        )
    elif reason == "signoff_stale":
        evidence._write_valid_signoff(plan, plan.name, auditor, iteration=1)
    elif reason == "signoff_unreadable":
        (plan / "audit" / "feature-signoffs").write_text("obstruction")
    elif reason == "plan_drift":
        path = plan / "features.json"
        data = json.loads(path.read_text())
        data["features"][0]["acceptance"] = "Changed requirement"
        path.write_text(json.dumps(data))
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert _finalize(plan) == code
    assert f"REFUSED ({reason})" in capsys.readouterr().err
    assert not evidence._passes(plan)
    assert hook.requests == []


def test_nested_feature_repair_preserves_the_other_signoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, plan_id = evidence._r10_plan(tmp_path, child=True)
    first = evidence._r10_volley(plan, plan_id, "F001")
    evidence._r10_volley(plan, plan_id, "F002")
    existing = evidence._r10_sign(plan, plan_id, first, feature_id=None, child=True)
    saved = existing.read_bytes()
    evidence._clear_pre_merge(plan, plan_id, ("F002",))
    plan_drift.record_baseline(plan)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        assert _finalize(plan, "F002") == 0
    assert existing.read_bytes() == saved
    assert signoff_writer.feature_signoff_path(plan, plan_id, "F002").is_file()
    assert evidence._r10_passes(plan, "F002")
    assert not evidence._r10_passes(plan, "F001")
    assert [_facts(body, plan_id) for body in hook.bodies] == [SIGNED_OFF | {"feature_id": "F002"}]


def test_finalize_survives_a_sink_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    plan = _ready(tmp_path)

    def fail(event: object) -> None:
        raise RuntimeError("synthetic-status-marker")

    with receiver() as hook:
        configure(monkeypatch, hook.url)
        monkeypatch.setattr(notify_webhook, "notify", fail)
        assert _finalize(plan) == 0
    err = capsys.readouterr().err
    assert_clean(err)
    assert "[notify_webhook]" in err
    assert evidence._passes(plan)
    assert signoff_writer.feature_signoff_path(plan, PLAN_ID, "F001").is_file()


def test_failed_feature_update_after_signoff_cannot_announce_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan = _ready(tmp_path)

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("feature update failed")

    monkeypatch.setattr(closeout, "_flip_feature_passes", fail)
    with receiver() as hook:
        configure(monkeypatch, hook.url)
        with pytest.raises(OSError, match="feature update failed"):
            _finalize(plan)
    assert signoff_writer.feature_signoff_path(plan, PLAN_ID, "F001").is_file()
    assert not evidence._passes(plan)
    assert hook.requests == []

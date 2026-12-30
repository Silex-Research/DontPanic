"""The intake sufficiency check: criteria, facts, questions and conflicts (#182).

The breakers are in test_intake_budget.py. No test here starts a process or
reaches a network: the model is :class:`_intake_fakes.FakeModel`.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from dontpanic_orchestrate import supervisor
from dontpanic_orchestrate.intake.criteria import COMMON, RUBRICS
from dontpanic_orchestrate.intake.models import Answer, Brief, Evidence, ProjectFacts
from dontpanic_orchestrate.intake.sufficiency import SufficiencyChecker
from dontpanic_orchestrate.tests._intake_fakes import (
    MODEL,
    STATED,
    brief_text,
    budget,
    configure,
    install,
    replies,
    section,
    still_open,
    why,
)
from dontpanic_orchestrate.worker_profiles import WorkerProfileError

KINDS = tuple(RUBRICS)
EVERY_CRITERION = [
    pytest.param(kind, c.id, id=f"{kind}-{c.id}") for kind in KINDS for c in RUBRICS[kind]
]


@pytest.fixture
def model(monkeypatch):
    return install(monkeypatch)


@pytest.fixture
def project(tmp_path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


@pytest.fixture
def check(model, project):
    return SufficiencyChecker(project, budget()).check


def complete(kind: str = "prd", *omit: str) -> Brief:
    return Brief(kind=kind, text=brief_text(kind, *omit))


def claim(status: str, *citations: tuple[str, str], **more: str) -> dict:
    cited = [{"source": source, "quote": quote} for source, quote in citations]
    return {"status": status, "citations": cited, **more}


# ── The documented criteria ────────────────────────────────────────────────


def test_every_type_checks_the_eight_common_facts() -> None:
    assert [c.id for c in COMMON] == [
        "project",
        "outcome",
        "surface",
        "constraints",
        "acceptance",
        "risk",
        "evidence",
        "scope",
    ]
    assert KINDS == ("prd", "issue", "feature", "parity")
    for rubric in RUBRICS.values():
        assert rubric[:8] == COMMON
        assert len({c.id for c in rubric}) == len(rubric) > 8


def test_the_criteria_are_the_ones_in_product_md() -> None:
    doc = (Path(__file__).parents[3] / "docs" / "PRODUCT.md").read_text()
    lists = doc.split('## What "Sufficient Enough" Means')[1].split("### How the intake")[0]
    common, prd, issue, feature, parity = re.split(r"\*\*For .*\*\*", lists)
    documented = {"prd": prd, "issue": issue, "feature": feature, "parity": parity}
    bullet = re.compile(r"^- \*\*(.+?)\*\*: (.+)$", re.MULTILINE)
    assert bullet.findall(common) == [(c.label, c.needs) for c in COMMON]
    for kind, text in documented.items():
        assert bullet.findall(text) == [(c.label, c.needs) for c in RUBRICS[kind][8:]], kind


# ── Complete requests pass, a missing fact is asked for ────────────────────


@pytest.mark.parametrize("kind", KINDS)
def test_a_complete_request_is_ready(check, model, kind: str) -> None:
    result = check(complete(kind))
    assert result.verdict == "ready"
    assert (result.missing, result.questions, result.stop) == ((), (), None)
    assert [f.fact_id for f in result.facts] == [c.id for c in RUBRICS[kind]]
    for fact in result.facts:
        assert [c.text for c in fact.citations] == [f"- {fact.fact_id}: {STATED[fact.fact_id]}"]
    assert len(model.tasks) == 1


@pytest.mark.parametrize(("kind", "omitted"), EVERY_CRITERION)
def test_an_omitted_fact_is_asked_for_and_its_answer_completes_the_request(
    check, kind: str, omitted: str
) -> None:
    brief = complete(kind, omitted)
    result = check(brief)
    assert result.verdict == "needs_answers"
    assert still_open(result) == {omitted: "missing"}
    assert [q.fact_id for q in result.questions] == [omitted]
    question = result.questions[0]
    assert omitted in question.text

    answered = brief.adding(answers=[question.answer(STATED[omitted])])
    result = check(answered)
    assert result.verdict == "ready"
    settled = {f.fact_id: f.citations for f in result.facts}[omitted]
    assert [(c.source, c.text) for c in settled] == [("answer-1", STATED[omitted])]


@pytest.mark.parametrize("kind", KINDS)
def test_a_one_line_request_is_asked_about_everything(check, kind: str) -> None:
    result = check(Brief(kind=kind, text="Build the creator hub."))
    assert [q.fact_id for q in result.questions] == [c.id for c in RUBRICS[kind]]
    assert result.facts == ()


def test_the_model_sees_the_criteria_and_everything_known(check, model, project) -> None:
    brief = Brief(
        kind="prd",
        text="Couples pick a place.",
        project=ProjectFacts(name="spindine", known=("languages: swift",), unconfirmed=("a?",)),
        evidence=(
            Evidence(id="E1", location="docs/adr-3.md:12", text="Exports go to S3"),
            Evidence(id="E2", location="logs/app.log", text=None),
        ),
        answers=(Answer(fact_id="persona", question="Who?", text="Couples"),),
    )
    check(brief)
    prompt = model.tasks[0].extra_context["prompt_override"]
    assert [(c["id"], c["needs"]) for c in section(prompt, "CRITERIA")] == [
        (c.id, c.needs) for c in RUBRICS["prd"]
    ]
    sources = {s["source"]: s for s in section(prompt, "SOURCES")}
    assert {name: s["text"] for name, s in sources.items()} == {
        "brief": "Couples pick a place.",
        "project": "project: spindine\nlanguages: swift",
        "evidence:E1": "Exports go to S3",
        "answer-1": "Couples",
    }
    assert sources["answer-1"]["asked"] == "Who?"
    assert section(prompt, "NOT CONFIRMED") == ["could not be read: logs/app.log", "a?"]
    assert str(project) not in prompt


# ── Facts come from the sources, never from the model ──────────────────────

PROJECT = ProjectFacts(
    name="spindine", known=("languages: swift",), unconfirmed=("rollout goes to staff first",)
)
PLACEHOLDERS = "\n- Launch date: TBD\n- The day of launch: not sure yet\n\nteam: ios\nrollout: tbd"
UNREADABLE = Evidence(id="E1", location="rollout goes to staff first", text=None)


@pytest.mark.parametrize(
    "made_up",
    [
        pytest.param(claim("met"), id="no citation"),
        pytest.param(claim("met", ("brief", "staff get it on Monday")), id="invented quote"),
        pytest.param(claim("met", ("brief", "")), id="empty quote"),
        pytest.param(claim("met", ("brief", "the")), id="a word that is in every text"),
        pytest.param(claim("met", ("brief", "Discovery screen")), id="part of a sentence"),
        pytest.param(claim("met", ("brief", "pick appears with")), id="cut inside a word"),
        pytest.param(claim("met", ("memo", STATED["scope"])), id="unknown source"),
        pytest.param(claim("met", ("project", STATED["scope"])), id="wrong source"),
        pytest.param(claim("met", ("brief", "Launch date: TBD")), id="placeholder"),
        pytest.param(claim("met", ("brief", "The day of launch")), id="label of a placeholder"),
        pytest.param(claim("met", ("brief", "rollout: tbd")), id="placeholder in a block"),
        pytest.param(claim("met", ("answer-1", "I don't know yet.")), id="answer without a fact"),
        pytest.param(claim("met", ("answer-1", "Is it staff first?")), id="its own question"),
        pytest.param(
            claim("met", ("project", "rollout goes to staff first")), id="a suggested project fact"
        ),
        pytest.param(
            claim("met", ("evidence:E1", "rollout goes to staff first")), id="unreadable evidence"
        ),
        pytest.param(
            claim("met", ("brief", STATED["scope"]), ("brief", "staff get it on Monday")),
            id="one real quote and one invented",
        ),
        pytest.param(
            claim("not_applicable", ("brief", STATED["scope"])), id="waves away a required fact"
        ),
        pytest.param(
            claim("conflict", ("brief", STATED["scope"]), ("brief", "invented other side")),
            id="invented conflict",
        ),
        pytest.param(claim("conflict", ("brief", STATED["scope"])), id="conflict with one side"),
    ],
)
def test_a_claim_the_sources_do_not_show_becomes_a_question(check, model, made_up: dict) -> None:
    text = brief_text("prd", "rollout") + PLACEHOLDERS
    unsure = Answer(fact_id="scope", question="Is it staff first?", text="I don't know yet.")
    brief = Brief(kind="prd", text=text, project=PROJECT, evidence=(UNREADABLE,), answers=(unsure,))
    model.claims = {
        "rollout": made_up,
        "scope": claim("met", ("brief", STATED["scope"]), ("answer-1", "unused")),
    }
    result = check(brief)
    assert result.verdict == "needs_answers"
    assert still_open(result) == {"scope": "unsupported", "rollout": "unsupported"}
    assert result.questions[-1].text == RUBRICS["prd"][-1].question
    assert result.missing[-1].citations == ()


@pytest.mark.parametrize(
    ("text", "quote", "shown"),
    [
        ("We do not support offline use. Fine.", "support offline use", None),
        ("We do not support\noffline use at all.", "offline use at all", None),
        ("We do not support\nSSO at launch.", "SSO at launch", None),
        ("- **Limit:** under 200 ms\n- other", "limit under 200 MS", "- **Limit:** under 200 ms"),
        ("Platform: iOS\nTarget: Android", "Platform: iOS", "Platform: iOS"),
        ("platform: ios\ntarget: android", "platform: ios", None),
        ("離線可用。需要網路。", "離線可用", "離線可用。"),
        ("Cafe\u0301 owners pay.", "caf\u00e9 owners pay", None),
    ],
)
def test_the_fact_shown_is_the_whole_sentence_from_the_source(
    check, model, text: str, quote: str, shown: str | None
) -> None:
    model.claims = {"problem": claim("met", ("evidence:E1", quote))}
    evidence = Evidence(id="E1", location="notes.md:1", text=text)
    result = check(complete().adding(evidence=[evidence]))
    shown = shown or text.removesuffix(" Fine.")
    assert [c.text for f in result.facts if f.fact_id == "problem" for c in f.citations] == [shown]


def test_a_conditional_fact_can_be_ruled_out_with_a_citation(check, model) -> None:
    text = brief_text("prd", "ux") + "\n- Nothing a user sees changes."
    model.claims = {"ux": claim("not_applicable", ("brief", "Nothing a user sees changes"))}
    result = check(Brief(kind="prd", text=text))
    assert result.verdict == "ready"
    assert [(f.fact_id, f.citations[0].text) for f in result.facts if not f.applies] == [
        ("ux", "- Nothing a user sees changes.")
    ]


def test_a_blank_question_falls_back_to_the_documented_one(check, model) -> None:
    model.claims = {
        "persona": {"status": "missing", "question": "  \n "},
        "problem": {"status": "missing"},
        "ux": {"status": "missing", "question": "Which\n  mockup?"},
    }
    asked = {q.fact_id: q.text for q in check(complete()).questions}
    documented = {c.id: c.question for c in RUBRICS["prd"]}
    assert asked == {
        "persona": documented["persona"],
        "problem": documented["problem"],
        "ux": "Which mockup?",
    }


# ── Conflicts ──────────────────────────────────────────────────────────────

LIVE, LOCAL = "It happens in production only.", "I only see it on staging."


def conflicting(model) -> Brief:
    """Two answers that disagree about the environment."""
    model.claims = {"environment": claim("conflict", ("answer-1", LIVE), ("answer-2", LOCAL))}
    answers = [
        Answer(fact_id="environment", question="Where does it happen?", text=LIVE),
        Answer(fact_id="logs", question="Do you have a log?", text=LOCAL),
    ]
    return complete("issue", "environment").adding(answers=answers)


def test_conflicting_answers_are_put_to_the_operator(check, model) -> None:
    result = check(conflicting(model))
    assert still_open(result) == {"environment": "conflict"}
    conflict = result.missing[0]
    assert [(c.source, c.text) for c in conflict.citations] == [
        ("answer-1", LIVE),
        ("answer-2", LOCAL),
    ]
    assert LIVE in conflict.question and LOCAL in conflict.question


def test_the_model_cannot_drop_a_conflict_nobody_settled(check, model) -> None:
    brief = conflicting(model)
    before = check(brief).missing
    model.claims = {"environment": claim("met", ("answer-1", LIVE))}
    more = Evidence(id="E1", location="notes.md:1", text="Something unrelated.")
    assert check(brief.adding(evidence=[more])).missing == before != ()


@pytest.mark.parametrize("settled", ["Both, staging runs the same build.", LIVE])
def test_an_answer_settles_a_conflict(check, model, settled: str) -> None:
    """Also when it repeats an earlier answer: it now replies to another question."""
    brief = conflicting(model)
    brief = replies(brief, check(brief), settled)
    model.claims = {"environment": claim("met", ("answer-3", settled))}
    assert check(brief).verdict == "ready"


def test_a_conflict_ends_when_a_side_is_withdrawn(check, model) -> None:
    brief = conflicting(model)
    check(brief)
    model.claims = {"environment": claim("met", ("answer-1", LIVE))}
    assert check(brief.model_copy(update={"answers": brief.answers[:1]})).verdict == "ready"


def test_an_older_answer_does_not_hide_the_latest_one(check, model) -> None:
    answers = [
        Answer(fact_id="environment", question="Where?", text=LIVE),
        Answer(fact_id="environment", question="Where exactly?", text=LOCAL),
    ]
    brief = complete("issue", "environment").adding(answers=answers)
    model.claims = {"environment": claim("met", ("answer-1", LIVE))}
    assert still_open(check(brief)) == {"environment": "unsupported"}


def test_disputed_evidence_is_not_a_fact_until_the_operator_decides(check, model) -> None:
    s3, gcs = "Exports go to an S3 bucket.", "Exports go to a GCS bucket."
    evidence = [
        Evidence(id="E1", location="docs/adr-3.md:12", text=s3),
        Evidence(id="E2", location="src/export.py:40", text=gcs, conflicts_with=("E1",)),
    ]
    brief = complete("feature", "dependencies").adding(evidence=evidence)
    model.claims = {"dependencies": claim("met", ("evidence:E1", s3))}
    result = check(brief)
    assert still_open(result) == {"dependencies": "conflict"}
    assert {(c.source, c.text) for c in result.missing[0].citations} == {
        ("evidence:E1", s3),
        ("evidence:E2", gcs),
    }
    decided = ("answer-1", "The code is right.")
    model.claims = {"dependencies": claim("met", decided, ("evidence:E2", gcs))}
    assert check(replies(brief, result, "The code is right.")).verdict == "ready"


# ── Replies that cannot be used ────────────────────────────────────────────


def reply(change) -> object:
    """An honest reply, changed before it is sent."""

    def altered(model):
        def send(prompt: str) -> str:
            data = json.loads(model.judge(prompt))
            return json.dumps(change(data["criteria"]) or data)

        return send

    return altered


MALFORMED = {
    "empty": lambda m: "",
    "prose": lambda m: "Everything looks complete to me.",
    "prose before the JSON": lambda m: lambda p: "Here you go:\n" + m.judge(p),
    "cut off": lambda m: lambda p: m.judge(p)[:-40],
    "nested too deeply": lambda m: '{"criteria":' * 100_000,
    "a list": lambda m: "[]",
    "an empty object": lambda m: "{}",
    "null": lambda m: "null",
    "no criteria": reply(lambda c: c.clear()),
    "a verdict of its own": reply(lambda c: {"verdict": "ready"}),
    "one criterion skipped": reply(lambda c: c.pop() and None),
    "one criterion twice": reply(lambda c: c.append(c[0])),
    "one replaced by a copy": reply(lambda c: c.__setitem__(1, c[0])),
    "an unknown criterion": reply(lambda c: c[0].update(id="vibes")),
    "an unknown status": reply(lambda c: c[0].update(status="probably")),
    "no status": reply(lambda c: c[0].pop("status") and None),
    "a status that is not text": reply(lambda c: c[0].update(status=True)),
    "citations as text": reply(lambda c: c[0].update(citations="brief")),
    "a citation without a quote": reply(lambda c: c[0].update(citations=[{"source": "brief"}])),
    "a question that is not text": reply(lambda c: c[0].update(question=7)),
}


@pytest.mark.parametrize("make", MALFORMED.values(), ids=MALFORMED)
def test_an_unusable_reply_stops_and_is_not_asked_for_again(check, model, make) -> None:
    model.reply = make(model)
    result = check(complete())
    assert (result.verdict, why(result)) == ("stopped", "malformed_response")
    assert (result.facts, result.missing, result.questions) == ((), (), ())
    assert len(model.tasks) == 1
    assert result.remaining.rounds == 3
    assert result.remaining.tokens == 10_000_000 - 1_000


def test_after_an_unusable_reply_the_caller_may_try_again(check, model) -> None:
    model.reply = "not JSON"
    check(complete())
    model.reply = model.judge
    result = check(complete())
    assert (result.verdict, result.remaining.rounds) == ("ready", 2)


def test_an_unusable_reply_keeps_what_was_open(check, model) -> None:
    brief = complete("prd", "persona")
    asked = check(brief)
    model.reply = "not JSON"
    result = check(replies(brief, asked, "Couples"))
    assert (result.verdict, result.questions) == ("stopped", ())
    assert (result.facts, result.missing) == (asked.facts, asked.missing)


def test_a_fenced_reply_is_read(check, model) -> None:
    model.reply = lambda prompt: f"```json\n{model.judge(prompt)}\n```"
    assert check(complete()).verdict == "ready"


# ── Read-only, and nothing but a check ─────────────────────────────────────


def _files(*roots: Path) -> dict[Path, bytes | None]:
    return {
        path: path.read_bytes() if path.is_file() else None
        for root in roots
        for path in root.rglob("*")
    }


def test_the_check_only_reads(monkeypatch, tmp_path, model, project) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("the check started an implementation dispatch")

    monkeypatch.setattr(supervisor, "dispatch_single_agent", refuse)
    monkeypatch.setattr(supervisor, "dispatch_volley", refuse)
    (project / "README.md").write_text("a project")
    before = _files(tmp_path)
    brief = complete("prd", "persona")
    checker = SufficiencyChecker(project, budget())
    result = checker.check(brief)
    assert checker.check(replies(brief, result, "Couples")).verdict == "ready"
    assert _files(tmp_path) == before
    assert len(model.tasks) == 2
    for task in model.tasks:
        assert (task.agent_role, task.permission_policy) == ("auditor", "auditor")
        assert (task.model, task.cwd) == (MODEL, project)


def test_a_worker_that_may_not_audit_is_refused(model, project) -> None:
    configure(harness="fake", model=MODEL, allowed_roles=["implementer"])
    with pytest.raises(WorkerProfileError, match="not allowed to hold role 'goal_auditor'"):
        SufficiencyChecker(project, budget())
    assert model.tasks == []


# ── The shared types ───────────────────────────────────────────────────────

# discover_project(root).to_public_dict() of the C1 branch (#181), on a small
# repository with a Makefile, one unconfigured test file and two Firebase aliases.
DISCOVERED = {
    "languages": ("python",),
    "platforms": (),
    "package_managers": (),
    "build_systems": ("make",),
    "test_runners": ("make", "pytest"),
    "infra": ("firebase",),
    "commands": (
        {
            "purpose": "test",
            "runner": "make",
            "command": "make test",
            "directory": ".",
            "source": "detected",
            "evidence": 'Makefile target "test"',
        },
        {
            "purpose": "test",
            "runner": "pytest",
            "command": "python -m pytest",
            "directory": ".",
            "source": "suggested",
            "evidence": "tests/test_a.py; no test runner is configured",
        },
    ),
    "firebase_files": (".firebaserc",),
    "firebase_environments": (
        {"tier": "dev", "project": "demo-dev", "evidence": '.firebaserc alias "dev"'},
    ),
    "firebase_ambiguities": (
        {
            "projects": ("demo-main",),
            "detail": 'demo-main (.firebaserc alias "default") is not tied to dev, staging or prod',
        },
    ),
    "governance": ({"kind": "agent instructions", "path": "AGENTS.md"},),
    "plan_dirs": (),
    "sensitive_paths": ({"path": ".firebaserc", "reason": "chooses the deploy target"},),
    "problems": ("package.json is not a JSON object, so it was ignored",),
    "scan_truncated": True,
}


def test_project_facts_keep_what_discovery_found_apart_from_what_it_guessed() -> None:
    facts = ProjectFacts.from_discovery("demo", DISCOVERED)
    assert facts.known == (
        "languages: python",
        "build systems: make",
        "test runners: make, pytest",
        "infrastructure: firebase",
        'test command in .: make test (Makefile target "test")',
        "dev Firebase project: demo-dev",
        "agent instructions: AGENTS.md",
    )
    assert facts.unconfirmed == (
        "test command in .: python -m pytest (tests/test_a.py; no test runner is configured)",
        'demo-main (.firebaserc alias "default") is not tied to dev, staging or prod',
        "package.json is not a JSON object, so it was ignored",
        "the scan did not cover the whole project",
    )


def test_a_discovery_report_with_a_missing_field_is_refused() -> None:
    report = {k: v for k, v in DISCOVERED.items() if k != "firebase_ambiguities"}
    with pytest.raises(KeyError, match="firebase_ambiguities"):
        ProjectFacts.from_discovery("demo", report)


@pytest.mark.parametrize(
    "bad",
    [
        {"kind": "epic"},
        {"text": "  \n"},
        {"answers": [{"fact_id": "persona", "question": "Who?", "text": " "}]},
        {"evidence": [{"id": "E1", "location": "a", "text": "x"}] * 2},
        {"evidence": [{"id": "E1", "location": "a", "text": "x", "conflicts_with": ["E2"]}]},
        {"approved": True},
    ],
)
def test_an_unusable_brief_is_refused(bad: dict) -> None:
    with pytest.raises(ValidationError):
        Brief.model_validate({"kind": "prd", "text": "Build it."} | bad)


def test_an_answer_to_an_unknown_criterion_is_refused(check, model) -> None:
    stray = Answer(fact_id="symptom", question="What happens?", text="It hangs.")
    with pytest.raises(ValueError, match="symptom"):
        check(complete("prd").adding(answers=[stray]))
    assert model.tasks == []

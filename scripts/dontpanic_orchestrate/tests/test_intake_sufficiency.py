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
from dontpanic_orchestrate.intake.models import Answer, Brief, Citation, Evidence, ProjectFacts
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
    assert section(prompt, "KNOWN CONFLICTS") == []
    assert section(prompt, "NOT CONFIRMED") == ["could not be read: logs/app.log", "a?"]
    assert str(project) not in prompt


# ── Facts come from the sources, never from the model ──────────────────────

PROJECT = ProjectFacts(
    name="spindine", known=("languages: swift",), unconfirmed=("rollout goes to staff first",)
)
PLACEHOLDERS = "\n- Launch date: TBD\n- The day of launch: not sure yet\n- launch: we're not sure\n- owner: I have no idea\n\nteam: ios\nrollout: tbd"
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
        pytest.param(claim("met", ("brief", "launch: we're not sure")), id="nobody is sure"),
        pytest.param(claim("met", ("brief", "owner: I have no idea")), id="no idea"),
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
        ("Limits: never show the answer", "never show the answer", None),
        ("We do not know which customers leave.", "which customers leave", None),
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


@pytest.mark.parametrize(
    "answer",
    [
        Answer(fact_id="environment", question="How often does it happen?", text="Every day."),
        Answer(fact_id="environment", question="Where does it happen?", text="In both, I think."),
        "not sure yet",
    ],
    ids=["to another question", "to the question before the conflict", "one that decides nothing"],
)
def test_another_answer_does_not_settle_a_conflict(check, model, answer: Answer | str) -> None:
    brief = conflicting(model)
    before = check(brief)
    if isinstance(answer, str):
        answer = before.questions[0].answer(answer)
    model.claims = {"environment": claim("met", ("answer-3", answer.text))}
    assert check(brief.adding(answers=[answer])).missing == before.missing != ()


def test_a_conflict_is_settled_only_for_the_criterion_that_was_answered(check, model) -> None:
    brief = conflicting(model)
    model.claims["urgency"] = claim("conflict", ("answer-1", LIVE), ("answer-2", LOCAL))
    place, _ = check(brief).questions
    model.claims = {
        "environment": claim("met", ("answer-3", LOCAL)),
        "urgency": claim("met", ("answer-1", LIVE)),
    }
    assert still_open(check(brief.adding(answers=[place.answer(LOCAL)]))) == {"urgency": "conflict"}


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


RULE = "Only approved logs may be read."
APPROVED = Citation(source="evidence:E1", text="App logs are approved.")
REFUSED = Citation(source="evidence:E2", text="App logs are not approved.")


def disputed(*answers: Answer, refused: str | None = REFUSED.text) -> Brief:
    """The operator said which logs may be read. The evidence then disagrees on
    whether the app logs are among them."""
    rule = Answer(fact_id="permission", question="Which logs may be read?", text=RULE)
    evidence = [
        Evidence(id="E1", location="docs/policy.md:3", text=APPROVED.text),
        Evidence(id="E2", location="docs/audit.md:9", text=refused, conflicts_with=("E1",)),
    ]
    return complete("issue", "permission").adding(answers=(rule, *answers), evidence=evidence)


def decision(text: str, *conflict: Citation) -> Answer:
    return Answer(fact_id="permission", question="Which one?", text=text, conflict=conflict)


def cites(*citations: Citation) -> dict:
    return claim("met", *((c.source, c.text) for c in citations))


FIRST = Citation(source="answer-1", text=RULE)


def test_an_earlier_answer_does_not_hide_disputed_evidence(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    result = check(disputed())
    assert still_open(result) == {"permission": "conflict"}
    question = result.questions[0]
    assert set(question.conflict) == {APPROVED, REFUSED}
    assert APPROVED.text in question.text and REFUSED.text in question.text

    leave = Citation(source="answer-2", text="The audit is right, leave the app logs alone.")
    model.claims = {"permission": cites(leave, REFUSED)}
    assert check(disputed(question.answer(leave.text))).verdict == "ready"


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        pytest.param("Read what the policy lists.", (), id="another question"),
        pytest.param(
            "The policy.",
            (APPROVED, Citation(source="evidence:E3", text="Ask first.")),
            id="another conflict",
        ),
        pytest.param(
            "The policy.",
            (APPROVED, Citation(source="evidence:E2", text="Ask first.")),
            id="an older text of one side",
        ),
    ],
)
def test_only_an_answer_to_this_very_conflict_settles_it(check, model, text: str, shown) -> None:
    second = Citation(source="answer-2", text=text)
    model.claims = {"permission": cites(second, FIRST, APPROVED)}
    result = check(disputed(decision(text, *shown)))
    assert still_open(result) == {"permission": "conflict"}
    assert set(result.missing[0].citations) == {APPROVED, REFUSED}


DUMPS = Citation(source="evidence:E3", text="Crash dumps are approved.")
NO_DUMPS = Citation(source="evidence:E4", text="Crash dumps are not approved.")


def two_disputes(*answers: Answer) -> Brief:
    """The evidence disagrees on the app logs, and apart from that on the crash dumps."""
    dumps = [
        Evidence(id="E3", location="docs/policy.md:8", text=DUMPS.text, conflicts_with=("E4",)),
        Evidence(id="E4", location="docs/audit.md:20", text=NO_DUMPS.text),
    ]
    return disputed(*answers).adding(evidence=dumps)


def shown(result) -> list[set[Citation]]:
    """What each question shows."""
    assert {q.fact_id for q in result.questions} <= {"permission"}
    return [set(q.conflict) for q in result.questions]


@pytest.mark.parametrize("first", [0, 1])
def test_each_dispute_needs_its_own_answer(check, model, first: int) -> None:
    says = ("E2 is right. Do not read app logs.", "E3 is right.")
    everything = (FIRST, APPROVED, REFUSED, DUMPS, NO_DUMPS)
    model.claims = {"permission": cites(*everything)}
    result = check(two_disputes())
    assert shown(result) == [{APPROVED, REFUSED}, {DUMPS, NO_DUMPS}]
    for question in result.questions:
        others = {APPROVED, REFUSED, DUMPS, NO_DUMPS} - set(question.conflict)
        assert all(c.text in question.text for c in question.conflict)
        assert not any(c.text in question.text for c in others)

    questions, last = result.questions, 1 - first
    one = questions[first].answer(says[first])
    model.claims = {"permission": cites(*everything, Citation(source="answer-2", text=one.text))}
    result = check(two_disputes(one))
    assert (result.verdict, shown(result)) == ("needs_answers", [set(questions[last].conflict)])

    both = (one, result.questions[0].answer(says[last]))
    decided = [Citation(source=f"answer-{n}", text=a.text) for n, a in enumerate(both, start=2)]
    model.claims = {"permission": cites(*everything, *decided)}
    assert check(two_disputes(*both)).verdict == "ready"


def test_an_answer_about_two_disputes_at_once_settles_neither(check, model) -> None:
    text = "E2 is right. Do not read app logs."
    model.claims = {"permission": cites(Citation(source="answer-2", text=text), APPROVED, DUMPS)}
    result = check(two_disputes(decision(text, APPROVED, REFUSED, DUMPS, NO_DUMPS)))
    assert shown(result) == [{APPROVED, REFUSED}, {DUMPS, NO_DUMPS}]


def test_evidence_in_two_disputes_needs_both_decisions(check, model) -> None:
    ask = Evidence(id="E3", location="docs/faq.md:2", text="Ask first.", conflicts_with=("E2",))
    brief = disputed().adding(evidence=[ask])
    model.claims = {"permission": cites(FIRST, REFUSED)}
    result = check(brief)
    third = Citation(source="evidence:E3", text="Ask first.")
    assert shown(result) == [{APPROVED, REFUSED}, {REFUSED, third}]

    brief = replies(brief, result, "The audit is right.")
    latest = Citation(source="answer-3", text="The audit is right.")
    model.claims = {"permission": cites(REFUSED, latest)}
    assert still_open(check(brief)) == {"permission": "unsupported"}


def test_a_dispute_marked_on_both_sides_is_asked_about_once(check, model) -> None:
    brief = disputed()
    one, two = brief.evidence
    both = [one.model_copy(update={"conflicts_with": ("E2",)}), two]
    model.claims = {"permission": cites(FIRST, APPROVED)}
    assert shown(check(brief.model_copy(update={"evidence": tuple(both)}))) == [{APPROVED, REFUSED}]


def test_separate_disagreements_the_model_finds_are_settled_apart(check, model) -> None:
    """The request contradicts itself twice. No evidence is marked, so only the model
    can tell; it lists the criterion once for each."""
    lines = ["App logs may be read.", "App logs are off limits."]
    lines += ["Crash dumps may be read.", "Crash dumps are off limits."]
    logs, no_logs, dumps, no_dumps = (Citation(source="brief", text=line) for line in lines)
    brief = Brief(kind="issue", text="\n\n".join((brief_text("issue", "permission"), *lines)))
    apart = [cites(logs, no_logs), cites(dumps, no_dumps)]
    model.claims = {"permission": [c | {"status": "conflict"} for c in apart]}
    result = check(brief)
    assert shown(result) == [{logs, no_logs}, {dumps, no_dumps}]

    answered = brief.adding(answers=[result.questions[0].answer("Not the app logs.")])
    model.claims = {"permission": claim("met", ("answer-1", "Not the app logs."))}
    assert shown(check(answered)) == [{dumps, no_dumps}]


def test_a_disagreement_with_disputed_evidence_is_a_question_of_its_own(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED) | {"status": "conflict"}}
    assert shown(check(disputed())) == [{APPROVED, REFUSED}, {FIRST, APPROVED}]


UNDECIDED = [
    "I don't know.",
    "I don't know which one is right.",
    "I don’t really know which one is right.",
    "We do not know yet which of them holds",
    "dont know",
    "I'm not sure which one is right.",
    "I am not 100% sure",
    "Not certain, ask the security team.",
    "Unsure. The audit is newer, though.",
    "The policy is old. I have no idea which one is right.",
    "I don't have a clue.",
    "I couldn't tell you.",
    "No decision yet.",
    "I have not made up my mind.",
    "I need to check which one is right.",
    "Let me ask the security team.",
    "Either is fine.",
    "I can't tell which one is right.",
    "I cannot say.",
    "Hard to say.",
    "I can't remember.",
    "I do not understand the question.",
    "Nobody knows.",
    "It isn't clear to me",
    "It is unclear.",
    "This has not been decided.",
    "We haven't\ndecided yet.",
    "To be decided",
    "TBD",
    "Maybe the audit.",
    "The audit, probably.",
    "Either could be right.",
    "The policy might be outdated.",
    "The audit?",
    "Which one is newer?",
    "...",
]


@pytest.mark.parametrize("text", UNDECIDED)
def test_not_knowing_which_side_is_right_settles_nothing(check, model, text: str) -> None:
    """Not even when the model takes it for a decision."""
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = check(disputed()).questions[0]
    quoted = ("answer-2", " ".join(text.split()))
    model.claims = {"permission": claim("met", quoted, ("evidence:E1", APPROVED.text))}
    result = check(disputed(question.answer(text)))
    assert (result.verdict, still_open(result)) == ("needs_answers", {"permission": "conflict"})
    assert result.questions == (question,)
    known = section(model.tasks[-1].extra_context["prompt_override"], "KNOWN CONFLICTS")
    assert [c["answered_by"] for c in known] == [[]]


@pytest.mark.parametrize(
    "text",
    [
        "E2",
        "E2 is right. Do not read app logs.",
        "E2 is right, not E1.",
        "It is not E1. We know the audit holds.",
        "The second one.",
        "App logs are not approved.",
        "Neither, only crash dumps may be read.",
        "No. Nobody may read app logs.",
        "I'm sure it is the audit.",
        "We decided on the audit in May.",
        "The client knows: the audit is right.",
        "Not the policy. The audit is clear.",
        "第二個是對的。",
    ],
)
def test_a_decision_settles_the_dispute_in_any_words(check, model, text: str) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    answer = check(disputed()).questions[0].answer(text)
    model.claims = {"permission": claim("met", ("answer-2", text), ("evidence:E2", REFUSED.text))}
    assert check(disputed(answer)).verdict == "ready"


def test_a_decision_can_be_taken_back(check, model) -> None:
    yes = decision("The audit is right.", APPROVED, REFUSED)
    no = decision("Wait, I don't know which one is right.", APPROVED, REFUSED)
    model.claims = {
        "permission": claim("met", ("answer-3", no.text), ("answer-2", yes.text)),
        "logs": cites(APPROVED),
    }
    result = check(disputed(yes, no))
    assert still_open(result) == {"logs": "conflict"}
    prompt = model.tasks[0].extra_context["prompt_override"]
    assert [c["answered_by"] for c in section(prompt, "KNOWN CONFLICTS")] == [[]]


@pytest.mark.parametrize("refused", [REFUSED.text, None], ids=["both sides read", "one unread"])
def test_the_model_can_say_that_an_answer_decides_nothing(check, model, refused) -> None:
    """In words the check itself does not recognise. The question then stays open until
    there is another answer, whatever the model says next."""
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = check(disputed(refused=refused)).questions[0]
    vague = question.answer("Beats me.")
    model.claims = {"permission": cites(APPROVED) | {"status": "conflict"}}
    again = check(disputed(vague, refused=refused))
    assert again.questions == (question,)

    more = Answer(fact_id="logs", question="Do you have a log?", text="Yes, one.")
    met = claim("met", ("answer-2", "Beats me."))
    model.claims = {"permission": met, "logs": claim("met", ("answer-3", more.text))}
    assert check(disputed(vague, more, refused=refused)).missing == again.missing


def test_the_model_may_not_leave_out_a_known_conflict(check, model) -> None:
    model.claims = {"permission": cites(FIRST)}
    result = check(disputed())
    assert (result.verdict, why(result)) == ("stopped", "malformed_response")
    assert "evidence:E2 and evidence:E1 disagree" in result.stop.detail


def test_a_settled_conflict_is_shown_to_the_model_and_needs_no_mention(check, model) -> None:
    settled = decision("The audit is right.", REFUSED, APPROVED)
    model.claims = {"permission": claim("met", ("answer-2", settled.text))}
    assert check(disputed(settled)).verdict == "ready"
    assert section(model.tasks[0].extra_context["prompt_override"], "KNOWN CONFLICTS") == [
        {"between": ["evidence:E2", "evidence:E1"], "answered_by": ["answer-2"]}
    ]


def test_a_rejected_statement_is_no_fact_elsewhere(check, model) -> None:
    """Settled for one criterion. Another one that relies on it has to show the answer."""
    settled = decision("The audit is right.", APPROVED, REFUSED)
    model.claims = {
        "permission": claim("met", ("answer-2", settled.text)),
        "logs": cites(APPROVED),
    }
    result = check(disputed(settled))
    assert still_open(result) == {"logs": "unsupported"}


@pytest.mark.parametrize("cited", [APPROVED, REFUSED], ids=["read side", "unread side"])
@pytest.mark.parametrize("status", ["met", "conflict", "missing"])
def test_a_side_that_cannot_be_read_still_disputes(check, model, status: str, cited) -> None:
    model.claims = {"permission": cites(cited) | {"status": status}}
    result = check(disputed(refused=None))
    assert still_open(result) == {"permission": "conflict"}
    unread = Citation(source="evidence:E2", text="could not be read: docs/audit.md:9")
    assert set(result.questions[0].conflict) == {APPROVED, unread}


def test_a_conflict_the_model_reports_shows_the_evidence_in_full(check, model) -> None:
    """Whatever the model quotes or asks: the answer has to settle what was shown."""
    refused = REFUSED.text + "\n\nThis holds until May."
    sides = [("evidence:E1", APPROVED.text), ("evidence:E2", "This holds until May.")]
    model.claims = {"permission": claim("conflict", *sides, question="Which month is it?")}
    result = check(disputed(refused=refused))
    question = result.questions[0]
    assert REFUSED.text in question.text and APPROVED.text in question.text
    assert "Which month" not in question.text and "\n" not in question.text
    model.claims = {"permission": claim("met", ("answer-2", "The policy is right."))}
    answer = question.answer("The policy is right.")
    assert check(disputed(answer, refused=refused)).verdict == "ready"


# ── Replies that cannot be used ────────────────────────────────────────────


def reply(change) -> object:
    """An honest reply, changed before it is sent."""

    def altered(model):
        def send(prompt: str) -> str:
            data = json.loads(model.judge(prompt))
            return json.dumps(change(data["criteria"]) or data)

        return send

    return altered


def two(join):
    """An honest reply joined with one that finds the risk missing."""

    def send(model):
        def both(prompt: str) -> str:
            text = model.judge(prompt)
            data = json.loads(text)
            for c in data["criteria"]:
                c["status"] = "missing" if c["id"] == "risk" else c["status"]
            return join(text, json.dumps(data))

        return both

    return send


MALFORMED = {
    "empty": lambda m: "",
    "prose": lambda m: "Everything looks complete to me.",
    "prose before the JSON": lambda m: lambda p: "Here you go:\n" + m.judge(p),
    "prose after the JSON": lambda m: lambda p: m.judge(p) + "\nCorrection: the risk is missing.",
    "two assessments": two(lambda a, b: f"{a}\n{b}"),
    "two assessments in fences": two(lambda a, b: f"```json\n{a}\n```\n```json\n{b}\n```"),
    "two assessments in a list": two(lambda a, b: f"[{a}, {b}]"),
    "two assessments in one object": two(lambda a, b: f"{b[:-1]}, {a[1:]}"),
    "a second assessment by another name": two(lambda a, b: f'{a[:-1]}, "revised": {b}}}'),
    "cut off": lambda m: lambda p: m.judge(p)[:-40],
    "nested too deeply": lambda m: '{"criteria":' * 100_000,
    "a list": lambda m: "[]",
    "an empty object": lambda m: "{}",
    "null": lambda m: "null",
    "no criteria": reply(lambda c: c.clear()),
    "a verdict of its own": reply(lambda c: {"verdict": "ready"}),
    "one criterion skipped": reply(lambda c: c.pop() and None),
    "one criterion twice": reply(lambda c: c.append(c[0])),
    "one criterion met and in conflict": reply(lambda c: c.append(c[0] | {"status": "conflict"})),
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
        "test runners: make",
        "infrastructure: firebase",
        'test command in .: make test (Makefile target "test")',
        "dev Firebase project: demo-dev",
        "agent instructions: AGENTS.md",
    )
    assert facts.unconfirmed == (
        "suggested test runners: pytest",
        "test command in .: python -m pytest (tests/test_a.py; no test runner is configured)",
        'demo-main (.firebaserc alias "default") is not tied to dev, staging or prod',
        "package.json is not a JSON object, so it was ignored",
        "the scan did not cover the whole project",
    )


@pytest.mark.parametrize(
    ("line", "verdict"),
    [
        ("test runners: make, pytest", "needs_answers"),
        ("suggested test runners: pytest", "needs_answers"),
        ("test command in .: python -m pytest", "needs_answers"),
        ("test runners: make", "ready"),
    ],
)
def test_a_suggested_runner_does_not_fill_in_a_constraint(check, model, line, verdict) -> None:
    facts = ProjectFacts.from_discovery("demo", DISCOVERED)
    model.claims = {"constraints": claim("met", ("project", line))}
    result = check(complete("prd", "constraints").model_copy(update={"project": facts}))
    assert result.verdict == verdict
    assert still_open(result) == ({"constraints": "unsupported"} if verdict != "ready" else {})


def test_a_runner_is_known_when_one_command_with_it_was_found() -> None:
    make, pytest_ = DISCOVERED["commands"]
    build = pytest_ | {"purpose": "build", "runner": "python", "command": "python -m build"}
    report = DISCOVERED | {
        "build_systems": ("make", "python"),
        "commands": (make, pytest_, pytest_ | {"directory": "api", "source": "detected"}, build),
    }
    facts = ProjectFacts.from_discovery("demo", report)
    assert "test runners: make, pytest" in facts.known
    assert "build systems: make" in facts.known
    assert "suggested build systems: python" in facts.unconfirmed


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

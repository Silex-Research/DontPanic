"""The intake sufficiency check: criteria, facts, questions and conflicts (#182).

The breakers are in test_intake_budget.py. No test here starts a process or
reaches a network: the model is :class:`_intake_fakes.FakeModel`.
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from dontpanic_orchestrate import supervisor
from dontpanic_orchestrate.intake.criteria import COMMON, RUBRICS
from dontpanic_orchestrate.intake.models import (
    Answer,
    Assessment,
    Brief,
    Citation,
    Evidence,
    Fact,
    ProjectFacts,
    Question,
)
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
def fresh(model, project):
    """Makes a check that knows nothing but what it is given."""
    return lambda: SufficiencyChecker(project, budget()).check


@pytest.fixture
def check(fresh):
    return fresh()


@pytest.fixture
def patient(model, project):
    """A check that may ask often enough for a long exchange."""
    return SufficiencyChecker(project, budget(max_rounds=10, max_asks=3)).check


def complete(kind: str = "prd", *omit: str) -> Brief:
    return Brief(kind=kind, text=brief_text(kind, *omit))


def only(questions):
    """The one question that is asked."""
    assert len(questions) == 1, questions
    return questions[0]


def fact_on(fact_id: str, result: Assessment) -> Fact:
    assert fact_id in {f.fact_id for f in result.facts}
    return next(f for f in result.facts if f.fact_id == fact_id)


def claim(status: str, *citations: tuple[str, ...], **more: str) -> dict:
    """Each citation: the source, the quote and, if any, the dispute it settles."""
    cited = [dict(zip(("source", "quote", "settles"), c, strict=False)) for c in citations]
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
    assert section(prompt, "KNOWN DISPUTES") == []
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
    assert result.questions[-1].dispute is None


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


def test_the_same_words_answer_another_question(check, model) -> None:
    model.claims = {"environment": {"status": "missing"}}
    asked = ("Is it in production?", "On iOS as well?", "On iOS as well?")
    answers = [Answer(fact_id="environment", question=text, text="Yes.") for text in asked]
    check(complete("issue").adding(answers=answers))
    sources = section(model.tasks[0].extra_context["prompt_override"], "SOURCES")
    assert [s["asked"] for s in sources if "asked" in s] == [*asked[:2]]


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
    question = result.missing[0].question
    assert [(c.source, c.text) for c in question.dispute.sides] == [
        ("answer-1", LIVE),
        ("answer-2", LOCAL),
    ]
    assert LIVE in question.text and LOCAL in question.text


def test_the_model_cannot_drop_a_conflict_nobody_settled(check, model) -> None:
    brief = conflicting(model)
    before = check(brief).missing
    model.claims = {"environment": claim("met", ("answer-1", LIVE))}
    more = Evidence(id="E1", location="notes.md:1", text="Something unrelated.")
    assert check(brief.adding(evidence=[more])).missing == before != ()


@pytest.mark.parametrize("settled", ["Both are right.", LIVE])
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
    questions = check(brief).questions
    assert len(questions) == 2
    place = questions[0]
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
    assert {(c.source, c.text) for c in result.questions[0].dispute.sides} == {
        ("evidence:E1", s3),
        ("evidence:E2", gcs),
    }
    model.claims = {
        "dependencies": claim("met", ("answer-1", "E2 is right."), ("evidence:E2", gcs))
    }
    assert check(replies(brief, result, "E2 is right.")).verdict == "ready"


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


def cites(*citations: Citation) -> dict:
    return claim("met", *((c.source, c.text) for c in citations))


FIRST = Citation(source="answer-1", text=RULE)


def quote(answer: Answer, number: int = 2) -> Citation:
    return Citation(source=f"answer-{number}", text=answer.text)


def test_an_earlier_answer_does_not_hide_disputed_evidence(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    result = check(disputed())
    assert still_open(result) == {"permission": "conflict"}
    question = result.questions[0]
    assert set(question.dispute.sides) == {APPROVED, REFUSED}
    assert APPROVED.text in question.text and REFUSED.text in question.text

    leave = Citation(source="answer-2", text="E2 is right.")
    model.claims = {"permission": cites(leave, REFUSED)}
    assert check(disputed(question.answer(leave.text))).verdict == "ready"


@pytest.mark.parametrize("change", ["another question", "another conflict", "an older text"])
def test_only_an_answer_to_this_very_conflict_settles_it(check, model, change: str) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = Question(fact_id="permission", text="Which policy holds?")
    if change == "an older text":
        question = check(disputed(refused="Ask first.")).questions[0]
    if change == "another conflict":
        other = Evidence(id="E3", location="docs/faq.md:2", text="No.", conflicts_with=("E1",))
        question = check(disputed().adding(evidence=[other])).questions[-1]
        assert {c.source for c in question.dispute.sides} == {"evidence:E1", "evidence:E3"}
    answer = question.answer("E1 is right.")
    model.claims = {"permission": cites(quote(answer), FIRST, APPROVED)}
    result = check(disputed(answer))
    assert still_open(result) == {"permission": "conflict"}
    assert set(result.questions[0].dispute.sides) == {APPROVED, REFUSED}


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
    assert all(q.dispute is not None for q in result.questions)
    return [set(q.dispute.sides) for q in result.questions]


@pytest.mark.parametrize("first", [0, 1])
def test_each_dispute_needs_its_own_answer(check, model, first: int) -> None:
    says = ("E2 is right.", "E3 is right.")
    everything = (FIRST, APPROVED, REFUSED, DUMPS, NO_DUMPS)
    model.claims = {"permission": cites(*everything)}
    result = check(two_disputes())
    assert shown(result) == [{APPROVED, REFUSED}, {DUMPS, NO_DUMPS}]
    for question in result.questions:
        others = {APPROVED, REFUSED, DUMPS, NO_DUMPS} - set(question.dispute.sides)
        assert all(c.text in question.text for c in question.dispute.sides)
        assert not any(c.text in question.text for c in others)

    questions, last = result.questions, 1 - first
    one = questions[first].answer(says[first])
    model.claims = {"permission": cites(*everything, quote(one))}
    result = check(two_disputes(one))
    assert (result.verdict, shown(result)) == (
        "needs_answers",
        [set(questions[last].dispute.sides)],
    )

    both = (one, result.questions[0].answer(says[last]))
    model.claims = {"permission": cites(*everything, *map(quote, both, (2, 3)))}
    assert check(two_disputes(*both)).verdict == "ready"


def same_documents(yes: str, no: str, *answers: Answer, marked: bool = True) -> Brief:
    """Two documents that disagree about more than one thing."""
    against = ("E1",) if marked else ()
    evidence = [
        Evidence(id="E1", location="docs/policy.md:3", text=yes),
        Evidence(id="E2", location="docs/audit.md:9", text=no, conflicts_with=against),
    ]
    return complete("issue", "permission").adding(evidence=evidence, answers=answers)


def against(yes: str, no: str, **more: str) -> dict:
    """The model reports that these two disagree."""
    return claim("conflict", ("evidence:E1", yes), ("evidence:E2", no), **more)


SAME_DOCUMENTS = {
    "a sentence each": (
        (f"{APPROVED.text} {DUMPS.text}", f"{REFUSED.text} {NO_DUMPS.text}"),
        [against(APPROVED.text, REFUSED.text), against(DUMPS.text, NO_DUMPS.text)],
    ),
    "among other sentences": (
        (f"From May. {APPROVED.text} {DUMPS.text}", f"{REFUSED.text} {NO_DUMPS.text}"),
        [against(APPROVED.text, REFUSED.text), against(DUMPS.text, NO_DUMPS.text)],
    ),
    "lines of one paragraph": (
        (
            "App logs are approved\nCrash dumps are approved",
            "App logs are not\nCrash dumps are not",
        ),
        [
            against("App logs are approved", "App logs are not"),
            against("Crash dumps are approved", "Crash dumps are not"),
        ],
    ),
    "one sentence for both": (
        ("App logs and crash dumps are approved.", "Neither logs nor dumps are approved."),
        [
            against(
                "App logs and crash dumps are approved.",
                "Neither logs nor dumps are approved.",
                question=question,
            )
            for question in ("May app logs be read?", "May crash dumps be read?")
        ],
    ),
}


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "not marked"])
@pytest.mark.parametrize("first", [0, 1])
@pytest.mark.parametrize(("texts", "conflicts"), SAME_DOCUMENTS.values(), ids=SAME_DOCUMENTS)
def test_two_disputes_in_the_same_documents_are_decided_apart(
    check, model, texts, conflicts, first: int, marked: bool
) -> None:
    model.claims = {"permission": conflicts}
    questions = check(same_documents(*texts, marked=marked)).questions
    assert len({q.text for q in questions}) == len(questions) == 2

    everything = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    one = questions[first].answer("E2 is right.")
    model.claims = {"permission": claim("met", ("answer-1", one.text), *everything)}
    result = check(same_documents(*texts, one, marked=marked))
    assert (result.verdict, result.questions) == ("needs_answers", (questions[1 - first],))

    other = questions[1 - first].answer("E1 is right.")
    decisions = [("answer-1", one.text), ("answer-2", other.text)]
    model.claims = {"permission": claim("met", *decisions, *everything)}
    assert check(same_documents(*texts, one, other, marked=marked)).verdict == "ready"


def test_two_disputes_in_the_same_documents_under_two_criteria(check, model) -> None:
    texts, (logs, dumps) = SAME_DOCUMENTS["a sentence each"]
    model.claims = {"permission": logs, "risk": dumps}
    questions = {q.fact_id: q for q in check(same_documents(*texts)).questions}
    assert {fact: {c.text for c in q.dispute.sides} for fact, q in questions.items()} == {
        "permission": {APPROVED.text, REFUSED.text},
        "risk": {DUMPS.text, NO_DUMPS.text},
    }
    answer = questions["permission"].answer("E2 is right.")
    met = claim("met", ("answer-1", answer.text), ("evidence:E2", REFUSED.text))
    model.claims = {"permission": met, "risk": met}
    assert check(same_documents(*texts, answer)).questions == (questions["risk"],)


def test_what_the_model_leaves_out_of_shared_documents_is_asked_as_well(check, model) -> None:
    (yes, no), conflicts = SAME_DOCUMENTS["a sentence each"]
    model.claims = {"permission": conflicts}
    texts = (f"{yes} Screenshots are approved.", f"{no} Screenshots are not approved.")
    asked = [{c.text for c in q.dispute.sides} for q in check(same_documents(*texts)).questions]
    assert len(asked) == 3
    assert {"Screenshots are approved.", "Screenshots are not approved."} in asked


def test_documents_are_shown_in_full_until_their_disputes_are_told_apart(check, model) -> None:
    """The operator sees all of it, so an answer about a part of it is not enough."""
    texts, _ = SAME_DOCUMENTS["a sentence each"]
    everything = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    model.claims = {"permission": claim("met", *everything)}
    question = only(check(same_documents(*texts)).questions)
    for shown_ in (APPROVED, REFUSED, DUMPS, NO_DUMPS):
        assert shown_.text in question.text

    partly = question.answer("E2 is right. Do not read app logs.")
    model.claims = {"permission": claim("met", ("answer-1", partly.text), *everything)}
    assert check(same_documents(*texts, partly)).questions == (question,)

    fully = question.answer("E2 is right.")
    model.claims = {"permission": claim("met", ("answer-2", fully.text), *everything)}
    assert check(same_documents(*texts, partly, fully)).verdict == "ready"


@pytest.mark.parametrize("reported", [0, 1])
def test_the_dispute_the_model_leaves_out_needs_its_own_answer(check, model, reported) -> None:
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    model.claims = {"permission": conflicts[reported]}
    questions = check(same_documents(*texts)).questions
    pairs = [{APPROVED.text, REFUSED.text}, {DUMPS.text, NO_DUMPS.text}]
    asked = [{c.text for c in q.dispute.sides} for q in questions]
    assert asked == [pairs[reported], pairs[1 - reported]]

    everything = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    answers = [q.answer("2") for q in questions]
    model.claims = {"permission": claim("met", ("answer-1", "2"), *everything)}
    assert check(same_documents(*texts, answers[0])).questions == questions[1:]
    model.claims = {"permission": claim("met", ("answer-1", "2"), ("answer-2", "2"), *everything)}
    assert check(same_documents(*texts, *answers)).verdict == "ready"


def test_narrower_questions_replace_an_open_one_about_everything(check, model) -> None:
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    everything = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    model.claims = {"permission": claim("met", *everything)}
    question = only(check(same_documents(*texts)).questions)
    mixed = question.answer("E2 for the app logs and E1 for the crash dumps.")
    model.claims = {"permission": conflicts}
    apart = check(same_documents(*texts, mixed)).questions
    assert [{c.text for c in q.dispute.sides} for q in apart] == [
        {APPROVED.text, REFUSED.text},
        {DUMPS.text, NO_DUMPS.text},
    ]
    answers = (mixed, apart[0].answer("2"), apart[1].answer("1"))
    model.claims = {"permission": claim("met", ("answer-2", "2"), ("answer-3", "1"), *everything)}
    assert check(same_documents(*texts, *answers)).verdict == "ready"


def test_a_question_about_everything_shrinks_to_what_is_left(check, model) -> None:
    (yes, no), conflicts = SAME_DOCUMENTS["a sentence each"]
    texts = (f"{yes} Screenshots are approved.", f"{no} Screenshots are not approved.")
    everything = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    model.claims = {"permission": claim("met", *everything)}
    question = only(check(same_documents(*texts)).questions)
    model.claims = {"permission": conflicts}
    apart = check(same_documents(*texts, question.answer("E2 for the app logs."))).questions
    assert [{c.text for c in q.dispute.sides} for q in apart] == [
        {APPROVED.text, REFUSED.text},
        {DUMPS.text, NO_DUMPS.text},
        {"Screenshots are approved.", "Screenshots are not approved."},
    ]


def test_disputes_told_apart_stay_apart(check, model) -> None:
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    model.claims = {"permission": conflicts}
    apart = check(same_documents(*texts)).questions
    more = Answer(fact_id="logs", question="Do you have a log?", text="Yes, one.")
    model.claims = {"permission": conflicts[0], "logs": claim("met", ("answer-1", more.text))}
    assert check(same_documents(*texts, more)).questions == apart


def test_the_same_answers_about_one_sentence_again_mean_no_call(patient, model) -> None:
    texts, conflicts = SAME_DOCUMENTS["one sentence for both"]
    model.claims = {"permission": conflicts}
    answers = [q.answer("No idea.") for q in patient(same_documents(*texts)).questions]
    patient(same_documents(*texts, *answers))
    result = patient(same_documents(*texts, *answers, *answers))
    assert (why(result), len(model.tasks)) == ("no_progress", 2)


def test_the_model_can_doubt_two_decisions_at_once(patient, model) -> None:
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    model.claims = {"permission": conflicts}
    questions = patient(same_documents(*texts)).questions
    answers = [q.answer("2") for q in questions]
    model.claims = {"permission": [claim("conflict", dispute=q.dispute.ref) for q in questions]}
    assert patient(same_documents(*texts, *answers)).questions == questions

    everything = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    again = (*answers, questions[0].answer("2"))
    model.claims = {"permission": claim("met", ("answer-1", "2"), ("answer-2", "2"), *everything)}
    assert patient(same_documents(*texts, *again)).questions == questions[1:]
    assert patient(same_documents(*texts, *again, questions[1].answer("2"))).verdict == "ready"


def test_a_dispute_found_after_a_decision_on_everything_is_its_own(check, model) -> None:
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    model.claims = {"permission": conflicts[0]}
    answer = check(same_documents(*texts)).questions[0].answer("E2 is right.")
    model.claims = {"permission": conflicts[1]}
    question = only(check(same_documents(*texts, answer)).questions)
    assert {c.text for c in question.dispute.sides} == {DUMPS.text, NO_DUMPS.text}


def test_an_answer_about_two_disputes_at_once_settles_neither(check, model) -> None:
    """The model reports them as one conflict."""
    four = (APPROVED, REFUSED, DUMPS, NO_DUMPS)
    model.claims = {"permission": cites(*four) | {"status": "conflict"}}
    lump = next(q for q in check(two_disputes()).questions if set(q.dispute.sides) == set(four))
    answer = lump.answer("E2 is right.")
    model.claims = {"permission": cites(quote(answer), *four)}
    assert shown(check(two_disputes(answer))) == [{APPROVED, REFUSED}, {DUMPS, NO_DUMPS}]


def test_evidence_in_two_disputes_needs_both_decisions(check, model) -> None:
    ask = Evidence(id="E3", location="docs/faq.md:2", text="Ask first.", conflicts_with=("E2",))
    brief = disputed().adding(evidence=[ask])
    model.claims = {"permission": cites(FIRST, REFUSED)}
    result = check(brief)
    third = Citation(source="evidence:E3", text="Ask first.")
    assert shown(result) == [{APPROVED, REFUSED}, {REFUSED, third}]

    brief = replies(brief, result, "E2 is right.")
    decisions = [quote(a, n) for n, a in enumerate(brief.answers, start=1) if a.dispute]
    model.claims = {"permission": cites(REFUSED, decisions[1])}
    assert still_open(check(brief)) == {"permission": "unsupported"}
    model.claims = {"permission": cites(REFUSED, *decisions)}
    more = Evidence(id="E4", location="notes.md:1", text="Something unrelated.")
    assert check(brief.adding(evidence=[more])).verdict == "ready"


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

    answered = brief.adding(answers=[result.questions[0].answer("App logs are off limits.")])
    model.claims = {"permission": claim("met", ("answer-1", "App logs are off limits."))}
    assert shown(check(answered)) == [{dumps, no_dumps}]


def test_the_model_may_quote_a_conflict_in_any_order(patient, model, exchange) -> None:
    dispute, urgency = asks(patient, exchange)
    model.claims = {
        "permission": [
            claim("conflict", *((c.source, c.text) for c in sides))
            for sides in (dispute.dispute.sides, dispute.dispute.sides[::-1])
        ]
    }
    question = only(patient(exchange.adding(answers=[urgency.answer("Today.")])).questions)
    assert question.dispute.sides == dispute.dispute.sides


def test_one_conflict_between_two_sources_has_two_sides(check, model) -> None:
    """However many sentences the model quotes. Here nobody has marked the evidence."""
    texts, _ = SAME_DOCUMENTS["a sentence each"]
    lump = [("evidence:E1", APPROVED.text), ("evidence:E2", REFUSED.text)]
    lump += [("evidence:E1", DUMPS.text), ("evidence:E2", NO_DUMPS.text)]
    model.claims = {"permission": claim("conflict", *lump)}
    question = only(check(same_documents(*texts, marked=False)).questions)
    assert [c.source for c in question.dispute.sides] == ["evidence:E1", "evidence:E2"]
    assert all(c.text in question.text for c in (APPROVED, DUMPS, REFUSED, NO_DUMPS))


def test_a_disagreement_with_disputed_evidence_is_a_question_of_its_own(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED) | {"status": "conflict"}}
    assert shown(check(disputed())) == [{FIRST, APPROVED}, {APPROVED, REFUSED}]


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
    # Not one word in common with a list of doubts
    "I can't confirm which one is right.",
    "I don't have enough information to decide.",
    "Beats me.",
    "I'm torn.",
    "It could go either way.",
    "Both sound plausible.",
    "The security team has to rule on it.",
    "Let's park this for now.",
    "We need more context here.",
    "50/50",
    "Je ne sais pas.",
    # They name a side and leave it open
    "Leaning towards E2.",
    "I think E2 is right.",
    "E2 is right, I guess.",
    "E2 is right, but I can't confirm it.",
    "E2 is right if the audit is current.",
    "E2 is right, unless app logs hold names.",
    "E2 seems right.",
    "E2 or E1",
    "Not E1.",
    "One is right.",
    "Is E2 right?",
    "E2 is right?!",
    # They decide and take it back
    "E2 is right. I can't confirm that, though.",
    "E2 is right. Not sure, though.",
    "E2 is right. Or maybe E1.",
    "E2 is right. Do not read app logs. Not sure, though.",
    "E2 is right. We have not checked the app logs.",
    "E2 is right. Are app logs even stored?",
    "E2 is right: which one is approved is open.",
    "1. I can't confirm which one is right.",
    "2: not enough information",
    "2. App logs, maybe.",
    "Neither is right. I can't say what is.",
    # Remarks that no list of doubts would catch
    "1 is right. App logs remain unresolved.",
    "2 is right. App logs are still being discussed.",
    "2 is right. Approved is only a guess.",
    "2 is right: pending confirmation.",
    "2 is right\nTBD",
    "Both are right. For now.",
    "Neither is right. Still being decided.",
    "Neither is right. App logs are still under discussion.",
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
    known = section(model.tasks[-1].extra_context["prompt_override"], "KNOWN DISPUTES")
    assert [c["decided_in"] for c in known] == [[]]


DECIDED = [
    "2",
    "2 is right.",
    "E2",
    "e2 is right",
    "evidence:E2 is correct.",
    "The second one.",
    "The second one is right!",
    REFUSED.text,
    "Both are right.",
]


@pytest.mark.parametrize("text", DECIDED)
def test_an_answer_in_the_form_asked_for_settles_the_dispute(check, model, text: str) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    answer = check(disputed()).questions[0].answer(text)
    model.claims = {"permission": claim("met", ("answer-2", text), ("evidence:E2", REFUSED.text))}
    assert check(disputed(answer)).verdict == "ready"


def test_when_neither_side_is_right_the_fact_is_still_missing(check, model) -> None:
    """Nobody has said what holds, whichever criterion wants to know."""
    model.claims = {"permission": cites(FIRST, APPROVED)}
    neither = check(disputed()).questions[0].answer("Neither is right.")
    both_sides = cites(quote(neither), APPROVED, REFUSED)
    model.claims = {"permission": both_sides, "logs": both_sides}
    result = check(disputed(neither))
    assert still_open(result) == {"permission": "missing", "logs": "missing"}
    question = {q.fact_id: q for q in result.questions}["permission"]
    assert question.text == (
        "Neither is right: 1. “App logs are approved.” (evidence:E1) "
        "2. “App logs are not approved.” (evidence:E2) What holds instead? Say it in full."
    )

    holds = question.answer("Crash dumps may be read, app logs only with consent.")
    model.claims = {"permission": cites(quote(neither), quote(holds, 3))}
    model.confirms = "stands"
    assert check(disputed(neither, holds)).verdict == "ready"


def test_the_question_says_how_to_decide(check, model) -> None:
    """Other words are asked about again, also when they would have been a decision."""
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = check(disputed()).questions[0]
    assert question.text == (
        "These statements disagree: 1. “App logs are approved.” (evidence:E1) "
        "2. “App logs are not approved.” (evidence:E2) Which one is right? "
        "Answer just “1 is right.”, “2 is right.”, “Both are right.” or “Neither is right.” "
        "Any other answer leaves this open."
    )
    answer = question.answer("E2 is right. Do not read app logs.")
    model.claims = {"permission": cites(quote(answer), REFUSED)}
    assert check(disputed(answer)).questions == (question,)


MAY, OFF = "App logs may be read.", "App logs are off limits."
NOT_SURE = "I don't know which one is right."


@pytest.fixture(params=["found by the model", "marked in the evidence"])
def exchange(request, model) -> Brief:
    """A request with a dispute about the permission. The urgency is missing as well."""
    base = Brief(kind="issue", text=brief_text("issue", "permission", "urgency"))
    if request.param == "found by the model":
        model.claims = {"permission": claim("conflict", ("brief", MAY), ("brief", OFF))}
        return base.model_copy(update={"text": f"{base.text}\n\n{MAY}\n\n{OFF}"})
    model.claims = {"permission": cites(APPROVED)}
    return base.adding(evidence=disputed().evidence)


def says_met(model, brief: Brief) -> None:
    """The model finds everything stated and every decision confirmed, and cites every
    answer to the permission."""
    model.confirms = "stands"
    lines = [(f"answer-{n}", a.text) for n, a in enumerate(brief.answers, start=1)]
    facts = {fact: [] for fact in ("permission", "urgency")}
    for line, answer in zip(lines, brief.answers, strict=True):
        facts[answer.fact_id].append(line)
    model.claims = {fact: claim("met", *cited) for fact, cited in facts.items() if cited}


def asks(check, brief: Brief) -> tuple[Question, Question]:
    """The first round: the question about the dispute, and the one about the urgency."""
    questions = {q.fact_id: q for q in check(brief).questions}
    assert set(questions) == {"permission", "urgency"}
    return questions["permission"], questions["urgency"]


@pytest.mark.parametrize(
    ("again", "other"),
    [
        (NOT_SURE, "Before the weekend."),
        ("Let me withdraw that.", "Before the weekend."),
        (None, f"Before the weekend. {NOT_SURE}"),
        (None, NOT_SURE),
        (None, "Before the weekend. And I can't confirm which of them is right any more."),
    ],
    ids=["same question", "in other words", "other question", "nothing else", "reworded"],
)
def test_a_decision_taken_back_opens_the_dispute_again(
    patient, model, exchange, again: str | None, other: str
) -> None:
    dispute, urgency = asks(patient, exchange)
    brief = exchange.adding(answers=[dispute.answer("1 is right.")])
    says_met(model, brief)
    assert [q.fact_id for q in patient(brief).questions] == ["urgency"]

    brief = brief.adding(answers=[urgency.answer(other)])
    if again:
        brief = brief.adding(answers=[dispute.answer(again)])
    says_met(model, brief)
    assert patient(brief).questions == (dispute,)
    prompt = model.tasks[-1].extra_context["prompt_override"]
    assert [c["decided_in"] for c in section(prompt, "KNOWN DISPUTES")] == [[]]

    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    assert patient(brief.adding(evidence=[more])).questions == (dispute,)
    brief = brief.adding(answers=[dispute.answer("1 is right.")])
    if again:  # else it repeats the last answer to this question, and goes by the same name
        says_met(model, brief)
    assert patient(brief).verdict == "ready"


TAKEN_BACK = [
    "I'm no longer sure about the app logs.",
    "I take that back.",
    "Scrap what I said before.",
    "Please disregard my earlier answer.",
    "On second thought, leave the app logs open.",
    "We have to look at the permission again.",
    "Das mit den Logs ziehe ich zurück.",
]


@pytest.mark.parametrize("words", TAKEN_BACK)
def test_the_model_has_to_say_whether_a_decision_still_stands(
    patient, model, exchange, words: str
) -> None:
    """The words alone do not show that this takes a decision back. The model is asked, and
    may not pass over it. Once taken back, the dispute is open until there is another
    decision, also one in the same words."""
    dispute, urgency = asks(patient, exchange)
    brief = exchange.adding(answers=[dispute.answer("1 is right."), urgency.answer(words)])
    says_met(model, brief)
    model.confirms = None
    result = patient(brief)
    assert (why(result), result.questions) == ("malformed_response", ())
    assert f"a decision stands: {dispute.dispute.ref}" in result.stop.detail

    model.confirms = "withdrawn"
    assert patient(brief).questions == (dispute,)
    prompt = model.tasks[-1].extra_context["prompt_override"]
    assert section(prompt, "DECISIONS TO CONFIRM") == {dispute.dispute.ref: ["answer-2"]}

    model.confirms = "stands"
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    assert patient(brief.adding(evidence=[more])).questions == (dispute,)
    model.confirms = None
    assert patient(brief.adding(answers=[dispute.answer("1 is right.")])).verdict == "ready"


def test_only_what_could_take_a_decision_back_has_to_be_judged(check, model) -> None:
    """Another decision cannot, and neither can what was said before."""
    model.claims = {"permission": cites(FIRST, APPROVED, DUMPS)}
    questions = check(two_disputes()).questions
    assert len(questions) == 2
    logs, dumps = questions
    picks = (logs.answer("2 is right."), dumps.answer("1 is right."))
    decisions = map(quote, picks, (2, 3))
    model.claims = {"permission": cites(REFUSED, DUMPS, *decisions)}
    assert check(two_disputes(*picks)).verdict == "ready"
    prompt = model.tasks[-1].extra_context["prompt_override"]
    assert section(prompt, "DECISIONS TO CONFIRM") == {}

    check(two_disputes(picks[0], dumps.answer("Not sure.")))
    prompt = model.tasks[-1].extra_context["prompt_override"]
    assert section(prompt, "DECISIONS TO CONFIRM") == {logs.dispute.ref: ["answer-3"]}


def test_not_knowing_about_one_dispute_leaves_the_decision_on_another(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED, DUMPS)}
    logs, dumps = check(two_disputes()).questions
    answers = (logs.answer("2 is right."), dumps.answer("I don't know which one is right."))
    model.confirms = "stands"
    assert check(two_disputes(*answers)).questions == (dumps,)


def test_only_the_decision_that_was_taken_back_is_open_again(patient, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED, DUMPS), "logs": {"status": "missing"}}
    questions = {
        q.dispute and q.dispute.sides[0] or q.fact_id: q for q in patient(two_disputes()).questions
    }
    logs, dumps = questions[APPROVED], questions[DUMPS]
    back = questions["logs"].answer("Yes, one. And scrap what I said before.")
    brief = two_disputes(logs.answer("2 is right."), back, dumps.answer("1 is right."))
    model.claims = {"permission": cites(FIRST, APPROVED, DUMPS), "logs": cites(quote(back, 3))}
    model.confirms = "withdrawn"
    assert patient(brief).questions == (logs,)


def test_a_decision_can_be_taken_back_after_the_check_was_ready(check, model, exchange) -> None:
    dispute, urgency = asks(check, exchange)
    brief = exchange.adding(answers=[dispute.answer("2"), urgency.answer("Today.")])
    says_met(model, brief)
    assert check(brief).verdict == "ready"
    brief = brief.adding(answers=[dispute.answer("I can't confirm that.")])
    says_met(model, brief)
    assert check(brief).questions == (dispute,)


def test_a_dispute_nobody_answers_stays_open(patient, model, exchange) -> None:
    """Over later questions, and when the model never mentions it again."""
    brief = exchange
    dispute, urgency = asks(patient, brief)
    model.claims = {"permission": claim("met", ("brief", f"risk: {STATED['risk']}"))}
    brief = brief.adding(answers=[urgency.answer("Today.")])
    assert patient(brief).questions == (dispute,)
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    assert patient(brief.adding(evidence=[more])).questions == (dispute,)


def test_a_dispute_is_known_again_when_its_statement_returns(patient, model, exchange) -> None:
    dispute, urgency = asks(patient, exchange)
    without = exchange.model_copy(update={"text": exchange.text.replace(OFF, ""), "evidence": ()})
    model.claims = {"permission": {"status": "missing"}}
    assert dispute not in patient(without).questions
    brief = exchange.adding(answers=[urgency.answer("Today.")])
    model.claims = {"permission": claim("met", ("brief", f"risk: {STATED['risk']}"))}
    if exchange.evidence:
        model.claims["permission"] = cites(APPROVED)
    assert patient(brief).questions == (dispute,)


def test_another_check_knows_the_disputes_from_the_answers(check, patient, model, exchange) -> None:
    dispute, urgency = asks(check, exchange)
    texts = ("1 is right.", NOT_SURE)
    brief = exchange.adding(answers=[urgency.answer("Today."), *map(dispute.answer, texts)])
    says_met(model, brief)
    assert patient(brief).questions == (dispute,)


@pytest.mark.parametrize(
    ("text", "opens"),
    [
        ("Today, or maybe tomorrow. I'm not sure.", False),
        ("See the excerpt in E2.", False),
        ("Friday is the right day.", False),
        ("The logs of Monday show it.", False),
        ("Two teams wait, which is why it cannot wait.", False),
        ("E1 is right after all.", True),
        ("Today. It seems E2 is wrong.", True),
        ("Today. I was wrong about the app logs.", True),
    ],
)
def test_an_answer_that_speaks_of_which_side_is_right_opens_the_dispute_by_itself(
    check, model, text: str, opens: bool
) -> None:
    """Even when the model says that the decision stands."""
    model.claims = {"permission": cites(FIRST, APPROVED), "logs": {"status": "missing"}}
    questions = {q.fact_id: q for q in check(disputed()).questions}
    answers = [questions["permission"].answer("2 is right."), questions["logs"].answer(text)]
    model.claims = {"permission": cites(quote(answers[0]), REFUSED)}
    model.claims["logs"] = cites(quote(answers[1], 3))
    model.confirms = "stands"
    assert still_open(check(disputed(*answers))) == ({"permission": "conflict"} if opens else {})


def test_only_the_last_decision_can_be_cited(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = check(disputed()).questions[0]
    answers = [question.answer("1 is right."), question.answer("2 is right.")]
    model.claims = {
        "permission": cites(*map(quote, answers, (2, 3)), REFUSED),
        "logs": cites(quote(answers[0]), APPROVED),
    }
    assert still_open(check(disputed(*answers))) == {"logs": "unsupported"}


def test_one_answer_decides_a_dispute_of_the_evidence_for_every_criterion(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED), "logs": cites(APPROVED)}
    questions = check(disputed()).questions
    assert [q.fact_id for q in questions] == ["logs", "permission"]
    assert questions[0].text == questions[1].text
    answer = questions[1].answer("1 is right.")
    model.claims = {fact: cites(quote(answer), APPROVED) for fact in model.claims}
    assert check(disputed(answer)).verdict == "ready"
    both = (answer, questions[0].answer("The first one."))
    model.claims["logs"] = cites(quote(both[1], 3), APPROVED)
    assert check(disputed(*both)).verdict == "ready"


def test_open_evidence_is_asked_about_wherever_it_is_used(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = only(check(disputed()).questions)
    model.claims["logs"] = cites(APPROVED)
    result = check(disputed(question.answer("Not sure.")))
    assert still_open(result) == {"logs": "conflict", "permission": "conflict"}
    assert {q.text for q in result.questions} == {question.text}


def test_a_name_that_fits_two_sides_picks_neither(check, model) -> None:
    """Evidence "2" is the first statement here, and evidence "3" the second."""
    evidence = [
        Evidence(id="2", location="docs/policy.md:3", text=APPROVED.text),
        Evidence(id="3", location="docs/audit.md:9", text=REFUSED.text, conflicts_with=("2",)),
    ]
    brief = complete("issue", "permission").adding(evidence=evidence)
    model.claims = {"permission": claim("met", ("evidence:2", APPROVED.text))}
    question = only(check(brief).questions)
    brief = brief.adding(answers=[question.answer("2 is right.")])
    model.claims = {"permission": claim("met", ("answer-1", "2 is right."))}
    assert check(brief).questions == (question,)
    brief = brief.adding(answers=[question.answer("Evidence 2 is right.")])
    model.claims = {"permission": claim("met", ("answer-2", "Evidence 2 is right."))}
    assert check(brief).verdict == "ready"


@pytest.mark.parametrize("refused", [REFUSED.text, None], ids=["both sides read", "one unread"])
def test_the_model_can_say_that_an_answer_decides_nothing(patient, model, refused) -> None:
    """The question then stays open until there is another answer, whatever the model says
    next."""
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = patient(disputed(refused=refused)).questions[0]
    answer = question.answer("E1 is right.")
    model.claims = {"permission": claim("conflict", dispute=question.dispute.ref)}
    assert patient(disputed(answer, refused=refused)).questions == (question,)

    more = Answer(fact_id="logs", question="Do you have a log?", text="Yes, one.")
    model.claims = {"permission": cites(quote(answer), APPROVED), "logs": cites(quote(more, 3))}
    model.confirms = "stands"
    assert patient(disputed(answer, more, refused=refused)).questions == (question,)
    final = question.answer("The first one is right.")
    model.claims["permission"] = cites(quote(final, 4), APPROVED)
    assert patient(disputed(answer, more, final, refused=refused)).verdict == "ready"


def test_the_model_may_not_leave_out_a_known_conflict(check, model) -> None:
    model.claims = {"permission": cites(FIRST)}
    result = check(disputed())
    assert (result.verdict, why(result)) == ("stopped", "malformed_response")
    assert "evidence:E1 and evidence:E2 disagree" in result.stop.detail


def decided(check, model) -> Answer:
    """The operator's decision on the dispute over the app logs."""
    model.claims = {"permission": cites(FIRST, APPROVED)}
    return check(disputed()).questions[0].answer("E2 is right.")


def test_a_settled_conflict_is_shown_to_the_model_and_needs_no_mention(check, model) -> None:
    settled = decided(check, model)
    model.claims = {"permission": cites(quote(settled))}
    assert check(disputed(settled)).verdict == "ready"
    first, last = (
        section(t.extra_context["prompt_override"], "KNOWN DISPUTES") for t in model.tasks
    )
    assert [(c["decided_in"], c["criteria"], c["holds"]) for c in first] == [([], [], [])]
    known = last
    assert [(c["decided_in"], c["criteria"]) for c in known] == [(["answer-2"], ["permission"])]
    assert known[0]["ref"] == first[0]["ref"] == settled.dispute.ref
    assert [Citation(**c) for c in known[0]["statements"]] == [APPROVED, REFUSED]
    assert [Citation(**c) for c in known[0]["holds"]] == [REFUSED]


def test_a_rejected_statement_is_no_fact_elsewhere(check, model) -> None:
    """Settled for one criterion. Another one that relies on it has to show the answer."""
    settled = decided(check, model)
    model.claims = {"permission": cites(quote(settled)), "logs": cites(APPROVED)}
    result = check(disputed(settled))
    assert still_open(result) == {"logs": "unsupported"}


@pytest.mark.parametrize("cited", [APPROVED, REFUSED], ids=["read side", "unread side"])
@pytest.mark.parametrize("status", ["met", "conflict", "missing"])
def test_a_side_that_cannot_be_read_still_disputes(check, model, status: str, cited) -> None:
    model.claims = {"permission": cites(cited) | {"status": status}}
    result = check(disputed(refused=None))
    assert still_open(result) == {"permission": "conflict"}
    unread = Citation(source="evidence:E2", text="could not be read: docs/audit.md:9")
    assert set(result.questions[0].dispute.sides) == {APPROVED, unread}


def test_what_only_one_document_goes_on_to_say_is_shown_as_well(check, model) -> None:
    """The model quotes the wrong sentence. The operator sees the other one too, and that the
    answer does not decide it."""
    refused = REFUSED.text + "\n\nAsk first.\n\nThis holds until May."
    sides = [("evidence:E1", APPROVED.text), ("evidence:E2", "This holds until May.")]
    model.claims = {"permission": claim("conflict", *sides, question="Which month is it?")}
    result = check(disputed(refused=refused))
    question = result.questions[0]
    assert {c.text for c in question.dispute.sides} == {APPROVED.text, "This holds until May."}
    assert question.text.endswith(f" Not decided here: “{REFUSED.text} Ask first.” (evidence:E2)")
    assert "Which month is it?" in question.text and "\n" not in question.text
    model.claims = {"permission": claim("met", ("answer-2", "E1 is right."))}
    answer = question.answer("E1 is right.")
    assert check(disputed(answer, refused=refused)).verdict == "ready"


# ── Each disagreement is its own, whatever it shares with another ──────────

YES = "App logs may be read, they hold no personal data."
NO = "App logs may not be read, they hold personal data."
MAY_READ, PERSONAL = "May app logs be read?", "Do app logs hold personal data?"
BOTH_TEXTS = (("evidence:E1", YES), ("evidence:E2", NO))


def one_sentence_each(*answers: Answer, marked: bool = True, omit=("permission",)) -> Brief:
    brief = same_documents(YES, NO, *answers, marked=marked)
    return brief.model_copy(update={"text": brief_text("issue", *omit)})


def cites_all(brief: Brief, *more: tuple[str, ...]) -> dict:
    """The model claims that it is stated, and cites both documents and every answer."""
    answers = [(f"answer-{n}", a.text) for n, a in enumerate(brief.answers, start=1)]
    return claim("met", *BOTH_TEXTS, *answers, *more)


@pytest.mark.parametrize("marked", [True, False], ids=["marked", "not marked"])
@pytest.mark.parametrize("asked", [(MAY_READ, PERSONAL), ("Which holds?",) * 2, (None, None)])
@pytest.mark.parametrize("first", ["permission", "risk"])
def test_the_same_sentences_can_disagree_about_two_criteria(
    check, model, first: str, asked, marked: bool
) -> None:
    facts, last = ("permission", "risk"), {"permission": "risk", "risk": "permission"}[first]
    brief = one_sentence_each(marked=marked, omit=facts)
    model.claims = {
        fact: claim("conflict", *BOTH_TEXTS, **({"question": q} if q else {}))
        for fact, q in zip(facts, asked, strict=True)
    }
    questions = {q.fact_id: q for q in check(brief).questions}
    assert set(questions) == set(facts)
    assert questions["permission"].text != questions["risk"].text
    for q in questions.values():
        assert YES in q.text and NO in q.text

    brief = brief.adding(answers=[questions[first].answer("2 is right.")])
    model.claims = dict.fromkeys(facts, cites_all(brief))
    result = check(brief)
    assert (result.verdict, still_open(result)) == ("needs_answers", {last: "conflict"})
    assert result.questions == (questions[last],)

    brief = brief.adding(answers=[questions[last].answer("1 is right.")])
    model.claims = dict.fromkeys(facts, cites_all(brief))
    result = check(brief)
    assert result.verdict == "ready"
    held = {f.fact_id: {c.text for c in f.citations} for f in result.facts}
    assert held[first] == {NO, "2 is right."}
    assert held[last] == {YES, "1 is right."}


def test_withdrawing_one_of_two_choices_in_the_same_sentences(patient, model) -> None:
    model.claims = {
        "permission": [claim("conflict", *BOTH_TEXTS, question=q) for q in (MAY_READ, PERSONAL)]
    }
    logs, data = patient(one_sentence_each()).questions
    brief = one_sentence_each(logs.answer("2"), data.answer("1"))
    model.claims = {"permission": cites_all(brief)}
    assert patient(brief).verdict == "ready"

    later = Answer(fact_id="urgency", question="When?", text="Today. Reconsider the data risk.")
    brief = brief.adding(answers=[later])
    model.confirms = {logs.dispute.ref: "stands", data.dispute.ref: "withdrawn"}
    assert patient(brief).questions == (data,)
    model.confirms = "stands"
    more = Evidence(id="E9", location="notes.md", text="Review tomorrow.")
    assert patient(brief.adding(evidence=[more])).questions == (data,)

    brief = brief.adding(answers=[data.answer("2")])
    model.claims = {"permission": cites_all(brief)}
    assert patient(brief).verdict == "ready"


def test_repeating_a_finding_with_one_sided_context_keeps_its_reference(check, model) -> None:
    brief = same_documents(YES, f"{NO} This applies until May.")
    findings = [
        claim("conflict", *BOTH_TEXTS, question=q, dispute="new") for q in (MAY_READ, PERSONAL)
    ]
    model.claims = {"permission": findings}
    result = check(brief)
    assert len(result.questions) == 2
    first, second = result.questions
    assert all("until May" in q.text for q in (first, second))
    assert not any("until May" in c.text for c in second.dispute.sides)
    brief = brief.adding(answers=[first.answer("2")])
    model.claims = {"permission": findings[1]}
    assert check(brief).questions == (second,)
    brief = brief.adding(answers=[second.answer("1")])
    model.claims = {"permission": cites_all(brief)}
    assert check(brief).verdict == "ready"


def test_the_dispute_that_is_left_stays_the_one_that_was_asked(fresh, model) -> None:
    """The model reports only that one, in the same words."""
    reports = [claim("conflict", *BOTH_TEXTS, question=q) for q in (MAY_READ, PERSONAL)]
    for answered, left in ((0, 1), (1, 0)):
        check = fresh()
        model.claims = {"permission": reports}
        questions = check(one_sentence_each()).questions
        brief = one_sentence_each(questions[answered].answer("2 is right."))
        model.claims = {"permission": reports[left]}
        assert check(brief).questions == (questions[left],)
        brief = brief.adding(answers=[questions[left].answer("1 is right.")])
        model.claims = {"permission": cites_all(brief)}
        result = check(brief)
        assert (result.verdict, why(result)) == ("ready", None)


@pytest.mark.parametrize(
    "change",
    [
        {"question": "Is there anything personal in the logs?"},
        {"citations": [{"source": s, "quote": q} for s, q in BOTH_TEXTS[::-1]]},
        {"citations": [{"source": "evidence:E2", "quote": NO}]},
        {"citations": None},
    ],
    ids=["another wording", "another order", "one side", "no quote"],
)
def test_a_dispute_is_known_by_its_reference(check, model, change: dict) -> None:
    reports = [claim("conflict", *BOTH_TEXTS, question=q) for q in (MAY_READ, PERSONAL)]
    model.claims = {"permission": reports}
    first, second = check(one_sentence_each()).questions
    model.claims = {"permission": reports[1] | {"dispute": second.dispute.ref} | change}
    assert check(one_sentence_each(first.answer("2"))).questions == (second,)


def test_the_model_has_to_say_if_a_reworded_dispute_is_another_one(patient, model) -> None:
    """The same sentences and another wording: that could be either, so nobody guesses."""
    report = claim("conflict", *BOTH_TEXTS, question=MAY_READ)
    model.claims = {"permission": report}
    first = only(patient(one_sentence_each()).questions)
    brief = one_sentence_each(first.answer("2"))
    model.claims = {"permission": report | {"question": PERSONAL}}
    result = patient(brief)
    assert (why(result), result.questions) == ("malformed_response", ())
    assert 'does not say if a dispute is known or "new"' in result.stop.detail

    model.claims = {"permission": report | {"question": PERSONAL, "dispute": "new"}}
    second = only(patient(brief).questions)
    assert PERSONAL in second.text and MAY_READ not in second.text
    brief = brief.adding(answers=[second.answer("1")])
    model.claims = {"permission": cites_all(brief)}
    assert patient(brief).verdict == "ready"


def test_known_sentences_can_be_in_a_dispute_of_another_criterion_later(check, model) -> None:
    """The subject is another one then, so there is nothing to be unsure about."""
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS, question=MAY_READ)}
    first = only(check(one_sentence_each()).questions)
    model.claims = {
        "permission": cites_all(brief := one_sentence_each(first.answer("2"))),
        "risk": claim("conflict", *BOTH_TEXTS, question=PERSONAL),
    }
    result = check(brief)
    assert still_open(result) == {"risk": "conflict"}
    assert PERSONAL in only(result.questions).text


@pytest.mark.parametrize(
    ("made_up", "problem"),
    [
        ({"dispute": "dispute-00000000"}, "an unknown dispute: dispute-00000000"),
        ({"citations": [{"source": "brief", "quote": STATED["risk"]}]}, "it quotes is not in"),
    ],
    ids=["no such dispute", "it is about something else"],
)
def test_a_reference_has_to_fit(check, model, made_up: dict, problem: str) -> None:
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS)}
    question = only(check(one_sentence_each()).questions)
    model.claims = {"permission": claim("conflict", dispute=question.dispute.ref) | made_up}
    result = check(one_sentence_each(question.answer("Not sure.")))
    assert why(result) == "malformed_response"
    assert problem in result.stop.detail


@pytest.mark.parametrize("other", [("brief", STATED["risk"]), ("evidence:E2", "invented")])
def test_a_correct_quote_cannot_validate_an_unrelated_one(check, model, other) -> None:
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS, question=MAY_READ)}
    question = only(check(one_sentence_each()).questions)
    model.claims["permission"] = claim(
        "conflict", BOTH_TEXTS[0], other, dispute=question.dispute.ref
    )
    assert why(check(one_sentence_each(question.answer("Not sure.")))) == "malformed_response"


def test_a_reference_to_a_statement_that_is_gone_does_not_count(check, model) -> None:
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS)}
    old = only(check(one_sentence_each()).questions)
    changed = same_documents(YES, "Ask first.", old.answer("1 is right."))
    model.claims = {"permission": claim("conflict", dispute=old.dispute.ref)}
    assert why(check(changed)) == "malformed_response"
    model.claims = {"permission": claim("met", ("evidence:E1", YES), ("answer-1", "1 is right."))}
    question = only(check(changed).questions)
    assert {c.text for c in question.dispute.sides} == {YES, "Ask first."}


def test_a_specific_decision_goes_before_one_about_everything(check, model) -> None:
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    everything = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    model.claims = {"permission": claim("met", *everything)}
    whole = check(same_documents(*texts)).questions[0].answer("2 is right.")
    model.claims = {"permission": conflicts[1]}
    dumps = check(same_documents(*texts, whole)).questions[0].answer("1 is right.")
    decisions = [("answer-1", whole.text), ("answer-2", dumps.text)]
    model.claims = {"permission": claim("met", *everything, *decisions)}
    result = check(same_documents(*texts, whole, dumps))
    fact = fact_on("permission", result)
    assert [c.text for c in fact.citations] == [
        REFUSED.text,
        DUMPS.text,
        "2 is right.",
        "1 is right.",
    ]


@pytest.mark.parametrize("named", [(0, 1, 2), (), (0,), (2,)], ids=["all", "none", "first", "last"])
def test_a_statement_picked_over_one_and_rejected_for_another_is_no_fact(
    fresh, model, named: tuple[int, ...]
) -> None:
    """Three versions of a decision record, each against the two others. The model says for
    some of the pairs what they disagree about."""
    texts = [f"Exports go to {store}." for store in ("S3", "GCS", "Azure")]
    ids = ("E1", "E2", "E3")
    versions = [
        Evidence(
            id=i,
            location=f"docs/adr-{i}.md",
            text=text,
            conflicts_with=tuple(other for other in ids if other != i),
        )
        for i, text in zip(ids, texts, strict=True)
    ]
    brief = complete("feature", "dependencies").adding(evidence=versions)
    cited = [(f"evidence:{i}", text) for i, text in zip(ids, texts, strict=True)]
    pairs = [(0, 1), (0, 2), (1, 2)]
    where = {"question": "Where do exports go?"}
    found = [claim("conflict", *(cited[i] for i in pairs[n]), **where) for n in named]
    model.claims = {"dependencies": found or claim("met", *cited)}
    check = fresh()
    asked = check(brief)
    assert len(asked.questions) == 3
    brief = replies(brief, asked, "2 is right.")
    says = [(f"answer-{n}", "2 is right.") for n in (1, 2, 3)]
    model.claims = {"dependencies": claim("met", *cited, *says)}
    result = check(brief)
    if named != (2,):  # there, a decision about the subject rejects GCS already
        question = only(result.questions)
        assert sides(question) == [texts[1]]
        model.claims = {"dependencies": claim("met", cited[1], *says)}
        assert only(fresh()(brief).questions).key == question.key
        model.means = "replaced"
        says.append(("answer-4", "It is Azure, exports go nowhere else."))
        model.confirms = "stands"
        brief = brief.adding(answers=[question.answer(says[-1][1])])
        model.claims = {"dependencies": claim("met", *cited, *says)}
        result = check(brief)
    assert result.verdict == "ready"
    fact = fact_on("dependencies", result)
    assert {c.text for c in fact.citations} == {texts[2], *(text for _, text in says)}
    model.claims = {"dependencies": claim("met", cited[1], *says[:3])}
    assert "dependencies" in still_open(fresh()(brief))


def test_a_fact_that_uses_a_disputed_statement_needs_the_decision(check, model) -> None:
    """The model found the dispute under another criterion."""
    model.claims = {
        "permission": claim("conflict", *BOTH_TEXTS, question=MAY_READ),
        "logs": claim("met", ("evidence:E1", YES)),
    }
    result = check(one_sentence_each())
    assert still_open(result) == {"logs": "conflict", "permission": "conflict"}
    assert len({q.key for q in result.questions}) == 1
    brief = one_sentence_each(result.questions[1].answer("2 is right."))
    decided = claim("met", ("answer-1", "2 is right."))
    model.claims = {"permission": decided, "logs": claim("met", ("evidence:E1", YES))}
    assert still_open(check(brief)) == {"logs": "unsupported"}
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    model.claims["logs"] = claim("met", ("evidence:E1", YES), ("answer-1", "2 is right."))
    assert still_open(check(brief.adding(evidence=[more]))) == {"logs": "unsupported"}


@pytest.mark.parametrize("pick", ["2 is right.", "Neither is right."])
def test_the_decision_on_another_dispute_states_nothing(check, model, pick: str) -> None:
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS, question=MAY_READ)}
    question = only(check(one_sentence_each()).questions)
    decided = claim("met", ("answer-1", pick))
    model.claims = {"permission": decided, "logs": decided}
    result = check(one_sentence_each(question.answer(pick)))
    assert still_open(result).get("logs") == "unsupported"


def test_two_criteria_can_need_the_same_decision(check, model) -> None:
    """The model gives the reference of a dispute it found under another criterion."""
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS, question=MAY_READ)}
    first = only(check(one_sentence_each()).questions)
    model.claims["risk"] = claim("conflict", dispute=first.dispute.ref)
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    brief = one_sentence_each().adding(evidence=[more])
    result = check(brief)
    assert still_open(result) == {"risk": "conflict", "permission": "conflict"}
    assert {q.key for q in result.questions} == {first.key}
    brief = brief.adding(answers=[first.answer("2 is right.")])
    model.claims = dict.fromkeys(("permission", "risk"), cites_all(brief))
    result = check(brief)
    assert result.verdict == "ready"
    assert NO in {c.text for c in fact_on("risk", result).citations}


def test_an_open_dispute_stays_when_the_model_speaks_of_another_one_only(patient, model) -> None:
    model.claims = {"permission": cites(APPROVED, DUMPS)}
    questions = patient(two_disputes()).questions
    assert shown(patient(two_disputes(questions[0].answer("Hard to say.")))) == [
        {APPROVED, REFUSED},
        {DUMPS, NO_DUMPS},
    ]
    named = cites(APPROVED, REFUSED) | {"status": "conflict", "question": MAY_READ}
    model.claims = {"permission": named}
    result = patient(two_disputes(questions[0].answer("I cannot say.")))
    assert shown(result) == [{DUMPS, NO_DUMPS}, {APPROVED, REFUSED}]
    assert questions[1] in result.questions


def test_what_only_one_document_still_says_is_no_dispute(check, model) -> None:
    """The other one no longer speaks of it."""
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    model.claims = {"permission": conflicts}
    questions = check(same_documents(*texts)).questions
    answers = [q.answer("2 is right.") for q in questions]
    says = [("answer-1", "2 is right."), ("answer-2", "2 is right.")]
    model.claims = {"permission": claim("met", ("evidence:E2", REFUSED.text), *says)}
    result = check(same_documents(texts[0], REFUSED.text, *answers))
    assert result.verdict == "ready"
    cited = fact_on("permission", result).citations
    assert [c.text for c in cited] == [REFUSED.text, "2 is right."]


def test_the_same_decision_again_after_a_doubt_goes_on(check, model) -> None:
    """The operator says so once more, in the same words. That is not nothing."""
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS)}
    question = only(check(one_sentence_each()).questions)
    answer = question.answer("2 is right.")
    model.claims = {"permission": claim("conflict", dispute=question.dispute.ref)}
    assert check(one_sentence_each(answer)).questions == (question,)
    model.claims = {"permission": claim("met", ("answer-1", answer.text), BOTH_TEXTS[1])}
    assert check(one_sentence_each(answer, answer)).verdict == "ready"


# ── What else the documents say ────────────────────────────────────────────

LOGS_YES, LOGS_NO = "App logs may be read.", "App logs may not be read."
DUMPS_YES, DUMPS_NO = "Crash dumps may be read.", "Crash dumps may not be read."
MESSAGES = "User messages may never be read."


@pytest.mark.parametrize("report", ["subjects", "references", "omitted"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("logs", [1, 2])
@pytest.mark.parametrize("dumps", [1, 2])
def test_permissions_from_a_shared_document(check, model, report, reverse, logs, dumps) -> None:
    """The same document can be right about logs and wrong about dumps, or vice versa."""
    brief = same_documents(f"{LOGS_YES} {DUMPS_YES}", LOGS_NO).adding(
        evidence=[Evidence(id="E3", location="dumps.md", text=DUMPS_NO, conflicts_with=("E1",))]
    )
    pairs = [
        [("evidence:E1", LOGS_YES), ("evidence:E2", LOGS_NO)],
        [("evidence:E1", DUMPS_YES), ("evidence:E3", DUMPS_NO)],
    ]
    chosen = [pairs[0][logs - 1], pairs[1][dumps - 1]]

    def first(prompt: str) -> str:
        model.claims["permission"] = {
            "subjects": [claim("conflict", *pair, dispute="new") for pair in pairs],
            "references": [
                claim("conflict", dispute=d["ref"]) for d in section(prompt, "KNOWN DISPUTES")
            ],
            "omitted": claim("met", *chosen),
        }[report]
        return model.judge(prompt)

    model.reply = first
    questions = check(brief).questions
    assert len(questions) == 2
    answers = [questions[0].answer(f"{logs} is right."), questions[1].answer(f"{dumps} is right.")]
    if reverse:
        answers.reverse()
    model.reply = model.judge
    decisions = [(f"answer-{n}", a.text) for n, a in enumerate(answers, 1)]
    model.claims = {"permission": claim("met", *chosen, *decisions)}
    brief = brief.adding(answers=answers)
    result = check(brief)
    if report != "subjects" and logs != dumps:
        # Both questions showed the entire first document. Ask which of its permissions
        # holds rather than infer it from the model's quotes.
        assert result.verdict == "needs_answers"
        questions = result.questions
        assert [sides(q) for q in questions] == [[LOGS_YES], [DUMPS_YES]]
        clarifications = [q.answer(text) for q, (_, text) in zip(questions, chosen, strict=True)]
        model.means = "replaced"
        model.confirms = "stands"
        model.claims = {
            "permission": claim(
                "met", *chosen, *decisions, ("answer-3", chosen[0][1]), ("answer-4", chosen[1][1])
            )
        }
        result = check(brief.adding(answers=clarifications))
        assert rules(result) == sorted(text for _, text in chosen)
        chosen += [
            (f"answer-{i}", text)
            for i, (_, text) in enumerate(chosen, 3)
            if text in (LOGS_NO, DUMPS_NO)
        ]
    assert result.verdict == "ready"
    fact = fact_on("permission", result)
    assert {(c.source, p) for c in fact.citations for p in c.text.split("\n\n")} == set(
        chosen + decisions
    )


DATE = "This policy took effect in May."
TRACES_YES, TRACES_NO = "Traces may be read.", "Traces may not be read."
CHAT_YES, CHAT_NO = "User messages may be read.", "User messages may not be read."
OWN_WORDS = {
    LOGS_YES: "Reading app logs is allowed.",
    LOGS_NO: "Do not read app logs.",
    DUMPS_YES: "Reading crash dumps is allowed.",
    DUMPS_NO: "Do not read crash dumps.",
    TRACES_YES: "Reading traces is allowed.",
    CHAT_YES: "Reading user messages is allowed.",
    DATE: "It started in May.",
}


def documents(*texts: str, pairs: tuple[tuple[int, int], ...], reverse: bool = False) -> Brief:
    """E1, E2, ..., of which ``pairs`` are marked as contradicting each other."""
    evidence = [
        Evidence(
            id=f"E{n}",
            location=f"{n}.md",
            text=text,
            conflicts_with=tuple(f"E{i}" for i, j in pairs if j == n),
        )
        for n, text in enumerate(texts, 1)
    ]
    return complete("issue", "permission").adding(evidence=evidence[:: -1 if reverse else 1])


def obedient(
    model, *also: tuple[str, str], whole: bool = False, without: str = "", references: bool = True
) -> None:
    """Quote held statements and every answer. Assume full replacements unless overridden."""

    def judge(prompt: str) -> str:
        known = section(prompt, "KNOWN DISPUTES")
        says = [
            (s["source"], s["text"])
            for s in section(prompt, "SOURCES")
            if s.get("answers") == "permission"
        ]
        quotes = []
        for side in (side for d in known for side in d["holds"]):
            lines = [line for line in side["text"].split("\n\n") if line != without]
            quotes += [(side["source"], s) for s in ([" ".join(lines)] if whole else lines) if s]
        model.claims["permission"] = (
            claim("met", *dict.fromkeys(quotes), *says, *also)
            if says
            else [claim("conflict", dispute=d["ref"]) for d in known]
        )
        if not says and not references:
            model.claims["permission"] = claim(
                "met", *((s["source"], s["text"]) for d in known for s in d["statements"])
            )
        return model.judge(prompt)

    model.reply = judge
    model.confirms = "stands"
    model.means = "replaced"


def rules(result: Assessment) -> list[str]:
    """What the permission fact states, without the mere choices."""
    cited = fact_on("permission", result).citations
    texts = dict.fromkeys(p for c in cited for p in c.text.split("\n\n"))
    return sorted(p for p in texts if not p.endswith(" right."))


def sides(question: Question) -> list[str]:
    return [c.text for c in question.dispute.sides] if question.dispute else []


def is_follow_up(question: Question) -> bool:
    """Whether this is a question about a single sentence."""
    return len(sides(question)) == 1


def exchange_with(check, brief: Brief, reply, reverse: bool = False) -> tuple[Assessment, int]:
    """Answer with ``reply(question)`` until there is nothing more to ask. And the calls."""
    result, calls = check(brief), 1
    while result.questions:
        answers = [q.answer(reply(q)) for q in result.questions]
        brief = brief.adding(answers=answers[:: -1 if reverse else 1])
        result, calls = check(brief), calls + 1
    return result, calls


BROAD = {
    "lost": (
        (f"{DUMPS_NO} {LOGS_YES}", LOGS_NO, f"{DUMPS_YES} {LOGS_YES}"),
        {(1, 2): 2, (1, 3): 1, (2, 3): 1},
        {LOGS_NO, DUMPS_NO},
    ),
    "partial": (
        (
            f"{LOGS_NO} {DUMPS_NO}",
            f"{LOGS_YES} {DUMPS_YES} {TRACES_NO}",
            f"{DUMPS_YES} {TRACES_YES}",
        ),
        {(1, 2): 2, (2, 3): 2},
        {LOGS_YES, DUMPS_YES, TRACES_YES},
    ),
    "rejected": (
        (f"{LOGS_YES} {DUMPS_YES} {DATE}", LOGS_NO, DUMPS_NO),
        {(1, 2): 1, (1, 3): 2},
        {LOGS_YES, DUMPS_NO, DATE},
    ),
}


@pytest.mark.parametrize("references", [True, False])
@pytest.mark.parametrize("case", BROAD)
@pytest.mark.parametrize("says", ["the number", "the sentence", "own words"])
@pytest.mark.parametrize("reverse_sources", [True, False])
@pytest.mark.parametrize("reverse_answers", [True, False])
@pytest.mark.parametrize("whole", [True, False])
def test_choices_that_disagree_on_a_sentence_lead_to_one_question_about_it(
    check, model, case, says, reverse_sources, reverse_answers, whole, references
) -> None:
    """The model quotes what 'holds' lists. That cannot resolve what the answers disagree
    about, and the operator can, within the default budget."""
    texts, picks, truth = BROAD[case]
    obedient(model, whole=whole, without=DATE, references=references)
    asked = []

    def reply(question: Question) -> str:
        if not is_follow_up(question):
            i, j = (int(c.source[-1]) for c in question.dispute.sides)
            return f"{picks[i, j]} is right."
        asked.append(sides(question))
        true = [s for s in asked[-1] if s in truth]
        if says == "the number" and len(true) == 1:
            return f"{asked[-1].index(true[0]) + 1} is right."
        words = [s for s in truth if any(s[:8] == shown[:8] for shown in asked[-1])]
        return " ".join(OWN_WORDS[s] if says == "own words" else s for s in words)

    brief = documents(*texts, pairs=tuple(picks), reverse=reverse_sources)
    result, calls = exchange_with(check, brief, reply, reverse_answers)
    assert (result.verdict, why(result), calls) == ("ready", None, 3)
    assert asked and all(len(group) == 1 for group in asked)
    asked = [only(group) for group in asked]
    assert len(set(asked)) == len(asked)
    if case == "partial":
        assert DUMPS_YES not in asked  # the choices agree on this sentence
    accepted = {s for (i, j), n in picks.items() for s in texts[(i, j)[n - 1] - 1].split(". ")}
    assert all(s.rstrip(".") in {a.rstrip(".") for a in accepted} for s in asked)
    stated = rules(result)
    for sentence in truth:
        assert sentence in stated or OWN_WORDS[sentence] in stated, sentence
    denied = {s for text in texts for s in text.replace(". ", ".|").split("|")} - truth
    assert not denied & set(stated)


@pytest.mark.parametrize("suffix", ["", " is right."])
def test_a_full_text_choice_cannot_restore_a_rejected_sentence(check, model, suffix) -> None:
    texts, picks, _ = BROAD["rejected"]
    brief = documents(*texts, pairs=tuple(picks))
    obedient(model, without=DATE)
    first, second = check(brief).questions
    brief = brief.adding(answers=[first.answer(texts[0] + suffix), second.answer(texts[2])])
    clarifications = [
        q.answer(DUMPS_NO if DUMPS_YES in sides(q) else only(sides(q)))
        for q in check(brief).questions
    ]
    result = check(brief.adding(answers=clarifications))
    assert result.verdict == "ready"
    assert set(rules(result)) == {LOGS_YES, DUMPS_NO, DATE}
    assert all(DUMPS_YES not in c.text for c in fact_on("permission", result).citations)


@pytest.mark.parametrize("says", ["E3 is right.", LOGS_NO, OWN_WORDS[LOGS_NO]])
@pytest.mark.parametrize("words", ["own", "documents'"])
@pytest.mark.parametrize("reverse_sources", [True, False])
@pytest.mark.parametrize("reverse_answers", [True, False])
@pytest.mark.parametrize("whole", [True, False])
def test_a_rule_confirmed_after_neither_is_not_rejected_again(
    check, model, says, words, reverse_sources, reverse_answers, whole
) -> None:
    """Each of the first two documents is right about one thing, the third one about all."""
    brief = documents(
        f"{LOGS_NO} {CHAT_NO}",
        f"{LOGS_YES} {CHAT_YES}",
        f"{LOGS_NO} {DUMPS_YES}",
        pairs=((1, 2), (2, 3)),
        reverse=reverse_sources,
    )
    obedient(model, whole=whole)
    holds = [LOGS_NO, CHAT_YES]
    instead = " ".join(holds if words == "documents'" else [OWN_WORDS[s] for s in holds])

    def reply(question: Question) -> str:
        if is_follow_up(question):
            assert sides(question) == [LOGS_NO]
            return says
        if question.instead:
            return instead
        between = [c.source for c in question.dispute.sides]
        if "evidence:E3" not in between:
            return "Neither is right."
        return f"{between.index('evidence:E3') + 1} is right."

    result, calls = exchange_with(check, brief, reply, reverse_answers)
    assert (result.verdict, why(result)) == ("ready", None)
    assert calls == (4 if words == "documents'" and reverse_answers and says[0] == "D" else 3)
    stated = set(rules(result))
    assert {DUMPS_YES} < stated <= {DUMPS_YES, *holds, *(OWN_WORDS[s] for s in holds)}
    for sentence in holds:
        assert {sentence, OWN_WORDS[sentence]} & stated


CONFIRMED = [
    MESSAGES,
    "User messages may never be read",
    "1 is right.",
    "Never read user messages.",
]


@pytest.mark.parametrize("copy", [False, True])
@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("says", CONFIRMED)
def test_a_cited_restriction_in_a_rejected_document_can_be_confirmed(
    check, model, copy, again, says
) -> None:
    """In the document's own words as well, and whether the model quotes it again or not."""
    brief = same_documents(f"{LOGS_YES} {MESSAGES}", LOGS_NO)
    if copy:
        brief = brief.adding(evidence=[Evidence(id="E3", location="messages.md", text=MESSAGES)])
    model.claims = {"permission": claim("met", ("evidence:E2", LOGS_NO))}
    choice = only(check(brief).questions).answer("2 is right.")
    brief = brief.adding(answers=[choice])
    chosen = [("evidence:E2", LOGS_NO), ("answer-1", choice.text)]
    restriction = ("evidence:E3" if copy else "evidence:E1", MESSAGES)
    model.claims = {"permission": claim("met", *chosen, restriction)}
    result = check(brief)
    question = only(result.questions)
    model.confirms = "stands"
    model.means = "replaced"
    cited = [*chosen, ("answer-2", says), *([restriction] if again else [])]
    model.claims = {"permission": claim("met", *cited)}
    result = check(brief.adding(answers=[question.answer(says)]))
    assert result.verdict == "ready"
    assert sides(question) == [MESSAGES]
    assert question.text == (
        f"Your answers leave this unclear: 1. “{MESSAGES}” (evidence:E1) What holds? "
        "Answer just “1 is right.”, or say it in full."
    )

    own = says == CONFIRMED[-1]
    assert {s.rstrip(".") for s in rules(result)} == {
        s.rstrip(".") for s in (LOGS_NO, says if own else MESSAGES)
    }


@pytest.mark.parametrize(
    "says", ["Yes, that holds.", "Hard to say.", "Both are right.", "2 is right.", "None"]
)
def test_a_follow_up_stays_open_until_the_answer_says_what_holds(patient, model, says) -> None:
    """The model goes on to rely on the sentence, so it must not get lost."""
    brief = same_documents(f"{LOGS_YES} {MESSAGES}", LOGS_NO)
    obedient(model, ("evidence:E1", MESSAGES))
    brief = brief.adding(answers=[only(patient(brief).questions).answer("2 is right.")])
    question = only(patient(brief).questions)
    model.means = "open"
    again = patient(brief.adding(answers=[question.answer(says)]))
    assert still_open(again) == {"permission": "conflict"}
    again = only(again.questions)
    assert (again.key, sides(again)) == (question.key, [MESSAGES])
    assert (again.text == question.text) == (says != "None")
    result = patient(brief.adding(answers=[question.answer(says), again.answer("1 is right.")]))
    assert rules(result) == [LOGS_NO, MESSAGES]


@pytest.mark.parametrize(
    "says", ["1 is right, but app logs may not be read.", LOGS_NO, "No app logs."]
)
@pytest.mark.parametrize("reverse", [False, True])
def test_reply_about_logs_leaves_the_dump_question_open(check, model, says, reverse) -> None:
    texts, picks, _ = BROAD["lost"]
    brief = documents(*texts, pairs=tuple(picks), reverse=reverse)
    obedient(model)
    brief = pick(check, brief, E1_E2=2, E1_E3=1, E2_E3=1)
    questions = check(brief).questions
    logs = only([q for q in questions if LOGS_YES in sides(q)])
    brief = brief.adding(answers=[logs.answer(says)])
    result = check(brief)
    assert result.verdict == "needs_answers"
    dumps = only(result.questions)
    assert dumps in questions and dumps.key != logs.key
    assert sides(dumps) == [DUMPS_NO] and sides(logs) == [LOGS_YES]
    result = check(brief.adding(answers=[dumps.answer(DUMPS_NO)]))
    assert result.verdict == "ready"
    assert {DUMPS_NO, LOGS_NO} <= set(rules(result))
    assert not {DUMPS_YES, LOGS_YES} & set(rules(result))


@pytest.mark.parametrize("reverse", [True, False])
def test_each_free_reply_needs_its_own_judgment(check, model, reverse) -> None:
    texts, picks, _ = BROAD["lost"]
    brief = documents(*texts, pairs=tuple(picks))
    obedient(model)
    brief = pick(check, brief, E1_E2=2, E1_E3=1, E2_E3=1)
    questions = check(brief).questions
    # The same words replace the log rule and say nothing about the dump ban.
    model.means = lambda statement, _: "replaced" if statement == LOGS_YES else "open"
    answers = [q.answer("No app logs.") for q in questions]
    brief = brief.adding(answers=answers[::-1] if reverse else answers)
    remaining = only(check(brief).questions)
    assert sides(remaining) == [DUMPS_NO]
    result = check(brief.adding(answers=[remaining.answer("1 is right.")]))
    assert result.verdict == "ready"
    assert {LOGS_NO, DUMPS_NO} <= set(rules(result))
    assert not {LOGS_YES, DUMPS_YES} & set(rules(result))


@pytest.mark.parametrize(
    "says",
    [
        "Can we decide on app logs later?",
        "I'm not sure whether app logs may be read.",
        "Ask legal about app logs.",
    ],
)
@pytest.mark.parametrize("meaning", [None, "open"])
def test_citing_indecision_does_not_resolve_a_clash(check, model, says, meaning) -> None:
    brief = documents(
        LOGS_YES, f"{LOGS_NO} {DUMPS_YES}", f"{LOGS_YES} {DUMPS_NO}", pairs=((1, 2), (2, 3))
    )
    obedient(model)
    model.means = meaning
    brief = pick(check, brief, E1_E2=1, E2_E3=1)
    questions = check(brief).questions
    brief = brief.adding(answers=[q.answer(says) for q in questions])
    result = check(brief)
    assert result.verdict == "needs_answers" and result.questions == questions
    assert model.claims["permission"]["status"] == "met"
    model.means = "replaced"
    answers = [q.answer(DUMPS_YES if DUMPS_YES in sides(q) else LOGS_YES) for q in questions]
    result = check(brief.adding(answers=answers))
    assert result.verdict == "ready"
    assert rules(result) == [LOGS_YES, DUMPS_YES]


@pytest.mark.parametrize("again", [True, False])
def test_confirmation_keeps_the_restriction(check, model, again) -> None:
    brief = same_documents(f"{LOGS_YES} {MESSAGES}", LOGS_NO)
    obedient(model, ("evidence:E1", MESSAGES))
    brief = pick(check, brief, E1_E2=2)
    question = only(check(brief).questions)
    if not again:
        obedient(model)
    model.means = "confirmed"
    answer = question.answer("Keep the user messages rule.")
    result = check(brief.adding(answers=[answer]))
    assert result.verdict == "ready"
    assert ("evidence:E1", MESSAGES) in {
        (c.source, c.text) for c in fact_on("permission", result).citations
    }
    assert LOGS_NO in rules(result) and LOGS_YES not in rules(result)


def test_answering_a_sibling_first_keeps_the_unanswered_follow_up(check, model) -> None:
    brief = same_documents(f"{LOGS_YES} {MESSAGES}", LOGS_NO)
    obedient(model, ("evidence:E1", MESSAGES))
    brief = brief.adding(answers=[only(check(brief).questions).answer("2 is right.")])
    model.claims["urgency"] = claim("missing", question="By when?")
    questions = {q.fact_id: q for q in check(brief).questions}
    restriction = questions["permission"]
    brief = brief.adding(answers=[questions["urgency"].answer("By Friday.")])
    obedient(model)
    model.claims["urgency"] = claim("met", ("answer-2", "By Friday."))
    assert check(brief).questions == (restriction,)
    result = check(brief.adding(answers=[restriction.answer(MESSAGES)]))
    assert result.verdict == "ready"
    assert rules(result) == [LOGS_NO, MESSAGES]


def test_an_open_follow_up_does_not_depend_on_the_model_any_more(patient, model) -> None:
    """It was asked because the model relied on the sentence. Now the model is silent on it."""
    brief = same_documents(f"{LOGS_YES} {MESSAGES}", LOGS_NO)
    obedient(model, ("evidence:E1", MESSAGES))
    brief = brief.adding(answers=[only(patient(brief).questions).answer("2 is right.")])
    question = only(patient(brief).questions)
    obedient(model)
    result = patient(brief.adding(answers=[question.answer("Which one is right? No idea.")]))
    assert result.questions == (question,)


@pytest.mark.parametrize("first", [None, f"{LOGS_NO} {DUMPS_NO}"])
def test_the_documents_own_words_can_say_what_holds_instead(check, model, first) -> None:
    """Also if the operator picked a side by its full text before."""
    brief = documents(f"{LOGS_YES} {DUMPS_YES}", f"{LOGS_NO} {DUMPS_NO}", pairs=((1, 2),))
    obedient(model, ("evidence:E1", LOGS_YES), ("evidence:E2", DUMPS_NO))
    choice = only(check(brief).questions)
    earlier = [choice.answer(first)] if first else []
    brief = brief.adding(answers=[*earlier, choice.answer("Neither is right.")])
    instead = only(check(brief).questions)
    assert instead.text.endswith("What holds instead? Say it in full.")
    result = check(brief.adding(answers=[instead.answer(f"{LOGS_YES} {DUMPS_NO}")]))
    assert result.verdict == "ready"
    assert rules(result) == [LOGS_YES, DUMPS_NO]


def test_what_holds_instead_can_be_in_a_third_document(check, model) -> None:
    """One that is in a dispute of its own and won it."""
    texts = [f"Exports go to {store}." for store in ("S3", "GCS", "Azure")]
    brief = documents(*texts, pairs=((1, 2), (1, 3), (2, 3)))
    obedient(model)

    def reply(question: Question) -> str:
        if question.instead:
            return texts[2]
        return "2 is right." if texts[2] in sides(question) else "Neither is right."

    result, calls = exchange_with(check, brief, reply)
    assert (result.verdict, calls) == ("ready", 3)
    assert rules(result) == [texts[2]]


def test_all_unclear_sentences_come_in_one_round(check, model) -> None:
    """Beside the one that is open anyway, and only the sentences themselves."""
    brief = documents(
        f"{LOGS_YES} {DUMPS_YES} {TRACES_YES}",
        f"{LOGS_NO} {DUMPS_NO} {TRACES_YES}",
        f"{LOGS_YES} {DUMPS_NO}",
        LOGS_NO,
        pairs=((1, 2), (3, 4)),
    )
    obedient(model)
    answers = [q.answer(t) for q, t in zip(check(brief).questions, ("Neither", "1"), strict=True)]
    questions = check(brief.adding(answers=answers)).questions
    assert all(q.instead for q in questions)
    assert [sides(q) for q in questions[1:]] == [[LOGS_YES], [DUMPS_NO]]
    assert len({q.key for q in questions}) == 3


def test_a_cited_rule_is_asked_about_although_another_part_won_elsewhere(check, model) -> None:
    """The second document is rejected, and the model relies on all of it but the sentence
    that the third one shares."""
    brief = documents(
        f"{CHAT_NO} {DUMPS_YES}",
        f"{DUMPS_YES} {LOGS_YES} {CHAT_YES}",
        f"{CHAT_YES} {DUMPS_NO}",
        pairs=((1, 2), (2, 3)),
    )
    obedient(model, ("evidence:E2", LOGS_YES))
    picks = ("1 is right.", "2 is right.")
    answers = [q.answer(t) for q, t in zip(check(brief).questions, picks, strict=True)]
    questions = check(brief.adding(answers=answers)).questions
    assert {only(sides(q)) for q in questions} == {DUMPS_YES, LOGS_YES, CHAT_YES}


TOPICS = ("App logs", "Crash dumps", "User messages", "Traces")


@pytest.mark.parametrize("count", [2, 3, 4])
@pytest.mark.parametrize("own_words", [True, False])
@pytest.mark.parametrize("relies_on", ["what holds", "what is true"])
def test_an_operator_who_knows_the_rules_gets_to_the_right_result(
    fresh, model, count, own_words, relies_on
) -> None:
    """Random documents that disagree as a whole, within the default budget. The model quotes
    what 'holds' lists or also each true sentence of a rejected document."""

    def line(topic: str, allowed: bool, own: bool = False) -> str:
        if own:
            return f"{'Allowed' if allowed else 'Forbidden'}: reading {topic.lower()}."
        return f"{topic} may {'' if allowed else 'not '}be read."

    def says(text: str) -> dict[str, bool]:
        return {t: a for t in TOPICS for a in (True, False) if line(t, a) in text}

    for seed in range(25):
        rng = random.Random(seed)  # noqa: S311
        texts = [
            {t: rng.random() < 0.5 for t in TOPICS if rng.random() < 0.7} for _ in range(count)
        ]
        pairs = [
            (i, j)
            for j, two in enumerate(texts, 1)
            for i, one in enumerate(texts[: j - 1], 1)
            if any(one.get(t, a) != a for t, a in two.items())
        ]
        disputed = {
            t for i, j in pairs for t, a in texts[j - 1].items() if texts[i - 1].get(t, a) != a
        }
        stated = {t: a for text in texts for t, a in text.items()}
        truth = {t: rng.random() < 0.5 if t in disputed else a for t, a in stated.items()}
        written = [" ".join(line(t, a) for t, a in text.items()) or DATE for text in texts]
        brief = documents(*written, pairs=tuple(pairs))
        true = [
            (f"evidence:E{n}", line(t, a))
            for n, text in enumerate(texts, 1)
            for t, a in text.items()
            if truth[t] == a
        ]
        obedient(model, *(true if relies_on == "what is true" else ()))

        def reply(question: Question, truth=truth, disputed=disputed) -> str:
            shown = [says(text) for text in sides(question)]
            if question.instead or not shown:
                about = [t for t in TOPICS if any(t in side for side in shown or [disputed])]
                return " ".join(line(t, truth[t], own_words) for t in about)
            one, two = shown
            differ = [t for t in one if two.get(t, one[t]) != one[t]]
            right = [all(side[t] == truth[t] for t in differ) for side in shown]
            return f"{right.index(True) + 1} is right." if any(right) else "Neither is right."

        if not pairs:
            continue
        result, calls = exchange_with(fresh(), brief, reply)
        assert (seed, result.verdict, why(result)) == (seed, "ready", None)
        text = " ".join(c.text for c in fact_on("permission", result).citations)
        for topic in disputed:
            right, wrong = (
                any(line(topic, a, own) in text for own in (True, False))
                for a in (truth[topic], not truth[topic])
            )
            assert (seed, topic, right, wrong) == (seed, topic, True, False)
        assert calls <= 4


# ── What goes before what ──────────────────────────────────────────────────


def after_a_follow_up(check, model, *also: tuple[str, str]) -> tuple[Brief, Question, Question]:
    """Answer all but the log clarification. Return it and the original choice."""
    texts, picks, _ = BROAD["rejected"]
    brief = documents(*texts, pairs=tuple(picks))
    obedient(model, *also, without=DATE)
    first = check(brief).questions
    answers = [q.answer(f"{n} is right.") for q, n in zip(first, picks.values(), strict=True)]
    brief = brief.adding(answers=answers)
    questions = {only(sides(q)): q for q in check(brief).questions}
    follow_up = questions[LOGS_YES]
    brief = brief.adding(
        answers=[
            q.answer(DUMPS_NO if s == DUMPS_YES else s)
            for s, q in questions.items()
            if s != LOGS_YES
        ]
    )
    return brief, first[0], follow_up


@pytest.mark.parametrize("says", ["1 is right.", OWN_WORDS[LOGS_YES]])
def test_a_later_choice_opens_a_confirmed_sentence_again(patient, model, says) -> None:
    brief, first, follow_up = after_a_follow_up(patient, model)
    shown = sides(follow_up)
    assert LOGS_YES in shown
    says = f"{shown.index(LOGS_YES) + 1} is right." if says[0] == "1" else says
    brief = brief.adding(answers=[follow_up.answer(says)])
    assert patient(brief).verdict == "ready"
    brief = brief.adding(answers=[first.answer("2 is right.")])
    result = patient(brief)
    if says.endswith("is right."):  # words cannot be compared; the model has to judge them
        assert result.verdict == "needs_answers"
        assert LOGS_YES in {s for q in result.questions for s in sides(q)}
    else:
        assert sides(only(result.questions)) == [DATE]
        result = patient(brief.adding(answers=[result.questions[0].answer(DATE)]))
        assert LOGS_YES not in rules(result)


def test_words_that_were_replaced_are_no_fact(patient, model) -> None:
    """The model goes on to quote the first reply as well."""
    brief, _, follow_up = after_a_follow_up(patient, model)
    old, new = OWN_WORDS[LOGS_YES], "App logs are closed from today."
    brief = brief.adding(answers=[follow_up.answer(old)])
    assert old in rules(patient(brief))
    brief = brief.adding(answers=[follow_up.answer(new)])
    result = patient(brief)
    assert new in rules(result)
    assert old not in {p for c in fact_on("permission", result).citations for p in [c.text]}


def test_the_model_judges_a_choice_of_sentences_against_earlier_words(patient, model) -> None:
    """ "1 is right." about a sentence can contradict what the operator said in words."""
    brief = documents(
        f"{LOGS_NO} {CHAT_NO}", f"{LOGS_YES} {CHAT_YES}", LOGS_NO, pairs=((1, 2), (2, 3))
    )
    obedient(model)
    replies_ = {True: OWN_WORDS[LOGS_YES], False: "2 is right."}
    first = patient(brief).questions
    brief = brief.adding(answers=[first[0].answer("Neither is right."), first[1].answer("2")])
    questions = patient(brief).questions
    assert [is_follow_up(q) for q in questions] == [False, True]
    answers = [questions[0].answer(replies_[True]), questions[1].answer("1 is right.")]
    brief = brief.adding(answers=answers)
    patient(brief)
    prompt = model.tasks[-1].extra_context["prompt_override"]
    later = section(prompt, "DECISIONS TO CONFIRM")
    assert later[questions[0].dispute.ref] == ["answer-3", "answer-4"]
    known = {d["ref"]: d for d in section(prompt, "KNOWN DISPUTES")}
    assert known[questions[1].dispute.ref]["about"] == "single statement"


def named_and_broad(check, model) -> tuple[Brief, Question]:
    """The operator said that app logs may be read, and that neither of two other documents
    is right. And the question what holds instead."""
    brief = documents(
        LOGS_YES,
        LOGS_NO,
        f"{LOGS_NO} {DUMPS_NO}",
        f"{TRACES_YES} {DUMPS_YES}",
        pairs=((1, 2), (3, 4)),
    )
    obedient(model)
    follow, found = model.reply, against(LOGS_YES, LOGS_NO, question=MAY_READ)

    def first(prompt: str) -> str:
        known = section(prompt, "KNOWN DISPUTES")
        rest = [d["ref"] for d in known if d["statements"][0]["source"] == "evidence:E3"]
        model.claims["permission"] = [found, claim("conflict", dispute=only(rest))]
        return model.judge(prompt)

    model.reply = first
    questions = check(brief).questions
    model.reply = follow
    says = {True: "1 is right.", False: "Neither is right."}
    brief = brief.adding(answers=[q.answer(says[bool(q.dispute.subject)]) for q in questions])
    return brief, only(check(brief).questions)


@pytest.mark.parametrize("correct", [True, False])
def test_words_against_a_decision_on_a_subject_are_asked_about(patient, model, correct) -> None:
    """A fact never holds both."""
    brief, instead = named_and_broad(patient, model)
    brief = brief.adding(answers=[instead.answer(f"{LOGS_NO} {DUMPS_YES}")])
    result = patient(brief)
    question = only(result.questions)
    assert is_follow_up(question) and LOGS_NO in sides(question)
    says = LOGS_YES if correct else f"{sides(question).index(LOGS_NO) + 1} is right."
    result = patient(brief.adding(answers=[question.answer(says)]))
    if correct:
        assert rules(result) == [LOGS_YES, DUMPS_YES]
    else:
        assert result.verdict == "needs_answers"


def subjects(model, *found: tuple[tuple[int, str], tuple[int, str]]) -> None:
    """Like :func:`obedient`, but first the model says what these documents disagree about,
    each a document and its sentence. For all others it repeats the references."""
    obedient(model)
    follow = model.reply

    def judge(prompt: str) -> str:
        if any(s.get("answers") for s in section(prompt, "SOURCES")):
            return follow(prompt)
        named = [{f"evidence:E{n}" for n, _ in pair} for pair in found]
        model.claims["permission"] = [
            claim("conflict", *((f"evidence:E{n}", s) for n, s in pair), question=MAY_READ)
            for pair in found
        ] + [
            claim("conflict", dispute=d["ref"])
            for d in section(prompt, "KNOWN DISPUTES")
            if {s["source"] for s in d["statements"]} not in named
        ]
        return model.judge(prompt)

    model.reply = judge


def pick(check, brief: Brief, **numbers: int) -> Brief:
    """The brief with a choice for each question of the first round: E1_E2=1 and so on."""
    questions = {
        "_".join(c.source.removeprefix("evidence:") for c in q.dispute.sides): q
        for q in check(brief).questions
    }
    assert questions.keys() == numbers.keys()
    return brief.adding(answers=[questions[k].answer(f"{n} is right.") for k, n in numbers.items()])


def test_a_decision_that_loses_every_sentence_needs_a_replacement(patient, model) -> None:
    """Answering the log question cannot support a choice about dumps."""
    brief = documents(
        DUMPS_YES,
        DUMPS_NO,
        f"{DUMPS_NO} {LOGS_YES}",
        DUMPS_YES,
        f"{LOGS_YES} {TRACES_NO}",
        TRACES_YES,
        pairs=((1, 2), (3, 4), (5, 6)),
    )
    subjects(model, ((1, DUMPS_YES), (2, DUMPS_NO)))
    brief = pick(patient, brief, E1_E2=1, E3_E4=1, E5_E6=2)
    questions = patient(brief).questions
    assert [sides(q) for q in questions] == [[DUMPS_YES], [LOGS_YES]]
    brief = brief.adding(answers=[questions[1].answer("1 is right.")])
    question = only(patient(brief).questions)
    assert sides(question) == [DUMPS_YES]
    result = patient(brief.adding(answers=[question.answer(DUMPS_NO)]))
    assert rules(result) == [LOGS_YES, DUMPS_NO, TRACES_YES]


def test_a_follow_up_can_end_a_disagreement_between_two_decisions(check, model) -> None:
    """Both were about the same subject. The one that lost no longer objects."""
    brief = documents(LOGS_YES, LOGS_NO, LOGS_NO, pairs=((1, 2), (1, 3)))
    subjects(model, ((1, LOGS_YES), (2, LOGS_NO)), ((1, LOGS_YES), (3, LOGS_NO)))
    brief = pick(check, brief, E1_E2=1, E1_E3=2)
    questions = check(brief).questions
    assert [sides(q) for q in questions] == [[LOGS_YES], [LOGS_NO]]
    brief = brief.adding(answers=[questions[0].answer("1 is right.")])
    question = only(check(brief).questions)
    assert sides(question) == [LOGS_NO]
    result = check(brief.adding(answers=[question.answer(LOGS_YES)]))
    assert rules(result) == [LOGS_YES]


def test_a_follow_up_is_not_the_question_about_the_same_documents(check, fresh, model) -> None:
    """Each of the last two documents is a single sentence, and both become unclear."""
    brief = documents(
        f"{LOGS_YES} {DUMPS_YES}",
        DUMPS_NO,
        f"{LOGS_NO} {TRACES_YES}",
        TRACES_NO,
        LOGS_YES,
        LOGS_NO,
        pairs=((1, 2), (3, 4), (5, 6)),
    )
    obedient(model)
    first = fresh()(brief).questions[2]
    brief = pick(check, brief, E1_E2=2, E3_E4=1, E5_E6=1)
    questions = check(brief).questions
    assert tuple(only(q.dispute.sides) for q in questions) == first.dispute.sides
    assert len({first.key, *(q.key for q in questions)}) == 3
    result = check(brief.adding(answers=[q.answer(LOGS_YES) for q in questions]))
    assert rules(result) == [LOGS_YES, DUMPS_NO, TRACES_YES]


def test_an_undecided_follow_up_is_asked_once(patient, model) -> None:
    """The answers still disagree about the same sentence."""
    brief, _, question = after_a_follow_up(patient, model)
    result = patient(
        brief.adding(answers=[question.answer("Both, I do not know which one is right.")])
    )
    assert result.questions == (question,)


def test_words_replace_a_choice_of_sentences(patient, model) -> None:
    brief, _, question = after_a_follow_up(patient, model)
    assert LOGS_YES in sides(question)
    number = question.answer(f"{sides(question).index(LOGS_YES) + 1} is right.")
    brief = brief.adding(answers=[number])
    assert LOGS_YES in rules(patient(brief))
    words = "App logs may be read with consent."
    result = patient(brief.adding(answers=[question.answer(words)]))
    cited = {(c.source, c.text) for c in fact_on("permission", result).citations}
    assert (f"answer-{len(brief.answers) + 1}", words) in cited
    assert f"answer-{len(brief.answers)}" not in {source for source, _ in cited}
    assert LOGS_YES not in rules(result)


def test_words_do_not_settle_a_choice_that_is_open_again(patient, model) -> None:
    """The operator doubts the rejection in the same round in which they say what holds."""
    brief, question = rejected(patient, model)
    doubt = Answer(
        fact_id="logs", question="Any log?", text="I can no longer say which one is right."
    )
    brief = brief.adding(answers=[doubt, question.answer(CONSENT)])
    model.claims["logs"] = claim("met", ("answer-3", doubt.text))
    model.claims["permission"]["citations"].append({"source": "answer-4", "quote": CONSENT})
    result = patient(brief)
    assert [q.instead for q in result.questions if q.dispute == question.dispute] == [False]


def test_a_part_of_a_side_about_a_subject_is_simply_rejected(check, model) -> None:
    """The question said what it is about, so the choice covers all that was shown."""
    yes, no = f"{LOGS_YES} Ask nobody.", f"{LOGS_NO} Ask first."
    brief = documents(yes, no, pairs=((1, 2),))
    obedient(model, ("evidence:E1", "Ask nobody."))
    follow = model.reply
    model.reply = model.judge
    model.claims = {"permission": against(yes, no, question=MAY_READ)}
    choice = only(check(brief).questions)
    model.reply = follow
    result = check(brief.adding(answers=[choice.answer("2 is right.")]))
    assert rules(result) == [LOGS_NO, "Ask first."]


def test_an_answer_about_a_sentence_reaches_every_criterion_that_needs_it(patient, model) -> None:
    """The other one relies on the same choice, and its claim does not show the answer."""
    brief = same_documents(f"{LOGS_YES} {MESSAGES}", LOGS_NO)
    both = ("permission", "risk")
    model.claims = dict.fromkeys(both, claim("met", ("evidence:E2", LOGS_NO)))
    brief = brief.adding(answers=[patient(brief).questions[0].answer("2 is right.")])
    chosen = [("evidence:E2", LOGS_NO), ("answer-1", "2 is right.")]
    model.claims = dict.fromkeys(both, claim("met", *chosen))
    model.claims["permission"] = claim("met", *chosen, ("evidence:E1", MESSAGES))
    question = only(patient(brief).questions)
    assert (question.fact_id, sides(question)) == ("permission", [MESSAGES])
    model.means = "replaced"
    words = "Never read user messages."
    model.claims["permission"] = claim("met", *chosen, ("answer-2", words))
    model.confirms = "stands"
    result = patient(brief.adding(answers=[question.answer(words)]))
    assert result.verdict == "ready"
    for fact_id in both:
        assert words in {c.text for c in fact_on(fact_id, result).citations}


@pytest.mark.parametrize("beside", [0, 1])
@pytest.mark.parametrize("pick", [1, 2])
@pytest.mark.parametrize("cited", [True, False])
def test_an_undisputed_restriction_is_context(check, model, beside, pick, cited) -> None:
    texts = [LOGS_YES, LOGS_NO]
    chosen = (f"evidence:E{pick}", texts[pick - 1])
    texts[beside] += f" {MESSAGES}"
    brief = same_documents(*texts)
    model.claims = {"permission": against(LOGS_YES, LOGS_NO, question=MAY_READ)}
    question = only(check(brief).questions)
    assert MESSAGES in question.text
    answer = question.answer(f"{pick} is right.")
    context = [(f"evidence:E{beside + 1}", MESSAGES)] if cited else []
    decision = ("answer-1", answer.text)
    model.claims = {"permission": claim("met", chosen, decision, *context)}
    result = check(brief.adding(answers=[answer]))
    assert result.verdict == "ready"
    fact = fact_on("permission", result)
    assert {(c.source, c.text) for c in fact.citations} == {chosen, decision, *context}


@pytest.mark.parametrize("stale", [True, False])
def test_a_narrower_decision_applies_to_every_use_of_the_broad_one(check, model, stale) -> None:
    texts, conflicts = SAME_DOCUMENTS["a sentence each"]
    brief = same_documents(*texts)
    both = [("evidence:E1", texts[0]), ("evidence:E2", texts[1])]
    model.claims = dict.fromkeys(("permission", "risk"), claim("met", *both))
    whole = check(brief).questions[0].answer("2 is right.")
    brief = brief.adding(answers=[whole])
    model.claims["permission"] = conflicts[1]
    questions = check(brief).questions
    assert [q.fact_id for q in questions] == ["risk", "permission"]  # both rely on the sentence
    assert len({q.key for q in questions}) == 1
    dumps = questions[1].answer("1 is right.")
    decisions = [("answer-1", whole.text), ("answer-2", dumps.text)]
    model.claims = dict.fromkeys(("permission", "risk"), claim("met", *both, *decisions))
    if stale:
        model.claims["risk"] = claim("met", both[1], decisions[0])
    result = check(brief.adding(answers=[dumps]))
    if stale:
        assert still_open(result) == {"risk": "unsupported"}
        return
    assert result.verdict == "ready"
    for key in model.claims:
        assert {c.text for c in fact_on(key, result).citations} == {
            REFUSED.text,
            DUMPS.text,
            whole.text,
            dumps.text,
        }


@pytest.mark.parametrize("extra", ["", f" {DUMPS_YES}"])
def test_unrelated_support_cannot_hide_a_lost_choice(check, model, extra) -> None:
    """Two incompatible decisions about the same statement need clarification."""
    brief = same_documents(LOGS_YES + extra, LOGS_NO).adding(
        evidence=[Evidence(id="E3", location="rules.md", text="Ask first.", conflicts_with=("E1",))]
    )
    model.claims = {"permission": claim("met", ("evidence:E1", LOGS_YES))}
    questions = check(brief).questions
    assert len(questions) == 2
    answers = [questions[0].answer("1"), questions[1].answer("2")]
    model.claims = {
        "permission": claim(
            "met", ("answer-1", "1"), ("answer-2", "2"), ("evidence:E3", "Ask first.")
        )
    }
    result = check(brief.adding(answers=answers))
    assert result.verdict == "needs_answers"
    assert [only(sides(q)) for q in result.questions] == [LOGS_YES, *([DUMPS_YES] if extra else [])]


# ── When neither side holds, or one cannot be read ─────────────────────────

LOGS_AND_DUMPS = (f"{MAY} Crash dumps may be read.", f"{OFF} Crash dumps are off limits.")
CONSENT = "App logs may be read only with written consent."


def logs_and_dumps(model, *answers: Answer) -> Brief:
    """The model tells the two disputes apart, or, once there are answers, claims that all is
    stated and cites everything there is."""
    brief = same_documents(*LOGS_AND_DUMPS, *answers)
    texts = [("evidence:E1", LOGS_AND_DUMPS[0]), ("evidence:E2", LOGS_AND_DUMPS[1])]
    says = [(f"answer-{n}", a.text) for n, a in enumerate(answers, start=1)]
    dumps = against("Crash dumps may be read.", "Crash dumps are off limits.")
    model.claims = {
        "permission": claim("met", *texts, *says)
        if answers
        else [against(MAY, OFF, question=MAY_READ), dumps | {"question": "May dumps be read?"}]
    }
    return brief


@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["neither first", "neither last"])
def test_neither_side_leaves_a_fact_that_no_other_decision_supplies(check, model, order) -> None:
    questions = check(logs_and_dumps(model)).questions
    says = ("Neither is right.", "1 is right.")
    answers = [questions[n].answer(says[n]) for n in order]
    result = check(logs_and_dumps(model, *answers))
    assert (result.verdict, list(still_open(result))) == ("needs_answers", ["permission"])
    question = only(result.questions)
    assert MAY_READ in question.text and "What holds instead?" in question.text
    assert "dumps" not in question.text and question.text != questions[0].text

    model.confirms = "stands"
    answers.append(question.answer(CONSENT))
    result = check(logs_and_dumps(model, *answers))
    assert result.verdict == "ready"
    fact = fact_on("permission", result)
    assert {c.text for c in fact.citations} == {CONSENT, "Crash dumps may be read.", *says}


def test_the_only_dispute_can_end_in_a_replacement(check, model) -> None:
    """The model goes on to cite both rejected sentences beside it."""
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS)}
    dispute = only(check(one_sentence_each()).questions)
    brief = one_sentence_each(dispute.answer("Neither is right."))
    model.claims = {"permission": cites_all(brief)}
    question = only(check(brief).questions)
    brief = brief.adding(answers=[question.answer(CONSENT)])
    model.claims = {"permission": cites_all(brief)}
    model.confirms = "stands"
    result = check(brief)
    assert result.verdict == "ready"
    fact = fact_on("permission", result)
    assert [c.text for c in fact.citations] == [CONSENT, "Neither is right."]


def test_neither_as_the_last_answer_fits_into_the_default_budget(check, model) -> None:
    logs, dumps = check(logs_and_dumps(model)).questions
    answers = [dumps.answer("1 is right.")]
    assert check(logs_and_dumps(model, *answers)).questions == (logs,)
    answers.append(logs.answer("Neither is right."))
    result = check(logs_and_dumps(model, *answers))
    assert (result.verdict, len(result.questions)) == ("needs_answers", 1)
    model.confirms = "stands"
    answers.append(result.questions[0].answer(CONSENT))
    assert check(logs_and_dumps(model, *answers)).verdict == "ready"


def rejected(check, model, *more: Evidence) -> tuple[Brief, Question]:
    """The operator has said that neither is right about the app logs, and that 1 is about the
    crash dumps."""
    questions = check(logs_and_dumps(model)).questions
    answers = [q.answer(t) for q, t in zip(questions, ("Neither", "1"), strict=True)]
    brief = logs_and_dumps(model, *answers).adding(evidence=more)
    question = only(check(brief).questions)
    model.confirms = "stands"
    return brief, question


def test_after_neither_the_model_can_still_call_it_a_dispute(patient, model) -> None:
    """That is no doubt about the answer, so the operator is not asked the same thing again."""
    brief, question = rejected(patient, model)
    model.claims = {"permission": claim("conflict", dispute=question.dispute.ref)}
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    assert patient(brief.adding(evidence=[more])).questions == (question,)


def test_other_evidence_can_say_what_holds_instead(patient, model) -> None:
    memo = Evidence(id="E3", location="docs/memo.md:1", text=CONSENT)
    brief, question = rejected(patient, model)
    brief = brief.adding(evidence=[memo])
    citation = {"source": "evidence:E3", "quote": CONSENT}
    model.claims["permission"]["citations"].append(citation)
    assert patient(brief).questions == (question,)  # the model has to say that it does
    citation["settles"] = question.dispute.ref
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    result = patient(brief.adding(evidence=[more]))
    assert result.verdict == "ready"
    fact = fact_on("permission", result)
    assert Citation(source="evidence:E3", text=CONSENT) in fact.citations


def test_evidence_says_what_holds_only_for_the_dispute_it_is_shown_for(check, model) -> None:
    memo = Evidence(id="E3", location="docs/memo.md:1", text=CONSENT)
    logs, dumps = check(logs_and_dumps(model)).questions
    answers = [logs.answer("Neither is right."), dumps.answer("None is right.")]
    brief = logs_and_dumps(model, *answers).adding(evidence=[memo])
    link = {"source": "evidence:E3", "quote": CONSENT, "settles": logs.dispute.ref}
    model.claims["permission"]["citations"].append(link)
    left = only(check(brief).questions)
    assert (left.dispute, left.instead) == (dumps.dispute, True)


@pytest.mark.parametrize(
    ("source", "text"),
    [
        ("evidence:E1", MAY),
        ("evidence:E1", "Crash dumps may be read."),
        ("evidence:E3", MAY),
        ("brief", f"risk: {STATED['risk']}"),
        ("answer-2", "1"),
        ("evidence:E3", "App logs may be read by nobody."),
    ],
    ids=[
        "rejected",
        "of another dispute",
        "rejected, elsewhere",
        "no evidence",
        "a choice",
        "made up",
    ],
)
def test_not_everything_can_stand_in_for_a_rejected_statement(
    patient, model, source: str, text: str
) -> None:
    copy = Evidence(id="E3", location="docs/copy.md:1", text=f"{MAY} It says no more.")
    brief, question = rejected(patient, model, copy)
    citation = {"source": source, "quote": text, "settles": question.dispute.ref}
    model.claims["permission"]["citations"].append(citation)
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    assert patient(brief.adding(evidence=[more])).questions == (question,)


def test_a_replacement_must_be_cited_for_the_affected_criterion(patient, model) -> None:
    memo = Evidence(id="E3", location="notes.md", text="The review deadline is tomorrow.")
    brief, question = rejected(patient, model)
    model.claims["urgency"] = claim("met", ("evidence:E3", memo.text, question.dispute.ref))
    assert patient(brief.adding(evidence=[memo])).questions == (question,)


def test_repeating_a_sibling_statement_is_no_replacement(patient, model) -> None:
    brief, question = rejected(patient, model)
    answer = question.answer("Crash dumps may be read.")
    model.claims["permission"]["citations"].append({"source": "answer-3", "quote": answer.text})
    assert patient(brief.adding(answers=[answer])).questions == (question,)


def test_neither_again_requires_a_new_replacement(patient, model) -> None:
    brief, question = rejected(patient, model)
    brief = brief.adding(answers=[question.answer(CONSENT)])
    model.claims["permission"] = claim("met", ("answer-3", CONSENT))
    assert patient(brief).verdict == "ready"
    again = brief.answers[0].model_copy(update={"text": "Neither is right."})
    model.claims["permission"] = claim("met", ("answer-3", CONSENT), ("answer-4", again.text))
    assert patient(brief.adding(answers=[again])).questions == (question,)
    known = section(model.tasks[-1].extra_context["prompt_override"], "KNOWN DISPUTES")
    state = next(d for d in known if d["ref"] == question.dispute.ref)
    assert state["decided_in"] == ["answer-4"] and not state["instead"]


def test_a_reply_counts_in_full_once_the_model_accepts_it(patient, model) -> None:
    """The model quotes one of two rules. The other one must not get lost."""
    brief, question = rejected(patient, model)
    more = "Screenshots may never be read."
    answer = question.answer(f"{CONSENT} {more}")
    model.claims["permission"] = claim("met", ("answer-3", CONSENT))
    result = patient(brief.adding(answers=[answer]))
    assert result.verdict == "ready"
    fact = fact_on("permission", result)
    assert [c.text for c in fact.citations if c.source == "answer-3"] == [f"{CONSENT}\n\n{more}"]


@pytest.mark.parametrize("linked", [1, 2])
def test_evidence_does_not_decide_what_the_operator_was_asked(check, model, linked: int) -> None:
    """Which side is right is still open. Nobody has rejected both."""
    memo = Evidence(id="E3", location="docs/memo.md:1", text=CONSENT)
    questions = check(logs_and_dumps(model).adding(evidence=[memo])).questions
    assert len(questions) == 2
    links = [("evidence:E3", CONSENT, q.dispute.ref) for q in questions[:linked]]
    model.claims = {"permission": claim("met", *links)}
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    brief = same_documents(*LOGS_AND_DUMPS).adding(evidence=[memo, more])
    assert check(brief).questions == questions


def test_an_answer_that_the_model_does_not_accept_is_asked_for_again(patient, model) -> None:
    brief, question = rejected(patient, model)
    brief = brief.adding(answers=[question.answer("Ask the client.")])
    vague = ("answer-3", "Ask the client.")
    model.claims = {"permission": claim("missing", vague, question="Which logs?")}
    assert patient(brief).questions == (question,)
    brief = brief.adding(answers=[question.answer(CONSENT)])
    model.claims = {"permission": claim("met", ("answer-4", CONSENT))}
    assert patient(brief).verdict == "ready"


@pytest.mark.parametrize(
    ("text", "asks"),
    [
        ("I don't know which one is right.", True),
        ("Only the audit team has the right to read app logs.", False),
        ("1 is right.", False),
        ("The 3 is correct.", True),
        ("30", False),
    ],
)
def test_what_the_reply_about_a_rejected_dispute_means(patient, model, text: str, asks) -> None:
    """Doubt opens the choice again, a choice settles it, and all else says what holds."""
    brief, question = rejected(patient, model)
    brief = brief.adding(answers=[question.answer(text)])
    model.claims["permission"]["citations"].append({"source": "answer-3", "quote": text})
    result = patient(brief)
    assert result.verdict == ("needs_answers" if asks else "ready")
    assert [q.key for q in result.questions] == ([question.dispute.ref] if asks else [])


def test_an_answer_is_not_asked_for_again_while_another_dispute_is_open(patient, model) -> None:
    """The model reports the open one only, so it has no reason to show the answer."""
    logs, dumps = patient(logs_and_dumps(model)).questions
    neither = logs.answer("Neither is right.")
    brief = logs_and_dumps(model, neither)
    asked = {q.key: q for q in patient(brief).questions}
    assert set(asked) == {dumps.key, f"{logs.key} instead"}
    brief = brief.adding(answers=[asked[f"{logs.key} instead"].answer(CONSENT)])
    model.claims = {"permission": claim("conflict", dispute=dumps.dispute.ref)}
    model.confirms = "stands"
    assert patient(brief).questions == (dumps,)


def test_doubt_after_neither_opens_the_choice_again(check, model) -> None:
    """Said in reply to the first question, it is not what holds."""
    model.claims = {"permission": claim("conflict", *BOTH_TEXTS)}
    dispute = only(check(one_sentence_each()).questions)
    brief = one_sentence_each(dispute.answer("Neither is right."), dispute.answer("Hard to say."))
    model.claims = {"permission": cites_all(brief)}
    assert check(brief).questions == (dispute,)


@pytest.mark.parametrize("words", TAKEN_BACK[:3])
def test_what_holds_instead_can_be_taken_back(patient, model, words: str) -> None:
    brief, question = rejected(patient, model)
    brief = brief.adding(answers=[question.answer(CONSENT)])
    model.claims["permission"]["citations"].append({"source": "answer-3", "quote": CONSENT})
    assert patient(brief).verdict == "ready"
    brief = brief.adding(answers=[Answer(fact_id="logs", question="Any log?", text=words)])
    model.claims["logs"] = claim("met", ("answer-4", words))
    model.confirms = "withdrawn"
    result = patient(brief)
    assert [q.instead for q in result.questions if q.dispute == question.dispute] == [False]


@pytest.mark.parametrize("pick", ["2 is right.", "E2", "The second one.", "Both are right."])
def test_a_source_nobody_could_read_states_nothing(check, model, pick: str) -> None:
    """Picking it does not either."""
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = only(check(disputed(refused=None)).questions)
    answer = question.answer(pick)
    model.claims = {"permission": claim("met", ("answer-2", pick))}
    result = check(disputed(answer, refused=None))
    assert (result.verdict, still_open(result)) == ("needs_answers", {"permission": "conflict"})
    assert result.questions == (question,)


def test_a_placeholder_is_not_a_readable_alternative(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = only(check(disputed(refused="TBD")).questions)
    answer = question.answer("2 is right.")
    model.claims = {"permission": cites(quote(answer))}
    assert check(disputed(answer, refused="TBD")).questions == (question,)


def test_beside_an_unreadable_source_the_other_one_can_be_right(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = only(check(disputed(refused=None)).questions)
    assert question.text == (
        "These statements disagree: 1. “App logs are approved.” (evidence:E1) "
        "2. evidence:E2 could not be read: docs/audit.md:9 Which one is right? "
        "Answer just “1 is right.” or “Neither is right.” Any other answer leaves this open. "
        "If it is one that could not be read, say “Neither is right.” and then what holds."
    )
    model.claims = {"permission": claim("met", ("answer-2", "1 is right."))}
    result = check(disputed(question.answer("1 is right."), refused=None))
    assert result.verdict == "ready"
    fact = fact_on("permission", result)
    assert APPROVED in fact.citations


def unreadable_both() -> Brief:
    unread = [
        Evidence(id="E1", location="a.md", text=None, conflicts_with=("E2",)),
        Evidence(id="E2", location="b.md", text=None),
    ]
    return complete("issue", "permission").adding(evidence=unread)


@pytest.mark.parametrize("pick", ["1 is right.", "E1 is right.", "Both are right."])
def test_when_no_source_could_be_read_the_operator_says_what_holds(check, model, pick) -> None:
    brief = unreadable_both()
    model.claims = {"permission": claim("missing", ("evidence:E1", "a.md"))}
    question = only(check(brief).questions)
    assert "What holds instead?" in question.text and "is right" not in question.text
    model.claims = {"permission": claim("met", ("answer-1", pick))}
    assert check(brief.adding(answers=[question.answer(pick)])).questions == (question,)
    model.claims = {"permission": claim("met", ("answer-1", CONSENT))}
    assert check(brief.adding(answers=[question.answer(CONSENT)])).verdict == "ready"


def test_what_the_model_doubts_does_not_come_back_by_itself(patient, model) -> None:
    model.claims = {"permission": claim("missing", ("evidence:E1", "a.md"))}
    question = only(patient(unreadable_both()).questions)
    brief = unreadable_both().adding(answers=[question.answer(CONSENT)])
    model.claims = {"permission": claim("conflict", dispute=question.dispute.ref)}
    assert patient(brief).questions == (question,)
    model.claims = {"permission": claim("met", ("answer-1", CONSENT))}
    more = Evidence(id="E9", location="notes.md:1", text="Something unrelated.")
    assert patient(brief.adding(evidence=[more])).questions == (question,)


def test_a_source_that_can_be_read_after_all_is_a_new_dispute(check, model) -> None:
    model.claims = {"permission": cites(FIRST, APPROVED)}
    question = only(check(disputed(refused=None)).questions)
    answer = question.answer("1 is right.")
    model.claims = {"permission": cites(quote(answer), APPROVED)}
    again = only(check(disputed(answer)).questions)
    assert set(again.dispute.sides) == {APPROVED, REFUSED}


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
    "a decision that may stand": reply(
        lambda c: {"criteria": c, "decisions": {"answer-1": "perhaps"}}
    ),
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


def test_a_field_that_does_not_apply_may_be_null(check, model) -> None:
    line = {"source": "brief", "quote": f"risk: {STATED['risk']}", "settles": None}
    model.claims = {
        "risk": {"status": "met", "citations": [line], "question": None, "dispute": None},
        "scope": {"status": "missing", "citations": None, "question": None, "dispute": None},
    }
    assert still_open(check(complete())) == {"scope": "missing"}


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

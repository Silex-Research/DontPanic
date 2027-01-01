"""Types the intake steps share: a request goes in, an assessment comes out.

Plain values. Nothing here reads a file, calls a model or keeps state.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

IntakeType = Literal["prd", "issue", "feature", "parity"]

Verdict = Literal["ready", "needs_answers", "stopped"]

MissingReason = Literal[
    "missing",  # no source states it
    "conflict",  # sources disagree
    "unsupported",  # the model said it is stated, but what it cited does not show that
]

StopReason = Literal[
    "cost",  # a token or spend limit is reached, or the next call would pass it
    "rounds",
    "no_progress",
    "usage_unaccounted",  # what a call uses is not reported, so no limit can hold
    "limits",  # no usable limit applies to the model, or nothing is reserved for one
    "model_unavailable",
    "call_failed",
    "malformed_response",
]

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Value(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ProjectFacts(_Value):
    """What is known about the project the request is for."""

    name: Text
    known: tuple[Text, ...] = ()
    """Found in the repository or confirmed by the operator."""
    unconfirmed: tuple[Text, ...] = ()
    """Suggestions and open points. Shown to the model, never accepted as fact."""

    @classmethod
    def from_discovery(cls, name: str, report: Mapping[str, Any]) -> ProjectFacts:
        """From ``discover_project(root).to_public_dict()``.

        Discovery marks what it guessed; a guess stays unconfirmed here. A field
        that is not in the report raises KeyError: it must not vanish unnoticed.
        """
        lists = {
            "languages": "languages",
            "platforms": "platforms",
            "package_managers": "package managers",
            "build_systems": "build systems",
            "test_runners": "test runners",
            "infra": "infrastructure",
            "plan_dirs": "plan directories",
        }
        # Discovery adds the runner of every command to two of these lists, also of
        # a command it only suggests.
        runners = {"test": "test_runners", "build": "build_systems"}
        suggested, detected = set(), set()
        for command in report["commands"]:
            marked = detected if command["source"] == "detected" else suggested
            marked.add((runners[command["purpose"]], command["runner"]))
        known, unconfirmed = [], []
        for key, label in lists.items():
            guessed = [n for n in report[key] if (key, n) in suggested - detected]
            if found := [n for n in report[key] if n not in guessed]:
                known.append(f"{label}: {', '.join(found)}")
            if guessed:
                unconfirmed.append(f"suggested {label}: {', '.join(guessed)}")
        for command in report["commands"]:
            line = "{purpose} command in {directory}: {command} ({evidence})".format(**command)
            (known if command["source"] == "detected" else unconfirmed).append(line)
        known += [
            "{tier} Firebase project: {project}".format(**e)
            for e in report["firebase_environments"]
        ]
        known += ["{kind}: {path}".format(**g) for g in report["governance"]]
        unconfirmed += [a["detail"] for a in report["firebase_ambiguities"]]
        unconfirmed += report["problems"]
        if report["scan_truncated"]:
            unconfirmed.append("the scan did not cover the whole project")
        return cls(name=name, known=tuple(known), unconfirmed=tuple(unconfirmed))


class Citation(_Value):
    """Whole sentences or lines of one source, in the source's own words."""

    source: Text
    """``brief``, ``project``, ``evidence:<id>``, or ``answer-<n>`` for the n-th of
    ``Brief.answers``, which also holds the question it replies to."""
    text: Text


class Evidence(_Value):
    """Something found while researching the request, and where."""

    id: Text
    location: Text
    """A path inside the project, with a line, or a link. The model sees it."""
    text: Text | None
    """The excerpt. None: it could not be read, so what it would say stays unknown."""
    revision: str = ""
    conflicts_with: tuple[Text, ...] = ()
    """Ids of other evidence that says something else."""


class Dispute(_Value):
    """One disagreement: a single thing to decide, and the statements that differ on it."""

    subject: str = ""
    """What has to be decided. Empty: two pieces of evidence are marked as contradicting
    each other, and nobody has said yet what about."""
    sides: tuple[Citation, ...]
    """In a fixed order: the operator picks one by its number."""
    unreadable: tuple[Text, ...] = ()
    """The sources among ``sides`` that could not be read. They state nothing."""
    criteria: tuple[Text, ...] = ()
    """The criteria that need the decision. More can be found out later."""
    follow_up: bool = False
    """Asks about single statements that the operator's answers leave unclear. They need
    not disagree with each other, and the reply may say in any words what holds."""

    @property
    def ref(self) -> str:
        """Tells it apart from every other one, in every round and every check. Worked out
        from what is in dispute, so it cannot come to stand for something else."""
        sides = [[side.source, side.text] for side in self.sides]
        content = [self.subject, self.follow_up, self.unreadable, sides]
        return f"dispute-{hashlib.sha256(json.dumps(content).encode()).hexdigest()[:16]}"


class Answer(_Value):
    """The operator's reply to one question. See :meth:`Question.answer`."""

    fact_id: Text
    question: Text
    text: Text
    dispute: Dispute | None = None
    instead: bool = False
    """See :class:`Question` for both. The answer can settle this dispute and no other."""


class Brief(_Value):
    """The request, with everything learned about it so far."""

    kind: IntakeType
    text: Text
    project: ProjectFacts | None = None
    evidence: tuple[Evidence, ...] = ()
    answers: tuple[Answer, ...] = ()
    """Oldest first."""

    @model_validator(mode="after")
    def _evidence_ids(self) -> Brief:
        ids = [e.id for e in self.evidence]
        if len(set(ids)) != len(ids):
            raise ValueError("evidence ids must be unique")
        if not {other for e in self.evidence for other in e.conflicts_with} <= set(ids):
            raise ValueError("conflicts_with must name evidence in the same brief")
        return self

    def adding(self, *, answers: Iterable[Answer] = (), evidence: Iterable[Evidence] = ()) -> Brief:
        """The same brief with more answers or evidence."""
        added = {
            "answers": (*self.answers, *answers),
            "evidence": (*self.evidence, *evidence),
        }
        return Brief.model_validate({**dict(self), **added})


class Fact(_Value):
    """One criterion that the sources settle."""

    fact_id: Text
    citations: tuple[Citation, ...]
    applies: bool = True
    """False: the sources show that this request does not need it."""


class Question(_Value):
    """A question to put to the operator."""

    fact_id: Text
    text: Text
    dispute: Dispute | None = None
    """What it is about, when sources disagree. The text only presents it."""
    instead: bool = False
    """False: which side of the dispute is right. True: none is, so what holds instead."""

    @property
    def key(self) -> str:
        """The same for the same question, however it is worded."""
        if self.dispute is None:
            return self.fact_id
        return f"{self.dispute.ref}{' instead' if self.instead else ''}"

    def answer(self, text: str) -> Answer:
        """The reply to this question, word for word, and to no other."""
        return Answer(
            fact_id=self.fact_id,
            question=self.text,
            text=text,
            dispute=self.dispute,
            instead=self.instead,
        )


class MissingFact(_Value):
    """A criterion that is still open, and the question that would settle it. A criterion
    with several disputes has one of these for each."""

    reason: MissingReason
    question: Question

    @property
    def fact_id(self) -> str:
        return self.question.fact_id


class Stop(_Value):
    """Why the check will not go on."""

    reason: StopReason
    detail: Text


class RemainingBudget(_Value):
    """What is left for more calls. For tokens and spend, None means that no such
    limit applies or, when ``accounted`` is False, that nobody knows."""

    rounds: int
    tokens: int | None
    spend_usd: Decimal | None
    accounted: bool


class Assessment(_Value):
    """The outcome of one check. Every criterion is in ``facts`` or in ``missing``.
    When a check stopped before judging, they are those of the last judged one, if any."""

    facts: tuple[Fact, ...]
    missing: tuple[MissingFact, ...]
    stop: Stop | None
    remaining: RemainingBudget

    @property
    def verdict(self) -> Verdict:
        if self.stop is not None:
            return "stopped"
        return "needs_answers" if self.missing else "ready"

    @property
    def questions(self) -> tuple[Question, ...]:
        """What to ask the operator now. Empty once stopped: ``missing`` still says
        what is open, but another answer would not be read."""
        if self.verdict != "needs_answers":
            return ()
        return tuple(m.question for m in self.missing)


__all__ = [
    "Answer",
    "Assessment",
    "Brief",
    "Citation",
    "Dispute",
    "Evidence",
    "Fact",
    "IntakeType",
    "MissingFact",
    "MissingReason",
    "ProjectFacts",
    "Question",
    "RemainingBudget",
    "Stop",
    "StopReason",
    "Verdict",
]

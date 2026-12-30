"""Types the intake steps share: a request goes in, an assessment comes out.

Plain values. Nothing here reads a file, calls a model or keeps state.
"""

from __future__ import annotations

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


class Answer(_Value):
    """The operator's reply to one question. See :meth:`Question.answer`."""

    fact_id: Text
    question: Text
    text: Text
    conflict: tuple[Citation, ...] = ()
    """What :attr:`Question.conflict` showed. The answer can settle that conflict only, and
    does so when :func:`~.disputes.decision` finds a choice in it."""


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


class MissingFact(_Value):
    """A criterion that is still open, and the question that would settle it. A criterion
    with several conflicts has one of these for each."""

    fact_id: Text
    reason: MissingReason
    question: Text
    citations: tuple[Citation, ...] = ()
    """For a conflict, the statements that disagree."""

    def asks(self) -> Question:
        return Question(fact_id=self.fact_id, text=self.question, conflict=self.citations)


class Question(_Value):
    """A question to put to the operator."""

    fact_id: Text
    text: Text
    conflict: tuple[Citation, ...] = ()
    """The statements that disagree, when the question is which one is right."""

    def answer(self, text: str) -> Answer:
        """The reply to this question, word for word, and to no other."""
        return Answer(fact_id=self.fact_id, question=self.text, text=text, conflict=self.conflict)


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
        return tuple(m.asks() for m in self.missing)


__all__ = [
    "Answer",
    "Assessment",
    "Brief",
    "Citation",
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

"""What the sources disagree about, and what the operator has decided about it.

One :class:`~models.Dispute` stands for one thing to decide. Its reference tells it apart,
not the documents or sentences it is in and not the wording of a question: the same two
sentences can disagree about several things, and an answer about one of them says nothing
about the others.

Disputes are found in two ways. Evidence can be marked as contradicting other evidence;
what the two say is then in dispute as a whole, until the model tells the separate things
apart. And the model can report a disagreement between any sources.

Where a dispute stands (:class:`Ruling`) is worked out from all answers, every time. A
reply decides when it picks a side and says nothing else (:func:`decision`), so nobody has
to list the ways to say "I don't know". Picking a side leads to what that side states. When
neither side is right, or none could be read, the operator is asked what holds instead.

Whether something the operator said later takes a decision back is a matter of meaning.
The model has to say so for each decision (:func:`to_confirm`); it cannot pass over it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

from dontpanic_orchestrate.intake.criteria import Criterion
from dontpanic_orchestrate.intake.models import (
    Answer,
    Brief,
    Citation,
    Dispute,
    Evidence,
    Question,
)

NEW = "new"
"""What the model writes in place of a reference when it reports another disagreement."""

_WORD = re.compile(r"[^\W_]+")
_PASSAGE_END = re.compile(
    r"\n\s*\n"  # a blank line
    r"|\n(?=\s*(?:[-*+#>|•]|\d+[.)]|[A-Z][^\n:.]{0,40}:))"  # a list item, heading or "Label:"
    r"|(?<=[.!?])\s+(?=[^a-z])|(?<=[。！？])"
)
_CHOICE = r"(?:the )?(?:{})(?: one)?(?: (?:is|are) (?:right|correct))?"
_ORDINALS = ("first", "second", "third")
_BOTH = ("both", "both of them", "all", "all of them")
_NEITHER = ("neither", "neither of them", "none", "none of them")
_WHICH_ONE = re.compile(r"\bwhich\s+(?:one\b|[^.!?]*\b(?:right|correct)\b)", re.IGNORECASE)
_VERDICT = re.compile(r"\b(?:right|correct|wrong)\b", re.IGNORECASE)

Statements = set[tuple[str, str]]
"""Single passages, each with its source."""


class Ruling(NamedTuple):
    """Where one dispute stands."""

    dispute: Dispute
    choice: tuple[Citation, ...] | None = None
    """The sides that are right. None: undecided. Empty: no side is."""
    decided_in: tuple[str, ...] = ()
    """The latest answer that says so, and those before it that agree."""
    instead: str = ""
    """If no side is right, the answer that says what holds."""

    @property
    def settled(self) -> bool:
        return bool(self.choice or self.instead)


class Report(NamedTuple):
    """One claim of the model about a criterion, with its quotes looked up."""

    criterion: Criterion
    status: str
    question: str
    dispute: str
    """The reference it gives, :data:`NEW` or nothing."""
    named: set[str]
    """The sources it names, also for a quote that is not there."""
    quotes: tuple[tuple[str | None, Citation], ...]
    """Verified citations with any dispute reference supplied by the model."""

    @property
    def cited(self) -> tuple[Citation, ...]:
        return tuple(c for _, c in self.quotes)


@dataclass(frozen=True)
class Docket:
    """The disputes of one request, by reference. Lives as long as the check does.

    A dispute that was answered is in the brief as well, so another check knows it too.
    """

    known: Mapping[str, Dispute] = field(default_factory=dict)
    doubted: Mapping[str, int] = field(default_factory=dict)
    """How many answers there were when the model last found a decision to be none. Only a
    later answer decides that dispute."""

    def rulings(self, brief: Brief, sources: Mapping[str, str]) -> list[Ruling]:
        """Every dispute whose statements all still stand."""
        known = dict(self.known)
        for dispute in (a.dispute for a in brief.answers if a.dispute):
            known[dispute.ref] = _needed_by(known.get(dispute.ref, dispute), dispute.criteria)
        evidence = _evidence(brief, sources)
        unread = {c.source for c in evidence.values()} - sources.keys()
        stated = {(name, p) for name, text in sources.items() for p in passages(text)}
        stated |= statements(evidence.values())
        named = named_answers(brief)
        ruled = [
            _rule(dispute, named, self.doubted.get(ref, 0))
            for ref, dispute in known.items()
            if statements(dispute.sides) <= stated
            and set(dispute.unreadable) == unread & _sources_of(dispute.sides)
        ]
        # Questions about separate things replace an open one about everything.
        apart = [r.dispute for r in ruled if r.dispute.subject]
        ruled = [
            r
            for r in ruled
            if r.dispute.subject or r.settled or not any(overlap(r.dispute, d) for d in apart)
        ]
        for sides in _marked(brief, evidence):
            rest = _unshown(sides, [r.dispute for r in ruled])
            if {source for source, _ in rest} == _sources_of(sides):
                dispute = Dispute(
                    sides=tuple(_excerpt(side, rest) for side in sides),
                    unreadable=tuple(s.source for s in sides if s.source in unread),
                )
                ruled.append(_rule(dispute, named, self.doubted.get(dispute.ref, 0)))
        return ruled

    def updated(
        self,
        brief: Brief,
        sources: Mapping[str, str],
        active: list[Ruling],
        reports: list[Report],
        withdrawn: Collection[str],
    ) -> tuple[Docket, list[Ruling]]:
        """With what a reply of the model adds, and the rulings after it. Raises ValueError
        when the reply does not fit the disputes it was shown."""
        ruled = {r.dispute.ref: r for r in active}
        doubted = set(withdrawn)
        needed: dict[str, list[str]] = {}
        new: list[Dispute] = []
        for report in (r for r in reports if r.status == "conflict"):
            ref = report.dispute
            if ref in ("", NEW):
                sides = _sides(report.cited, sources)
                if len(sides) < 2:
                    continue  # nothing to choose from; the criterion stays open
                subject = f"{report.criterion.label}: {_flat(report.question)}"
                found = Dispute(subject=subject, sides=sides, criteria=(report.criterion.id,))
                # A proposal quotes the disagreement. Its recorded sides may also
                # include context shown from just one of the documents.
                related = [
                    r.dispute for r in active if r.dispute.subject and overlap(r.dispute, found)
                ]
                for d in related:
                    if d.subject == subject and statements(sides) <= statements(d.sides):
                        ref = d.ref
                        break
                else:
                    if ref != NEW and any(report.criterion.id in d.criteria for d in related):
                        raise ValueError(
                            f'it does not say if a dispute is known or "{NEW}": {subject}'
                        )
                    new.append(found)
                    continue
            elif ref in ruled and not statements(report.cited) <= statements(
                ruled[ref].dispute.sides
            ):
                raise ValueError(f"what it quotes is not in {ref}")
            needed.setdefault(ref, []).append(report.criterion.id)
            if ref in ruled and ruled[ref].settled:
                doubted.add(ref)
        if unknown := (doubted | needed.keys()) - ruled.keys():
            raise ValueError(f"it names an unknown dispute: {', '.join(sorted(unknown))}")

        docket = Docket(
            {**self.known, **{d.ref: d for d in _completed(new, brief, sources, active)}},
            {**self.doubted, **dict.fromkeys(doubted, len(brief.answers))},
        )
        result = _attached(docket.rulings(brief, sources), brief, reports, needed)
        known = {**docket.known, **{r.dispute.ref: r.dispute for r in result}}
        return Docket(known, docket.doubted), result


def words(text: str) -> list[str]:
    # NFC: text copied from a PDF may spell an accented letter as two characters.
    return [w.casefold() for w in _WORD.findall(unicodedata.normalize("NFC", text))]


def passages(text: str) -> list[str]:
    """The sentences, list items and paragraphs of a text, each as it is written."""
    return [p.strip() for p in _PASSAGE_END.split(text) if words(p)]


def statements(sides: Iterable[Citation]) -> Statements:
    return {(side.source, p) for side in sides for p in passages(side.text)}


def unreadable(evidence: Evidence) -> str:
    return f"could not be read: {evidence.location}"


def question(ruling: Ruling, fact_id: str) -> Question:
    """What the operator has to say next about a dispute that is not settled."""
    dispute, sides = ruling.dispute, ruling.dispute.sides
    about = f" about “{dispute.subject}”" if dispute.subject else ""
    unread = [side.source in dispute.unreadable for side in sides]
    shown = " ".join(
        f"{n}. {f'{side.source} {side.text}' if blind else f'“{_flat(side.text)}” ({side.source})'}"
        for n, (side, blind) in enumerate(zip(sides, unread, strict=True), start=1)
    )
    both, neither = ("Both are", "Neither is") if len(sides) == 2 else ("All are", "None is")
    if ruling.choice is not None:
        said = "These contradict each other" if all(unread) else f"{neither} right"
        text = f"{said}{about}: {shown} What holds instead? Say it in full."
        return Question(fact_id=fact_id, text=text, dispute=dispute, instead=True)
    picks = [f"“{n} is right.”" for n, blind in enumerate(unread, start=1) if not blind]
    if not any(unread):
        picks.append(f"“{both} right.”")
    text = (
        f"These statements disagree{about}: {shown} Which one is right? Answer just "
        f"{', '.join(picks)} or “{neither} right.” Any other answer leaves this open."
    )
    if any(unread):
        text += f" If it is one that could not be read, say “{neither} right.” and then what holds."
    return Question(fact_id=fact_id, text=text, dispute=dispute)


def decision(answer: Answer) -> tuple[Citation, ...] | None:
    """The statements that the reply says are right, or None when it does not decide.

    The reply is the number, the name or the full text of one statement, "both" or
    "neither", with or without "is right", and nothing else: a remark could take the
    choice back or narrow it down. A side that could not be read cannot be picked: nobody
    knows what it states. "Neither" decides as well, but not what holds instead.
    """
    if not answer.dispute or "?" in answer.text or "？" in answer.text:
        return None
    picked = _picked(answer.text, answer.dispute.sides)
    if picked and any(side.source in answer.dispute.unreadable for side in picked):
        return None
    ambiguous = picked and len(picked) > 1 and not _is(answer.text, _BOTH)
    return None if ambiguous else picked


def named_answers(brief: Brief) -> list[tuple[str, Answer]]:
    """Every answer, oldest first, with its source name. One that only repeats the last
    answer to the same question adds nothing and goes by the name of that one."""
    named: list[tuple[str, Answer]] = []
    latest: dict[tuple[object, ...], tuple[str, list[list[str]]]] = {}
    for number, answer in enumerate(brief.answers, start=1):
        about = (answer.fact_id, answer.dispute and answer.dispute.ref, answer.instead)
        reply = [words("" if answer.dispute else answer.question), words(answer.text)]
        name, before = latest.get(about, ("", None))
        if reply != before:
            name = f"answer-{number}"
        latest[about] = (name, reply)
        named.append((name, answer))
    return named


def to_confirm(brief: Brief, ruled: Iterable[Ruling]) -> dict[str, list[str]]:
    """The disputes with a decision, each with the later answers that could take it back:
    all that are not a mere decision themselves."""
    named = named_answers(brief)
    names = [name for name, _ in named]
    later = {}
    for ruling in ruled:
        if ruling.decided_in:
            start = len(names) - names[::-1].index(ruling.decided_in[-1])
            since = [name for name, answer in named[start:] if decision(answer) is None]
            if since:
                later[ruling.dispute.ref] = list(dict.fromkeys(since))
    return later


def _rule(dispute: Dispute, named: list[tuple[str, Answer]], doubted: int) -> Ruling:
    """What the answers say about it, the latest last."""
    blind = {side.source for side in dispute.sides} <= set(dispute.unreadable)
    undecided = Ruling(dispute, () if blind else None)
    ruling = undecided
    for number, (name, answer) in enumerate(named, start=1):
        if answer.dispute and answer.dispute.ref == dispute.ref:
            choice = decision(answer) if number > doubted else None
            if choice is not None and choice == ruling.choice:
                agreeing = dict.fromkeys((*ruling.decided_in, name))
                ruling = ruling._replace(decided_in=tuple(agreeing))
            elif choice is not None:
                ruling = Ruling(dispute, choice, (name,))
            elif (
                answer.instead
                and number > doubted
                and ruling.choice == ()
                and _picked(answer.text, dispute.sides) is None
                and not _WHICH_ONE.search(answer.text)
            ):
                ruling = Ruling(dispute, (), ruling.decided_in or (name,), name)
            else:
                ruling = undecided
        elif _takes_back(answer, dispute):
            ruling = undecided
    return ruling


def _takes_back(answer: Answer, dispute: Dispute) -> bool:
    """Whether the answer to another question speaks of which side is right. What it says
    about that is not judged here: the dispute is put again."""
    if answer.dispute:  # doubt about a choice is about that dispute only
        return False
    ids = [side.source for side in dispute.sides if side.source.startswith("evidence:")]
    names = [f" {' '.join(words(s.removeprefix('evidence:')))} " for s in ids]
    # The words that tell what the statements are about. Short ones occur everywhere.
    subject = {w for side in dispute.sides for w in words(side.text) if len(w) > 3}
    for said in passages(answer.text):
        about = not subject.isdisjoint(words(said)) or any(
            name in f" {' '.join(words(said))} " for name in names
        )
        if _WHICH_ONE.search(said) or (about and _VERDICT.search(said)):
            return True
    return False


def _completed(
    new: list[Dispute], brief: Brief, sources: Mapping[str, str], ruled: Collection[Ruling]
) -> list[Dispute]:
    """The disputes just found, with what only one of two contradicting pieces of evidence
    has left to say. By itself that contradicts nothing, but the operator has to see it."""
    before = [r.dispute for r in ruled if r.dispute.subject or r.settled]
    for sides in _marked(brief, _evidence(brief, sources)):
        rest = _unshown(sides, [*before, *new])
        if len({source for source, _ in rest}) == 1:
            for n, dispute in enumerate(new):
                if _sources_of(dispute.sides) == _sources_of(sides):
                    shown = rest | statements(dispute.sides)
                    more = tuple(_excerpt(side, shown) for side in sides)
                    new[n] = dispute.model_copy(update={"sides": more})
    return new


def _attached(
    ruled: list[Ruling], brief: Brief, reports: list[Report], needed: Mapping[str, list[str]]
) -> list[Ruling]:
    """Each dispute with every criterion that needs its decision: the one it was found under,
    and any that relies on a statement in it. Not one that has a dispute of its own about the
    statement, or whose own question the statement answers."""
    own: dict[str, Statements] = {}
    for name, answer in named_answers(brief):
        own.setdefault(answer.fact_id, set()).update((name, p) for p in passages(answer.text))
    for dispute in (r.dispute for r in ruled):
        for fact_id in dispute.criteria:
            own.setdefault(fact_id, set()).update(statements(dispute.sides))
    result = []
    for ruling in ruled:
        dispute, sources = ruling.dispute, _sources_of(ruling.dispute.sides)
        more = [
            r.criterion.id
            for r in reports
            if statements(dispute.sides) & (statements(r.cited) - own.get(r.criterion.id, set()))
            or (not dispute.criteria and r.named & sources)
        ]
        dispute = _needed_by(dispute, [*needed.get(dispute.ref, ()), *more])
        if not dispute.criteria:
            raise ValueError(f"it leaves out that {' and '.join(sorted(sources))} disagree")
        result.append(ruling._replace(dispute=dispute))
    return result


def _needed_by(dispute: Dispute, criteria: Iterable[str]) -> Dispute:
    every = tuple(dict.fromkeys((*dispute.criteria, *criteria)))
    return dispute.model_copy(update={"criteria": every})


def _sources_of(sides: Iterable[Citation]) -> set[str]:
    return {side.source for side in sides}


def overlap(one: Dispute, other: Dispute) -> bool:
    """Whether the same sources disagree in both, with a statement in common."""
    same = _sources_of(one.sides) == _sources_of(other.sides)
    return same and not statements(one.sides).isdisjoint(statements(other.sides))


def _sides(cited: Iterable[Citation], sources: Mapping[str, str]) -> tuple[Citation, ...]:
    """The statements of one conflict in a fixed order: one side for each source, or, when
    a source contradicts itself, one for each statement."""
    quoted = [statements([c]) for c in cited]
    names = {source for group in quoted for source, _ in group}
    groups = quoted if len(names) == 1 else [set().union(*quoted)]
    sides = {
        _excerpt(Citation(source=name, text=sources[name]), group)
        for name in names
        for group in groups
    }
    return tuple(sorted(sides, key=lambda side: (side.source, side.text)))


def _excerpt(side: Citation, shown: Statements) -> Citation:
    """The passages of a side that are in ``shown``, in the order of the text."""
    kept = [p for p in passages(side.text) if (side.source, p) in shown]
    return side.model_copy(update={"text": "\n\n".join(kept)})


def _marked(brief: Brief, evidence: Mapping[str, Citation]) -> list[tuple[Citation, ...]]:
    """Every two pieces of evidence that are marked as contradicting each other."""
    pairs = {tuple(sorted((e.id, other))) for e in brief.evidence for other in e.conflicts_with}
    return [tuple(evidence[name] for name in pair) for pair in sorted(pairs)]


def _unshown(sides: Iterable[Citation], disputes: Iterable[Dispute]) -> Statements:
    """What the sides say that no dispute between their sources has shown."""
    between = [d.sides for d in disputes if _sources_of(d.sides) == _sources_of(sides)]
    return statements(sides) - {shown for other in between for shown in statements(other)}


def _is(text: str, names: Iterable[str]) -> bool:
    """Whether ``text`` picks what one of ``names`` stands for, and says nothing else."""
    called = "|".join(re.escape(" ".join(words(name))) for name in names if words(name))
    return bool(re.fullmatch(_CHOICE.format(called), " ".join(words(text))))


def _picked(text: str, sides: tuple[Citation, ...]) -> tuple[Citation, ...] | None:
    """The sides that ``text`` could stand for, or None when it is not a mere choice."""
    if _is(text, _NEITHER):
        return ()
    if _is(text, _BOTH):
        return sides
    picked = []
    for n, side in enumerate(sides):
        names = [str(n + 1), side.text, side.source, side.source.removeprefix("evidence:")]
        if _is(text, [*names, *_ORDINALS[n : n + 1]]):
            picked.append(side)
    return tuple(picked) or None


def _evidence(brief: Brief, sources: Mapping[str, str]) -> dict[str, Citation]:
    return {
        e.id: Citation(
            source=f"evidence:{e.id}", text=sources.get(f"evidence:{e.id}", unreadable(e))
        )
        for e in brief.evidence
    }


def _flat(text: str) -> str:
    return " ".join(text.split())


__all__ = [
    "NEW",
    "Docket",
    "Report",
    "Ruling",
    "decision",
    "named_answers",
    "overlap",
    "passages",
    "question",
    "statements",
    "to_confirm",
    "unreadable",
    "words",
]

"""What the sources disagree about, and what the operator has decided about it.

One :class:`~models.Dispute` stands for one thing to decide. Its reference tells it apart,
not the documents or sentences it is in and not the wording of a question: the same two
sentences can disagree about several things, and an answer about one of them says nothing
about the others, or about what else the documents say.

Evidence can be marked as contradicting other evidence. What the two say is then in dispute
as a whole, until the model tells the separate things apart. And the model can report a
disagreement between any sources.

Where a dispute stands (:class:`Ruling`) is worked out from all answers, every time. A
reply decides when it picks a side and says nothing else (:func:`decision`), so nobody has
to list the ways to say "I don't know". Picking a side leads to what that side states. When
neither side is right, or none could be read, the operator is asked what holds instead.
Each statement that the answers leave unclear (:func:`unclear`) is then asked about by
itself, and the answer to that goes before the others.

The model judges free replies to those questions and possible later withdrawals.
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
_PICK = r"(?:the )?(?:{})(?: one)?"
_RIGHT = r" (?:is|are) (?:right|correct)"
_CHOICE = _PICK + rf"(?:{_RIGHT})?"
_ORDINALS = ("first", "second", "third")
_NUMBERED = re.compile(_PICK.format(r"\d+|" + "|".join(_ORDINALS)) + _RIGHT)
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
    instead: Citation | None = None
    """Proposed replacement. A free reply about one sentence still needs interpretation."""
    context: tuple[Citation, ...] = ()
    """What only one of the documents goes on to say. Shown, but not decided here."""

    @property
    def holds(self) -> tuple[Citation, ...]:
        """What is right, in the words of the sources or of the operator."""
        return self.choice or ((self.instead,) if self.instead else ())

    @property
    def rejects(self) -> set[str]:
        """Every other statement that the operator was shown."""
        return said(self.dispute.sides) - said(self.holds) if self.decided_in else set()

    def repeats_side(self, text: str) -> bool:
        """A choice made by copying a side can repeat passages later ruled out."""
        return bool(self.choice) and _is(text, (side.text for side in self.choice))

    def clarified(self, meaning: str | None) -> Ruling:
        """A citation alone cannot tell a confirmation from a replacement or a non-answer."""
        if not self.dispute.single or not self.instead or meaning == "replaced":
            return self
        if meaning == "confirmed":
            return Ruling(self.dispute, self.dispute.sides, (self.instead.source,))
        return Ruling(self.dispute, ())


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

    def asked(self, questions: Iterable[Question]) -> Docket:
        """Keep each clarification open even if the operator answers a different question first."""
        known = dict(self.known)
        for question in questions:
            if dispute := question.dispute:
                known[dispute.ref] = _needed_by(
                    known.get(dispute.ref, dispute), (question.fact_id,)
                )
        return Docket(known, self.doubted)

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
            if r.dispute.subject
            or r.dispute.single
            or r.holds
            or not any(_overlap(r.dispute, d) for d in apart)
        ]
        context = {}
        for sides in _marked(brief, evidence):
            between = _sources_of(sides)
            shown = [r.dispute for r in ruled if _sources_of(r.dispute.sides) == between]
            rest = statements(sides).difference(*(statements(d.sides) for d in shown))
            left = tuple(part for side in sides if (part := _excerpt(side, rest)).text)
            if len(left) == len(sides):
                blind = tuple(side.source for side in sides if side.source in unread)
                dispute = Dispute(sides=left, unreadable=blind)
                ruled.append(_rule(dispute, named, self.doubted.get(dispute.ref, 0)))
            else:
                context[between] = left
        return [r._replace(context=context.get(_sources_of(r.dispute.sides), ())) for r in ruled]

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
        new: dict[str, Dispute] = {}
        for report in (r for r in reports if r.status == "conflict"):
            ref, fact_id = report.dispute, report.criterion.id
            if ref in ("", NEW):
                sides = _sides(report.cited, sources)
                if len(sides) < 2:
                    continue  # nothing to choose from; the criterion stays open
                subject = f"{report.criterion.label}: {_flat(report.question)}"
                found = Dispute(subject=subject, sides=sides, criteria=(fact_id,))
                if found.ref not in ruled:
                    asked = (r.dispute for r in active if fact_id in r.dispute.criteria)
                    if ref != NEW and any(d.subject and _overlap(d, found) for d in asked):
                        raise ValueError(
                            f'it does not say if a dispute is known or "{NEW}": {subject}'
                        )
                    new[found.ref] = found
                    continue
                ref = found.ref
            elif ref in ruled and not statements(report.cited) <= statements(
                ruled[ref].dispute.sides
            ):
                raise ValueError(f"what it quotes is not in {ref}")
            needed.setdefault(ref, []).append(fact_id)
            if ref in ruled and ruled[ref].holds:
                doubted.add(ref)
        if unknown := (doubted | needed.keys()) - ruled.keys():
            raise ValueError(f"it names an unknown dispute: {', '.join(sorted(unknown))}")

        refused = {**self.doubted, **dict.fromkeys(doubted, len(brief.answers))}
        docket = Docket({**self.known, **new}, refused)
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


def said(cited: Iterable[Citation]) -> set[str]:
    """The passages, whoever says them: a rejected statement is no fact elsewhere either."""
    return {_words_of(p) for c in cited for p in passages(c.text)}


def without(wrong: set[str], cited: Iterable[Citation]) -> list[Citation]:
    """What is left of the citations, each one once."""
    left = []
    for c in dict.fromkeys(cited):
        if kept := [p for p in passages(c.text) if _words_of(p) not in wrong]:
            left.append(c.model_copy(update={"text": "\n\n".join(kept)}))
    return left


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
        found = "These contradict each other" if all(unread) else f"{neither} right"
        if dispute.single:
            found = "You rejected this statement"
        text = f"{found}{about}: {shown} What holds instead? Say it in full."
        if dispute.single and not ruling.decided_in:
            text = f"Your answers leave this unclear: {shown} What holds? Answer just "
            text += "“1 is right.”, or say it in full."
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
    if ruling.context:
        more = " ".join(f"“{_flat(c.text)}” ({c.source})" for c in ruling.context)
        text += f" Not decided here: {more}"
    return Question(fact_id=fact_id, text=text, dispute=dispute)


def decision(answer: Answer) -> tuple[Citation, ...] | None:
    """Only a plain choice of readable sides counts. Neither returns (), indecision None."""
    if not answer.dispute or re.search("[?？]", answer.text):
        return None
    picked = _picked(answer.text, answer.dispute.sides)
    if picked and any(side.source in answer.dispute.unreadable for side in picked):
        return None
    ambiguous = picked and (len(picked) > 1) != _is(answer.text, _BOTH)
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
    """Later replies that could retract a decision, including choices against prior words."""
    named = named_answers(brief)
    names = [name for name, _ in named]
    later = {}
    for ruling in ruled:
        if ruling.decided_in:
            start = len(names) - names[::-1].index(ruling.decided_in[-1])
            since = [
                name
                for name, answer in named[start:]
                if decision(answer) is None or (ruling.instead and answer.dispute.single)
            ]
            if since:
                later[ruling.dispute.ref] = list(dict.fromkeys(since))
    return later


def overruling(ruling: Ruling, ruled: Iterable[Ruling]) -> list[Ruling]:
    """Decisions that narrow a choice, and every question about one of its statements."""
    mine = said(ruling.holds)
    shown = mine | said(ruling.dispute.sides)
    broad = not (ruling.dispute.subject or ruling.dispute.single or ruling.instead)
    return [
        other
        for other in ruled
        if (other.dispute.single and said(other.dispute.sides) & shown)
        or (broad and other.dispute.subject and other.rejects & mine)
    ]


def unclear(needed: list[Ruling], ruled: list[Ruling], cited: list[Citation]) -> list[Citation]:
    """Clashing choices and partial claims on rejected documents, one sentence at a time."""
    claimed, quoted = said(cited), statements(cited)
    accepted = said(c for r in needed for c in r.holds)
    singles = [r for r in ruled if r.dispute.single]
    explicit = said(c for r in ruled if r.instead or r.dispute.single for c in r.holds)
    pending = said(s for r in singles if not r.decided_in for s in r.dispute.sides)
    dropped = pending | {p for r in singles for p in r.rejects}
    doubt: set[str] = set()
    for r in needed:
        if not r.holds:
            continue
        mine = said(r.holds).difference(*(o.rejects for o in overruling(r, ruled)))
        for other in ruled:
            d = other.dispute
            if d.single:
                continue
            clash = mine & other.rejects
            if d.subject:
                if d.subject == r.dispute.subject or not r.dispute.subject:
                    doubt |= clash if said(other.holds) - dropped else clash - explicit
            elif not r.dispute.subject or r.instead or not _overlap(d, r.dispute):
                doubt |= clash - explicit
        if not (r.dispute.subject or r.dispute.single):
            # A quote of the entire rejected side identifies no particular exception.
            lost = {s for s in statements(r.dispute.sides) if _words_of(s[1]) in r.rejects}
            if not lost <= quoted:
                doubt |= r.rejects & claimed - accepted - dropped
    parts = {
        _words_of(p): Citation(source=side.source, text=p)
        for r in needed
        for side in (*r.dispute.sides, *r.holds)
        for p in passages(side.text)
    }
    return [c for p, c in parts.items() if p in doubt - pending]


def _rule(dispute: Dispute, named: list[tuple[str, Answer]], doubted: int) -> Ruling:
    """What the answers say about it, the latest last."""
    blind = {side.source for side in dispute.sides} <= set(dispute.unreadable)
    undecided = Ruling(dispute, () if blind or dispute.single else None)
    ruling = undecided
    for number, (name, answer) in enumerate(named, start=1):
        if answer.dispute and answer.dispute.ref == dispute.ref:
            choice = decision(answer) if number > doubted else None
            if choice is not None:
                agrees = choice == ruling.choice and not ruling.instead
                prior = ruling.decided_in if agrees else ()
                ruling = Ruling(dispute, choice, tuple(dict.fromkeys((*prior, name))))
            elif (
                answer.instead
                and number > doubted
                and ruling.choice is not None
                and _picked(answer.text, dispute.sides) is None
                and not _NUMBERED.fullmatch(_words_of(answer.text))
                and not _WHICH_ONE.search(answer.text)
                and not re.search("[?？]", answer.text)
            ):
                # A "neither" before it still stands. Other words of the operator are replaced.
                old = {c.source for c in ruling.holds}
                before = () if ruling.choice else (n for n in ruling.decided_in if n not in old)
                instead = Citation(source=name, text=answer.text)
                ruling = Ruling(dispute, (), tuple(before) or (name,), instead)
            else:
                ruling = undecided
        elif _takes_back(answer, ruling):
            ruling = undecided
    return ruling


def _takes_back(answer: Answer, ruling: Ruling) -> bool:
    """Reopen a decision if a later answer contradicts it or calls it into question."""
    dispute = ruling.dispute
    if answer.dispute:
        if not (ruling.instead or dispute.single):
            return False
        choice = decision(answer)
        later = (
            said(choice) if choice is not None else {_words_of(p) for p in passages(answer.text)}
        )
        rejected = said(answer.dispute.sides) - later if choice is not None else set()
        return bool(rejected & said(ruling.holds) or (dispute.single and ruling.rejects & later))
    ids = [side.source for side in dispute.sides if side.source.startswith("evidence:")]
    names = [f" {' '.join(words(s.removeprefix('evidence:')))} " for s in ids]
    for remark in passages(answer.text):
        about = not _topic(dispute.sides).isdisjoint(words(remark)) or any(
            name in f" {_words_of(remark)} " for name in names
        )
        if _WHICH_ONE.search(remark) or (about and _VERDICT.search(remark)):
            return True
    return False


def _attached(
    ruled: list[Ruling], brief: Brief, reports: list[Report], needed: Mapping[str, list[str]]
) -> list[Ruling]:
    """Each dispute with every criterion that needs its decision: the one it was found under,
    and any that relies on a statement in it. Only a specific subject can distinguish
    independent uses of the same sentence. An earlier broad decision cannot."""
    own: dict[str, Statements] = {}
    for name, answer in named_answers(brief):
        own.setdefault(answer.fact_id, set()).update((name, p) for p in passages(answer.text))
    for dispute in (r.dispute for r in ruled if r.dispute.subject):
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


def _sources_of(sides: Iterable[Citation]) -> frozenset[str]:
    return frozenset(side.source for side in sides)


def _overlap(one: Dispute, other: Dispute) -> bool:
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


def _topic(cited: Iterable[Citation]) -> set[str]:
    """The words that tell what it is about. Short ones occur everywhere."""
    return {w for c in cited for w in words(c.text) if len(w) > 3}


def _words_of(passage: str) -> str:
    return " ".join(words(passage))


def _flat(text: str) -> str:
    return " ".join(text.split())


__all__ = [
    "NEW",
    "Docket",
    "Report",
    "Ruling",
    "decision",
    "named_answers",
    "overruling",
    "passages",
    "question",
    "said",
    "statements",
    "to_confirm",
    "unclear",
    "unreadable",
    "without",
    "words",
]

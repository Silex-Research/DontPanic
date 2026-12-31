"""What the sources disagree about, and whether the operator has decided it.

A dispute is one question to the operator: a :class:`~models.Question` with the
statements that disagree in ``conflict``. The statements tell it apart, not the
documents they are in: two documents can disagree about several things, and an answer
about one of them says nothing about the others.

A dispute that was put to the operator stays known for as long as its statements stand.
It is closed only while the latest reply to that very question decides it. A reply
decides when it picks a side and says nothing else (:func:`decision`). Everything else
leaves the dispute open, so nobody has to list the ways to say "I don't know".

Whether something the operator said later takes a decision back is a matter of meaning.
The model has to say so for each decision (:func:`to_confirm`); it cannot pass over it.

Which of two pieces of evidence is right does not depend on the criterion, so one answer
holds for all of them. Other disputes belong to the criterion they were found under.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping

from dontpanic_orchestrate.intake.models import Answer, Brief, Citation, Evidence, Question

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

Known = dict[Question, tuple[str, ...]]
"""Disputes, each with the source names of the answers that decide it. None: it is open."""


def words(text: str) -> list[str]:
    # NFC: text copied from a PDF may spell an accented letter as two characters.
    return [w.casefold() for w in _WORD.findall(unicodedata.normalize("NFC", text))]


def passages(text: str) -> list[str]:
    """The sentences, list items and paragraphs of a text, each as it is written."""
    return [p.strip() for p in _PASSAGE_END.split(text) if words(p)]


def unreadable(evidence: Evidence) -> str:
    return f"could not be read: {evidence.location}"


def question(fact_id: str, sides: tuple[Citation, ...], about: str = "") -> Question:
    """Asks the operator to decide between ``sides``. ``about`` is only needed when the
    same statements are in dispute for more than one reason."""
    shown = [f"{n}. “{_flat(side.text)}” ({side.source})" for n, side in enumerate(sides, start=1)]
    picks = "".join(f"“{n} is right.”, " for n in range(1, len(sides) + 1))
    both, neither = ("Both are", "Neither is") if len(sides) == 2 else ("All are", "None is")
    text = (
        f"These statements disagree{f' about “{_flat(about)}”' if about else ''}: "
        f"{' '.join(shown)} Which one is right? Answer just {picks}“{both} right.” or "
        f"“{neither} right.” Any other answer leaves this open."
    )
    return Question(fact_id=fact_id, text=text, conflict=sides)


def decision(answer: Answer) -> tuple[Citation, ...] | None:
    """The statements that the reply says are right, or None when it does not decide.

    The reply is the number, the name or the full text of one statement, "both" or
    "neither", with or without "is right", and nothing else: a remark could take the
    choice back or narrow it down. "Neither" decides as well, but then nobody has said
    yet what holds.
    """
    if not answer.conflict or "?" in answer.text or "？" in answer.text:
        return None
    return () if _is(answer.text, _NEITHER) else _choice(answer.text, answer.conflict)


def named_answers(brief: Brief) -> list[tuple[str, Answer]]:
    """Every answer, oldest first, with its source name. One that only repeats the last
    answer to the same question adds nothing and goes by the name of that one."""
    named: list[tuple[str, Answer]] = []
    latest: dict[tuple[object, ...], tuple[str, list[list[str]]]] = {}
    for number, answer in enumerate(brief.answers, start=1):
        about = (answer.fact_id, answer.conflict, answer.question if answer.conflict else "")
        reply = [words(answer.question), words(answer.text)]
        name, before = latest.get(about, ("", None))
        if reply != before:
            name = f"answer-{number}"
        latest[about] = (name, reply)
        named.append((name, answer))
    return named


def known(brief: Brief, sources: Mapping[str, str], put: Mapping[Question, int]) -> Known:
    """Every dispute that was put to the operator and whose statements all still stand.

    ``put`` holds the disputes a checker remembers, and how many answers there were when
    the model last found each undecided: only a later one closes it. A dispute that was
    answered is in the brief as well.
    """
    named = named_answers(brief)
    answered = {
        Question(fact_id=a.fact_id, text=a.question, conflict=a.conflict): 0
        for a in brief.answers
        if a.conflict
    }
    evidence = {side.source: side.text for side in _evidence(brief).values()}
    stated = {name: set(passages(text)) for name, text in (evidence | dict(sources)).items()}
    return {
        dispute: _decided_by(dispute, after, named)
        for dispute, after in (answered | dict(put)).items()
        if all(set(passages(s.text)) <= stated.get(s.source, set()) for s in dispute.conflict)
    }


def to_confirm(brief: Brief, sources: Mapping[str, str]) -> dict[str, list[str]]:
    """The answers that decide a dispute, each with the later ones that could take that
    back: all that are not a mere decision themselves."""
    named = named_answers(brief)
    names = [name for name, _ in named]
    later = {}
    for decided_by in filter(None, known(brief, sources, {}).values()):
        start = len(names) - names[::-1].index(decided_by[-1])
        since = [name for name, answer in named[start:] if decision(answer) is None]
        if since:
            later[decided_by[-1]] = list(dict.fromkeys(since))
    return later


def told_apart(disputes: Known, put: Mapping[Question, int]) -> Known:
    """Without the open ones that ask about several things at once, where narrower ones ask
    about each. Narrower ones that were decided before do not count: the model has doubted
    those decisions since."""

    def narrower(than: Question) -> list[Question]:
        whole = _statements(than.conflict)
        between = sources_of(than.conflict)
        return [
            d
            for d in disputes
            if sources_of(d.conflict) == between
            and _statements(d.conflict) < whole
            and (not disputes[d] or put.get(d, 0) >= put.get(than, 0))
        ]

    return {
        d: decided_by
        for d, decided_by in disputes.items()
        if decided_by or len(sources_of(d.conflict)) == 1 or _rest(d.conflict, narrower(d))
    }


def not_put(brief: Brief, disputes: Iterable[Question] = ()) -> list[tuple[Citation, ...]]:
    """For every two pieces of evidence that contradict each other, what they say that none
    of ``disputes`` between the two has shown."""
    evidence = _evidence(brief)
    pairs = {tuple(sorted((e.id, other))) for e in brief.evidence for other in e.conflicts_with}
    sides = [tuple(evidence[name] for name in pair) for pair in sorted(pairs)]
    return [rest for pair in sides if (rest := _rest(pair, disputes))]


def concerns(dispute: Question, fact_id: str) -> bool:
    """Which piece of evidence is right matters to every criterion."""
    sources = sources_of(dispute.conflict)
    return dispute.fact_id == fact_id or all(s.startswith("evidence:") for s in sources)


def replies_to(answer: Answer, dispute: Question) -> bool:
    """Whether ``dispute`` is what the operator was asked when giving this answer."""
    asked = (answer.question, answer.conflict) == (dispute.text, dispute.conflict)
    return asked and concerns(dispute, answer.fact_id)


def sources_of(sides: Iterable[Citation]) -> set[str]:
    return {side.source for side in sides}


def _statements(sides: Iterable[Citation]) -> set[tuple[str, str]]:
    return {(side.source, p) for side in sides for p in passages(side.text)}


def _rest(sides: tuple[Citation, ...], disputes: Iterable[Question]) -> tuple[Citation, ...]:
    """What ``sides`` say that no dispute between their sources has shown. Nothing when only
    one of them has more to say: there is nothing left that it contradicts."""
    between = [d.conflict for d in disputes if sources_of(d.conflict) == sources_of(sides)]
    shown = {statement for conflict in between for statement in _statements(conflict)}
    rest = [[p for p in passages(s.text) if (s.source, p) not in shown] for s in sides]
    if not all(rest):
        return ()
    return tuple(joined(s.source, more) for s, more in zip(sides, rest, strict=True))


def joined(source: str, statements: Iterable[str]) -> Citation:
    """Several passages of one source as one side."""
    return Citation(source=source, text="\n\n".join(statements))


def shares(one: Citation, other: Citation) -> bool:
    """Whether both have a statement of the same source in common."""
    return not _statements([one]).isdisjoint(_statements([other]))


def _is(text: str, names: Iterable[str]) -> bool:
    """Whether ``text`` picks what one of ``names`` stands for, and says nothing else."""
    called = "|".join(re.escape(" ".join(words(name))) for name in names if words(name))
    return bool(re.fullmatch(_CHOICE.format(called), " ".join(words(text))))


def _choice(text: str, sides: tuple[Citation, ...]) -> tuple[Citation, ...] | None:
    """What ``text`` picks, if it is nothing but a choice of one of ``sides`` or of all."""
    if _is(text, _BOTH):
        return sides
    picked = []
    for n, side in enumerate(sides):
        names = [str(n + 1), side.text, side.source, side.source.removeprefix("evidence:")]
        if _is(text, [*names, *_ORDINALS[n : n + 1]]):
            picked.append(side)
    return tuple(picked) if len(picked) == 1 else None


def _decided_by(dispute: Question, after: int, named: list[tuple[str, Answer]]) -> tuple[str, ...]:
    """The answers that decide it now: the latest, and those before it that agree."""
    names: list[str] = []
    last = None
    for number, (name, answer) in enumerate(named, start=1):
        if replies_to(answer, dispute):
            chosen = decision(answer) if number > after else None
            names = [*names, name] if chosen == last else [name]
            last = chosen
        elif not answer.conflict and _comes_back(answer.text, dispute):
            last = None
    return tuple(dict.fromkeys(names)) if last is not None else ()


def _comes_back(text: str, dispute: Question) -> bool:
    """Whether the answer to another question speaks of which side is right. What it says
    about that is not judged here: the dispute is put again."""
    ids = [s for s in sources_of(dispute.conflict) if s.startswith("evidence:")]
    names = [f" {' '.join(words(s.removeprefix('evidence:')))} " for s in ids]
    subject = _subject(dispute.conflict)
    for said in passages(text):
        about = not subject.isdisjoint(words(said)) or any(
            name in f" {' '.join(words(said))} " for name in names
        )
        if _WHICH_ONE.search(said) or (about and _VERDICT.search(said)):
            return True
    return False


def _subject(sides: Iterable[Citation]) -> set[str]:
    """The words that tell what the statements are about. Short ones occur everywhere."""
    return {w for side in sides for w in words(side.text) if len(w) > 3}


def _evidence(brief: Brief) -> dict[str, Citation]:
    return {
        e.id: Citation(
            source=f"evidence:{e.id}", text=e.text if words(e.text or "") else unreadable(e)
        )
        for e in brief.evidence
    }


def _flat(text: str) -> str:
    return " ".join(text.split())


__all__ = [
    "Known",
    "concerns",
    "decision",
    "joined",
    "known",
    "named_answers",
    "not_put",
    "passages",
    "question",
    "replies_to",
    "shares",
    "sources_of",
    "to_confirm",
    "told_apart",
    "unreadable",
    "words",
]

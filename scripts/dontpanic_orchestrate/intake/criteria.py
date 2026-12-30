"""What a request must state before planning starts, for each type of request.

``docs/PRODUCT.md`` ("What 'Sufficient Enough' Means") is the same list for
people. A test compares the two, so change both together.
"""

from __future__ import annotations

from typing import NamedTuple

from dontpanic_orchestrate.intake.models import IntakeType


class Criterion(NamedTuple):
    id: str
    label: str
    needs: str
    question: str
    """Asked when the model supplies no question of its own."""
    only_when: str = ""
    """The condition under which it applies. Empty: always."""


COMMON: tuple[Criterion, ...] = (
    Criterion(
        "project",
        "project",
        "the project or repository the work belongs to",
        "Which project is this for?",
    ),
    Criterion(
        "outcome",
        "desired outcome",
        "what is true for the user or operator when the work is done",
        "What should be true when this is done?",
    ),
    Criterion(
        "surface",
        "target surface",
        "the app, screen, API, command or system that changes",
        "Which app, screen, API, command or system changes?",
    ),
    Criterion(
        "constraints",
        "constraints",
        "limits the work must respect, such as time, technology, privacy or cost, "
        "or that there are none",
        "What limits must the work respect? If there are none, say so.",
    ),
    Criterion(
        "acceptance",
        "acceptance criteria",
        "checks that tell done from not done",
        "Which checks will show that this is done?",
    ),
    Criterion(
        "risk",
        "risk level",
        "how bad a mistake would be, and whether production data, money or security is involved",
        "How bad would a mistake be? Is production data, money or security involved?",
    ),
    Criterion(
        "evidence",
        "evidence needed",
        "the proof required before sign-off, such as tests, screenshots or logs",
        "What proof do you want before sign-off: tests, screenshots, logs?",
    ),
    Criterion(
        "scope",
        "what is out of scope",
        "what this work must not include",
        "What is out of scope?",
    ),
)

_PRD = (
    Criterion("persona", "user / persona", "who will use it", "Who will use this?"),
    Criterion(
        "problem",
        "problem",
        "what goes wrong or is not possible for that user today",
        "What problem does the user have today?",
    ),
    Criterion(
        "behavior",
        "desired behavior",
        "what the user can do and how the product responds",
        "What can the user do, and how does the product respond?",
    ),
    Criterion(
        "release",
        "MVP or parity claim",
        "what the first release includes, or which product it must match",
        "What must the first release include, or which product must it match?",
    ),
    Criterion(
        "examples",
        "acceptance examples",
        "at least one concrete situation with its expected result",
        "Can you give a concrete example: a situation and the expected result?",
    ),
    Criterion(
        "ux",
        "UX references if user-facing",
        "designs, screens or products to follow",
        "Which designs, screens or products should it follow?",
        only_when="the work changes something a user sees",
    ),
    Criterion(
        "rollout",
        "rollout constraints",
        "who gets it and when, or that there are no restrictions",
        "Who gets this first, and when? If there are no restrictions, say so.",
    ),
)

_ISSUE = (
    Criterion("symptom", "symptom", "what actually happens", "What actually happens?"),
    Criterion(
        "expected",
        "expected behavior",
        "what should happen instead",
        "What should happen instead?",
    ),
    Criterion(
        "environment",
        "environment",
        "where it happens: production, staging or local, with version or device if known",
        "Where does it happen: production, staging or local? Which version or device?",
    ),
    Criterion(
        "logs",
        "logs / examples",
        "an error message, a log excerpt or an example that shows it",
        "Do you have an error message, a log excerpt or an example that shows it?",
    ),
    Criterion(
        "blast_radius",
        "blast radius",
        "who and what is affected",
        "Who and what is affected?",
    ),
    Criterion(
        "urgency",
        "urgency",
        "how soon it must be fixed",
        "How soon must this be fixed?",
    ),
    Criterion(
        "permission",
        "permission to inspect relevant data / logs",
        "which data and logs may be read, or that none may be",
        "Which data and logs may be read to investigate this?",
    ),
)

_FEATURE = (
    Criterion("users", "users", "who will use it", "Who will use this?"),
    Criterion(
        "journey",
        "user journey",
        "the steps the user takes from start to result",
        "Which steps does the user take, from start to result?",
    ),
    Criterion(
        "behavior_tests",
        "a test for each requested behavior",
        "every requested behavior, each with what to do and what must happen",
        "For each behavior you want: what do we do to test it, and what must happen?",
    ),
    Criterion(
        "limits",
        "limits",
        "what the feature allows and refuses, such as sizes, counts or permissions, "
        "or that there are none",
        "What must the feature refuse or cap? If nothing, say so.",
    ),
    Criterion(
        "dependencies",
        "dependencies",
        "the services, data or other work it relies on, or that there are none",
        "Which services, data or other work does this rely on? If none, say so.",
    ),
)

_PARITY = (
    Criterion(
        "source_platform",
        "source platform",
        "the platform to match",
        "Which platform do we match?",
    ),
    Criterion(
        "target_platform",
        "target platform",
        "the platform that must catch up",
        "Which platform must catch up?",
    ),
    Criterion(
        "dimensions",
        "parity dimensions",
        "what must match, such as features, data, layout or performance",
        "What must match: features, data, layout, performance?",
    ),
    Criterion(
        "differences",
        "acceptable differences",
        "what may differ, or that nothing may",
        "What may differ between the two? If nothing, say so.",
    ),
    Criterion(
        "flows",
        "priority flows",
        "the user flows to match first",
        "Which user flows matter most?",
    ),
    Criterion(
        "qa",
        "QA evidence",
        "the proof to collect from both platforms for each flow",
        "What proof do you want from both platforms for each flow?",
    ),
)

RUBRICS: dict[IntakeType, tuple[Criterion, ...]] = {
    "prd": COMMON + _PRD,
    "issue": COMMON + _ISSUE,
    "feature": COMMON + _FEATURE,
    "parity": COMMON + _PARITY,
}

__all__ = ["COMMON", "RUBRICS", "Criterion"]

"""The renderer every intake type shares: a draft plan as values, then as files.

A :class:`Draft` is made of the plan and feature models that ``plan_loader`` reads, so
nothing here describes a plan a second time. :func:`write` puts it in the layout of
``docs/AUTHORING_PLANS.md``.

A draft starts nothing. Its status is ``draft``, it declares the ``pre_impl`` gate and
none of its features has passed. Locking, approving and dispatching it stay separate
steps that the operator takes.
"""

from __future__ import annotations

import json
import re
import tempfile
import unicodedata
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from dontpanic_orchestrate import plan_loader
from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models.decisions_model import Decision
from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models.features_model import (
    Feature,
    Features,
)
from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models.plan_model import (
    HumanGate,
    Plan,
    Status,
)
from dontpanic_orchestrate.plan_target import PROD_REQUIRED_GATES, TARGET_PROJECT_NONE_SENTINEL

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Section(NamedTuple):
    """One ``##`` section of plan.md."""

    heading: str
    text: str
    """Markdown. Text that somebody else wrote goes through :func:`quote` first."""


class Decided(NamedTuple):
    """One line of decisions.jsonl. It gets its number when the draft is rendered."""

    question: str
    answer: str
    rationale: str = ""


class Draft(BaseModel):
    """Everything in a new plan directory."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    plan: Plan
    sections: tuple[Section, ...]
    features: tuple[Feature, ...] = Field(min_length=1)
    decisions: tuple[Decided, ...] = ()
    target_env: Literal["dev", "staging", "prod"] = "dev"
    target_project: Text = TARGET_PROJECT_NONE_SENTINEL

    @model_validator(mode="after")
    def _starts_nothing(self) -> Draft:
        if self.plan.status is not Status.draft:
            raise ValueError("the status of a draft must be draft")
        if HumanGate.pre_impl not in (self.plan.human_gates or []):
            raise ValueError("a draft must declare the pre_impl gate")
        if any(feature.passes for feature in self.features):
            raise ValueError("no feature of a draft may be marked as passed")
        return self


def new_plan_id(plans_dir: Path, day: date, plan_type: str, title: str) -> str:
    """The next free plan id of ``day`` in ``plans_dir``, which need not exist yet."""
    numbers = [
        int(match[1])
        for path in Path(plans_dir).glob(f"{day}-*")
        if (match := re.match(r"-(\d{3})-", path.name[10:]))
    ]
    plain = unicodedata.normalize("NFKD", title.casefold()).encode("ascii", "ignore").decode()
    words = "-".join(re.findall(r"[a-z0-9]+", plain))
    slug = words[:60].strip("-") or "untitled"
    return f"{day}-{max(numbers, default=0) + 1:03d}-{plan_type}-{slug}"


def quote(text: str) -> str:
    """``text`` as a Markdown quote. Its headings and lists stay inside the quote."""
    return "\n".join(f"> {line}".rstrip() for line in text.splitlines())


def render(draft: Draft) -> dict[str, str]:
    """The files of the plan directory, by name."""
    plan = draft.plan
    target = {"target_env": draft.target_env, "target_project": draft.target_project}
    # Target comes first: the loader reads the first section of that name.
    sections = (Section("Target", f"```yaml\n{_yaml(target)}```"), *draft.sections)
    front_matter = _yaml(plan.model_dump(mode="json", exclude_none=True))
    body = "\n\n".join(f"## {s.heading}\n\n{s.text}" for s in sections)
    features = Features(task_id=plan.id, schema_version="1.0", features=list(draft.features))
    decisions = [
        Decision(
            id=f"D{number:03d}",
            date=plan.date,
            status="resolved",
            question=decided.question,
            answer=decided.answer,
            **({"rationale": decided.rationale} if decided.rationale else {}),
        )
        for number, decided in enumerate(draft.decisions, start=1)
    ]
    return {
        "plan.md": f"---\n{front_matter}---\n\n{body}\n",
        "features.json": _json(features, indent=2),
        "decisions.jsonl": "".join(map(_json, decisions)),
    }


def write(draft: Draft, plans_dir: Path) -> Path:
    """Write the draft as a new directory in ``plans_dir`` and return its path.

    The directory appears complete and accepted by ``plan_loader.load()``, or not at
    all. A plan that exists is never changed: FileExistsError. Gates that the project
    requires for the target are added to those of the draft.
    """
    plan_dir = Path(plans_dir) / draft.plan.id
    if plan_dir.exists():
        raise FileExistsError(f"there is a plan already: {plan_dir}")
    files = render(_with_required_gates(draft, plan_dir))
    plan_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".draft-", dir=plan_dir.parent) as scratch:
        new = Path(scratch) / plan_dir.name
        for folder in ("audit", "evidence"):
            (new / folder).mkdir(parents=True)
        for name, text in files.items():
            (new / name).write_text(text, encoding="utf-8", newline="\n")
        plan_loader.load(new)
        new.rename(plan_dir)
    return plan_dir


def _with_required_gates(draft: Draft, plan_dir: Path) -> Draft:
    """The loader refuses a plan without the gates that ``environments.json`` lists for
    its target. Adding one only means one more approval."""
    required = plan_loader._registry_required_gates(plan_dir, draft.target_env)
    if required is None:
        required = PROD_REQUIRED_GATES if draft.target_env == "prod" else ()
    gates = [*(draft.plan.human_gates or []), *map(HumanGate, required)]
    plan = draft.plan.model_copy(update={"human_gates": list(dict.fromkeys(gates))})
    return draft.model_copy(update={"plan": plan})


class _Dumper(yaml.SafeDumper):
    """Writes text of several lines as a block, the way people write it."""


def _represent_text(dumper: yaml.SafeDumper, text: str) -> yaml.ScalarNode:
    # In other styles, U+0085 would come back as a line feed.
    escape = "---" in text or "\x85" in text
    style = '"' if escape else "|" if "\n" in text else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", text, style=style)


_Dumper.add_representer(str, _represent_text)


def _yaml(fields: dict[str, Any]) -> str:
    text = yaml.dump(fields, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=88)
    # Readers cut the front matter at the next "---", also inside a value. Such a value
    # is in double quotes (see above), where a dash can be written as an escape.
    return text.replace("---", r"\x2d\x2d\x2d")


def _json(model: BaseModel, indent: int | None = None) -> str:
    fields = model.model_dump(mode="json", exclude_none=True)
    return json.dumps(fields, ensure_ascii=False, indent=indent) + "\n"


__all__ = ["Decided", "Draft", "Section", "Text", "new_plan_id", "quote", "render", "write"]

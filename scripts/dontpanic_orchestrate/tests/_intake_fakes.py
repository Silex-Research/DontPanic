"""A fake model for the intake tests, reached the way a real one is.

It is registered as a harness and named by a worker profile, so a test goes
through config, role gates, executor and breaker. It judges honestly: a criterion
is met when a source states it. Tests override single claims to make it lie.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from dontpanic_orchestrate import global_config
from dontpanic_orchestrate.config.limits import UsageSnapshot
from dontpanic_orchestrate.executors import AGENT_REGISTRY
from dontpanic_orchestrate.executors.base import BaseExecutor, DispatchResult, DispatchTask
from dontpanic_orchestrate.intake.budget import IntakeBudget
from dontpanic_orchestrate.intake.criteria import RUBRICS
from dontpanic_orchestrate.intake.models import Assessment, Brief

MODEL = "fake-model-1"
NO_ANSWER = "no idea"

STATED = {
    "project": "spindine, the date planning app",
    "outcome": "couples leave with one agreed place",
    "surface": "the Discovery screen of the iOS app",
    "constraints": "must work offline and add no paid service",
    "acceptance": "a pick appears within two seconds in the device test",
    "risk": "low, no payment or production data is touched",
    "evidence": "device test log and two screenshots",
    "scope": "restaurant booking is not part of this",
    "persona": "couples planning a first date",
    "problem": "they scroll for twenty minutes and give up",
    "behavior": "tapping Spin shows one place with a reason",
    "release": "the first release covers one city",
    "examples": "given ten saved places, one spin returns one of them",
    "ux": "follow the approved Discovery mockup",
    "rollout": "staff first, everybody a week later",
    "symptom": "the spinner never stops after a tap",
    "expected": "a place appears within two seconds",
    "environment": "production, version 2.5 on iOS 27",
    "logs": "ERROR discovery timeout after 30s",
    "blast_radius": "every user in one city, about 400 people",
    "urgency": "before the weekend",
    "permission": "Crashlytics may be read, user messages may not",
    "users": "couples who already have an account",
    "journey": "open Discovery, tap Spin, read the place, accept it",
    "behavior_tests": "tap Spin with ten saved places, one of them must appear",
    "limits": "at most twenty spins a day for each couple",
    "dependencies": "the saved places API",
    "source_platform": "the iOS app, version 2.5",
    "target_platform": "the Android app",
    "dimensions": "features and data, not layout",
    "differences": "system share sheet may differ",
    "flows": "Discovery to History",
    "qa": "paired recordings from both apps",
}


def brief_text(kind: str, *omit: str) -> str:
    """A request of this kind that states every criterion except ``omit``."""
    return "\n".join(f"- {c.id}: {STATED[c.id]}" for c in RUBRICS[kind] if c.id not in omit)


def section(prompt: str, name: str) -> Any:
    """The JSON under one heading of the prompt."""
    return json.JSONDecoder().raw_decode(prompt.split(f"\n{name}", 1)[1].split("\n", 1)[1])[0]


class FakeModel(BaseExecutor):
    agent_name = "fake"
    usage_reported = frozenset({"tokens", "spend"})

    def __init__(self) -> None:
        self.tasks: list[DispatchTask] = []
        self.claims: dict[str, dict[str, Any] | list[dict[str, Any]]] = {}
        """Claims to make instead of the honest ones, by criterion. A list: several."""
        self.confirms: str | dict[str, str] | None = None
        """What to say by reference or for every decision: "stands" or "withdrawn". A test
        has to choose: the fake cannot tell, and with None it leaves them out."""
        self.means: str | Callable[[str, str], str] | None = None
        """The same for a reply in the operator's own words: "confirmed", "replaced" or
        "open", or a function of the statement and the reply that returns one of them."""
        self.reply: str | Callable[[str], str] = self.judge
        self.quota: dict[str, Any] = {"tokens_in": 900, "tokens_out": 100, "cost_usd": 0.1}
        self.error: str | None = None
        self.available = True

    def is_available(self) -> bool:
        return self.available

    def dispatch(self, task: DispatchTask) -> DispatchResult:
        self.tasks.append(task)
        prompt = task.extra_context["prompt_override"]
        text = "" if self.error else self.reply(prompt) if callable(self.reply) else self.reply
        return DispatchResult(
            agent=self.agent_name,
            agent_role=task.agent_role,
            iteration=0,
            started_at="",
            completed_at="",
            success=not self.error,
            summary=text,
            raw_response=text,
            error=self.error,
            quota_consumed=self.quota,
        )

    def judge(self, prompt: str) -> str:
        """Every criterion, judged by whether a source has a line for it. The wording
        of a question changes with every call."""
        sources = section(prompt, "SOURCES")
        claims = []
        for criterion in section(prompt, "CRITERIA"):
            fact = criterion["id"]
            lines = [
                {"source": s["source"], "quote": line}
                for s in sources
                for line in s["text"].splitlines()
                if line.startswith(f"- {fact}:") or (s.get("answers") == fact and line != NO_ANSWER)
            ]
            honest = {"id": fact, "status": "met", "citations": lines}
            if not lines:
                wording = ("What is the {}?", "Please describe the {}.", "Tell me about the {}.")
                question = wording[len(self.tasks) % 3].format(fact)
                honest = {"id": fact, "status": "missing", "question": question}
            made = self.claims.get(fact, honest)
            claims += [{"id": fact} | c for c in (made if isinstance(made, list) else [made])]
        decisions = self.confirms or {}
        if isinstance(decisions, str):
            decisions = dict.fromkeys(section(prompt, "DECISIONS TO CONFIRM"), decisions)
        replies = {}
        if self.means:
            texts = {s["source"]: s["text"] for s in sources}
            for d in section(prompt, "KNOWN DISPUTES"):
                if d["instead"] and len(d["statements"]) == 1:
                    statement = d["statements"][0]["text"]
                    answer = texts[d["instead"]]
                    replies[d["ref"]] = (
                        self.means if isinstance(self.means, str) else self.means(statement, answer)
                    )
        return json.dumps({"criteria": claims, "decisions": decisions, "replies": replies})


def install(monkeypatch) -> FakeModel:
    """The fake as the configured goal auditor."""
    model = FakeModel()
    monkeypatch.setitem(AGENT_REGISTRY, "fake", lambda: model)
    configure(harness="fake", model=MODEL, allowed_roles=["goal_auditor"])
    return model


def configure(**profile: Any) -> None:
    config = {"worker_profiles": {"reader": profile}, "roles": {"goal_auditor": "reader"}}
    global_config.save_config(global_config.GlobalConfig.model_validate(config))


def budget(**changes: Any) -> IntakeBudget:
    """Room for every round unless a test says otherwise."""
    settings: dict[str, Any] = {
        "policy": {"default_limits": {"token_limit": 10_000_000, "spend_limit_usd": 100}},
        "used": UsageSnapshot(0, 0),
        "reserve": UsageSnapshot(1_000, 0.1),
    }
    return IntakeBudget(**settings | changes)


def replies(brief: Brief, assessment: Assessment, text: str = NO_ANSWER) -> Brief:
    """The brief with ``text`` as the answer to every question asked."""
    return brief.adding(answers=[q.answer(text) for q in assessment.questions])


def why(assessment: Assessment) -> str | None:
    """Why the check stopped, or None."""
    return assessment.stop.reason if assessment.stop else None


def still_open(assessment: Assessment) -> dict[str, str]:
    """The open criteria and why each is open."""
    return {m.fact_id: m.reason for m in assessment.missing}

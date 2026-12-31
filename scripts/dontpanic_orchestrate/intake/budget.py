"""The breakers of the sufficiency check: may the model be called once more?

:class:`Breaker` counts every model call before it is made and refuses the next one

- when the model's token or spend limit is reached, or the call would pass it;
- when no such limit applies, nothing is reserved for one that does, or what a
  call uses is not reported, because a limit nobody can measure does not hold;
- when the rounds are used up;
- when a question was asked ``max_asks`` times and is still open, or nothing was
  added since the last questions;
- after a failed call. Nothing here classifies the failure, and
  :mod:`~dontpanic_orchestrate.config.limits` never retries an unknown one.

The limits come from ``executor_policy`` through
:func:`~dontpanic_orchestrate.config.limits.enforce_model_limits`. Counts live in
the breaker only; nothing is written to disk.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from types import MappingProxyType
from typing import Any, NamedTuple

from dontpanic_orchestrate.config.limits import (
    LimitInputError,
    ResolvedLimits,
    UsageSnapshot,
    enforce_model_limits,
    resolve_limits,
)
from dontpanic_orchestrate.intake.models import RemainingBudget, Stop

MAX_ROUNDS = 10
"""The most rounds a budget may allow."""

MAX_ASKS = 3
"""The most times a budget may allow one question to be asked."""

_NONE_USED = UsageSnapshot(0, 0)


@dataclass(frozen=True)
class IntakeBudget:
    """What one intake may use."""

    policy: dict[str, Any]
    """The merged ``executor_policy`` block, as :mod:`config.limits` reads it."""

    used: UsageSnapshot
    """What the model already used under this policy: ``UsageSnapshot(0, 0)`` if
    nothing. No default, because usage that is not known must not pass for zero."""

    reserve: UsageSnapshot
    """The most one call can use. A call that would pass a limit is not made, and
    neither is one with 0 here for something that is limited: it could cost anything."""

    max_rounds: int = 4
    max_asks: int = 2

    def __post_init__(self) -> None:
        for name, value, top in (
            ("max_rounds", self.max_rounds, MAX_ROUNDS),
            ("max_asks", self.max_asks, MAX_ASKS),
        ):
            if type(value) is not int or not 1 <= value <= top:
                raise ValueError(f"{name} must be an integer from 1 to {top}")
        for name, usage in (("used", self.used), ("reserve", self.reserve)):
            if type(usage) is not UsageSnapshot:
                raise ValueError(f"{name} must be a UsageSnapshot")
            # Raises on an unusable number. Makes the spend a Decimal, as all sums here.
            object.__setattr__(self, name, usage.plus(tokens=0, spend_usd=0))


class CallUsage(NamedTuple):
    """What one call used. None: not reported, which is never read as zero."""

    tokens: int | None = None
    spend_usd: Decimal | None = None


def read_usage(quota: Mapping[str, Any]) -> CallUsage:
    """The usage in ``DispatchResult.quota_consumed``.

    The harness adapters write 0 for a count the provider left out. No call uses
    nothing, so 0 is read as not reported as well.
    """
    tokens = [quota.get("tokens_in"), quota.get("tokens_out")]
    counted = all(type(n) is int and n > 0 for n in tokens)
    try:
        spend = _NONE_USED.plus(tokens=0, spend_usd=quota.get("cost_usd")).spend_usd
    except LimitInputError:
        spend = None
    return CallUsage(sum(tokens) if counted else None, spend or None)


@dataclass(frozen=True)
class Round:
    """One model call and what came of it."""

    prompt: str
    """Once it is judged: the prompt that would follow if nothing is added."""
    usage: CallUsage
    missing: tuple[str, ...]
    """The questions still open after it, each by its key."""
    stop: Stop | None
    """None: it was judged, and any questions went to the operator."""


class Breaker:
    """Counts the model calls of one intake and says when to stop."""

    def __init__(self, budget: IntakeBudget, model: str | None, reported: frozenset[str]) -> None:
        """``reported`` is the harness's ``usage_reported``."""
        self._budget = budget
        self._model = model
        self._reported = reported
        self.rounds: list[Round] = []

    def begin(self, prompt: str) -> Stop | None:
        """Record a call with ``prompt``, or say why it may not be made.

        Recorded as failed and unaccounted until :meth:`finish`, so a call that is
        interrupted halfway is not forgotten.
        """
        last = self.rounds[-1].stop if self.rounds else None
        if last is not None and last.reason != "malformed_response":
            return last
        if any(r.stop is None and r.prompt == prompt for r in self.rounds):
            return Stop(reason="no_progress", detail="nothing was added since the last questions")
        if stop := self._exhausted(prompt):
            return stop
        unfinished = Stop(reason="call_failed", detail="the last model call did not finish")
        self.rounds.append(Round(prompt, CallUsage(), (), unfinished))
        return None

    def finish(
        self,
        usage: CallUsage,
        *,
        missing: Mapping[str, str] = MappingProxyType({}),
        prompt: str = "",
        stop: Stop | None = None,
    ) -> Stop | None:
        """Settle the call :meth:`begin` recorded, and say why to stop, if so.

        ``stop`` is why its reply could not be judged. Otherwise, with questions
        ``missing`` an answer (by :attr:`~models.Question.key`, each with its criterion),
        this decides whether asking them is any use: a question is only worth asking if
        the answer can still be read. ``prompt`` is the next one if nothing is added.
        """
        done = replace(self.rounds[-1], usage=usage, missing=tuple(missing), stop=stop)
        done = replace(done, prompt=prompt or done.prompt)
        self.rounds[-1] = done
        if stop is None and done.missing:
            stop = self._repeated(missing) or self._exhausted(done.prompt)
            self.rounds[-1] = replace(done, stop=stop)
        return stop

    def used(self) -> UsageSnapshot | None:
        """All usage so far: where the next budget for the same model and policy
        starts. None: a call did not report what a limit needs."""
        try:
            return self._used(resolve_limits(self._budget.policy, self._model))
        except LimitInputError:
            return None

    def remaining(self) -> RemainingBudget:
        """What is left now."""
        rounds = self._budget.max_rounds - len(self.rounds)
        if (used := self.used()) is None:
            return RemainingBudget(rounds=rounds, tokens=None, spend_usd=None, accounted=False)
        limits = resolve_limits(self._budget.policy, self._model)
        tokens, spend = limits.token_limit, limits.spend_limit_usd
        return RemainingBudget(
            rounds=rounds,
            tokens=None if tokens is None else max(tokens - used.tokens, 0),
            spend_usd=None if spend is None else max(spend - used.spend_usd, Decimal(0)),
            accounted=True,
        )

    def _repeated(self, missing: Mapping[str, str]) -> Stop | None:
        """Counted by what is asked, so a reworded question is still the same question."""
        asked = Counter(key for r in self.rounds[:-1] if r.stop is None for key in r.missing)
        most = self._budget.max_asks
        stuck = dict.fromkeys(fact for key, fact in missing.items() if asked[key] >= most)
        if not stuck:
            return None
        detail = f"asked {most} times and still open: {', '.join(stuck)}"
        return Stop(reason="no_progress", detail=detail)

    def _exhausted(self, prompt: str) -> Stop | None:
        """Why the budget allows no call with ``prompt``, or None."""
        if len(self.rounds) >= self._budget.max_rounds:
            return Stop(reason="rounds", detail=f"all {self._budget.max_rounds} rounds are used")
        try:
            limits = resolve_limits(self._budget.policy, self._model)
            if not (needed := _needed(limits)):
                return Stop(
                    reason="limits",
                    detail="no token or spend limit applies to this model; set one first",
                )
            if silent := needed - self._reported:
                return Stop(
                    reason="usage_unaccounted",
                    detail=f"a limit applies to {' and '.join(sorted(silent))}, which this "
                    "harness does not report",
                )
            reserve = self._budget.reserve
            reserved = {"tokens": reserve.tokens, "spend": reserve.spend_usd}
            if unreserved := [name for name in sorted(needed) if not reserved[name]]:
                return Stop(
                    reason="limits",
                    detail=f"a limit applies to {' and '.join(unreserved)}; reserve the most "
                    "that one call can use",
                )
            used = self._used(limits)
        except LimitInputError as exc:
            return Stop(reason="limits", detail=str(exc))
        if used is None:
            return Stop(
                reason="usage_unaccounted",
                detail="an earlier call did not report what it used, so what is left is not known",
            )
        calls = [r.usage for r in self.rounds]
        # The most this call is expected to use. A token is at least one byte, so
        # the prompt cannot be more tokens than bytes.
        decision = enforce_model_limits(
            self._budget.policy,
            self._model,
            used,
            additional_tokens=max(
                reserve.tokens, len(prompt.encode()), *(c.tokens or 0 for c in calls)
            ),
            additional_spend_usd=max(reserve.spend_usd, 0, *(c.spend_usd or 0 for c in calls)),
        )
        if decision.allowed:
            return None
        return Stop(reason="cost", detail=decision.detail)

    def _used(self, limits: ResolvedLimits) -> UsageSnapshot | None:
        """All usage so far, or None if a call left out a number a limit needs."""
        used = self._budget.used
        needed = _needed(limits)
        for call in (r.usage for r in self.rounds):
            if ("tokens" in needed and call.tokens is None) or (
                "spend" in needed and call.spend_usd is None
            ):
                return None
            # A number that is absent here has no limit to count against.
            used = used.plus(tokens=call.tokens or 0, spend_usd=call.spend_usd or 0)
        return used


def _needed(limits: ResolvedLimits) -> set[str]:
    """What has to be reported for these limits to hold."""
    applies = {"tokens": limits.token_limit, "spend": limits.spend_limit_usd}
    return {name for name, limit in applies.items() if limit is not None}


__all__ = [
    "MAX_ASKS",
    "MAX_ROUNDS",
    "Breaker",
    "CallUsage",
    "IntakeBudget",
    "Round",
    "read_usage",
]

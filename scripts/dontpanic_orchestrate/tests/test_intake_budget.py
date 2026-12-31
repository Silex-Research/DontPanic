"""The breakers of the intake check: cost, rounds and no progress (#182).

Every test drives :class:`SufficiencyChecker` and counts the calls that reach the
model. No test starts a process or reaches a network.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

from dontpanic_orchestrate import global_config
from dontpanic_orchestrate.config.limits import UsageSnapshot
from dontpanic_orchestrate.executors import claude_cli, codex_cli, ollama_cli, openrouter_api
from dontpanic_orchestrate.executors.base import BaseExecutor
from dontpanic_orchestrate.intake.budget import MAX_ASKS, MAX_ROUNDS, CallUsage, read_usage
from dontpanic_orchestrate.intake.models import Brief, Evidence
from dontpanic_orchestrate.intake.sufficiency import SufficiencyChecker
from dontpanic_orchestrate.subprocess_runner import SubprocessResult
from dontpanic_orchestrate.tests._intake_fakes import (
    MODEL,
    FakeModel,
    brief_text,
    budget,
    configure,
    install,
    replies,
    still_open,
    why,
)

TOKENS_ONLY = {"default_limits": {"token_limit": 10_000_000}}
OPEN = Brief(kind="prd", text=brief_text("prd", "persona", "ux"))
COMPLETE = Brief(kind="prd", text=brief_text("prd"))


@pytest.fixture
def model(monkeypatch):
    return install(monkeypatch)


@pytest.fixture
def checker(model, tmp_path):
    return lambda **changes: SufficiencyChecker(tmp_path, budget(**changes))


def limit(**limits: object) -> dict:
    return {"default_limits": limits}


def run_out(check, brief: Brief = OPEN) -> list:
    """Answer "no idea" to every question until the check stops asking."""
    results = [check(brief)]
    while results[-1].verdict == "needs_answers":
        assert len(results) < 20, "nothing stopped the questions"
        brief = replies(brief, results[-1])
        results.append(check(brief))
    return results


def usage(tokens: int, cost: float | None = 0.1) -> dict:
    return {"tokens_in": tokens - 1, "tokens_out": 1, "cost_usd": cost}


# ── Cost ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("token_limit", "calls"), [(50_000, 1), (49_999, 0)])
def test_a_call_may_reach_the_token_limit_and_not_pass_it(
    checker, model, token_limit: int, calls: int
) -> None:
    reserve = UsageSnapshot(50_000, 0)
    result = checker(policy=limit(token_limit=token_limit), reserve=reserve).check(COMPLETE)
    assert len(model.tasks) == calls
    assert result.verdict == ("ready" if calls else "stopped")
    if not calls:
        assert (why(result), result.remaining.tokens) == ("cost", token_limit)


@pytest.mark.parametrize(("spend_limit", "calls"), [("0.30", 1), ("0.29", 0)])
def test_a_call_may_reach_the_spend_limit_and_not_pass_it(
    checker, model, spend_limit: str, calls: int
) -> None:
    policy = limit(spend_limit_usd=Decimal(spend_limit))
    result = checker(policy=policy, reserve=UsageSnapshot(0, 0.3)).check(COMPLETE)
    assert len(model.tasks) == calls
    assert why(result) == (None if calls else "cost")


def test_cost_adds_up_over_the_rounds(checker, model) -> None:
    """Three calls of 0.1 fit in 0.3 exactly. The questions of the last one are not
    asked, because nobody could read the answers."""
    policy = limit(spend_limit_usd=0.3)
    check = checker(policy=policy, reserve=UsageSnapshot(0, 0.1), max_asks=3).check
    results = run_out(check)
    left = [Decimal("0.2"), Decimal("0.1"), Decimal(0)]
    assert [r.remaining.spend_usd for r in results] == left
    third = results[-1]
    assert (why(third), third.questions) == ("cost", ())
    assert set(still_open(third)) == {"persona", "ux"}
    assert len(model.tasks) == 3


def test_a_finished_check_is_ready_whatever_is_left(checker, model) -> None:
    policy = limit(token_limit=50_000)
    model.quota = usage(60_000)
    result = checker(policy=policy).check(COMPLETE)
    assert (result.verdict, result.remaining.tokens) == ("ready", 0)


def test_the_next_call_is_expected_to_cost_as_much_as_the_largest_so_far(checker, model) -> None:
    model.quota = usage(60_000, 4)
    assert why(checker(policy=limit(token_limit=119_999)).check(OPEN)) == "cost"
    assert checker(policy=limit(token_limit=120_000)).check(OPEN).stop is None
    assert why(checker(policy=limit(spend_limit_usd=7.99)).check(OPEN)) == "cost"
    assert checker(policy=limit(spend_limit_usd=8)).check(OPEN).stop is None


def test_a_long_request_counts_even_when_the_reserve_is_small(checker, model) -> None:
    brief = Brief(kind="prd", text="ü" * 30_000)
    result = checker(policy=limit(token_limit=60_000)).check(brief)
    assert (why(result), model.tasks) == ("cost", [])


def test_earlier_usage_counts_and_can_be_carried_on(checker, model) -> None:
    policy, reserve = limit(token_limit=52_000), UsageSnapshot(50_000, 0)
    for used, verdict in ((0, "ready"), (1_000, "ready"), (2_000, "ready"), (3_000, "stopped")):
        check = checker(policy=policy, reserve=reserve, used=UsageSnapshot(used, 0))
        assert check.check(COMPLETE).verdict == verdict
    assert check.used == UsageSnapshot(3_000, 0)
    check = checker(used=UsageSnapshot(3_000, Decimal("0.5")))
    check.check(COMPLETE)
    assert check.used == UsageSnapshot(4_000, Decimal("0.6"))


@pytest.mark.parametrize(("spent", "left"), [(0.5, "0"), (0.45, "0.05"), (0.7, "0")])
def test_spend_may_start_at_the_limit(checker, model, spent: float, left: str) -> None:
    """Given as a float, as a caller that reads it from JSON has it."""
    policy = limit(spend_limit_usd=Decimal("0.50"))
    checker = checker(policy=policy, used=UsageSnapshot(0, spent))
    assert type(checker.used.spend_usd) is Decimal
    assert checker.used == UsageSnapshot(0, Decimal(str(spent)))
    result = checker.check(COMPLETE)
    assert (why(result), result.remaining.spend_usd) == ("cost", Decimal(left))
    assert model.tasks == []


@pytest.mark.parametrize(
    ("limits", "reserve", "missing"),
    [
        ({"spend_limit_usd": 0.5}, UsageSnapshot(1_000, 0), "spend"),
        ({"spend_limit_usd": 0.5}, UsageSnapshot(1_000, 0.0), "spend"),
        ({"token_limit": 50_000}, UsageSnapshot(0, 0.1), "tokens"),
        ({"token_limit": 50_000, "spend_limit_usd": 5}, UsageSnapshot(0, 0), "spend and tokens"),
    ],
)
def test_a_limit_with_nothing_reserved_refuses_the_call(
    checker, model, limits: dict, reserve: UsageSnapshot, missing: str
) -> None:
    """A cent is left and the call costs ten: only a reserve can tell beforehand."""
    checker = checker(policy=limit(**limits), used=UsageSnapshot(0, 0.49), reserve=reserve)
    result = checker.check(COMPLETE)
    assert (result.verdict, why(result), model.tasks) == ("stopped", "limits", [])
    assert f"a limit applies to {missing};" in result.stop.detail
    assert checker.used == UsageSnapshot(0, Decimal("0.49"))


@pytest.mark.parametrize(
    ("limits", "reserve"),
    [
        ({"token_limit": 50_000}, UsageSnapshot(1_000, 0)),
        ({"spend_limit_usd": 5}, UsageSnapshot(0, 0.1)),
    ],
)
def test_what_is_not_limited_needs_no_reserve(checker, model, limits: dict, reserve) -> None:
    assert checker(policy=limit(**limits), reserve=reserve).check(COMPLETE).verdict == "ready"


def test_the_limits_of_the_configured_model_apply(checker, model) -> None:
    global_config.save_config(
        global_config.GlobalConfig.model_validate(
            {
                "worker_profiles": {"reader": {"harness": "fake", "model": "quick"}},
                "roles": {"goal_auditor": "reader"},
                "model_aliases": {"quick": MODEL},
            }
        )
    )
    policy = {"default_limits": {"token_limit": 1}, "models": {MODEL: {"token_limit": 50_000}}}
    assert checker(policy=policy).check(COMPLETE).verdict == "ready"
    assert model.tasks[0].model == MODEL
    policy["models"] = {"quick": {"token_limit": 50_000}}
    assert why(checker(policy=policy).check(COMPLETE)) == "cost"


# ── Usage nobody can count ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("reported", "policy", "allowed"),
    [
        ({"tokens", "spend"}, limit(token_limit=50_000, spend_limit_usd=5), True),
        ({"tokens"}, limit(token_limit=50_000), True),
        ({"tokens"}, limit(token_limit=50_000, spend_limit_usd=5), False),
        ({"tokens"}, limit(spend_limit_usd=5), False),
        ({"spend"}, limit(token_limit=50_000), False),
        (set(), limit(token_limit=50_000), False),
        (set(), limit(spend_limit_usd=5), False),
    ],
)
def test_a_limit_the_harness_cannot_account_for_refuses_the_call(
    checker, model, reported: set, policy: dict, allowed: bool
) -> None:
    model.usage_reported = frozenset(reported)
    result = checker(policy=policy).check(COMPLETE)
    assert len(model.tasks) == allowed
    assert why(result) == (None if allowed else "usage_unaccounted")


def test_a_harness_reports_nothing_unless_it_says_so() -> None:
    assert BaseExecutor.usage_reported == frozenset()


@pytest.mark.parametrize(
    "quota",
    [
        {},
        {"tokens_in": 0, "tokens_out": 0, "cost_usd": None},
        {"tokens_in": 900, "tokens_out": 0, "cost_usd": 0.1},
        {"tokens_in": 0, "tokens_out": 100, "cost_usd": 0.1},
        {"tokens_in": 900, "tokens_out": 100},
        {"tokens_in": 900, "tokens_out": 100, "cost_usd": 0},
        {"tokens_in": 900, "tokens_out": 100, "cost_usd": "0.1"},
        {"tokens_in": 900, "tokens_out": 100, "cost_usd": -0.1},
        {"tokens_in": 900, "tokens_out": 100, "cost_usd": float("nan")},
        {"tokens_in": True, "tokens_out": 100, "cost_usd": 0.1},
        {"tokens_in": "900", "tokens_out": 100, "cost_usd": 0.1},
        {"tokens_in": -900, "tokens_out": 1000, "cost_usd": 0.1},
    ],
)
def test_a_call_that_does_not_report_its_usage_is_the_last(checker, model, quota: dict) -> None:
    """Missing usage is never counted as free: the reply is used, and then it ends."""
    model.quota = quota
    checker = checker()
    result = checker.check(OPEN)
    assert (result.verdict, why(result)) == ("stopped", "usage_unaccounted")
    assert set(still_open(result)) == {"persona", "ux"}
    assert result.questions == ()
    assert (result.remaining.accounted, result.remaining.tokens) == (False, None)
    assert checker.used is None
    more = OPEN.adding(evidence=[Evidence(id="E1", location="a.md", text="Couples use it.")])
    assert why(checker.check(more)) == "usage_unaccounted"
    assert len(model.tasks) == 1


def test_usage_without_a_limit_on_it_may_be_missing(checker, model) -> None:
    model.quota = usage(1_000, None)
    result = checker(policy=TOKENS_ONLY).check(OPEN)
    assert result.verdict == "needs_answers"
    assert (result.remaining.tokens, result.remaining.spend_usd) == (9_999_000, None)


def test_read_usage_keeps_what_is_reported() -> None:
    assert read_usage(usage(1_000)) == CallUsage(1_000, Decimal("0.1"))
    assert read_usage(usage(1_000, None)) == CallUsage(1_000, None)
    assert read_usage({"cost_usd": 0.1}) == CallUsage(None, Decimal("0.1"))
    assert read_usage({}) == CallUsage(None, None)


@pytest.mark.parametrize(
    "policy",
    [
        {},
        limit(),
        limit(token_limit=None),
        {"models": {"another-model": {"token_limit": 50_000}}},
        limit(token_limit=0),
        limit(token_limit=50_000.0),
        limit(token_limit=50_000, surprise=1),
        {"default_limit": {"token_limit": 50_000}},
        None,
    ],
)
def test_no_usable_limit_refuses_the_call(checker, model, policy: object) -> None:
    result = checker(policy=policy).check(COMPLETE)
    assert (why(result), model.tasks) == ("limits", [])


# ── Rounds ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("rounds", [1, 2, 3])
def test_the_rounds_run_out(checker, model, rounds: int) -> None:
    checker = checker(max_rounds=rounds, max_asks=3)
    results = run_out(checker.check)
    assert len(model.tasks) == len(results) == rounds
    assert [r.remaining.rounds for r in results] == list(range(rounds))[::-1]
    last = results[-1]
    assert (why(last), last.questions) == ("rounds", ())
    assert set(still_open(last)) == {"persona", "ux"}
    assert why(checker.check(COMPLETE)) == "rounds"
    assert len(model.tasks) == rounds


def test_unusable_replies_use_up_rounds_and_cost(checker, model) -> None:
    model.reply = "not JSON"
    checker = checker(max_rounds=3)
    reasons = [why(checker.check(COMPLETE)) for _ in range(5)]
    assert reasons == ["malformed_response"] * 3 + ["rounds"] * 2
    assert len(model.tasks) == 3
    assert checker.used == UsageSnapshot(3_000, Decimal("0.3"))


# ── No progress ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("asks", [1, 2, 3])
def test_a_reworded_question_is_still_the_same_question(checker, model, asks: int) -> None:
    results = run_out(checker(max_rounds=10, max_asks=asks).check)
    asked = [q.text for r in results for q in r.questions if q.fact_id == "persona"]
    assert len(asked) == len(set(asked)) == asks
    last = results[-1]
    assert (why(last), last.questions) == ("no_progress", ())
    assert last.stop.detail == f"asked {asks} times and still open: persona, ux"
    assert len(model.tasks) == asks + 1


def test_once_stopped_more_text_does_not_buy_another_call(checker, model) -> None:
    checker = checker(max_rounds=10)
    last = run_out(checker.check)[-1]
    again = checker.check(COMPLETE)
    assert (again.stop, again.missing) == (last.stop, last.missing)
    assert len(model.tasks) == 3


def test_a_new_question_may_be_asked_while_an_old_one_is_closed(checker, model) -> None:
    check = checker(max_rounds=10).check
    brief = OPEN
    result = check(brief)
    persona = {q.fact_id: q for q in result.questions}["persona"]
    brief = brief.adding(answers=[persona.answer("Couples")])
    model.claims = {"risk": {"status": "missing", "question": "Is money involved?"}}
    result = check(brief)
    assert [q.fact_id for q in result.questions] == ["risk", "ux"]
    brief = replies(brief, result, "Low, see the mockup")
    result = check(brief)
    assert [q.fact_id for q in result.questions] == ["risk"]
    result = check(replies(brief, result, "I said it is low"))
    assert result.stop.detail == "asked 2 times and still open: risk"


def test_a_conflict_nobody_decides_ends_the_questions(checker, model) -> None:
    ios, web = "Couples use the iOS app.", "Couples use the web app."
    model.claims = {
        "persona": {"status": "met", "citations": [{"source": "evidence:E1", "quote": ios}]}
    }
    evidence = [
        Evidence(id="E1", location="a.md", text=ios, conflicts_with=("E2",)),
        Evidence(id="E2", location="b.md", text=web),
    ]
    results = run_out(checker(max_rounds=10).check, COMPLETE.adding(evidence=evidence))
    assert [still_open(r) for r in results] == [{"persona": "conflict"}] * 3
    assert why(results[-1]) == "no_progress"
    assert len(model.tasks) == 2


TOPICS = ("Couples use", "Staff use")


def two_disputes(model) -> Brief:
    """Evidence that disagrees about the persona twice."""
    pairs = [(f"{who} the iOS app.", f"{who} the web app.") for who in TOPICS]
    evidence = [
        Evidence(id=f"E{n}{side}", location="a.md", text=text, conflicts_with=against)
        for n, pair in enumerate(pairs)
        for side, text, against in zip("ab", pair, ((), (f"E{n}a",)), strict=True)
    ]
    cited = [{"source": f"evidence:{e.id}", "quote": e.text} for e in evidence]
    model.claims = {"persona": {"status": "met", "citations": cited}}
    return COMPLETE.adding(evidence=evidence)


def test_two_conflicts_of_one_criterion_are_counted_apart(checker, model) -> None:
    """Answered one at a time, neither was asked too often."""
    check = checker(max_asks=2).check
    brief = two_disputes(model)
    first = check(brief)
    assert len(first.questions) == 2
    brief = brief.adding(answers=[first.questions[0].answer("2 is right.")])
    second = check(brief)
    assert second.questions == first.questions[1:]
    brief = brief.adding(answers=[second.questions[0].answer("1 is right.")])
    answers = [
        {"source": f"answer-{n}", "quote": a.text} for n, a in enumerate(brief.answers, start=1)
    ]
    model.claims["persona"]["citations"] += answers
    assert check(brief).verdict == "ready"


def test_which_side_is_right_and_what_holds_instead_are_two_questions(checker, model) -> None:
    """Each may be asked as often as the budget says, and no more."""
    check = checker(max_asks=1).check
    brief = two_disputes(model)
    first = check(brief)
    brief = replies(brief, first, "Neither is right.")
    second = check(brief)
    assert (second.verdict, len(second.questions)) == ("needs_answers", 2)
    model.confirms = "stands"
    third = check(replies(brief, second))
    assert (why(third), third.questions) == ("no_progress", ())
    assert third.stop.detail == "asked 1 times and still open: persona"


def test_a_reworded_dispute_is_still_the_same_question(checker, model) -> None:
    """The model words it anew every time, and gives the reference."""
    check = checker(max_rounds=10).check
    brief = two_disputes(model)
    questions = check(brief).questions

    def reword(wording: str) -> None:
        model.claims["persona"] = [
            {"status": "conflict", "dispute": q.dispute.ref, "question": wording} for q in questions
        ]

    reword("Which app is it?")
    brief = brief.adding(answers=[q.answer("No idea.") for q in questions])
    assert check(brief).questions == questions
    reword("Do they use the web?")
    brief = brief.adding(answers=[q.answer("Still no idea.") for q in questions])
    result = check(brief)
    assert (why(result), len(result.missing)) == ("no_progress", 2)


def test_the_same_answers_to_two_conflicts_again_mean_no_call(checker, model) -> None:
    check = checker(max_asks=3).check
    brief = two_disputes(model)
    asked = check(brief)
    brief = brief.adding(answers=[q.answer("No idea.") for q in asked.questions])
    check(brief)
    result = check(brief.adding(answers=brief.answers))
    assert (why(result), len(model.tasks)) == ("no_progress", 2)


@pytest.mark.parametrize("change", ["nothing", "the same answer again"])
def test_nothing_new_means_no_call(checker, model, change: str) -> None:
    check = checker().check
    brief = OPEN
    if change != "nothing":
        brief = replies(brief, check(brief))
    before = check(brief)
    calls = len(model.tasks)
    if change != "nothing":
        brief = brief.adding(answers=brief.answers[-2:])
    result = check(brief)
    assert (result.verdict, why(result)) == ("stopped", "no_progress")
    assert (result.missing, result.remaining) == (before.missing, before.remaining)
    assert len(model.tasks) == calls


def test_an_answer_after_an_empty_repeat_goes_on(checker, model) -> None:
    check = checker().check
    asked = check(OPEN)
    check(OPEN)
    assert check(replies(OPEN, asked, "Couples, see the mockup")).verdict == "ready"


def test_a_ready_request_is_not_judged_twice(checker, model) -> None:
    check = checker().check
    assert check(COMPLETE) == check(COMPLETE)
    assert len(model.tasks) == 1


# ── Failed calls ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("quota", [{}, usage(1_000)], ids=["usage unknown", "usage known"])
@pytest.mark.parametrize("error", ["exit=1; stderr=rate limit", " "])
def test_a_failed_call_is_counted_and_never_retried(checker, model, error, quota) -> None:
    model.error, model.quota = error, quota
    checker = checker()
    result = checker.check(COMPLETE)
    assert (result.verdict, why(result)) == ("stopped", "call_failed")
    assert result.stop.detail == (error.strip() or "no reply")
    assert (result.remaining.rounds, result.remaining.accounted) == (3, bool(quota))
    model.error = None
    assert why(checker.check(COMPLETE)) == "call_failed"
    assert len(model.tasks) == 1


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_an_interrupted_call_is_not_forgotten(checker, model, error) -> None:
    def interrupted(prompt: str) -> str:
        raise error

    model.reply = interrupted
    checker = checker()
    with pytest.raises(error):
        checker.check(COMPLETE)
    model.reply = model.judge
    result = checker.check(COMPLETE)
    assert why(result) == "call_failed"
    assert (result.remaining.rounds, result.remaining.accounted) == (3, False)
    assert len(model.tasks) == 1


def test_an_unavailable_model_costs_no_round(checker, model) -> None:
    model.available = False
    check = checker().check
    result = check(COMPLETE)
    assert (why(result), result.remaining.rounds) == ("model_unavailable", 4)
    model.available = True
    assert check(COMPLETE).verdict == "ready"


# ── The budget itself ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        {"max_rounds": 0},
        {"max_rounds": MAX_ROUNDS + 1},
        {"max_rounds": True},
        {"max_rounds": 2.0},
        {"max_asks": 0},
        {"max_asks": MAX_ASKS + 1},
        {"used": None},
        {"used": (0, 0)},
        {"used": UsageSnapshot(-1, 0)},
        {"reserve": UsageSnapshot(None, 0)},
        {"reserve": UsageSnapshot(0, float("nan"))},
    ],
)
def test_an_unusable_budget_is_refused(bad: dict) -> None:
    with pytest.raises(ValueError):
        budget(**bad)


# ── The real adapters, with their transport replaced ───────────────────────


def _claude(reply: str, counted: bool) -> bytes:
    counts = {"input_tokens": 400, "cache_read_input_tokens": 500, "output_tokens": 100}
    payload = {"result": reply} | (
        {"usage": counts, "total_cost_usd": 0.1, "modelUsage": {"m": {}}} if counted else {}
    )
    return json.dumps(payload).encode()


def _codex(reply: str, counted: bool) -> bytes:
    done = {"usage": {"input_tokens": 900, "output_tokens": 100}} if counted else {}
    events = [
        {"type": "item.completed", "item": {"type": "agent_message", "text": reply}},
        {"type": "turn.completed"} | done,
    ]
    return "\n".join(map(json.dumps, events)).encode()


@pytest.fixture
def adapter(monkeypatch, tmp_path):
    """One real harness as the auditor. Returns its checker and the calls it made."""
    honest, calls = FakeModel(), []

    def start(harness: str, policy: dict, counted: bool):
        def run(argv, *, input_data=None, **_):
            calls.append(argv)
            prompt = input_data or argv[-1]
            encode = {"claude": _claude, "codex": _codex, "ollama": lambda r, _: r.encode()}
            out = encode[harness](honest.judge(prompt), counted)
            return SubprocessResult(
                exit_code=0,
                stdout=out,
                stderr=b"",
                timed_out=False,
                timeout_seconds=1,
                grace_period_used=False,
                captured_stdout_bytes=len(out),
                captured_stderr_bytes=0,
                worktree_changed=False,
                pgid=0,
                env_markers=[],
            )

        def post(payload, api_key, timeout):
            calls.append(payload)
            reply = honest.judge(payload["messages"][0]["content"])
            counts = {"prompt_tokens": 900, "completion_tokens": 100} if counted else {}
            return {"choices": [{"message": {"content": reply}}], "usage": counts}

        for module in (claude_cli, codex_cli, ollama_cli):
            monkeypatch.setattr(module, "run_subprocess", run)
        monkeypatch.setattr(openrouter_api, "_post_chat", post)
        monkeypatch.setattr(BaseExecutor, "is_available", lambda self: True)
        monkeypatch.setenv(openrouter_api.API_KEY_ENV, "not-a-key")
        configure(harness=harness, model="some-model")
        return SufficiencyChecker(tmp_path, budget(policy=policy)), calls

    return start


@pytest.mark.parametrize(
    ("harness", "policy"),
    [
        ("claude", limit(token_limit=50_000, spend_limit_usd=5)),
        ("codex", TOKENS_ONLY),
        ("openrouter", TOKENS_ONLY),
    ],
)
def test_an_accounted_harness_runs_read_only(adapter, harness: str, policy: dict) -> None:
    checker, calls = adapter(harness, policy, counted=True)
    result = checker.check(OPEN)
    assert result.verdict == "needs_answers"
    assert checker.used.tokens == 1_000
    assert checker.used.spend_usd == (Decimal("0.1") if harness == "claude" else 0)
    assert checker.check(replies(OPEN, result, "Couples")).verdict == "ready"
    assert len(calls) == 2
    read_only = {"claude": ["--allowedTools", "Read"], "codex": ["--sandbox", "read-only"]}
    if flags := read_only.get(harness):
        for argv in calls:
            assert argv[argv.index(flags[0]) + 1] == flags[1]


@pytest.mark.parametrize("harness", ["claude", "codex", "openrouter"])
def test_a_harness_that_leaves_out_usage_is_not_called_again(adapter, harness: str) -> None:
    checker, calls = adapter(harness, TOKENS_ONLY, counted=False)
    result = checker.check(OPEN)
    assert why(result) == "usage_unaccounted"
    checker.check(replies(OPEN, result, "Couples"))
    checker.check(COMPLETE)
    assert len(calls) == 1


@pytest.mark.parametrize("policy", [TOKENS_ONLY, limit(spend_limit_usd=5), {}])
def test_local_ollama_is_refused_and_not_counted_as_free(adapter, policy: dict) -> None:
    checker, calls = adapter("ollama", policy, counted=False)
    result = checker.check(COMPLETE)
    assert why(result) == ("usage_unaccounted" if policy else "limits")
    assert calls == []


def test_every_registered_harness_reports_only_what_it_returns() -> None:
    """A harness added later must be looked at here before it can be used."""
    from dontpanic_orchestrate.executors import AGENT_REGISTRY

    assert {name: set(cls.usage_reported) for name, cls in AGENT_REGISTRY.items()} == {
        "claude": {"tokens", "spend"},
        "codex": {"tokens"},
        "ollama": set(),
        "openrouter": {"tokens"},
    }

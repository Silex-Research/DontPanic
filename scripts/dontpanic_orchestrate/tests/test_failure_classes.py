"""M1 — provider-agnostic failure classification."""

from __future__ import annotations

import json

import pytest

from dontpanic_orchestrate.failure_classes import CLASS_POLICY, classify, retry_delay

from ._m1_fakes import result


@pytest.mark.parametrize("harness", ["gemini", "claude", "codex", "openrouter"])
@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        ("HTTP 429: your project has exceeded its monthly spending cap", "spend_cap"),
        ("429 you hit your spend limit", "spend_cap"),
        ("billing_hard_limit_reached", "spend_cap"),
        ("monthly budget exceeded", "spend_cap"),
        ("429 insufficient_quota: check your plan", "credits_depleted"),
        ("Your credit balance is too low", "credits_depleted"),
        ("prepaid credits are depleted", "credits_depleted"),
        ("429 RESOURCE_EXHAUSTED: daily quota exceeded", "daily_quota"),
        ("quota metric GenerateRequestsPerDayPerProject", "daily_quota"),
        ("you have exceeded your per-day request limit", "daily_quota"),
        ("429 requests per minute limit reached. Retry-After: 7", "rate_limit"),
        ("429 TPM exceeded, retry after 3s", "rate_limit"),
        # Either half of the transient signature alone is not enough.
        ("429 rate limit: requests per minute limit reached", "spend_cap"),
        ("429 Retry-After: 7", "spend_cap"),
        ("429 requests per minute. Retry-After: 7. Check your billing", "spend_cap"),
        ("429 You exceeded your current quota", "spend_cap"),
        ("resource has been exhausted", "spend_cap"),
        ("429 No capacity available", "spend_cap"),
        ("context token limit exceeded", "spend_cap"),
        ("503 overloaded", "capacity"),
        ("ModelNotFoundError: x", "model_rejected"),
        ("something broke", "error"),
        # A docs anchor alone must not decide a billing class.
        (
            "429 RPM. Retry-After: 2, see https://example.invalid/docs/billing#spend-limit",
            "rate_limit",
        ),
        ("at file.js:402:12 503", "capacity"),
    ],
)
def test_precedence(harness, stderr, code):
    verdict = classify(result(harness, stderr=stderr))
    assert verdict.code == code
    assert verdict.eligible is CLASS_POLICY[code].eligible
    assert verdict.lane_closed is CLASS_POLICY[code].lane_closed


def test_policy_table_flags():
    def flags(code):
        rule = CLASS_POLICY[code]
        return (rule.eligible, rule.retries, rule.lane_closed, rule.operator_action_required)

    assert flags("spend_cap") == (True, 0, True, True)
    assert flags("credits_depleted") == (True, 0, True, True)
    assert flags("daily_quota") == (True, 0, True, False)
    assert CLASS_POLICY["daily_quota"].closed_until == "quota_reset"
    assert flags("rate_limit") == (True, 1, False, False)
    assert flags("capacity") == (True, 0, False, False)
    for code in ("auth_failure", "auth_preflight_refused"):
        assert flags(code) == (False, 0, True, True)
    for code in ("turn_limit", "bad_input", "unusable_response", "error"):
        assert flags(code) == (False, 0, False, False)


def test_claude_structured_error_on_exit_zero():
    stdout = json.dumps(
        {"is_error": True, "api_error_status": 429, "result": "You hit your spending limit"}
    )
    verdict = classify(result("claude", exit_code=0, stdout=stdout))
    assert verdict.code == "spend_cap"


@pytest.mark.parametrize("kind", ["error", "turn.failed"])
def test_codex_structured_error_events(kind):
    event = {"type": kind}
    if kind == "error":
        event["message"] = "429 insufficient_quota"
    else:
        event["error"] = {"message": "429 insufficient_quota"}
    verdict = classify(result("codex", stdout=json.dumps(event) + "\n"))
    assert verdict.code == "credits_depleted"


def test_assistant_prose_is_never_classified():
    stdout = json.dumps({"type": "item.completed", "item": {"text": "spending cap 429"}})
    verdict = classify(result("codex", exit_code=0, stdout=stdout))
    assert verdict.code == "unusable_response"
    # A failing exit reads the whole stdout (R13 item 4): fail closed, no retry.
    assert classify(result("codex", stdout=stdout)).code == "spend_cap"


@pytest.mark.parametrize("harness", ["claude", "codex"])
def test_non_gemini_auth_text_is_auth_failure(harness):
    verdict = classify(result(harness, stderr="401 invalid api key"))
    assert (verdict.code, verdict.eligible) == ("auth_failure", False)
    assert verdict.reason.startswith(f"{harness} authentication failed")


@pytest.mark.parametrize("exit_code", [41, 42, 53])
def test_gemini_exit_codes_are_scoped_to_gemini(exit_code):
    assert classify(result("claude", exit_code=exit_code, stderr="x")).code == "error"
    assert (
        classify(result("gemini", exit_code=exit_code, stderr="x")).code
        == {
            41: "auth_failure",
            42: "bad_input",
            53: "turn_limit",
        }[exit_code]
    )


def test_reasons_name_the_real_harness_and_model():
    verdict = classify(result("codex", stderr="ModelNotFoundError"), model="gpt-5.2-codex")
    assert verdict.reason == "codex rejected model 'gpt-5.2-codex'"
    # A model nobody approved is never echoed.
    verdict = classify(result("codex", stderr="ModelNotFoundError"), model="gpt-9")
    assert verdict.reason == "codex rejected model 'unrecognized'"
    assert "gemini" not in classify(result("claude", stderr="503")).reason


@pytest.mark.parametrize(
    ("stderr", "cap", "delay"),
    [
        ("429 Retry-After: 4", 30, 4.0),
        ("429 Retry-After: 9999", 30, 30.0),
        ("429 Retry-After: 9999", 100, 30.0),
        ("429 Retry-After: 20", 5, 5.0),
        ("429", 30, 1.5),
    ],
)
def test_retry_delay(stderr, cap, delay):
    assert retry_delay(result("gemini", stderr=stderr), cap) == delay

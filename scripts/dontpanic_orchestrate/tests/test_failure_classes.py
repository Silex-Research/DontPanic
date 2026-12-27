"""M1 — provider-agnostic failure classification."""

from __future__ import annotations

import json

import pytest

from dontpanic_orchestrate.failure_classes import (
    CLASS_POLICY,
    MAX_RETRY_DELAY_SECONDS,
    classify,
    retry_delay,
)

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
        # An explicit throttle needs no Retry-After.
        ("429 rate limit: requests per minute limit reached", "rate_limit"),
        ("429 RPM exceeded", "rate_limit"),
        ("429 rate limit exceeded", "rate_limit"),
        ("rate_limit_error: slow down", "rate_limit"),
        # Nothing here says it is a throttle.
        ("429 Retry-After: 7", "spend_cap"),
        ("429 requests per minute. Retry-After: 7. Check your billing", "spend_cap"),
        ("429 requests per minute limit reached. Check your billing", "spend_cap"),
        ("429 rate limit exceeded: monthly limit", "spend_cap"),
        ("429 rate limit: add a payment method", "spend_cap"),
        ("429 rate limit: quota exceeded for requests per minute", "spend_cap"),
        ("429 rate limit reached, resets in 5 hours", "spend_cap"),
        ("429 weekly rate limit reached", "spend_cap"),
        ("429 rate limit: 403 forbidden for this credential", "spend_cap"),
        ("429 rate limit 401 invalid api key", "auth_failure"),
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
    assert CLASS_POLICY["rate_limit"].backoff_retries == 3
    assert {code for code, rule in CLASS_POLICY.items() if rule.backoff_retries} == {"rate_limit"}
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


def test_backoff_doubles_from_the_default():
    run = result("gemini", stderr="429 rate limit exceeded")
    assert [retry_delay(run, 30, attempt=n) for n in range(3)] == [1.5, 3.0, 6.0]
    assert retry_delay(run, 30, attempt=1, jitter=1.0) == 3.75


@pytest.mark.parametrize("attempt", [0, 4, 5, 50, 5000])
def test_backoff_never_exceeds_the_maximum(attempt):
    run = result("gemini", stderr="429 rate limit exceeded")
    for jitter in (0.0, 0.5, 1.0):
        assert 0 < retry_delay(run, 30, attempt=attempt, jitter=jitter) <= MAX_RETRY_DELAY_SECONDS
    assert retry_delay(run, 30, attempt=5000, jitter=1.0) == MAX_RETRY_DELAY_SECONDS


def test_retry_after_ignores_the_backoff_attempt_and_jitter():
    run = result("gemini", stderr="429 rate limit. Retry-After: 4")
    assert retry_delay(run, 30, attempt=9, jitter=1.0) == 4.0


# ── R15-4: a structured provider error keeps its specific class ──────────


@pytest.mark.parametrize("harness", ["gemini", "claude", "codex"])
@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    ("error", "code"),
    [
        ({"code": 503, "message": "overloaded"}, "capacity"),
        ({"type": "overloaded_error", "message": "Overloaded"}, "capacity"),
        ({"code": "model_not_found", "message": "no such model"}, "model_rejected"),
        ({"type": "not_found_error", "message": "model: x"}, "model_rejected"),
        ({"code": 404, "message": "The model `x` does not exist"}, "model_rejected"),
        ({"code": 429, "message": "rate limit: requests per minute"}, "rate_limit"),
        # Nothing specific, or a cap beside the specific class: fail closed.
        ({"code": 500, "message": "boom"}, "spend_cap"),
        ({"message": "please try again later"}, "spend_cap"),
        ({"code": 503, "message": "overloaded: spending cap reached"}, "spend_cap"),
        ({"code": 429, "message": "overloaded"}, "spend_cap"),
    ],
)
def test_structured_error_keeps_its_class(harness, exit_code, error, code):
    body = {"error": error}
    if harness == "codex":
        body["type"] = "turn.failed"
    assert classify(result(harness, exit_code=exit_code, stdout=json.dumps(body))).code == code


def test_a_token_count_never_names_the_class_of_a_structured_error():
    stdout = json.dumps({"error": {"message": "boom"}, "stats": {"tokens": 503}})
    assert classify(result("gemini", stdout=stdout)).code == "spend_cap"


def test_a_reply_about_rate_limits_is_not_a_throttle():
    reply = {"type": "agent_message", "text": "Added a rate limit of 5 requests per minute."}
    stdout = json.dumps({"type": "item.completed", "item": reply})
    assert classify(result("codex", stdout=stdout, stderr="boom")).code == "spend_cap"


# ── #118: a Bedrock payment-instrument rejection is billing ──────────────

_BAD_PAYMENT = "INVALID_PAYMENT_INSTRUMENT:A valid payment instrument must be provided."
_BEDROCK_STDERR = (
    "An error occurred (AccessDeniedException) when calling the InvokeModel operation: "
    f"Model access is denied due to {_BAD_PAYMENT}"
)


def _assert_credits_depleted(verdict):
    assert verdict.code == "credits_depleted"
    assert verdict.retry is False
    assert (verdict.lane_closed, verdict.operator_action_required) == (True, True)


@pytest.mark.parametrize("harness", ["gemini", "claude", "codex", "openrouter"])
@pytest.mark.parametrize(
    "stderr",
    [
        _BEDROCK_STDERR,
        f"403 {_BEDROCK_STDERR}",
        "INVALID_PAYMENT_INSTRUMENT",
        "InvalidPaymentInstrument",
        "invalid payment instrument",
        # JSON on stderr, and JSON inside a JSON string.
        json.dumps({"__type": "AccessDeniedException", "message": _BAD_PAYMENT}),
        "boom " + json.dumps({"error": json.dumps({"message": _BAD_PAYMENT})}),
        # A billing signal wins over every class checked after it.
        f"429 rate limit: requests per minute. Retry-After: 2. {_BAD_PAYMENT}",
        f"401 unauthorized. {_BAD_PAYMENT}",
        f"503 overloaded. {_BAD_PAYMENT}",
        f"ModelNotFoundError: x. {_BAD_PAYMENT}",
    ],
)
def test_invalid_payment_instrument_text_is_billing(harness, stderr):
    _assert_credits_depleted(classify(result(harness, stderr=stderr)))


@pytest.mark.parametrize("harness", ["gemini", "claude", "codex"])
@pytest.mark.parametrize("exit_code", [0, 1])
@pytest.mark.parametrize(
    "error",
    [
        {"code": 403, "type": "AccessDeniedException", "message": _BAD_PAYMENT},
        {"code": "INVALID_PAYMENT_INSTRUMENT", "message": "access denied"},
        {"code": 503, "message": f"overloaded: {_BAD_PAYMENT}"},
    ],
)
def test_invalid_payment_instrument_structured_error_is_billing(harness, exit_code, error):
    body = {"error": error}
    if harness == "codex":
        body["type"] = "turn.failed"
    run = result(harness, exit_code=exit_code, stdout=json.dumps(body))
    _assert_credits_depleted(classify(run))


def test_invalid_payment_instrument_in_a_claude_error_result_is_billing():
    body = {"is_error": True, "api_error_status": 403, "result": f"API Error: 403 {_BAD_PAYMENT}"}
    _assert_credits_depleted(classify(result("claude", exit_code=0, stdout=json.dumps(body))))


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        # The more specific spending cap is still checked first.
        (f"spending cap reached. {_BAD_PAYMENT}", "spend_cap"),
        # Part of a longer word, or only in a docs URL.
        ("invalid payment instrumentation", "error"),
        ("uninvalid_payment_instrument", "error"),
        # Part of a longer identifier: "_" or a digit on either side.
        ("NOT_INVALID_PAYMENT_INSTRUMENT", "error"),
        ("invalid_payment_instrument_count=0", "error"),
        ("2INVALID_PAYMENT_INSTRUMENT", "error"),
        ("INVALID_PAYMENT_INSTRUMENT2", "error"),
        ("boom, see https://example.invalid/errors#INVALID_PAYMENT_INSTRUMENT", "error"),
        # Neighbouring wording keeps its class.
        ("AccessDeniedException: Model access is denied", "error"),
        ("INVALID_ARGUMENT: payment instrument on file", "error"),
        ("401 invalid api key", "auth_failure"),
        ("429 rate limit: add a payment instrument", "spend_cap"),
        ("402 payment required", "credits_depleted"),
    ],
)
def test_invalid_payment_instrument_leaves_adjacent_classes_alone(stderr, code):
    assert classify(result("claude", stderr=stderr)).code == code


@pytest.mark.parametrize("harness", ["gemini", "claude", "codex", "openrouter"])
def test_a_longer_payment_identifier_does_not_override_an_auth_failure(harness):
    stderr = "401 unauthorized, invalid_payment_instrument_count=0"
    verdict = classify(result(harness, stderr=stderr))
    assert verdict.code == "auth_failure"
    # A rejected credential never reroutes to another vendor; billing would.
    assert (verdict.eligible, verdict.retry) == (False, False)
    assert verdict == classify(result(harness, stderr="401 unauthorized"))


def test_a_redacted_secret_never_reads_as_an_invalid_payment_instrument():
    value = "INVALID_PAYMENT_INSTRUMENT"
    run = result("claude", stderr=f"boom {value}")
    assert classify(run, subprocess_env={"OPENROUTER_API_KEY": value}).code == "error"

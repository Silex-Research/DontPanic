"""Design-review envelope: a repeated JSON key is refused (#117).

``json.loads`` keeps the last value of a repeated key, so a reviewer response
saying ``needs_changes`` then ``signed_off`` used to parse as a sign-off and
advance the convergence ledger. The invariant every test protects: an envelope
that repeats any key is ``blocked`` and is never a completed review.
"""

from __future__ import annotations

import json
from itertools import permutations
from pathlib import Path

import pytest

from dontpanic_orchestrate.plan_review import design_review as dr
from dontpanic_orchestrate.tests.test_design_review_convergence import (
    _FEATURES,
    _CodexLikeReviewer,
    _feature,
    _finding,
    _hermetic_codex_home,  # noqa: F401 — autouse fixture: tmp CODEX_HOME
    _lock_volley,
    _make_plan,
    _write_features,
)
from dontpanic_orchestrate.tests.test_design_review_ledger_integrity import (
    _assert_unchanged_relock_dispatches,
    _ledger_path,
    _RawReviewer,
)

PID = "2026-11-23-901-feat-converge"
_SIGNED = {"verdict": "signed_off", "findings": []}
_VERDICTS = ("signed_off", "needs_changes", "blocked")
_NEEDS_THEN_SIGNED = '{"verdict": "needs_changes", "findings": [], "verdict": "signed_off"}'


def _assert_refused(env: dr.DesignVolleyEnvelope, *keys: str) -> None:
    assert env.verdict == "blocked"
    assert env.findings == []
    assert env.unrecognized == [{"findings": {"repeated_keys": sorted(keys)}}]
    assert env.reviewed is False
    assert dr.ledger_advances(env) is False


# ───────────────────────────── repeated verdict ─────────────────────────────


@pytest.mark.parametrize(("first", "second"), list(permutations(_VERDICTS, 2)))
def test_conflicting_verdicts_are_refused_in_either_order(first: str, second: str) -> None:
    raw = f'{{"verdict": "{first}", "findings": [], "verdict": "{second}"}}'
    _assert_refused(dr.parse_design_envelope(raw), "verdict")


@pytest.mark.parametrize(
    "raw",
    [
        f"```json\n{_NEEDS_THEN_SIGNED}\n```",
        '{"verdict": "needs_changes", "verd\\u0069ct": "signed_off"}',
        '{"verdict": "signed_off", "verdict": "needs_changes", "verdict": "signed_off"}',
        '{"verdict": "APPROVED", "verdict": "signed_off"}',
        '{"verdict": null, "verdict": "signed_off"}',
    ],
    ids=["fenced", "escaped_key", "three_verdicts", "unknown_first", "null_first"],
)
def test_conflicting_verdict_variants_are_refused(raw: str) -> None:
    _assert_refused(dr.parse_design_envelope(raw), "verdict")


@pytest.mark.parametrize("verdict", _VERDICTS)
def test_identical_repeated_verdict_is_refused(verdict: str) -> None:
    raw = f'{{"verdict": "{verdict}", "verdict": "{verdict}"}}'
    _assert_refused(dr.parse_design_envelope(raw), "verdict")


@pytest.mark.parametrize("verdict", _VERDICTS)
def test_single_verdict_is_still_accepted(verdict: str) -> None:
    # The same key in sibling objects is not a repeat.
    findings = [_finding("F002"), _finding("F009", "oversize", "warn")]
    env = dr.parse_design_envelope(json.dumps({"verdict": verdict, "findings": findings}))
    assert env.verdict == verdict
    assert [f.to_dict() for f in env.findings] == findings
    assert env.unrecognized == [] and env.reviewed is True


@pytest.mark.parametrize("template", ["{}\n{}", "```json\n{}\n```\n```json\n{}\n```"])
def test_two_whole_envelopes_are_blocked(template: str) -> None:
    raw = template.format('{"verdict": "needs_changes"}', '{"verdict": "signed_off"}')
    env = dr.parse_design_envelope(raw)
    assert env.verdict == "blocked" and dr.ledger_advances(env) is False


# ─────────────────────────── other repeated keys ────────────────────────────


def test_repeated_findings_cannot_drop_a_blocking_finding() -> None:
    block = json.dumps(_finding("F002"))
    raw = f'{{"verdict": "signed_off", "findings": [{block}], "findings": []}}'
    _assert_refused(dr.parse_design_envelope(raw), "findings")


def test_repeated_feature_id_cannot_scope_a_finding_out_to_a_signoff() -> None:
    """The last ``feature_id`` is out of scope, so keeping it would downgrade
    needs_changes to signed_off without any repeated verdict."""
    prior = {
        "feature_hashes": {f["id"]: dr.feature_hash(f) for f in _FEATURES},
        "open_findings": [],
        "verdict": "signed_off",
    }
    changed = [_feature("F002", "a small helper, CHANGED"), *_FEATURES[1:]]
    scope = dr.compute_scope(changed, prior)
    assert scope.mode == "scoped" and scope.in_scope == ("F002",)
    raw = (
        '{"verdict": "needs_changes", "findings": [{"kind": "oversize", "severity": "block",'
        ' "feature_id": "F002", "feature_id": "F010", "evidence": "too big"}]}'
    )
    env = dr.run_design_volley("p1", changed, auditor=_RawReviewer([raw]), scope=scope)
    _assert_refused(env, "feature_id")


# ──────────────────────────── volley and ledger ─────────────────────────────


def test_refused_summary_never_falls_back_to_raw_response() -> None:
    class _CleanRaw(_RawReviewer):
        def dispatch(self, task):  # type: ignore[override]
            result = super().dispatch(task)
            result.raw_response = json.dumps(_SIGNED)
            return result

    env = dr.run_design_volley("p1", _FEATURES, auditor=_CleanRaw([_NEEDS_THEN_SIGNED]))
    _assert_refused(env, "verdict")


def test_conflicting_verdicts_never_write_the_ledger(tmp_path: Path) -> None:
    plan_dir = _make_plan(tmp_path, _FEATURES)
    out = _lock_volley(plan_dir, _RawReviewer([_NEEDS_THEN_SIGNED]))
    assert "verdict=blocked" in out, out
    assert '"repeated_keys": ["verdict"]' in out, out
    assert not _ledger_path(plan_dir).exists()
    _assert_unchanged_relock_dispatches(plan_dir)


def test_conflicting_verdicts_never_advance_an_existing_ledger(tmp_path: Path) -> None:
    plan_dir = _make_plan(tmp_path, _FEATURES)
    _lock_volley(plan_dir, _CodexLikeReviewer([_SIGNED]))
    before = _ledger_path(plan_dir).read_bytes()
    _write_features(plan_dir, PID, [*_FEATURES[:2], _feature("F010", "retries with jitter")])
    reviewer = _RawReviewer([_NEEDS_THEN_SIGNED])
    _lock_volley(plan_dir, reviewer)
    assert reviewer.calls == 1
    assert _ledger_path(plan_dir).read_bytes() == before

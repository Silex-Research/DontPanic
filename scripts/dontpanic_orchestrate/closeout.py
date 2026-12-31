"""Plan 2026-05-11-002 v3 F004 — operator-resolved close-out workflow.

When a volley terminates ``stopped_no_progress`` and the operator judges
the audit finding as non-defect (e.g. ``spec_ambiguity`` from v3 F003),
the close-out path needs three artifacts the operator would otherwise
hand-author:

  1. ``evidence/closeout-memo.md`` — minimal markdown template recording
     ``status: operator_resolved``, the named class, and a summary lifted
     from the latest auditor envelope so the operator's edits start from
     real context.
  2. ``audit/gate-state.json`` clearance of ``breaker:no_progress`` via
     :func:`gate_pause.approve_gate`.
  3. ``audit/signoff-<plan_id>.json`` marking the feature
     ``operator_resolved`` (``signoff: true``, ``next_action: merge``,
     ``signoff_reason`` names the class).

Plus a passes-flip on ``features.json`` so the feature is not re-queued
on the next dispatch.

Transaction order (v3 F004 i1 audit fix; DPN-009a/b): "stage-then-commit".
Validation + payload construction happens in memory FIRST; nothing touches
disk until the signoff envelope is built and validated. Both close paths then
commit through one helper (:func:`_commit_close`), in this order:

  1. ``evidence/closeout-memo-<feature>.md``
  2. ``audit/signoff-<plan>.json``  (durable record of operator decision)
  3. ``audit/operator-resolution-<plan>-<feature>.json``
  4. ``features.json``               (passes flip + evidence_refs append)
  5. ``audit/gate-state.json``      (``approve_gate`` pops the breaker — last,
     so an unfinished close still has an active breaker and the SAME command
     completes it, unless the close of another feature cleared it: then
     ``--allow-missing-breaker`` does)

Every file is replaced whole through the no-follow evidence writer
(:mod:`signoff_writer`), so an interrupted close never leaves a torn record.
Each file 1-4 is first set aside under a hidden name (``.<name>.<tag>.prior``,
same directory, one random tag per close). A failed write or a Ctrl-C in 1-4
renames them back, ``features.json`` first, which needs no free space; a
finished close removes them. After a failed step 5, a kill, or a rename that
fails too, they stay there. The memo goes back last, and not at all when a
side-car could not be put back: the new memo is then the only current record that
is sure to hold that side-car's ``--note``, and no later close reads the note from
a set-aside copy.

The rename that replaces ``features.json`` is what publishes the decision. The
side-car is replaced before it, so until then the set-aside side-car, not the
current one, names the class that the evidence note in ``features.json`` may
still have. A close after a kill has to know which of the two holds, and reads it
from what that rename leaves behind, never from the note, which is the operator's
to edit (:class:`_Baseline`, :func:`signoff_writer.was_replaced`).

Re-running a finished ``close --operator-resolved`` needs
``--allow-missing-breaker`` (the breaker is gone) and is idempotent: memo,
signoff and side-car are refreshed, features flip is a no-op. The new memo keeps
the one it replaces and an earlier ``--note`` (:func:`_keep_operator_text`).

Design notes:
  * No ``agent-conventions`` schema changes — the existing Signoff
    envelope shape is what we write. The operator-resolved semantics
    live in ``signoff_reason`` + ``next_action``.
  * The class string is validated against the v0 7-class taxonomy
    (the 6 v0 classes + ``spec_ambiguity`` from v3 F003) when supplied
    via the CLI. Other strings raise :class:`CloseoutError`.
  * Refuses to run when ``breaker:no_progress`` is not currently active
    on the plan — defends against operators close-ing a feature that
    didn't actually hit the no-progress terminal. Override path is to
    pop the breaker manually first.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dontpanic_orchestrate import circuit_breakers, gate_pause, signoff_writer

CLOSEOUT_MEMO_RELPATH = Path("evidence") / "closeout-memo.md"
"""Legacy shared path. Retained ONLY so the conflict guard can still find and
attribute memos written before close-out artifacts were named per feature.
Never write here — use :func:`closeout_memo_relpath`."""


class CloseoutArtifactConflict(RuntimeError):
    """A close-out write would have destroyed another feature's record.

    Raised instead of overwriting. The previous behaviour was a silent
    clobber with a zero exit code: three artifacts were named per PLAN while
    the operation they record is per FEATURE, so the Nth operator-resolved
    close on a plan replaced the (N-1)th. Measured across the fleet on
    2026-08-14: 13 plans, 51 memos destroyed, worst case one plan whose memo
    had held 16 different feature ids. See
    ``docs/solutions/2026-08-14-closeout-memo-clobber.md``.
    """


def closeout_memo_relpath(feature_id: str) -> Path:
    """Memo path for ONE feature's close-out.

    Named for the feature because that is what the memo records. The audit
    envelopes already got this right (``codex-auditor-F002-i1.json`` carries
    both feature and iteration); the close path simply never adopted the
    convention.
    """
    return Path("evidence") / f"closeout-memo-{feature_id}.md"


def _artifact_feature_id(path: Path) -> str | None:
    """The feature a close-out artifact says it belongs to, or None.

    Reads the markdown frontmatter of a memo or the ``feature_id`` key of a
    JSON sidecar. Returns None when the file is absent, unreadable, or simply
    does not say — an artifact we cannot attribute is not evidence that we are
    about to destroy someone else's record.
    """
    try:
        if not path.is_file():
            return None
        if path.suffix == ".json":
            data = json.loads(path.read_text())
            value = data.get("feature_id") if isinstance(data, dict) else None
            return str(value) if value else None
        for line in path.read_text().splitlines()[:12]:
            if line.startswith("feature_id:"):
                return line.split(":", 1)[1].strip() or None
    except (OSError, json.JSONDecodeError):
        return None
    return None


def assert_artifact_not_another_features(path: Path, *, feature_id: str) -> None:
    """Refuse to write over a close-out artifact belonging to a DIFFERENT feature.

    Only a POSITIVE mismatch refuses. Re-running a close for the same feature
    is a legitimate refresh, and an unattributable file does not block — being
    unable to read a file is not proof that it holds something precious, and
    refusing there would strand operators behind an artifact nobody can name.
    """
    found = _artifact_feature_id(path)
    if found is not None and found != feature_id:
        raise CloseoutArtifactConflict(
            f"{path} records feature {found}, but this close is for {feature_id}. "
            f"Refusing to overwrite it — writing here is how 51 close-out records "
            f"were destroyed across 13 plans before this guard existed. Move or "
            f"rename the existing artifact if it is genuinely stale."
        )


def operator_resolution_path(plan_dir: Path, plan_id: str, feature_id: str | None = None) -> Path:
    """v3 F004 i1 fix: side-car file recording operator-resolution metadata.

    The Signoff schema has ``extra='forbid'`` so we can't attach
    ``operator_resolution`` directly onto the validated payload. Same idiom
    as ``charter-compliance-{plan_id}.json`` (plan 2026-05-02-003 F002) and
    ``patch_completeness`` (plan 2026-05-01-004 F003) — keep extra blocks in
    sibling files so the canonical envelope stays schema-clean. Downstream
    consumers learn this layout from one place; the auditor's i1 finding
    flagged the original in-band attach as schema-invalid.
    """
    if feature_id:
        return plan_dir / "audit" / f"operator-resolution-{plan_id}-{feature_id}.json"
    # Legacy shared name. Kept resolvable so the conflict guard can attribute
    # sidecars written before close-out artifacts were named per feature.
    return plan_dir / "audit" / f"operator-resolution-{plan_id}.json"

# v0 7-class taxonomy (auditor_taxonomy.FindingClass). Kept duplicated as a
# frozenset rather than imported so a stray import-time cycle can't break the
# CLI surface; the taxonomy module imports nothing from this one.
KNOWN_CLOSEOUT_CLASSES: frozenset[str] = frozenset(
    {
        "implementation_defect",
        "environmental_reproduction_failure",
        "evidence_shape_disagreement",
        "scope_overreach",
        "spec_ambiguity",
        "unknown",
        # Catch-all for operator-supplied classes outside the v0 taxonomy.
        # Recorded verbatim in the signoff reason; allowed so the CLI
        # surface doesn't get in the operator's way when the volley terminal
        # has no classification at all (zero findings, classifier sidecar
        # missing). Operator types `--reason operator_judgment` and the
        # workflow proceeds.
        "operator_judgment",
    }
)


# Plan 2026-06-02-002 F002 — honest TERMINAL classes for the operator-finish
# close path. Distinct from KNOWN_CLOSEOUT_CLASSES (which are no-progress finding
# classes): these name WHAT terminal the operator is finishing, not a
# classification of an auditor finding. Each carries its own eligibility check
# (see run_operator_finish) so the close cannot be a relabel of an unresolved
# audit:
#   - signed_off_adjacent: auditor signed off but a downstream gate (e.g.
#     patch-completeness on untracked files) blocked the automated finalize.
#     ANTI-BYPASS: refuses unless the latest auditor verdict IS signed_off.
#   - staging_blocked: a recorded downstream-gate block (e.g. patch_completeness
#     fail) is its required evidence.
#   - operator_verified: operator ran their own verification; the rationale note
#     is required and recorded.
TERMINAL_FINISH_CLASSES: frozenset[str] = frozenset(
    {"signed_off_adjacent", "staging_blocked", "operator_verified"}
)


class CloseoutError(RuntimeError):
    """Raised when the close-out workflow cannot proceed safely."""


@dataclass(frozen=True)
class CloseoutResult:
    plan_id: str
    feature_id: str
    reason_class: str
    memo_path: Path
    signoff_path: Path
    breaker_cleared: bool
    features_json_path: Path
    features_passes_flipped: bool


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_record(plan_dir: Path, path: Path, text: str) -> None:
    """Replace the close-out record ``path`` whole, through the shared
    no-follow evidence writer."""
    signoff_writer.safe_write_evidence_text(plan_dir, path.relative_to(plan_dir).parts, text)


def _commit_plan_signoff(plan_dir: Path, signoff_path: Path, payload: dict[str, Any]) -> None:
    """Write the plan-level signoff envelope (DPN-012b: never through a link)."""
    _write_record(plan_dir, signoff_path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


# What :mod:`gate_pause` records in ``history`` about one gate, which it names.
_GATE_ACTIONS = frozenset(
    {
        "approve",
        "resume_all",
        "legacy_upfront_pre_merge",
        "breaker_trip",
        "defer_trip",
        "defer_clear",
        "pre_resume_after_child_arm",
        "pre_resume_after_child_clear",
    }
)


def _require_readable_gate_state(plan_dir: Path) -> None:
    """Refuse a gate state that is there but cannot be read: a truncated write,
    or gates in another form than :mod:`gate_pause` writes. It takes either for
    "no active breaker", or fails on it once the feature passes already."""
    path = gate_pause.gate_state_path(plan_dir)
    breakers = [circuit_breakers.gate_name(kind) for kind in circuit_breakers.BreakerKind]

    def require_gates(names: Any, where: str, *, breaker: bool = False) -> None:
        if not isinstance(names, list):
            raise ValueError(f"{where} is not a list")
        for name in names:
            if not isinstance(name, str) or not name.strip():
                raise ValueError(f"{where} names {name!r}, which is not a gate")
            meant = breaker or name.startswith("breaker:") or f"breaker:{name}" in breakers
            if meant and name not in breakers:
                raise ValueError(f"{where} names {name!r}, which is not a breaker")

    try:
        raw = signoff_writer._safe_read_bytes(plan_dir, *path.relative_to(plan_dir).parts)
        state = {} if raw is None else json.loads(raw.decode("utf-8"))
        if not isinstance(state, dict):
            raise ValueError("not a JSON object")
        # Everything that clearing a breaker reads.
        require_gates(state.get("active_breakers", []), "active_breakers", breaker=True)
        for key in ("pause_gates", "active_defers", "active_pre_resume_after_children"):
            require_gates(state.get(key, []), key)
        cleared = state.get("cleared_gates") or []
        require_gates(list(cleared) if isinstance(cleared, dict) else cleared, "cleared_gates")
        if not isinstance(state.get("history", []), list):
            raise ValueError("history is not a list")
        for event in state.get("history", []):
            action = event.get("action") if isinstance(event, dict) else None
            if not isinstance(action, str) or not action.strip():
                raise ValueError("history has an entry that is not an event")
            if action in _GATE_ACTIONS or "gate" in event:
                require_gates([event.get("gate")], "history", breaker=action == "breaker_trip")
            require_gates(event.get("pause_gates", []), "history")
        json.dumps(state, ensure_ascii=False).encode("utf-8")  # it can be written again
    except (OSError, ValueError, signoff_writer.SignoffWriteError) as exc:
        raise CloseoutError(
            f"the gate state {path} cannot be read ({exc}), so whether a breaker is active is "
            f"unknown. Restore the file and re-run the same command."
        ) from exc


def _commit_close(
    plan_dir: Path,
    *,
    plan_id: str,
    feature_id: str,
    reason_class: str,
    memo_body: str,
    signoff: dict[str, Any],
    resolution: dict[str, Any],
) -> CloseoutResult:
    """DPN-009a/b — the one commit of :func:`run_close_out` and
    :func:`run_operator_finish`, in the order the module docstring gives.

    A symlink at any of the five files, or at ``evidence/`` or ``audit/``, is
    refused with :class:`CloseoutError` before the first write, and so is a
    gate state that cannot be read; any other error propagates unchanged. When
    a write up to and including ``features.json`` fails or is interrupted, the
    rollback restores the four records and leaves the breaker untouched. If
    restoring a previous side-car fails, rollback keeps the new memo so the
    next close can recover the earlier note. If clearing the breaker
    fails, it stays active, a re-run clears it, and the earlier records stay
    set aside."""
    memo_path = plan_dir / closeout_memo_relpath(feature_id)
    signoff_path = signoff_writer.signoff_path(plan_dir, plan_id)
    resolution_path = operator_resolution_path(plan_dir, plan_id, feature_id)
    # Refuse rather than destroy: both the per-feature target and the legacy
    # shared path are checked, so a memo written before per-feature naming is
    # still protected from a close for a different feature.
    for candidate in (
        memo_path,
        plan_dir / CLOSEOUT_MEMO_RELPATH,
        resolution_path,
        operator_resolution_path(plan_dir, plan_id),
    ):
        assert_artifact_not_another_features(candidate, feature_id=feature_id)

    memo, plan_signoff, side_car = (
        path.relative_to(plan_dir).parts for path in (memo_path, signoff_path, resolution_path)
    )
    tag = secrets.token_hex(6)
    # What puts each record back: its set-aside copy, or None when there was no such
    # file, and then a hidden file that must not go before the record is back.
    asides: dict[tuple[str, ...], tuple[str, ...] | None] = {}
    goes_last: dict[tuple[str, ...], tuple[str, ...]] = {}

    def set_aside(record: tuple[str, ...], name: str = tag) -> None:
        # Noted first: a Ctrl-C may come as soon as the copy is there.
        asides[record] = signoff_writer.aside_name(record, name)
        if not signoff_writer.safe_set_aside_evidence(plan_dir, record, name):
            asides[record] = None

    try:
        _require_readable_gate_state(plan_dir)
        earlier = {
            r: signoff_writer._safe_read_bytes(plan_dir, *r)
            for r in (memo, plan_signoff, side_car, _FEATURES)
        }
        note = _read_side_car(plan_dir, side_car).get("note")
        memo_body = _keep_operator_text(
            memo_body,
            (earlier[memo] or b"").decode("utf-8"),
            note if note != resolution.get("note") else None,
        )
        unfinished = _unfinished_baseline(plan_dir, side_car, feature_id)

        set_aside(memo)
        if unfinished:
            # The side-car is from the unfinished close. What was decided before
            # that one still holds, now under this close's tag.
            set_aside(side_car, f"{tag}.retry")
            baseline = _Baseline(unfinished.record, tag, unfinished.first)
            asides[unfinished.name] = baseline.name
            signoff_writer.safe_put_back_evidence(plan_dir, baseline.name, unfinished.name)
        elif earlier[side_car] is not None:
            baseline = _Baseline(side_car, tag)
            set_aside(side_car)
        else:
            baseline = _Baseline(_FEATURES, tag, f".first-{feature_id}")
            asides[side_car], goes_last[side_car] = None, baseline.name
            signoff_writer.safe_set_aside_evidence(plan_dir, _FEATURES, tag + baseline.first)
        set_aside(plan_signoff)  # here, so that a rollback has put it back before the side-car
        earlier_class = baseline.decided_class(plan_dir)

        _write_record(plan_dir, memo_path, memo_body)
        _commit_plan_signoff(plan_dir, signoff_path, signoff)
        # The Signoff schema has extra='forbid', so the operator-resolution
        # metadata lives in this side-car (v3 F004 i1 fix).
        _write_record(
            plan_dir, resolution_path, json.dumps(resolution, indent=2, ensure_ascii=False) + "\n"
        )
        features_text, features_changed = _render_feature_passes(
            plan_dir,
            feature_id,
            reason_class=reason_class,
            memo_relpath=str(closeout_memo_relpath(feature_id)),
            earlier_class=earlier_class,
        )
        # Also when only the decision is new and the file stays as it is: this
        # rename is what publishes it.
        if features_changed or unfinished or earlier_class != reason_class:
            asides[_FEATURES] = signoff_writer.aside_name(_FEATURES, tag)
            goes_last[_FEATURES] = signoff_writer.prepared_name(_FEATURES, tag)
            signoff_writer.safe_replace_evidence_keeping_prior(
                plan_dir, _FEATURES, features_text.encode("utf-8"), tag
            )
    except BaseException as exc:
        # Restore features.json before removing evidence of a pass. Restore
        # the memo last, once the side-car holds its own rationale again.
        for record, aside in reversed(asides.items()):
            try:
                if aside is None:  # there was none
                    signoff_writer.safe_unlink_evidence(plan_dir, record)
                else:
                    with contextlib.suppress(FileNotFoundError):  # stopped before it was set aside
                        signoff_writer.safe_put_back_evidence(plan_dir, record, aside)
                if record in goes_last:
                    signoff_writer.safe_unlink_evidence(plan_dir, goes_last[record])
            except (OSError, signoff_writer.SignoffWriteError):
                if record == _FEATURES:
                    break  # it may still pass, so its evidence stays
                if record == side_car and aside:
                    break  # only the new memo has the earlier one's --note, so it stays
        if isinstance(exc, signoff_writer.SignoffWriteError):
            raise CloseoutError(f"cannot close out {feature_id}: {exc}") from exc
        raise

    # False (nothing written) when the breaker is not active.
    breaker_gate = circuit_breakers.gate_name(circuit_breakers.BreakerKind.NO_PROGRESS)
    try:
        breaker_cleared = gate_pause.approve_gate(
            plan_dir, breaker_gate, plan_id=plan_id, actor="operator"
        )
    except signoff_writer.SignoffWriteError as exc:
        raise CloseoutError(
            f"{feature_id} is closed out, but {breaker_gate} could not be cleared and is "
            f"still active; fix the path and re-run the same command: {exc}"
        ) from exc

    with contextlib.suppress(OSError, signoff_writer.SignoffWriteError):
        # The baseline goes first, and when it cannot go, nothing does: without the
        # copy of features.json, this close would seem unfinished.
        if unfinished:
            signoff_writer.safe_put_back_evidence(plan_dir, unfinished.spent, baseline.name)
        else:
            signoff_writer.safe_unlink_evidence(plan_dir, baseline.name)
        for aside in filter(None, asides.values()):
            signoff_writer.safe_unlink_evidence(plan_dir, aside)

    return CloseoutResult(
        plan_id=plan_id,
        feature_id=feature_id,
        reason_class=reason_class,
        memo_path=memo_path,
        signoff_path=signoff_path,
        breaker_cleared=breaker_cleared,
        features_json_path=plan_dir / "features.json",
        features_passes_flipped=features_changed,
    )


def _is_feature_envelope_name(name: str, feature_id: str) -> bool:
    """True when ``name`` is ``<vendor>-<role>-<feature_id>-i<N>.json``."""
    if not name.endswith(".json"):
        return False
    # The feature_id segment must match exactly so F001 doesn't pick up
    # F010 envelopes.
    parts = name[:-5].split("-")
    if len(parts) < 4 or feature_id not in parts:
        return False
    # Role must be implementer or auditor — skip patch-completeness etc.
    return any(part in {"implementer", "auditor"} for part in parts)


def _audit_paths_for_feature(plan_dir: Path, feature_id: str) -> list[Path]:
    """Return the audit envelope paths for ``feature_id``, in append order
    (implementer-i0, auditor-i0, implementer-i1, auditor-i1, ...).

    Files in ``<plan_dir>/audit/`` follow the
    ``<vendor>-<role>-<feature_id>-i<N>.json`` convention written by
    :mod:`audit_writer`. Patches like ``patch-completeness-*.json`` and
    ``gate-state.json`` are skipped.
    """
    audit_dir = plan_dir / "audit"
    if not audit_dir.is_dir():
        return []
    matches = [
        p
        for p in sorted(audit_dir.iterdir())
        if _is_feature_envelope_name(p.name, feature_id) and p.is_file()
    ]

    # Sort by (iteration, role-precedence) so implementer-iN precedes auditor-iN.
    def _sort_key(path: Path) -> tuple[int, int]:
        stem = path.name[:-5]
        # iteration suffix: last segment is "i<N>".
        iter_seg = stem.rsplit("-", 1)[-1]
        iteration = int(iter_seg[1:]) if iter_seg.startswith("i") and iter_seg[1:].isdigit() else 0
        # implementer (0) before auditor (1).
        role_rank = 0 if "implementer" in stem else 1 if "auditor" in stem else 2
        return (iteration, role_rank)

    matches.sort(key=_sort_key)
    return matches


def _auditor_iteration_of(path: Path) -> int:
    """Parse the ``i<N>`` iteration suffix from an audit envelope filename.
    Returns 0 when the suffix is absent or malformed."""
    stem = path.name[:-5] if path.name.endswith(".json") else path.name
    iter_seg = stem.rsplit("-", 1)[-1]
    return int(iter_seg[1:]) if iter_seg.startswith("i") and iter_seg[1:].isdigit() else 0


def _latest_auditor_envelope(audit_paths: list[Path]) -> dict[str, Any] | None:
    """Return the parsed JSON of the freshest auditor envelope, or None when no
    auditor envelope is present. When the freshest one cannot be read (e.g. a
    truncated write), the latest verdict is unknown: :class:`CloseoutError`,
    never the envelope before it.

    Plan 2026-05-30-002 F002 (D028 fix): rank by modification time (freshest
    wins), with the iteration index as the tie-break. Re-dispatching a feature
    reuses the ``<vendor>-auditor-<FNNN>-iN.json`` filename per iteration, so a
    superseded run with more iterations can leave a STALE higher-index envelope
    on disk. Selecting by iteration index alone (the old ``reversed()`` walk)
    let that stale ``i1 needs_changes`` outrank a fresh ``i0 signed_off``,
    mislabeling ``latest_audit_status`` and refusing a valid finalize.

    The common cases are unchanged: a single envelope returns itself; a
    monotonic run (i0,i1,i2 written in order, so mtime increases with the
    index) still resolves to the highest index. The iteration tie-break keeps
    same-mtime (coarse-filesystem / same-second) writes ranked by index, so a
    true monotonic run is never mis-ordered on a timestamp tie.
    """
    auditors = [p for p in audit_paths if "auditor" in p.name]
    if not auditors:
        return None
    latest = max(auditors, key=lambda p: (p.stat().st_mtime, _auditor_iteration_of(p)))
    try:
        envelope = json.loads(latest.read_bytes())
        if not isinstance(envelope, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as exc:
        raise CloseoutError(
            f"the latest auditor envelope {latest} cannot be read ({exc}), so the latest "
            f"verdict is unknown; an earlier one is not used in its place. Re-run that audit "
            f"or restore the file."
        ) from exc
    return envelope


def _lift_auditor_summary(envelope: dict[str, Any] | None) -> str:
    """Pull a short summary string from the auditor envelope.

    Preference order: ``summary`` field (truncated to 800 chars), then a
    concatenation of finding ``issue`` excerpts, then a generic placeholder.
    """
    if isinstance(envelope, dict):
        summary = envelope.get("summary")
        if isinstance(summary, str) and summary.strip():
            text = summary.strip()
            if len(text) > 800:
                text = text[:797] + "..."
            return text
        findings = envelope.get("findings")
        if isinstance(findings, list) and findings:
            parts: list[str] = []
            for f in findings[:5]:
                if isinstance(f, dict):
                    issue = f.get("issue")
                    if isinstance(issue, str) and issue.strip():
                        parts.append(f"- {issue.strip()}")
            if parts:
                return "Latest auditor findings:\n" + "\n".join(parts)
    return "(no auditor envelope summary available — operator should fill in)"


def render_closeout_memo(
    *,
    plan_id: str,
    feature_id: str,
    reason_class: str,
    auditor_envelope: dict[str, Any] | None,
    captured_at: str | None = None,
    status_label: str = "operator_resolved",
    decision_paragraph: str | None = None,
) -> str:
    """Pure renderer — returns the closeout-memo template body. Used by
    :func:`run_close_out` and by tests that pin the template shape.

    ``decision_paragraph`` (Plan 2026-06-02-002 F002): when supplied, replaces
    the default ``## Operator decision`` paragraph. The default paragraph
    describes a ``stopped_no_progress`` review + ``breaker:no_progress``
    clearance; the operator-finish close path passes a terminal-class-specific
    paragraph so the memo records the ACTUAL terminal (signed_off_adjacent /
    staging_blocked / operator_verified) instead of a no-progress pretence.
    ``status_label`` overrides the frontmatter ``status:`` line for the same
    reason."""
    captured = captured_at or _now_iso()
    auditor_status = "unknown"
    auditor_path_hint = "(latest auditor envelope not located)"
    if isinstance(auditor_envelope, dict):
        status = auditor_envelope.get("audit_status")
        if isinstance(status, str):
            auditor_status = status
        # We don't carry the path through to here; keep the hint generic so
        # callers can attach the real path if they want.
    summary = _lift_auditor_summary(auditor_envelope)
    default_paragraph = (
        f"This feature was closed under class `{reason_class}` after operator "
        f"review of a `stopped_no_progress` terminal. The audit finding is "
        f"recorded as non-defect; the close-out workflow generated this "
        f"template, cleared `breaker:no_progress`, wrote the signoff "
        f"envelope, and flipped `features.json` `passes: true` for this "
        f"feature."
    )
    lines = [
        "---",
        f"status: {status_label}",
        f"reason_class: {reason_class}",
        f"plan_id: {plan_id}",
        f"feature_id: {feature_id}",
        f"closed_at: {captured}",
        f"latest_audit_status: {auditor_status}",
        "---",
        "",
        f"# Closeout memo — {plan_id} / {feature_id}",
        "",
        "## Operator decision",
        "",
        decision_paragraph or default_paragraph,
        "",
        "## Latest auditor envelope summary (lifted automatically)",
        "",
        summary,
        "",
        "## Rationale (operator — fill in)",
        "",
        "<!--",
        "Explain in 2-4 sentences:",
        "  - Why the finding does not warrant a re-dispatch.",
        "  - What spec/doc/convention change (if any) should follow to",
        "    prevent the same friction next time.",
        "  - Any follow-up tickets, plan IDs, or D-entries to file.",
        "-->",
        "",
        "## Evidence references",
        "",
        f"- `audit/signoff-{plan_id}.json`",
        f"- `{auditor_path_hint}`",
        "",
    ]
    return "\n".join(lines) + "\n"


_CLOSED_AT_RE = re.compile(r"^closed_at: [-:\dT]+Z$", re.MULTILINE)  # as :func:`_now_iso` writes it


def _keep_operator_text(memo: str, earlier: str, earlier_note: Any) -> str:
    """The new ``memo`` with all of the ``earlier`` one, word for word.

    If the earlier memo starts with the same decision (closing time aside),
    everything after that stays where it is. Otherwise (another decision, e.g.
    another ``--note``, or the operator's own edits) all of it goes to the end.
    It is never split at a heading: the operator may have written the same one.

    ``earlier_note`` is the ``--note`` that only the replaced side-car is sure to
    hold; it goes to the end too."""
    # The last heading is the template's; nothing after it is the operator's yet.
    head = memo[: memo.rindex("\n## Rationale (operator")]
    closed_at = _CLOSED_AT_RE.search(earlier)
    if closed_at and earlier.startswith(
        same := _CLOSED_AT_RE.sub(lambda _: closed_at[0], head, count=1)
    ):
        memo = head + earlier[len(same) :]
    elif earlier:
        memo += f"\n## Earlier memo (kept by a later close)\n\n{earlier}\n"
    kept_note = f"\n## Earlier note (kept by a later close)\n\n{earlier_note}\n"
    if earlier_note and kept_note not in memo:
        memo += kept_note
    return memo


_FEATURES = ("features.json",)


@dataclass(frozen=True)
class _Baseline:
    """The copy that names the class last published to ``features.json``, kept while
    a close replaces the records: the side-car from before
    (``audit/.<side-car>.<tag>.prior``), or, for the first close of a feature, a
    ``features.json`` whose name says that there was none
    (``.features.json.<tag>.first-<feature>.prior``).

    A feature has at most one. When a close is killed before it publishes, the next
    one renames the baseline to its own tag instead of making another, so however
    often that happens, it names the same decision."""

    record: tuple[str, ...]
    tag: str
    first: str = ""

    @property
    def name(self) -> tuple[str, ...]:
        return signoff_writer.aside_name(self.record, self.tag + self.first)

    @property
    def spent(self) -> tuple[str, ...]:
        """Its name once a later decision is published: no longer a baseline."""
        return signoff_writer.aside_name(self.record, f"{self.tag}{self.first}.done")

    def decided_class(self, plan_dir: Path) -> Any:
        return None if self.first else _read_side_car(plan_dir, self.name).get("class")


def _unfinished_baseline(
    plan_dir: Path, side_car: tuple[str, ...], feature_id: str
) -> _Baseline | None:
    """The baseline of a close of this feature that was killed before it replaced
    ``features.json``. That of one killed after it is marked as spent here: the
    current side-car names the published decision then."""
    for record, first in ((side_car, ""), (_FEATURES, f".first-{feature_id}")):
        shape = rf"\.{re.escape(record[-1])}\.([0-9a-f]+){re.escape(first)}\.prior"
        for entry in plan_dir.joinpath(*record).parent.iterdir():
            if match := re.fullmatch(shape, entry.name):
                baseline = _Baseline(record, match[1], first)
                if not signoff_writer.was_replaced(plan_dir, _FEATURES, baseline.tag):
                    return baseline
                signoff_writer.safe_put_back_evidence(plan_dir, baseline.spent, baseline.name)
    return None


def _generated_note(reason_class: Any) -> str:
    """The evidence note as a close writes it."""
    return f"operator_resolved close-out (class={reason_class})"


def _read_side_car(plan_dir: Path, name: tuple[str, ...]) -> dict[str, Any]:
    """What the side-car ``name`` records. One that cannot be parsed counts as the
    operator's note, whole."""
    raw = signoff_writer._safe_read_bytes(plan_dir, *name) or b"{}"
    try:
        side_car = json.loads(raw)
    except ValueError:
        side_car = None
    return side_car if isinstance(side_car, dict) else {"note": raw.decode("utf-8", "replace")}


def _flip_feature_passes(
    plan_dir: Path,
    feature_id: str,
    *,
    reason_class: str,
    memo_relpath: str,
    extra_refs: list[dict[str, Any]] | None = None,
) -> tuple[Path, bool]:
    """Write what :func:`_render_feature_passes` returns, if it changed anything.

    Returns (path, changed) so callers can report whether the file was
    actually mutated. Idempotent — re-running on an already-flipped feature
    is a no-op."""
    features_json = plan_dir / "features.json"
    text, changed = _render_feature_passes(
        plan_dir,
        feature_id,
        reason_class=reason_class,
        memo_relpath=memo_relpath,
        extra_refs=extra_refs,
    )
    if changed:
        _write_record(plan_dir, features_json, text)
    return features_json, changed


def _render_feature_passes(
    plan_dir: Path,
    feature_id: str,
    *,
    reason_class: str,
    memo_relpath: str,
    extra_refs: list[dict[str, Any]] | None = None,
    earlier_class: Any = None,
) -> tuple[str, bool]:
    """The current ``features.json`` with ``passes: true`` for the matching
    feature, and whether that changed anything (if not, it is the same text).

    Preserves any pre-existing ``evidence_refs`` and appends a new entry
    pointing at the closeout memo (de-duplicated by uri).

    ``earlier_class``: the class last published to the file. If the note of an
    existing entry starts with what a close under that class writes, that part
    follows ``reason_class`` and the rest stays; any other note is the
    operator's and stays as it is.

    ``extra_refs`` lets callers append additional evidence refs (each a dict
    with at least a ``uri``) alongside the memo ref — e.g. the no-paid
    finalizer cites the signed_off auditor envelope so the flip points at the
    artifact that authorized it (F007 AC9). De-duplicated by uri like the memo.
    """
    features_json = plan_dir / "features.json"
    if not features_json.is_file():
        raise CloseoutError(f"features.json not found at {features_json}")
    text = features_json.read_bytes().decode("utf-8")
    data = json.loads(text)
    features = data.get("features")
    if not isinstance(features, list):
        raise CloseoutError(f"features.json missing a `features` array: {features_json}")

    target_idx: int | None = None
    for i, f in enumerate(features):
        if isinstance(f, dict) and f.get("id") == feature_id:
            target_idx = i
            break
    if target_idx is None:
        raise CloseoutError(
            f"feature {feature_id!r} not found in {features_json} "
            f"(available: {[f.get('id') for f in features if isinstance(f, dict)]})"
        )

    feature = features[target_idx]
    changed = False
    if not feature.get("passes"):
        feature["passes"] = True
        changed = True

    # Append the closeout-memo evidence ref unless already present.
    refs = feature.get("evidence_refs") or []
    if not isinstance(refs, list):
        refs = []
    memo_uri = memo_relpath
    memo_note = _generated_note(reason_class)
    memo_ref = next((r for r in refs if isinstance(r, dict) and r.get("uri") == memo_uri), None)
    old_note = str(memo_ref.get("note")) if memo_ref else ""
    generated = _generated_note(earlier_class)
    if memo_ref is None:
        refs.append({"type": "file", "uri": memo_uri, "note": memo_note})
        feature["evidence_refs"] = refs
        changed = True
    elif earlier_class not in (None, reason_class) and old_note.startswith(generated):
        memo_ref["note"] = memo_note + old_note.removeprefix(generated)
        changed = True

    # Append any caller-supplied evidence refs (e.g. the signed_off auditor
    # envelope) unless an entry with the same uri already exists.
    for ref in extra_refs or []:
        if not isinstance(ref, dict) or not ref.get("uri"):
            continue
        if any(isinstance(r, dict) and r.get("uri") == ref["uri"] for r in refs):
            continue
        refs.append(ref)
        feature["evidence_refs"] = refs
        changed = True

    if not feature.get("verified_by"):
        feature["verified_by"] = ["operator"]
        changed = True
    elif "operator" not in feature["verified_by"]:
        feature["verified_by"].append("operator")
        changed = True
    if not feature.get("verified_at"):
        feature["verified_at"] = _now_iso()
        changed = True

    if changed:
        text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    return text, changed


def _build_operator_signoff(
    *,
    plan_id: str,
    feature_id: str,
    reason_class: str,
    audit_paths: list[Path],
    plan_dir: Path,
    tier: str,
    agents_in_panel: list[str],
    iteration: int,
) -> dict[str, Any]:
    """Wrap :func:`signoff_writer.build_signoff_dict` with operator-resolved
    semantics: ``signoff: true`` (operator accepted the feature),
    ``next_action: merge``, and a ``signoff_reason`` that names the class so
    a downstream reader can tell apart operator close-out from auditor
    signoff at a glance."""
    if not audit_paths:
        # Synthesize a placeholder audit path so signoff schema validation
        # passes. We point at the closeout memo (relative URI), which the
        # schema accepts as a path-string.
        raise CloseoutError(
            "no audit envelopes found for feature — cannot write signoff "
            "envelope. Run at least one volley round first or hand-author."
        )

    signoff_reason = (
        f"operator_resolved (class={reason_class}): operator accepted the "
        f"stopped_no_progress terminal as non-defect after review. "
        f"See {closeout_memo_relpath(feature_id)} for rationale."
    )
    # build_signoff_dict consults volley_status for the next_action mapping.
    # We pass "signed_off" so next_action resolves to "merge" — matches the
    # operator-resolved semantics (feature is accepted, ready to merge).
    payload = signoff_writer.build_signoff_dict(
        plan_id=plan_id,
        tier=tier,
        iteration=iteration,
        agents_in_panel=agents_in_panel,
        audit_paths=audit_paths,
        plan_dir=plan_dir,
        volley_status="signed_off",
        signoff_reason=signoff_reason,
    )
    return payload


def _build_operator_resolution_sidecar(
    *,
    plan_id: str,
    feature_id: str,
    reason_class: str,
) -> dict[str, Any]:
    """v3 F004 i1 fix: operator_resolution sidecar payload.

    Separate file so the Signoff envelope stays schema-clean (extra='forbid').
    Same pattern as charter-compliance-{plan_id}.json. Plan_id is implicit
    in the file path; feature_id + class + memo path are the only fields
    downstream consumers need to tell apart operator-resolved from auditor-
    signed-off close-out.
    """
    return {
        "plan_id": plan_id,
        "feature_id": feature_id,
        "class": reason_class,
        "memo": str(closeout_memo_relpath(feature_id)),
        "resolved": True,
        "resolved_at": _now_iso(),
    }


def run_close_out(
    *,
    plan_dir: Path,
    plan_id: str,
    feature_id: str,
    reason_class: str,
    tier: str,
    agents_in_panel: list[str],
    require_active_breaker: bool = True,
) -> CloseoutResult:
    """Execute the close-out workflow end-to-end. Raises
    :class:`CloseoutError` on any safety check failure (unknown class,
    missing feature, no audit history, unreadable latest auditor envelope or
    gate state, missing breaker — when ``require_active_breaker`` is True).

    Side effects, in order (stage-then-commit; see module docstring):
      1. Validate inputs (class, feature exists, audit history present).
      2. Build + validate the signoff payload in memory (pure — raises
         :class:`signoff_writer.SignoffWriteError` on validation drift
         without touching disk).
      3. Commit through :func:`_commit_close`: memo template, signoff
         envelope, operator-resolution side-car, ``features.json``
         ``passes: true`` + memo evidence ref, and LAST the
         ``breaker:no_progress`` clear (no-op if not active and
         ``require_active_breaker`` is False), so a crash never produces a
         cleared breaker without its evidence (high finding from v3 F004 i0
         audit) and the same command completes an interrupted close.
    """
    if reason_class not in KNOWN_CLOSEOUT_CLASSES:
        raise CloseoutError(
            f"unknown reason class {reason_class!r}; valid classes: "
            f"{sorted(KNOWN_CLOSEOUT_CLASSES)}. Use the v0 7-class "
            f"taxonomy or 'operator_judgment' for free-form."
        )

    audit_paths = _audit_paths_for_feature(plan_dir, feature_id)
    if not audit_paths:
        raise CloseoutError(
            f"no audit envelopes found for feature {feature_id!r} in "
            f"{plan_dir / 'audit'}. The close-out workflow requires at "
            f"least one volley round so the signoff envelope can cite "
            f"audit history."
        )

    # Safety check: refuse to close-out a feature whose breaker isn't
    # currently active. Defends against operators close-ing a feature that
    # didn't actually hit no_progress.
    _require_readable_gate_state(plan_dir)
    breaker_gate = circuit_breakers.gate_name(circuit_breakers.BreakerKind.NO_PROGRESS)
    active_breakers = set(gate_pause.active_breakers(plan_dir))
    if require_active_breaker and breaker_gate not in active_breakers:
        raise CloseoutError(
            f"breaker {breaker_gate!r} is not currently active for {plan_id} "
            f"(active breakers: {sorted(active_breakers) or '[]'}). The "
            f"close-out workflow only runs when the no_progress breaker "
            f"tripped; use --allow-missing-breaker to close-out without the "
            f"safety check, e.g. to complete an interrupted close after "
            f"another one cleared the breaker."
        )

    auditor_envelope = _latest_auditor_envelope(audit_paths)

    # Step 2 — STAGE: build + validate the signoff payload in memory before
    # any side effect. _build_operator_signoff calls signoff_writer's
    # Pydantic validator; an invalid payload raises SignoffWriteError BEFORE
    # the memo or any state file is touched. (v3 F004 i0 high finding.)
    iteration = max(
        0,
        len([p for p in audit_paths if "auditor" in p.name]) - 1,
    )
    payload = _build_operator_signoff(
        plan_id=plan_id,
        feature_id=feature_id,
        reason_class=reason_class,
        audit_paths=audit_paths,
        plan_dir=plan_dir,
        tier=tier,
        agents_in_panel=agents_in_panel,
        iteration=iteration,
    )
    memo_body = render_closeout_memo(
        plan_id=plan_id,
        feature_id=feature_id,
        reason_class=reason_class,
        auditor_envelope=auditor_envelope,
    )
    return _commit_close(
        plan_dir,
        plan_id=plan_id,
        feature_id=feature_id,
        reason_class=reason_class,
        memo_body=memo_body,
        signoff=payload,
        resolution=_build_operator_resolution_sidecar(
            plan_id=plan_id,
            feature_id=feature_id,
            reason_class=reason_class,
        ),
    )


def _recorded_gate_block(plan_dir: Path) -> str | None:
    """Plan 2026-06-02-002 F002 — find a recorded downstream-gate block to use
    as staging_blocked evidence. Returns a short evidence descriptor (the
    artifact relpath) when a ``patch-completeness-*.json`` artifact reports a
    ``fail`` status, else None. This keeps staging_blocked honest: it cannot be
    claimed without an on-disk gate block."""
    audit_dir = plan_dir / "audit"
    if not audit_dir.is_dir():
        return None
    for p in sorted(audit_dir.glob("patch-completeness-*.json")):
        try:
            data = json.loads(p.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("status") == "fail":
            return f"audit/{p.name}"
    return None


def _operator_finish_signoff_reason(
    *, feature_id: str, terminal_class: str, evidence: str | None, note: str | None
) -> str:
    """Honest signoff_reason naming the ACTUAL terminal class (F002 acceptance
    #4) — never a stopped_no_progress pretence."""
    memo = closeout_memo_relpath(feature_id)
    if terminal_class == "signed_off_adjacent":
        return (
            "operator_finish (terminal=signed_off_adjacent): the auditor signed "
            "off; a downstream gate blocked the automated finalize. Operator "
            f"accepted the feature as merge-ready. See {memo}."
        )
    if terminal_class == "staging_blocked":
        return (
            "operator_finish (terminal=staging_blocked): blocked by a recorded "
            f"downstream gate ({evidence}). Operator accepted as ready-to-stage. "
            f"See {memo}."
        )
    # operator_verified
    return (
        "operator_finish (terminal=operator_verified): operator verified the "
        f"feature out-of-band — {note}. See {memo}."
    )


def _operator_finish_decision_paragraph(
    *, terminal_class: str, reason: str
) -> str:
    """Memo ## Operator decision paragraph naming the terminal class. Echoes the
    signoff_reason so the memo and envelope agree; explicitly avoids any
    no-progress / breaker:no_progress language (F002 acceptance #4)."""
    return (
        f"This feature was finished under terminal class `{terminal_class}` via "
        f"the operator-finish close path (no re-dispatch, no breaker required). "
        f"{reason} The close wrote the signoff envelope, recorded the terminal "
        f"class in the operator-resolution sidecar, and flipped `features.json` "
        f"`passes: true` for this feature."
    )


def run_operator_finish(
    *,
    plan_dir: Path,
    plan_id: str,
    feature_id: str,
    terminal_class: str,
    tier: str,
    agents_in_panel: list[str],
    note: str | None = None,
) -> CloseoutResult:
    """Plan 2026-06-02-002 F002 — first-class operator-finish close for honest
    terminal classes (signed_off_adjacent / staging_blocked / operator_verified).

    Unlike :func:`run_close_out` (which is bound to the stopped_no_progress
    terminal + ``breaker:no_progress``), this path:
      * does NOT require ``breaker:no_progress`` to be active;
      * applies a per-class eligibility gate so the close cannot be a relabel of
        an unresolved audit (anti-bypass);
      * writes a signoff_reason + memo naming the ACTUAL terminal class;
      * performs no paid agent dispatch (reads on-disk envelopes, writes files).

    Eligibility per class (for all of them the latest auditor envelope and the
    gate state, if any, must be readable):
      * ``signed_off_adjacent`` — the latest auditor envelope's verdict must be
        ``signed_off`` (else :class:`CloseoutError`).
      * ``staging_blocked`` — a recorded downstream-gate block
        (``patch-completeness-*.json`` with ``status: fail``) must exist.
      * ``operator_verified`` — a non-empty ``note`` (operator rationale) is
        required.

    Commits exactly like :func:`run_close_out` (stage-then-commit): validate +
    build payload in memory, then :func:`_commit_close`. An active no_progress
    breaker is cleared too, so the plan's gate-state doesn't keep blocking
    dispatch after the feature is finished.
    """
    if terminal_class not in TERMINAL_FINISH_CLASSES:
        raise CloseoutError(
            f"unknown terminal class {terminal_class!r}; valid operator-finish "
            f"classes: {sorted(TERMINAL_FINISH_CLASSES)}. For a "
            f"stopped_no_progress close use the no-progress taxonomy via "
            f"run_close_out."
        )

    audit_paths = _audit_paths_for_feature(plan_dir, feature_id)
    if not audit_paths:
        raise CloseoutError(
            f"no audit envelopes found for feature {feature_id!r} in "
            f"{plan_dir / 'audit'}. The operator-finish close requires at least "
            f"one volley round so the signoff envelope can cite audit history."
        )

    # Per-class eligibility (anti-bypass). The one envelope read here also
    # fills the memo; when it cannot be read, no class can finish.
    auditor_envelope = _latest_auditor_envelope(audit_paths)
    evidence: str | None = None
    if terminal_class == "signed_off_adjacent":
        verdict = auditor_envelope.get("audit_status") if auditor_envelope else None
        if verdict != "signed_off":
            raise CloseoutError(
                f"signed_off_adjacent refused: the latest auditor verdict is "
                f"{verdict!r}, not 'signed_off'. This terminal class cannot "
                f"relabel a needs_changes / failed audit as operator-resolved. "
                f"Use staging_blocked or operator_verified, or re-dispatch."
            )
    elif terminal_class == "staging_blocked":
        evidence = _recorded_gate_block(plan_dir)
        if evidence is None:
            raise CloseoutError(
                "staging_blocked refused: no recorded downstream-gate block "
                "(expected a patch-completeness-*.json artifact with "
                "status='fail') found under audit/. staging_blocked requires "
                "on-disk gate evidence."
            )
    else:  # operator_verified
        if not (isinstance(note, str) and note.strip()):
            raise CloseoutError(
                "operator_verified refused: a non-empty --note rationale is "
                "required (record what was verified and why the terminal is "
                "non-defect)."
            )

    signoff_reason = _operator_finish_signoff_reason(
        feature_id=feature_id,
        terminal_class=terminal_class, evidence=evidence, note=note
    )
    decision_paragraph = _operator_finish_decision_paragraph(
        terminal_class=terminal_class, reason=signoff_reason
    )

    # STAGE: build + validate the signoff payload in memory before any side
    # effect (mirrors run_close_out; an invalid payload raises before disk).
    iteration = max(0, len([p for p in audit_paths if "auditor" in p.name]) - 1)
    payload = signoff_writer.build_signoff_dict(
        plan_id=plan_id,
        tier=tier,
        iteration=iteration,
        agents_in_panel=agents_in_panel,
        audit_paths=audit_paths,
        plan_dir=plan_dir,
        volley_status="signed_off",
        signoff_reason=signoff_reason,
    )
    memo_body = render_closeout_memo(
        plan_id=plan_id,
        feature_id=feature_id,
        reason_class=terminal_class,
        auditor_envelope=auditor_envelope,
        status_label="operator_finished",
        decision_paragraph=decision_paragraph,
    )
    resolution_payload = _build_operator_resolution_sidecar(
        plan_id=plan_id, feature_id=feature_id, reason_class=terminal_class
    )
    resolution_payload["terminal_class"] = terminal_class
    if note is not None:
        resolution_payload["note"] = note
    if evidence is not None:
        resolution_payload["evidence"] = evidence

    return _commit_close(
        plan_dir,
        plan_id=plan_id,
        feature_id=feature_id,
        reason_class=terminal_class,
        memo_body=memo_body,
        signoff=payload,
        resolution=resolution_payload,
    )


def format_no_progress_close_hint(
    *, plan_id: str, feature_id: str, recommended_class: str | None
) -> str:
    """Render the operator-facing hint block appended to the
    ``no_progress_classification`` INBOX event. Recommended class is the
    aggregate taxonomy class from auditor_taxonomy (passed by the
    supervisor); ``None`` falls back to a placeholder."""
    class_token = recommended_class or "<class>"
    return (
        "\n\n"
        "To close-out this feature without a re-dispatch (operator accepts "
        "the finding as non-defect):\n"
        f"  dontpanic close --operator-resolved "
        f"{plan_id} {feature_id} --reason {class_token}\n"
        "\n"
        "This generates a closeout-memo template at "
        f"{closeout_memo_relpath(feature_id)}, clears breaker:no_progress, writes the "
        "signoff envelope, and flips features.json passes:true — all in one "
        "transaction."
    )


__all__ = [
    "CLOSEOUT_MEMO_RELPATH",
    "CloseoutArtifactConflict",
    "assert_artifact_not_another_features",
    "closeout_memo_relpath",
    "CloseoutError",
    "CloseoutResult",
    "KNOWN_CLOSEOUT_CLASSES",
    "TERMINAL_FINISH_CLASSES",
    "format_no_progress_close_hint",
    "operator_resolution_path",
    "render_closeout_memo",
    "run_close_out",
    "run_operator_finish",
]

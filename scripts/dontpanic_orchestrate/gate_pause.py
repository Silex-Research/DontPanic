"""F008 Item 2 — gate-pause protocol.

Plans declare `human_gates: [pre_impl, on_escalation, ...]`. Before any
dispatch begins, the supervisor checks whether each declared gate has been
cleared by the operator. Unmet gates pause the supervisor: a marker is
written, an INBOX entry is appended, terminal-notifier fires, and
dispatch_volley returns VolleyResult(final_status="paused_on_gate") without
calling any executor.

The operator clears gates via CLI:
  - `jarvis approve <plan-id> <gate>`     clears one gate
  - `jarvis resume  <plan-id> --gate <g>` clears one gate (parity with approve)
  - `jarvis resume  <plan-id> --all`      clears all declared gates

Both are no-op when state is already that way; both record the operator
action in INBOX.

State lives in <plan_dir>/audit/gate-state.json:
  {
    "plan_id": "...",
    "cleared_gates": ["pre_impl"],
    "history": [
      {"action": "approve", "gate": "pre_impl", "at": "...", "actor": "operator"}
    ],
    "paused_at": "...",          # set when supervisor last paused
    "pause_gates": ["on_escalation"]
  }

Design choice (B2): gates are checked once at the *start* of dispatch.
Mid-volley runtime checks (e.g., re-pause when auditor returns
needs_changes and on_escalation hasn't been re-cleared) are an
engagement-surface v2 concern.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dontpanic_orchestrate import readable_text, signoff_writer

GATE_STATE_FILENAME = "gate-state.json"

# Plan 2026-05-08-003 F001 — synthetic gate-name prefixes that are valid in
# persisted state without being declared in plan.human_gates. Active breakers,
# defers, and child-return gates live on the supervisor side of the lifecycle
# (transient transitions) but their names show up in cleared_gates / pause_gates
# during in-flight runs. The reconciliation helper treats any name with one of
# these prefixes as legitimate even when the plan has not declared it.
_SYNTHETIC_GATE_PREFIXES: tuple[str, ...] = (
    "breaker:",
    "defer:",
    "pre_resume_after_child:",
)

# Plan 2026-05-04-002 F001 — lifecycle stages for staged human-gate evaluation.
# Maps each canonical lifecycle stage to the human-gate names that fire there.
# Other declared human gates (e.g. on_escalation, tier_promotion) remain in the
# upfront-evaluation bucket — F001 explicitly does not stage those (D003).
LIFECYCLE_STAGES: tuple[str, ...] = ("pre_impl", "pre_merge")
_STAGE_GATES: dict[str, tuple[str, ...]] = {
    "pre_impl": ("pre_impl",),
    "pre_merge": ("pre_merge",),
}
# Inverse: the set of human-gate names handled by lifecycle staging. Used by
# the supervisor to filter out staged gates from the upfront evaluate() call.
LIFECYCLE_STAGED_GATES: frozenset[str] = frozenset(
    g for gates in _STAGE_GATES.values() for g in gates
)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gate_state_path(plan_dir: Path) -> Path:
    return plan_dir / "audit" / GATE_STATE_FILENAME


def _stringify_gates(gates: list[Any] | None) -> list[str]:
    """Coerce a list of gate names to plain strings. Accepts plain str values
    or Pydantic-generated enum members (which expose `.value`)."""
    if not gates:
        return []
    out: list[str] = []
    for g in gates:
        if hasattr(g, "value"):
            out.append(str(g.value))
        else:
            out.append(str(g))
    return out


def _read_state(plan_dir: Path) -> dict[str, Any]:
    p = gate_state_path(plan_dir)
    if not p.is_file():
        return {"plan_id": None, "cleared_gates": [], "history": []}
    try:
        return json.loads(p.read_text())
    except (json.JSONDecodeError, UnicodeDecodeError):
        # Reads stay side-effect free. _write_state preserves corrupt input
        # immediately before replacing it.
        return {"plan_id": None, "cleared_gates": [], "history": []}


def _coerce_cleared_gates(raw: Any) -> list[str]:
    """Plan 2026-05-04-002 F001 D004 — tolerate two legacy `cleared_gates`
    shapes plus the canonical list shape:

      - list[str]  (existing canonical shape)
      - dict[str, bool]  (illustrative legacy shape from upfront regime — a
        gate is cleared iff its mapped value is truthy)
      - None / missing  (treat as empty)

    The returned list is the de-duplicated set of gates currently considered
    cleared, preserving insertion order for the canonical list shape.
    """
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(g) for g in raw]
    if isinstance(raw, dict):
        return [str(g) for g, v in raw.items() if v]
    return []


def _write_state(plan_dir: Path, state: dict[str, Any]) -> None:
    """DPN-009a — replace ``gate-state.json`` whole, through the shared
    no-follow evidence writer. A torn file would read as "no active breaker"
    (:func:`_read_state`), so it must never be written in place."""
    rel = ("audit", GATE_STATE_FILENAME)
    existing = signoff_writer._safe_read_bytes(plan_dir, *rel)
    if existing is not None:
        try:
            json.loads(existing)
        except (json.JSONDecodeError, UnicodeDecodeError):
            backup = gate_state_path(plan_dir).with_suffix(".corrupt.json").name
            signoff_writer.safe_write_evidence_bytes(plan_dir, ("audit", backup), existing)
    signoff_writer.safe_write_evidence_text(
        plan_dir, rel, json.dumps(state, indent=2, ensure_ascii=False) + "\n"
    )


def is_gate_cleared(plan_dir: Path, gate: str) -> bool:
    return gate in _coerce_cleared_gates(_read_state(plan_dir).get("cleared_gates"))


def cleared_gates(plan_dir: Path) -> list[str]:
    return _coerce_cleared_gates(_read_state(plan_dir).get("cleared_gates"))


def unmet_gates(plan_dir: Path, declared_gates: list[Any]) -> list[str]:
    cleared = set(cleared_gates(plan_dir))
    declared_strs = _stringify_gates(declared_gates)
    return [g for g in declared_strs if g not in cleared]


def _stage_for_gate(gate: str) -> str | None:
    """Plan 2026-05-04-002 F001 — return the lifecycle stage the named gate
    belongs to, or None for non-lifecycle gates (e.g. on_escalation, breaker:*).
    """
    for stage, gates in _STAGE_GATES.items():
        if gate in gates:
            return stage
    return None


def is_lifecycle_gate(gate: str) -> bool:
    """Plan 2026-05-04-002 F001 — True iff ``gate`` is one of the lifecycle-
    staged human gates (``pre_impl``, ``pre_merge``). Non-lifecycle gate names
    (``on_escalation``, ``breaker:*``, ``defer:*``, ``pre_resume_after_child:*``)
    follow their existing approve/resume semantics; the staged-only constraints
    apply only to the lifecycle-gate subset."""
    return gate in LIFECYCLE_STAGED_GATES


def _append_gate_event(state: dict[str, Any], gate: str, stage: str, actor: str, when: str) -> None:
    events = list(state.get("gate_events") or [])
    events.append(
        {
            "gate": gate,
            "stage": stage,
            "cleared_at": when,
            "cleared_by": actor,
        }
    )
    state["gate_events"] = events


def _mark_stage_completed_if_done(state: dict[str, Any], stage: str) -> None:
    """Plan 2026-05-04-002 F001 — append ``stage`` to ``completed_stages``
    on the in-memory state dict iff every gate in that stage is now present
    in ``cleared_gates``. Idempotent: re-marking a completed stage is a no-op.
    The supervisor consults ``completed_stages`` to decide whether to skip
    re-evaluating the stage on subsequent dispatch iterations or on resume
    (D006 audit-focus item 8 — idempotent stage evaluation)."""
    if stage not in _STAGE_GATES:
        return
    cleared = set(_coerce_cleared_gates(state.get("cleared_gates")))
    if not all(g in cleared for g in _STAGE_GATES[stage]):
        return
    completed = list(state.get("completed_stages") or [])
    if stage in completed:
        return
    completed.append(stage)
    state["completed_stages"] = completed


# ``pre_merge`` is a per-FEATURE human stop: approving it for F001 must not let
# F002 write a success signoff unreviewed. Its completion is keyed by feature in
# ``completed_stage_features``; the plan-wide ``cleared_gates`` /
# ``completed_stages`` entries are still written for other readers but never
# authorize skipping the stop for a staged-schema gate-state (see
# :func:`_legacy_pre_merge_authority` for the one legacy exception).
PER_FEATURE_STAGES: frozenset[str] = frozenset({"pre_merge"})

# Keys that only the staged gate code writes. A gate-state carrying ANY of
# them is in the staged schema and gets no plan-wide pre_merge authority.
_STAGED_SCHEMA_KEYS: tuple[str, ...] = (
    "gate_events",
    "completed_stages",
    "pending_stage",
    "completed_stage_features",
    "pending_stage_features",
    "completed_stage_bindings",
)

# D004/D009 legacy-resume marker. Written ONLY by
# :func:`record_legacy_upfront_pre_merge` while migrating a truly-legacy
# upfront-cleared gate-state (it converts the file to the staged schema, so the
# marker is what keeps later features of that same legacy plan honored). A
# hand-added marker is gate-state drift (plan_drift projects it).
LEGACY_UPFRONT_PRE_MERGE = "legacy_upfront_pre_merge"


def _is_truly_legacy(state: dict[str, Any]) -> bool:
    """True for a gate-state written before staged gates existed."""
    return not any(k in state for k in _STAGED_SCHEMA_KEYS)


def _legacy_pre_merge_authority(state: dict[str, Any]) -> bool:
    """D004/D009: a truly-legacy upfront ``pre_merge`` clearance (or the marker
    left by migrating one) keeps authorizing pre_merge for every feature. A
    staged-schema plan-wide clearance never does."""
    if state.get(LEGACY_UPFRONT_PRE_MERGE) is True:
        return True
    if not _is_truly_legacy(state):
        return False
    cleared = set(_coerce_cleared_gates(state.get("cleared_gates")))
    return all(g in cleared for g in _STAGE_GATES["pre_merge"])


def _completed_features(state: dict[str, Any], stage: str) -> list[str]:
    by_stage = state.get("completed_stage_features")
    if not isinstance(by_stage, dict):
        return []
    done = by_stage.get(stage)
    return [str(f) for f in done] if isinstance(done, list) else []


def _pending_features(state: dict[str, Any], stage: str) -> list[str]:
    """Features currently paused on per-feature ``stage``. Reads the list
    ``pending_stage_features[stage]`` plus the older single
    ``pending_feature_id`` slot (compat with gate-state written before the
    list existed)."""
    if stage not in PER_FEATURE_STAGES:
        return []
    out: list[str] = []
    by_stage = state.get("pending_stage_features")
    if isinstance(by_stage, dict) and isinstance(by_stage.get(stage), list):
        out = [str(f) for f in by_stage[stage] if f]
    legacy_slot = state.get("pending_feature_id")
    if legacy_slot and state.get("pending_stage") == stage and str(legacy_slot) not in out:
        out.append(str(legacy_slot))
    return list(dict.fromkeys(out))


def _set_pending_features(state: dict[str, Any], stage: str, features: list[str]) -> None:
    by_stage = state.get("pending_stage_features")
    by_stage = dict(by_stage) if isinstance(by_stage, dict) else {}
    if features:
        by_stage[stage] = list(dict.fromkeys(features))
    else:
        by_stage.pop(stage, None)
    if by_stage:
        state["pending_stage_features"] = by_stage
    else:
        state.pop("pending_stage_features", None)
    # The single slot is folded into the list; never written any more.
    state.pop("pending_feature_id", None)


def pending_features(plan_dir: Path, stage: str = "pre_merge") -> list[str]:
    """Features currently paused on per-feature ``stage`` (``pre_merge``)."""
    return _pending_features(_read_state(plan_dir), stage)


def _per_feature_approval_refusal(
    state: dict[str, Any], stage: str, feature_id: str | None
) -> str | None:
    """Why approving per-feature ``stage`` for ``feature_id`` must be refused,
    or None when it may proceed. One approval credits exactly one feature:

      - a named feature must be one of the pending features;
      - an unnamed approval is allowed only when exactly one feature is
        pending (or none is recorded at all — an old-style feature-less pause,
        which credits no feature and so authorizes no finalize)."""
    if stage not in PER_FEATURE_STAGES:
        return None
    pending = _pending_features(state, stage)
    if feature_id:
        if str(feature_id) not in pending:
            return (
                f"feature {feature_id!r} is not paused on {stage} "
                f"(pending: {pending or '(none)'})"
            )
        return None
    if len(pending) > 1:
        return (
            f"{len(pending)} features are paused on {stage} ({', '.join(pending)}); "
            f"name the one you approve with --feature"
        )
    return None


def approval_refusal(plan_dir: Path, gate: Any, feature_id: str | None = None) -> str | None:
    """Public pre-check for CLI / MCP / bridge: the reason :func:`approve_gate`
    would refuse ``gate`` for ``feature_id`` on per-feature grounds, else None."""
    gate_str = _stringify_gates([gate])[0]
    stage = _stage_for_gate(gate_str)
    if stage is None:
        return None
    return _per_feature_approval_refusal(_read_state(plan_dir), stage, feature_id)


# Outcome fields the finalizer (closeout) writes on the feature record AFTER
# the approval (passes flip + evidence). They are not part of the approved
# revision, or a legit finalize would void its own approval.
_REVISION_EXCLUDED_FIELDS: frozenset[str] = frozenset(
    {"passes", "evidence_refs", "verified_by", "verified_at"}
)

# Per-feature approval bindings: ``{stage: {feature_id: binding}}`` beside
# ``completed_stage_features`` (whose list-of-ids shape is unchanged).
_COMPLETED_BINDINGS_KEY = "completed_stage_bindings"


def approval_binding(plan_dir: Path, feature_id: str | None) -> dict[str, str | None]:
    """What a per-feature approval is bound to: the plan (``task_id`` of the
    plan's ``features.json``) and the feature's revision (sha256 of the
    canonical JSON of its ``features.json`` record, minus the finalizer's
    outcome fields). Missing file / record -> None for that part."""
    plan_id: str | None = None
    revision: str | None = None
    try:
        data = json.loads((Path(plan_dir) / "features.json").read_text())
    except (OSError, ValueError):
        data = None
    if isinstance(data, dict):
        plan_id = str(data["task_id"]) if data.get("task_id") else None
        for record in data.get("features") or []:
            if isinstance(record, dict) and str(record.get("id")) == str(feature_id):
                canonical = json.dumps(
                    {k: v for k, v in record.items() if k not in _REVISION_EXCLUDED_FIELDS},
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
                revision = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
                break
    return {"plan_id": plan_id, "feature_revision": revision}


def _entry_binding(state: dict[str, Any], stage: str, feature_id: str) -> Any:
    by_stage = state.get(_COMPLETED_BINDINGS_KEY)
    if not isinstance(by_stage, dict) or not isinstance(by_stage.get(stage), dict):
        return None
    return by_stage[stage].get(feature_id)


def _is_feature_stage_completed(
    state: dict[str, Any],
    stage: str,
    feature_id: str | None,
    binding: dict[str, str | None],
) -> bool:
    """Fail closed: no feature id, or no per-feature record -> not completed.
    The record counts only when both its ``completed_stage_features`` entry and
    a matching approval event are bound to ``binding`` (the current plan and
    the feature's current revision). The only plan-wide exception is the
    D004/D009 legacy authority."""
    if not feature_id:
        return False
    fid = str(feature_id)
    if (
        fid in _completed_features(state, stage)
        and _entry_binding(state, stage, fid) == binding
        and _has_feature_approval_event(state, stage, fid, binding)
    ):
        return True
    return stage == "pre_merge" and _legacy_pre_merge_authority(state)


# Actor recorded on the gate event written by the D004/D009 legacy migration.
LEGACY_MIGRATION_ACTOR = "legacy_upfront_migration"


def _has_feature_approval_event(
    state: dict[str, Any], stage: str, feature_id: str, binding: dict[str, str | None]
) -> bool:
    """True iff ``gate_events`` holds an approval of ``stage`` for
    ``feature_id`` bound to ``binding``. A ``completed_stage_features`` entry
    without one (e.g. hand-written before dispatch, copied from another plan,
    or approved before the feature's record was edited) is not trusted."""
    events = state.get("gate_events")
    if not isinstance(events, list):
        return False
    return any(
        isinstance(e, dict)
        and e.get("gate") in _STAGE_GATES.get(stage, ())
        and e.get("stage") == stage
        and str(e.get("feature_id") or "") == feature_id
        and e.get("plan_id") == binding["plan_id"]
        and e.get("feature_revision") == binding["feature_revision"]
        for e in events
    )


def _bind_entry(
    state: dict[str, Any], stage: str, feature_id: str, binding: dict[str, str | None]
) -> None:
    by_stage = state.get(_COMPLETED_BINDINGS_KEY)
    by_stage = dict(by_stage) if isinstance(by_stage, dict) else {}
    per_feature = by_stage.get(stage)
    per_feature = dict(per_feature) if isinstance(per_feature, dict) else {}
    per_feature[feature_id] = dict(binding)
    by_stage[stage] = per_feature
    state[_COMPLETED_BINDINGS_KEY] = by_stage


def _mark_feature_stage_completed(
    state: dict[str, Any],
    stage: str,
    feature_id: str | None,
    binding: dict[str, str | None],
) -> None:
    """Record ``stage`` complete for ``feature_id`` (bound to ``binding``) and
    drop it from pending."""
    if stage not in PER_FEATURE_STAGES or not feature_id:
        return
    by_stage = state.get("completed_stage_features")
    by_stage = dict(by_stage) if isinstance(by_stage, dict) else {}
    done = _completed_features(state, stage)
    if str(feature_id) not in done:
        done.append(str(feature_id))
    by_stage[stage] = done
    state["completed_stage_features"] = by_stage
    _bind_entry(state, stage, str(feature_id), binding)
    _set_pending_features(
        state, stage, [f for f in _pending_features(state, stage) if f != str(feature_id)]
    )


def record_legacy_upfront_pre_merge(plan_dir: Path, *, plan_id: str, feature_id: str) -> bool:
    """D004/D009 migration: the supervisor honored a legacy upfront
    ``pre_merge`` clearance for ``feature_id``. Record the feature in
    ``completed_stage_features`` (so the finalizer's per-feature check passes)
    and, when the file is still truly legacy, set the
    ``legacy_upfront_pre_merge`` marker so later features of the same legacy
    plan stay honored after this write converts the file to the staged schema.
    Returns True iff state changed. Never sets the marker on a staged file."""
    if not feature_id:
        return False
    state = _read_state(plan_dir)
    if not _legacy_pre_merge_authority(state):
        return False
    if str(feature_id) in _completed_features(state, "pre_merge") and state.get(
        LEGACY_UPFRONT_PRE_MERGE
    ) is True:
        return False
    if _is_truly_legacy(state):
        state[LEGACY_UPFRONT_PRE_MERGE] = True
    by_stage = state.get("completed_stage_features")
    by_stage = dict(by_stage) if isinstance(by_stage, dict) else {}
    done = _completed_features(state, "pre_merge")
    if str(feature_id) not in done:
        done.append(str(feature_id))
    by_stage["pre_merge"] = done
    state["completed_stage_features"] = by_stage
    binding = approval_binding(plan_dir, feature_id)
    _bind_entry(state, "pre_merge", str(feature_id), binding)
    state["plan_id"] = plan_id
    now = _now_iso()
    _append_gate_event(state, "pre_merge", "pre_merge", LEGACY_MIGRATION_ACTOR, now)
    state["gate_events"][-1].update({"feature_id": str(feature_id), **binding})
    history = list(state.get("history") or [])
    history.append(
        {
            "action": "legacy_upfront_pre_merge",
            "gate": "pre_merge",
            "feature_id": str(feature_id),
            "at": now,
            "actor": "supervisor",
        }
    )
    state["history"] = history
    _write_state(plan_dir, state)
    return True


def is_stage_completed(plan_dir: Path, stage: str, *, feature_id: str | None = None) -> bool:
    """Plan 2026-05-04-002 F001 — True iff ``stage`` is recorded as completed
    in ``gate-state.json`` (every gate of the stage has been cleared at some
    earlier point). Used by the supervisor to short-circuit re-evaluation on
    multi-iteration loops and on resume.

    Backwards-compat: a legacy ``gate-state.json`` predating ``completed_stages``
    is also treated as "completed" for any stage whose gates are all listed in
    ``cleared_gates`` (D004 + D009 — legacy upfront-cleared plans resume
    without re-prompting).

    ``pre_merge`` is per-feature: completed only when ``feature_id`` is in
    ``completed_stage_features["pre_merge"]``. Plan-wide entries and a missing
    ``feature_id`` fail closed (not completed)."""
    if stage not in _STAGE_GATES:
        return False
    state = _read_state(plan_dir)
    if stage in PER_FEATURE_STAGES:
        return _is_feature_stage_completed(
            state, stage, feature_id, approval_binding(plan_dir, feature_id)
        )
    completed = state.get("completed_stages") or []
    if isinstance(completed, list) and stage in completed:
        return True
    cleared = set(_coerce_cleared_gates(state.get("cleared_gates")))
    return all(g in cleared for g in _STAGE_GATES[stage])


def is_gate_currently_pending(plan_dir: Path, gate: str) -> bool:
    """Plan 2026-05-04-002 F001 — True iff ``gate`` is currently in the
    supervisor's pending pause set (``pause_gates``). Used by the CLI's
    ``approve`` and ``resume --gate`` paths to enforce the
    "currently-pending-stage only" constraint on lifecycle gates: a lifecycle
    gate may only be cleared when it's the gate the supervisor is actually
    waiting on, never to pre-clear a future stage. Non-lifecycle gates use
    their existing relaxed semantics — see ``_approve_main`` for the wiring.
    """
    state = _read_state(plan_dir)
    stage = _stage_for_gate(gate)
    if stage is not None:
        # Sentinel r3b (A) — for lifecycle gates the persisted pending_stage
        # is the authority when set; pause_gates only matters when it is not.
        return stage in _pending_lifecycle_stages(state)
    pause_gates = state.get("pause_gates") or []
    if not isinstance(pause_gates, list):
        return False
    return gate in pause_gates


def _pending_stage_invalid(state: dict[str, Any]) -> bool:
    """Sentinel 5870049314 MED-2 — True when ``pending_stage`` is PRESENT (not
    absent / null) but does not name a known lifecycle stage (e.g.
    ``"garbage"``, ``""``, a number). Such a state is corrupt: no lifecycle
    stage can be proven pending, so every lifecycle approval fails closed."""
    pending = state.get("pending_stage")
    return pending is not None and pending not in _STAGE_GATES


def _pending_lifecycle_stages(state: dict[str, Any]) -> set[str]:
    """Sentinel r3b (A) — the lifecycle stage(s) currently pending.

    When ``pending_stage`` names a lifecycle stage it is the single authority:
    only that stage is pending, regardless of any (possibly stale or
    contradictory) lifecycle entries in ``pause_gates``. ``pause_gates`` is
    consulted only when ``pending_stage`` is unset (absent / null — legacy /
    upfront pauses). A present but INVALID ``pending_stage`` fails closed: no
    stage is pending and ``pause_gates`` is NOT consulted (Sentinel
    5870049314 MED-2).
    """
    pending = state.get("pending_stage")
    if pending in _STAGE_GATES:
        return {str(pending)}
    if _pending_stage_invalid(state):
        return set()
    pause = state.get("pause_gates") or []
    if not isinstance(pause, list):
        return set()
    return {s for s in (_stage_for_gate(str(g)) for g in pause) if s}


def pending_stage(plan_dir: Path) -> str | None:
    """Plan 2026-05-04-002 F001 — return the lifecycle stage currently paused,
    or None if no stage pause is active. Wraps the persisted ``pending_stage``
    field on ``gate-state.json``; reads via :func:`load_gate_state_compat` so
    legacy state shapes return None."""
    return load_gate_state_compat(plan_dir).pending_stage


def _maybe_clear_pause_marker(state: dict[str, Any]) -> None:
    """When the pause condition is fully resolved, drop the paused_at +
    pause_gates fields so the state file matches ground truth. Called from
    approve / resume_all / reconcile_defers after they mutate the relevant
    set.

    A gate is "resolved" by lifecycle:
      - plan-declared gate    → resolved when in cleared_gates
      - F006 breaker:<kind>   → resolved when NOT in active_breakers
      - F007 defer:<kind>     → resolved when NOT in active_defers

    Without this, transient gates (which are intentionally not added to
    cleared_gates after approval) leave paused_at / pause_gates stale —
    evaluate() ignores those fields so dispatch still proceeds, but the
    state file misrepresents ground truth.
    """
    pending = state.get("pause_gates") or []
    if not pending:
        return
    cleared = set(_coerce_cleared_gates(state.get("cleared_gates")))
    active_breakers_set = set(state.get("active_breakers") or [])
    active_defers_set = set(state.get("active_defers") or [])
    active_pre_resume_set = set(state.get("active_pre_resume_after_children") or [])

    def _is_resolved(gate: str) -> bool:
        if gate.startswith("breaker:"):
            return gate not in active_breakers_set
        if gate.startswith("defer:"):
            return gate not in active_defers_set
        if gate.startswith("pre_resume_after_child:"):
            # Plan 2026-05-02-003 F003 — same transient lifecycle as
            # breakers/defers; tracked via active_pre_resume_after_children.
            return gate not in active_pre_resume_set
        return gate in cleared

    if all(_is_resolved(g) for g in pending):
        state.pop("paused_at", None)
        state.pop("pause_gates", None)
        # Plan 2026-05-04-002 F001 — pending_stage tracks which lifecycle stage
        # the run is currently waiting on. When the corresponding gates are all
        # cleared, the run has moved past that stage; drop the marker so a
        # re-dispatch isn't misread as still-pending. The supervisor re-sets it
        # when the next staged check pauses.
        if "pending_stage" in state:
            del state["pending_stage"]
            # Still the staged schema: without any of its keys, a plan-wide
            # ``pre_merge`` would count as a legacy approval of every feature.
            state.setdefault("gate_events", [])


def _blocked_by_other_pending_stage(state: dict[str, Any], gate: str) -> bool:
    """DP-002 / F1 — True iff approving lifecycle ``gate`` would pre-clear a
    stage that is not currently pending:

      - ``gate`` belongs to a stage OTHER than the lifecycle stage the
        supervisor is currently paused on (DP-002); or
      - ``gate`` is a ``pre_merge`` stage gate and the ``pre_merge`` stage is
        not pending — including when NO stage is pending (F1, matching
        ``cli.py approve``).

    "Pending" follows :func:`_pending_lifecycle_stages`: a set
    ``pending_stage`` is the sole authority; ``pause_gates`` is consulted only
    when ``pending_stage`` is unset.

    ``pre_impl`` with no pending stage stays approvable (documented pre_impl
    compatibility). Non-lifecycle gates are never blocked."""
    stage = _stage_for_gate(gate)
    if stage is None:
        return False
    # Sentinel 5870049314 MED-2 — a present but invalid pending_stage blocks
    # every lifecycle approval (pre_merge and any other unreached stage).
    if _pending_stage_invalid(state):
        return True
    # Sentinel r3b (A) — pending_stage, when set, is the authority; stale
    # lifecycle entries in pause_gates never widen eligibility.
    pending_stages = _pending_lifecycle_stages(state)
    if stage == "pre_merge":
        return stage not in pending_stages
    return bool(pending_stages) and stage not in pending_stages


def is_gate_approval_eligible(plan_dir: Path, gate: Any) -> bool:
    """DP-002 / F1 — shared eligibility used by the writer and MCP preview:
    False when the gate would pre-clear a stage that is not pending (see
    :func:`_blocked_by_other_pending_stage`; ``pre_merge`` needs a pending
    ``pre_merge`` stage)."""
    gate_str = _stringify_gates([gate])[0]
    return not _blocked_by_other_pending_stage(_read_state(plan_dir), gate_str)


def approve_gate(
    plan_dir: Path,
    gate: Any,
    *,
    plan_id: str,
    actor: str = "operator",
    feature_id: str | None = None,
) -> bool:
    """Mark a single gate cleared. Idempotent — re-approving is a no-op
    (no INBOX append). Returns True if state changed.

    ``pre_merge`` is per-feature: one approval credits exactly ONE pending
    feature. ``feature_id`` names it and must be pending; omitted, it is
    allowed only when exactly one feature is pending. Otherwise the call is
    refused (returns False, nothing written). The stage stays pending (and
    plan-wide ``pre_merge`` stays out of ``cleared_gates``) while any other
    feature is still paused on it.

    Three lifecycles, distinguished by name prefix:

      - plan-declared gate (e.g. "pre_impl"):
        durable; tracked via `cleared_gates`. Re-approve is no-op.

      - F006 breaker:<kind>:
        transient; tracked via `active_breakers`. Approve pops it; re-trip
        re-adds. Re-approve when already cleared is no-op.

      - F007 defer:<kind>:
        transient; tracked via `active_defers`. Same approve semantics as
        breakers; the supervisor's pre-dispatch admission reconcile may
        re-add the entry on the next dispatch if the underlying condition
        is still true.
    """
    gate_str = _stringify_gates([gate])[0]
    state = _read_state(plan_dir)
    state["plan_id"] = plan_id
    stage = _stage_for_gate(gate_str)
    per_feature = stage in PER_FEATURE_STAGES
    pending_feats = _pending_features(state, stage) if per_feature and stage else []
    if per_feature and stage and _per_feature_approval_refusal(state, stage, feature_id):
        return False  # refuse: ambiguous or not-pending feature; nothing written
    target_feature: str | None = None
    if per_feature and pending_feats:
        target_feature = str(feature_id) if feature_id else pending_feats[0]
    is_breaker = gate_str.startswith("breaker:")
    is_defer = gate_str.startswith("defer:")
    cleared = list(state.get("cleared_gates") or [])
    active_breakers_list = list(state.get("active_breakers") or [])
    active_defers_list = list(state.get("active_defers") or [])

    if is_breaker:
        if gate_str not in active_breakers_list:
            return False
    elif is_defer:
        if gate_str not in active_defers_list:
            return False
    else:
        # A targeted per-feature approval is idempotent per feature (a credited
        # feature is no longer pending), not on the plan-wide entry.
        if target_feature is None and gate_str in cleared:
            return False
        # DP-002 — never pre-clear an unreached lifecycle stage (no mutation).
        if _blocked_by_other_pending_stage(state, gate_str):
            return False

    now = _now_iso()
    history = list(state.get("history") or [])
    history.append({"action": "approve", "gate": gate_str, "at": now, "actor": actor})
    state["history"] = history

    # Plan 2026-05-04-002 F001 D004 — record a per-clearance audit entry on
    # `gate_events` whenever a lifecycle-staged gate is cleared. Non-lifecycle
    # gates (on_escalation, breaker:*, defer:*) do not write `gate_events`.
    target_binding = approval_binding(plan_dir, target_feature)
    if stage is not None:
        _append_gate_event(state, gate_str, stage, actor, now)
        if target_feature is not None:
            state["gate_events"][-1].update({"feature_id": target_feature, **target_binding})

    if is_breaker:
        # F006 transient lifecycle: pop from active_breakers; do NOT accumulate
        # in cleared_gates so the next trip re-pauses without prior approval
        # bleeding through.
        active_breakers_list = [b for b in active_breakers_list if b != gate_str]
        if active_breakers_list:
            state["active_breakers"] = active_breakers_list
        else:
            state.pop("active_breakers", None)
        if isinstance(state.get("cleared_gates"), dict):
            # Legacy ``{gate: cleared or not}``: a list of its names would clear
            # the ones that are not.
            state["cleared_gates"].pop(gate_str, None)
        else:
            state["cleared_gates"] = [c for c in cleared if c != gate_str]
    elif is_defer:
        # F007 transient lifecycle, mirrors breakers: pop from active_defers,
        # never accumulate in cleared_gates.
        active_defers_list = [d for d in active_defers_list if d != gate_str]
        if active_defers_list:
            state["active_defers"] = active_defers_list
        else:
            state.pop("active_defers", None)
        state["cleared_gates"] = [c for c in cleared if c != gate_str]
    elif target_feature is not None and [f for f in pending_feats if f != target_feature]:
        # Another feature is still paused on this per-feature stage: credit
        # only the target; the plan-wide entry stays uncleared (stage pending).
        state["cleared_gates"] = [c for c in cleared if c != gate_str]
    else:
        if gate_str not in cleared:
            cleared.append(gate_str)
        state["cleared_gates"] = cleared

    # Plan 2026-05-04-002 F001 — when a lifecycle gate is cleared, mark its
    # stage completed iff every stage gate is now in cleared_gates. The
    # supervisor consults completed_stages on subsequent dispatches to skip
    # re-evaluating the stage (idempotency contract).
    if stage is not None:
        _mark_stage_completed_if_done(state, stage)
        _mark_feature_stage_completed(state, stage, target_feature, target_binding)

    _maybe_clear_pause_marker(state)
    _write_state(plan_dir, state)
    return True


def resume_all(
    plan_dir: Path,
    *,
    plan_id: str,
    declared_gates: list[Any],
    actor: str = "operator",
) -> list[str]:
    """Plan 2026-05-04-002 F001 — clear the gates the supervisor is currently
    paused on (``pause_gates``), narrowed to the current ``pending_stage``'s
    canonical gate set when a lifecycle stage is active, plus every active
    transient gate (breakers + F007 defers). Returns the list of names newly
    cleared in this call.

    Bulk-clear scope (D012, audit-focus item 11): under the staged regime,
    ``--all`` MUST NOT silently pre-clear future-stage gates. When the
    supervisor recorded a ``pending_stage`` (``pre_impl`` or ``pre_merge``),
    this call clears the gates of THAT stage only. Other declared lifecycle
    gates remain uncleared and re-pause at their canonical lifecycle point.
    Non-lifecycle declared gates (``on_escalation``, etc.) are also cleared
    when they're in ``pause_gates`` — they live in the upfront pause bucket.
    Active transient breakers/defers are always cleared; they never live on a
    lifecycle stage.

    ``declared_gates`` is the plan's declared human-gate list and used as a
    safety filter so the helper never invents a gate the plan doesn't declare.
    """
    declared_strs = _stringify_gates(declared_gates)
    state = _read_state(plan_dir)
    state["plan_id"] = plan_id
    cleared = set(_coerce_cleared_gates(state.get("cleared_gates")))
    pending_breakers = list(state.get("active_breakers") or [])
    pending_defers = list(state.get("active_defers") or [])
    persisted_pause_gates = state.get("pause_gates") or []
    pending_stage_value = state.get("pending_stage")

    # Compute the candidate set: current pause_gates intersected with declared
    # human gates — never widen beyond what the supervisor recorded as pending.
    declared_set = set(declared_strs)
    pause_set = set(persisted_pause_gates) & declared_set
    if pending_stage_value in _STAGE_GATES:
        # Sentinel r3b (A) — pending_stage is the authority: drop every
        # lifecycle gate of ANOTHER stage even if a stale/contradictory
        # pause_gates names it, then include the stage's canonical gates that
        # are declared but somehow not in pause_gates (defensive — covers a
        # stale pause_gates write). Non-lifecycle pause gates are unaffected.
        stage_gates = set(_STAGE_GATES[pending_stage_value])
        pause_set = {g for g in pause_set if not is_lifecycle_gate(g) or g in stage_gates}
        pause_set |= stage_gates & declared_set
        if _per_feature_approval_refusal(state, pending_stage_value, None):
            # Several features paused on a per-feature stage: a bulk resume
            # cannot pick one, so it clears none of them (use approve --feature).
            pause_set -= stage_gates
    elif _pending_stage_invalid(state):
        # Sentinel 5870049314 MED-2 — invalid pending_stage: fail closed for
        # lifecycle gates (never clear pre_merge / pre_impl from pause_gates);
        # non-lifecycle pause gates and transients are unaffected.
        pause_set = {g for g in pause_set if not is_lifecycle_gate(g)}
    elif not persisted_pause_gates:
        # No pause active: legacy bulk-clear convenience for the case where
        # operator runs `resume --all` without an active pause (e.g. clearing
        # leftover non-lifecycle declared gates from a prior regime). Only
        # touches non-lifecycle gates so a future staged pause still fires.
        pause_set = {g for g in declared_set if not is_lifecycle_gate(g)}
    newly = sorted(pause_set - cleared)

    # Don't early-return when there's nothing in the staged scope but a
    # transient is still active — operator's "resume all" must still reach
    # breakers/defers.
    if not newly and not pending_breakers and not pending_defers:
        return []
    if newly:
        cleared.update(newly)
        state["cleared_gates"] = sorted(cleared)
    history = list(state.get("history") or [])
    now = _now_iso()
    cleared_stages: set[str] = set()
    new_events: dict[str, list[dict[str, Any]]] = {}
    for g in newly:
        history.append({"action": "resume_all", "gate": g, "at": now, "actor": actor})
        # Plan 2026-05-04-002 F001 — bulk-clear also records gate_events for
        # lifecycle-staged gates so the audit log reflects the clearance.
        stage = _stage_for_gate(g)
        if stage is not None:
            _append_gate_event(state, g, stage, actor, now)
            new_events.setdefault(stage, []).append(state["gate_events"][-1])
            cleared_stages.add(stage)
    for b in pending_breakers:
        history.append({"action": "resume_all", "gate": b, "at": now, "actor": actor})
    for d in pending_defers:
        history.append({"action": "resume_all", "gate": d, "at": now, "actor": actor})
    if pending_breakers:
        state.pop("active_breakers", None)
    if pending_defers:
        state.pop("active_defers", None)
    if pending_breakers or pending_defers:
        # Strip transient entries from cleared_gates too (they should never
        # accumulate there).
        state["cleared_gates"] = sorted(
            c
            for c in (state.get("cleared_gates") or [])
            if not c.startswith("breaker:") and not c.startswith("defer:")
        )
    # Mark stage completion for any lifecycle stage whose gates just cleared.
    for stage_name in cleared_stages:
        _mark_stage_completed_if_done(state, stage_name)
        resumed = _pending_features(state, stage_name)
        if len(resumed) == 1:
            # Bind this call's approval event(s) to the credited feature so the
            # per-feature completion is backed by an event (HIGH-Y).
            binding = approval_binding(plan_dir, resumed[0])
            for event in new_events.get(stage_name, []):
                event.update({"feature_id": resumed[0], **binding})
            _mark_feature_stage_completed(state, stage_name, resumed[0], binding)
    state["history"] = history
    _maybe_clear_pause_marker(state)
    _write_state(plan_dir, state)
    return newly + pending_breakers + pending_defers


def record_pause(
    plan_dir: Path,
    *,
    plan_id: str,
    pause_gates: list[Any],
    stage: str | None = None,
    feature_id: str | None = None,
) -> None:
    """Record that the supervisor paused waiting on these gates.

    Plan 2026-05-04-002 F001 — when ``stage`` is one of ``LIFECYCLE_STAGES``,
    also records ``pending_stage`` on the state file so resume-time logic can
    tell which lifecycle stage the run is waiting on. Omitted/None ``stage``
    leaves ``pending_stage`` untouched (preserves the existing upfront-pause
    contract for transient breakers/defers and non-lifecycle human gates).

    A per-feature stage (``pre_merge``) also appends ``feature_id`` to
    ``pending_stage_features[stage]`` and re-arms the stage plan-wide: an earlier feature's ``pre_merge`` clearance
    is removed from ``cleared_gates`` / ``completed_stages`` so every approve
    path (CLI approve, resume, MCP, bridge) treats it as pending again. The
    earlier feature's own completion stays in ``completed_stage_features``.
    """
    pause_strs = _stringify_gates(pause_gates)
    state = _read_state(plan_dir)
    state["plan_id"] = plan_id
    state["paused_at"] = _now_iso()
    state["pause_gates"] = pause_strs
    if stage is not None:
        if stage not in LIFECYCLE_STAGES:
            raise ValueError(f"unknown lifecycle stage {stage!r}; valid: {list(LIFECYCLE_STAGES)}")
        state["pending_stage"] = stage
        if stage in PER_FEATURE_STAGES:
            pending = _pending_features(state, stage)
            if feature_id and str(feature_id) not in pending:
                pending.append(str(feature_id))
            _set_pending_features(state, stage, pending)
            stage_gates = set(_STAGE_GATES[stage])
            state["cleared_gates"] = [
                g
                for g in _coerce_cleared_gates(state.get("cleared_gates"))
                if g not in stage_gates
            ]
            state["completed_stages"] = [
                s for s in (state.get("completed_stages") or []) if s != stage
            ]
        # Plan 2026-05-04-002 F001 — fresh staged pause must always materialize
        # the additive new schema (cleared_gates + gate_events + pending_stage),
        # so a round-trip read of a never-cleared staged pause shows the empty
        # event log explicitly rather than leaving the field absent. Legacy
        # state files (which never enter this branch) keep their old shape.
        if "gate_events" not in state or not isinstance(state.get("gate_events"), list):
            state["gate_events"] = []
    history = list(state.get("history") or [])
    history.append(
        {
            "action": "pause",
            "at": state["paused_at"],
            "actor": "supervisor",
            "pause_gates": pause_strs,
            **({"stage": stage} if stage is not None else {}),
        }
    )
    state["history"] = history
    _write_state(plan_dir, state)


def implicit_clear_pre_impl_for_active_plan(
    plan_dir: Path,
    *,
    plan_id: str,
    declared_gates: list[Any],
) -> bool:
    """Plan 2026-05-09-002 F002 — clear ``pre_impl`` on behalf of the
    supervisor when ``plan.md`` status is ``active`` (i.e. the operator
    explicitly locked the plan and expects the status flip + lock
    D-entry to be load-bearing, without a separate ``dontpanic approve
    <plan> pre_impl`` step).

    Returns True iff state changed. Returns False (no-op) when:
      - ``pre_impl`` is not declared in the plan's human gates;
      - ``pre_impl`` is already in ``cleared_gates`` (idempotent);
      - the persisted state's ``plan_id`` already shows the gate cleared
        via this same path (idempotent re-call).

    On state change: writes a normal ``gate_events`` entry with
    ``actor='supervisor:plan_status_active'`` so the audit log
    distinguishes this implicit clearance from operator approve/resume
    (``'operator'``) AND from plan 2026-05-08-003 F002's direct-
    dispatch auto-clear (``'supervisor:auto_clear_pre_impl'``).

    Mirrors :func:`record_pause` + :func:`approve_gate` semantics so
    downstream audit consumers (signoff_writer, transcripts) see the
    same paused → cleared transition shape they always do.

    Crucially, this helper does NOT live inside
    :func:`reconcile_gate_state` — that function's contract added in
    plan 2026-05-08-003 F001 D004 is ``"No mutation regardless of
    outcome"``. F002 of plan 2026-05-09-002 keeps reconcile pure and
    runs the sync as a separate post-reconcile step.
    """
    declared_strs = _stringify_gates(declared_gates)
    if "pre_impl" not in declared_strs:
        return False

    state = _read_state(plan_dir)
    cleared = list(_coerce_cleared_gates(state.get("cleared_gates")))
    if "pre_impl" in cleared:
        return False

    state["plan_id"] = plan_id
    pause_gates = state.get("pause_gates") or []
    if not isinstance(pause_gates, list):
        pause_gates = []
    if "pre_impl" not in pause_gates:
        # Pause briefly so the gate_events log carries the same shape as
        # the manual approve flow (paused → cleared transition with
        # stage='pre_impl'). Mirrors plan 2026-05-08-003 F002.
        state["paused_at"] = _now_iso()
        state["pause_gates"] = list(pause_gates) + ["pre_impl"]
        if state.get("pending_stage") not in LIFECYCLE_STAGES:
            state["pending_stage"] = "pre_impl"
        if "gate_events" not in state or not isinstance(
            state.get("gate_events"), list
        ):
            state["gate_events"] = []
        history = list(state.get("history") or [])
        history.append(
            {
                "action": "pause",
                "at": state["paused_at"],
                "actor": "supervisor",
                "pause_gates": ["pre_impl"],
                "stage": "pre_impl",
            }
        )
        state["history"] = history

    now = _now_iso()
    cleared.append("pre_impl")
    state["cleared_gates"] = cleared
    history = list(state.get("history") or [])
    history.append(
        {
            "action": "approve",
            "gate": "pre_impl",
            "at": now,
            "actor": "supervisor:plan_status_active",
        }
    )
    state["history"] = history
    _append_gate_event(
        state, "pre_impl", "pre_impl", "supervisor:plan_status_active", now
    )
    _mark_stage_completed_if_done(state, "pre_impl")
    _maybe_clear_pause_marker(state)
    _write_state(plan_dir, state)
    return True


def reset_for_test(plan_dir: Path) -> None:
    """Test helper — wipe state."""
    p = gate_state_path(plan_dir)
    if p.is_file():
        p.unlink()


@dataclass(frozen=True)
class GateCheck:
    paused: bool
    declared: list[str]
    cleared: list[str]
    unmet: list[str]


@dataclass(frozen=True)
class GatePauseInfo:
    """Plan 2026-05-04-002 F001 — staged human-gate evaluation result.

    Returned by :func:`evaluate_human_gates`. ``pending`` is the list of
    declared human-gate names mapped to ``stage`` that have NOT yet been
    cleared. Empty pending means the supervisor may proceed past that
    lifecycle stage.
    """

    stage: str
    pending: list[str]
    declared: list[str]

    @property
    def paused(self) -> bool:
        return bool(self.pending)


@dataclass(frozen=True)
class CompatGateState:
    """Plan 2026-05-04-002 F001 D004 — normalized gate-state.json view.

    `cleared_gates` is coerced from either the canonical list shape or the
    illustrative legacy dict shape (``{gate: bool}``). `gate_events` and
    `pending_stage` default to empty/None when the state file predates the
    staged-evaluation regime, so legacy in-flight plans load without error.
    """

    cleared_gates: list[str]
    gate_events: list[dict[str, Any]]
    pending_stage: str | None
    raw: dict[str, Any]


def load_gate_state_compat(plan_dir: Path) -> CompatGateState:
    """Plan 2026-05-04-002 F001 step 5 — read gate-state.json into a
    normalized object regardless of input shape.

    Tolerates absence of `gate_events` / `pending_stage` (legacy shape readable
    unchanged). Tolerates either list-shape or dict-shape `cleared_gates`. The
    raw dict is preserved for callers that need fields outside the normalized
    surface (history, active_breakers, active_defers, etc.).
    """
    state = _read_state(plan_dir)
    raw_events = state.get("gate_events")
    events = list(raw_events) if isinstance(raw_events, list) else []
    pending_stage_raw = state.get("pending_stage")
    pending_stage = (
        str(pending_stage_raw) if isinstance(pending_stage_raw, str) and pending_stage_raw else None
    )
    return CompatGateState(
        cleared_gates=_coerce_cleared_gates(state.get("cleared_gates")),
        gate_events=events,
        pending_stage=pending_stage,
        raw=state,
    )


class GateStateReconciliationError(Exception):
    """Plan 2026-05-08-003 F001 — persisted gate-state contradicts the plan
    declaration in a way the supervisor refuses to silently normalize.

    Carries the operator-facing remediation surface explicitly so callers
    (supervisor / CLI) can render INBOX evidence without re-deriving the
    fields. Per D004, no caller mutates ``gate-state.json`` before this error
    is raised; the artifact is preserved for inspection.
    """

    KIND_UNDECLARED_GATE = "undeclared_gate_name"
    KIND_INCOMPATIBLE_STAGE = "incompatible_pending_stage"
    KIND_STALE_ACTIVE_DEFER = "stale_active_defer"

    def __init__(
        self,
        *,
        kind: str,
        plan_id: str,
        gate: str | None,
        stage: str | None,
        persisted_state_path: Path,
        remediation: str,
    ) -> None:
        self.kind = kind
        self.plan_id = plan_id
        self.gate = gate
        self.stage = stage
        self.persisted_state_path = persisted_state_path
        self.remediation = remediation
        msg = (
            f"gate-state reconciliation failed [{kind}]: "
            f"plan_id={plan_id} gate={gate!r} stage={stage!r} "
            f"path={persisted_state_path}\n"
            f"remediation: {remediation}"
        )
        super().__init__(msg)


def format_reconciliation_inbox_body(err: GateStateReconciliationError) -> str:
    """Plan 2026-05-08-003 F001 — canonical INBOX body for a reconciliation
    failure. Kept module-local so every supervisor / CLI entry point emits the
    same operator-readable shape (kind + path + remediation)."""
    return (
        readable_text.job_title(
            readable_text.BLOCKED,
            err.plan_id,
            f"gate-state reconciliation fails (kind={err.kind})",
        )
        + "\n\n"
        f"Plan: {err.plan_id}\n"
        f"Persisted state: {err.persisted_state_path}\n"
        f"Offending gate: {err.gate or '(none)'}\n"
        f"Offending stage: {err.stage or '(none)'}\n\n"
        f"Remediation: {err.remediation}\n\n"
        "No gate-state.json mutation has occurred; inspect the artifact "
        "above and repair before re-running."
    )


def _is_synthetic_gate_name(name: str) -> bool:
    return any(name.startswith(p) for p in _SYNTHETIC_GATE_PREFIXES)


def _known_defer_gate_names() -> frozenset[str]:
    """Plan 2026-05-08-003 F001 — set of synthetic ``defer:<kind>`` names that
    quota_admission can legitimately add to ``active_defers``. Imported lazily
    so gate_pause stays loosely coupled to the admission module's import chain.
    """
    from dontpanic_orchestrate import quota_admission  # local to avoid cycles

    return frozenset(quota_admission.gate_name(k) for k in quota_admission.DeferKind)


def reconcile_gate_state(
    plan_dir: Path,
    *,
    plan_id: str,
    declared_gates: list[Any],
) -> CompatGateState:
    """Plan 2026-05-08-003 F001 — verify persisted gate-state is internally
    consistent with the plan declaration before any caller mutates state.

    Raises :class:`GateStateReconciliationError` on contradiction; returns the
    loaded :class:`CompatGateState` on a clean read (including the legacy
    ``cleared_gates``-only shape).

    Owned contradictions:

      1. ``undeclared_gate_name`` — ``cleared_gates`` or ``pause_gates``
         contains a non-synthetic gate name absent from ``declared_gates``.
      2. ``incompatible_pending_stage`` — ``pending_stage`` is set to a value
         outside :data:`LIFECYCLE_STAGES`, or to a stage whose canonical gates
         are not in ``declared_gates``.
      3. ``stale_active_defer`` — ``active_defers`` contains an entry that
         does not map back to any known :class:`quota_admission.DeferKind`.

    No mutation to ``gate-state.json`` regardless of outcome (D004).
    """
    state_path = gate_state_path(plan_dir)
    compat = load_gate_state_compat(plan_dir)
    if not state_path.is_file():
        # Nothing persisted yet — fresh runs cannot be in contradiction.
        return compat

    declared_set = set(_stringify_gates(declared_gates))

    # Case 1: undeclared, non-synthetic gate names in cleared_gates / pause_gates.
    raw_pause = compat.raw.get("pause_gates")
    pause_list: list[str] = []
    if isinstance(raw_pause, list):
        pause_list = [g for g in raw_pause if isinstance(g, str)]
    for source_name, gate_list in (
        ("cleared_gates", compat.cleared_gates),
        ("pause_gates", pause_list),
    ):
        for gate in gate_list:
            if gate in declared_set or _is_synthetic_gate_name(gate):
                continue
            raise GateStateReconciliationError(
                kind=GateStateReconciliationError.KIND_UNDECLARED_GATE,
                plan_id=plan_id,
                gate=gate,
                stage=None,
                persisted_state_path=state_path,
                remediation=(
                    f"Gate {gate!r} appears in {source_name} of "
                    f"{state_path} but is not declared in plan.human_gates "
                    f"({sorted(declared_set)}) and is not a synthetic "
                    f"breaker:/defer:/pre_resume_after_child: gate. "
                    "Either restore the declared gate in plan.md or remove "
                    "the stale entry from gate-state.json after operator "
                    "review."
                ),
            )

    # Case 2: incompatible pending_stage.
    if compat.pending_stage is not None:
        if compat.pending_stage not in LIFECYCLE_STAGES:
            raise GateStateReconciliationError(
                kind=GateStateReconciliationError.KIND_INCOMPATIBLE_STAGE,
                plan_id=plan_id,
                gate=None,
                stage=compat.pending_stage,
                persisted_state_path=state_path,
                remediation=(
                    f"pending_stage={compat.pending_stage!r} in "
                    f"{state_path} is not a valid lifecycle stage "
                    f"(valid: {list(LIFECYCLE_STAGES)}). After operator "
                    "review, repair gate-state.json — typically by clearing "
                    "pending_stage when no stage pause is currently active."
                ),
            )
        stage_gates = _STAGE_GATES.get(compat.pending_stage, ())
        if stage_gates and not any(g in declared_set for g in stage_gates):
            raise GateStateReconciliationError(
                kind=GateStateReconciliationError.KIND_INCOMPATIBLE_STAGE,
                plan_id=plan_id,
                gate=None,
                stage=compat.pending_stage,
                persisted_state_path=state_path,
                remediation=(
                    f"pending_stage={compat.pending_stage!r} in "
                    f"{state_path} maps to gates {list(stage_gates)} but "
                    f"the plan declares {sorted(declared_set)}, none of "
                    "which match this stage. Either declare the stage's "
                    "gate in plan.md or remove pending_stage after "
                    "operator review."
                ),
            )

    # Case 3: stale active_defer entries.
    raw_defers = compat.raw.get("active_defers")
    if isinstance(raw_defers, list) and raw_defers:
        valid_defers = _known_defer_gate_names()
        for entry in raw_defers:
            if not isinstance(entry, str):
                continue
            if entry in valid_defers:
                continue
            raise GateStateReconciliationError(
                kind=GateStateReconciliationError.KIND_STALE_ACTIVE_DEFER,
                plan_id=plan_id,
                gate=entry,
                stage=None,
                persisted_state_path=state_path,
                remediation=(
                    f"active_defers contains {entry!r} in {state_path}, "
                    f"which does not match any known defer kind "
                    f"({sorted(valid_defers)}). After operator review, "
                    "remove the stale entry from gate-state.json."
                ),
            )

    return compat


def evaluate_human_gates(
    plan_dir: Path,
    declared_gates: list[Any],
    stage: str,
    *,
    feature_id: str | None = None,
) -> GatePauseInfo:
    """Plan 2026-05-04-002 F001 step 3 — evaluate declared human gates for a
    single lifecycle stage.

    Returns a :class:`GatePauseInfo` whose ``pending`` field is the list of
    declared gates mapped to ``stage`` that are NOT yet cleared. Pure read —
    does not write to gate-state.json. The caller (typically the supervisor)
    decides whether to record_pause + emit INBOX events when ``pending`` is
    non-empty.

    Stage routing (D003): ``pre_impl`` → the ``pre_impl`` human gate, fires
    before implementer iteration 0. ``pre_merge`` → the ``pre_merge`` human
    gate, fires immediately before ``signoff_writer.write_signoff(passes=True)``
    on the candidate-success path. Non-lifecycle declared gates
    (``on_escalation``, etc.) are NOT evaluated here — they remain in the
    upfront-evaluation bucket per D003.

    Backwards compat (D004 + D009): the load tolerates legacy `gate-state.json`
    shapes where `gate_events` / `pending_stage` are absent and `cleared_gates`
    may be a dict (illustrative legacy shape) or list (canonical). A plan whose
    legacy state has both gates cleared resumes cleanly under the staged code —
    every stage's pending list is empty, so no re-prompting fires.

    ``pre_merge`` is per-feature: its gates are pending unless ``feature_id``
    has a per-feature completion record. A plan-wide clearance (or no
    ``feature_id``) fails closed — the stop re-arms for every feature.
    """
    if stage not in _STAGE_GATES:
        raise ValueError(f"unknown lifecycle stage {stage!r}; valid: {list(LIFECYCLE_STAGES)}")
    declared_strs = _stringify_gates(declared_gates)
    compat = load_gate_state_compat(plan_dir)
    stage_gates = _STAGE_GATES[stage]
    if stage in PER_FEATURE_STAGES:
        done = _is_feature_stage_completed(
            compat.raw, stage, feature_id, approval_binding(plan_dir, feature_id)
        )
        pending = [g for g in declared_strs if g in stage_gates and not done]
        return GatePauseInfo(stage=stage, pending=pending, declared=list(declared_strs))
    cleared = set(compat.cleared_gates)
    pending = [g for g in declared_strs if g in stage_gates and g not in cleared]
    return GatePauseInfo(stage=stage, pending=pending, declared=list(declared_strs))


def evaluate(plan_dir: Path, declared_gates: list[Any]) -> GateCheck:
    """Pure read of current gate state vs declared gates. Does not write.

    Three sources can pause dispatch:
      - plan-declared gates (durable, cleared via approve/resume)
      - F006 active_breakers (transient, set by supervisor on circuit-breaker trip)
      - F007 active_defers   (transient, set by pre-dispatch admission reconcile)

    Any unmet plan-declared gate plus any active transient gate is by-
    construction "unmet" — the supervisor pauses with paused_on_gate.
    """
    declared_strs = _stringify_gates(declared_gates)
    state = _read_state(plan_dir)
    cleared = _coerce_cleared_gates(state.get("cleared_gates"))
    active_breakers_list = list(state.get("active_breakers") or [])
    active_defers_list = list(state.get("active_defers") or [])
    # Plan 2026-05-02-003 F003 — pre_resume_after_child:* gates participate in
    # the unmet check the same way breakers/defers do. resume --all does NOT
    # clear them (the operator must use `approve <plan> pre_resume_after_child
    # --child <child_id>` with fan-in memo + child-compliance validation).
    active_pre_resume_list = list(state.get("active_pre_resume_after_children") or [])
    plan_unmet = [g for g in declared_strs if g not in cleared]
    combined_declared = (
        declared_strs + active_breakers_list + active_defers_list + active_pre_resume_list
    )
    unmet = plan_unmet + active_breakers_list + active_defers_list + active_pre_resume_list
    return GateCheck(paused=bool(unmet), declared=combined_declared, cleared=cleared, unmet=unmet)


def add_breaker(plan_dir: Path, breaker_gate: str, *, plan_id: str, reason: str = "") -> bool:
    """F006 — record that a circuit breaker tripped. Adds the synthetic
    breaker:<kind> name to active_breakers. Idempotent: re-adding is a no-op.
    Returns True if state changed.
    """
    state = _read_state(plan_dir)
    state["plan_id"] = plan_id
    breakers = list(state.get("active_breakers") or [])
    if breaker_gate in breakers:
        return False
    breakers.append(breaker_gate)
    state["active_breakers"] = breakers
    history = list(state.get("history") or [])
    history.append(
        {
            "action": "breaker_trip",
            "gate": breaker_gate,
            "at": _now_iso(),
            "actor": "supervisor",
            "reason": reason,
        }
    )
    state["history"] = history
    _write_state(plan_dir, state)
    return True


def active_breakers(plan_dir: Path) -> list[str]:
    return list(_read_state(plan_dir).get("active_breakers") or [])


def add_defer(plan_dir: Path, defer_gate: str, *, plan_id: str, reason: str = "") -> bool:
    """F007 — record that an admission-policy defer should fire. Adds the
    synthetic defer:<kind> name to active_defers. Idempotent."""
    state = _read_state(plan_dir)
    state["plan_id"] = plan_id
    defers = list(state.get("active_defers") or [])
    if defer_gate in defers:
        return False
    defers.append(defer_gate)
    state["active_defers"] = defers
    history = list(state.get("history") or [])
    history.append(
        {
            "action": "defer_trip",
            "gate": defer_gate,
            "at": _now_iso(),
            "actor": "supervisor",
            "reason": reason,
        }
    )
    state["history"] = history
    _write_state(plan_dir, state)
    return True


def active_defers(plan_dir: Path) -> list[str]:
    return list(_read_state(plan_dir).get("active_defers") or [])


# ──────────────────────────────  Plan 2026-05-02-003 F003 — pre_resume_after_child  ──────────────────────────────


def add_pre_resume_after_child(
    plan_dir: Path,
    child_plan_id: str,
    *,
    plan_id: str,
    reason: str = "",
) -> bool:
    """F003 — arm a `pre_resume_after_child:{child_plan_id}` gate on the
    parent. Tracked separately from active_breakers / active_defers because
    its clearance lifecycle is different: only `approve <parent>
    pre_resume_after_child --child <child_id>` (with fan-in memo +
    child-compliance validation) can clear it. `resume --all` and
    `resume --gate pre_resume_after_child:*` do NOT clear it.

    Idempotent: returns True on first arm, False on re-arm. Records a
    `pre_resume_after_child_arm` history entry on first arm.
    """
    gate_str = f"pre_resume_after_child:{child_plan_id}"
    state = _read_state(plan_dir)
    state["plan_id"] = plan_id
    pending = list(state.get("active_pre_resume_after_children") or [])
    if gate_str in pending:
        return False
    pending.append(gate_str)
    state["active_pre_resume_after_children"] = pending
    history = list(state.get("history") or [])
    history.append(
        {
            "action": "pre_resume_after_child_arm",
            "gate": gate_str,
            "at": _now_iso(),
            "actor": "supervisor",
            "reason": reason,
        }
    )
    state["history"] = history
    _write_state(plan_dir, state)
    return True


def clear_pre_resume_after_child(
    plan_dir: Path,
    child_plan_id: str,
    *,
    plan_id: str,
    actor: str = "operator",
    reason: str = "",
) -> bool:
    """F003 — clear a previously-armed pre_resume_after_child gate.
    Idempotent: returns True if state changed, False if the gate was
    already cleared (or never armed). `nested_orchestration.
    approve_pre_resume_after_child` is the canonical caller; direct
    calls bypass the fan-in memo + child-compliance validation."""
    gate_str = f"pre_resume_after_child:{child_plan_id}"
    state = _read_state(plan_dir)
    pending = list(state.get("active_pre_resume_after_children") or [])
    if gate_str not in pending:
        return False
    pending = [g for g in pending if g != gate_str]
    if pending:
        state["active_pre_resume_after_children"] = pending
    else:
        state.pop("active_pre_resume_after_children", None)
    state["plan_id"] = plan_id
    history = list(state.get("history") or [])
    history.append(
        {
            "action": "pre_resume_after_child_clear",
            "gate": gate_str,
            "at": _now_iso(),
            "actor": actor,
            "reason": reason,
        }
    )
    state["history"] = history
    _maybe_clear_pause_marker(state)
    _write_state(plan_dir, state)
    return True


def active_pre_resume_after_children(plan_dir: Path) -> list[str]:
    """F003 — currently-armed `pre_resume_after_child:*` gates. Each entry
    is the full gate name (`pre_resume_after_child:{child_plan_id}`).
    `resume --all` does NOT touch this list."""
    return list(_read_state(plan_dir).get("active_pre_resume_after_children") or [])


def reconcile_defers(
    plan_dir: Path,
    desired: set[str],
    *,
    plan_id: str,
    reason_for: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """F007 — make active_defers match `desired` (the set computed from
    quota_admission.evaluate). Returns (added, removed) for logging.

    Transient lifecycle:
      - desired ∋ gate, not currently active → add (records defer_trip)
      - desired ∌ gate, currently active     → remove (records defer_clear,
                                                actor='supervisor', reason='condition_cleared')
      - intersection                          → leave alone

    Operator approve/resume_all between dispatches still works the same —
    they pop entries from active_defers; the next reconcile re-adds anything
    whose underlying condition is still true.
    """
    state = _read_state(plan_dir)
    state["plan_id"] = plan_id
    current = list(state.get("active_defers") or [])
    current_set = set(current)
    added: list[str] = []
    removed: list[str] = []
    history = list(state.get("history") or [])
    now_iso = _now_iso()

    for gate in sorted(desired - current_set):
        current.append(gate)
        added.append(gate)
        history.append(
            {
                "action": "defer_trip",
                "gate": gate,
                "at": now_iso,
                "actor": "supervisor",
                "reason": (reason_for or {}).get(gate, ""),
            }
        )
    for gate in sorted(current_set - desired):
        current = [g for g in current if g != gate]
        removed.append(gate)
        history.append(
            {
                "action": "defer_clear",
                "gate": gate,
                "at": now_iso,
                "actor": "supervisor",
                "reason": "condition_cleared",
            }
        )

    if added or removed:
        if current:
            state["active_defers"] = current
        else:
            state.pop("active_defers", None)
        state["history"] = history
        # Auto-clear the pause marker if every gate the supervisor recorded
        # as pending is now resolved. Reconcile may auto-drop a defer whose
        # condition resolved between dispatches; without this call, paused_at
        # / pause_gates stay stale on the state file even though dispatch
        # would proceed.
        _maybe_clear_pause_marker(state)
        _write_state(plan_dir, state)
    return added, removed


__all__ = [
    "GATE_STATE_FILENAME",
    "LIFECYCLE_STAGED_GATES",
    "LIFECYCLE_STAGES",
    "CompatGateState",
    "GateCheck",
    "GatePauseInfo",
    "GateStateReconciliationError",
    "active_breakers",
    "active_defers",
    "active_pre_resume_after_children",
    "add_breaker",
    "add_defer",
    "add_pre_resume_after_child",
    "approve_gate",
    "clear_pre_resume_after_child",
    "cleared_gates",
    "evaluate",
    "evaluate_human_gates",
    "format_reconciliation_inbox_body",
    "gate_state_path",
    "implicit_clear_pre_impl_for_active_plan",
    "is_gate_cleared",
    "is_gate_currently_pending",
    "is_lifecycle_gate",
    "is_stage_completed",
    "load_gate_state_compat",
    "pending_stage",
    "reconcile_defers",
    "reconcile_gate_state",
    "record_pause",
    "reset_for_test",
    "resume_all",
    "unmet_gates",
]

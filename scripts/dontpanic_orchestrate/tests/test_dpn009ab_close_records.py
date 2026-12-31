"""DPN-009a / DPN-009b (#180) — the no-progress close and the operator finish
never leave torn close-out records.

Both close paths write five records: memo, signoff, operator-resolution
side-car, ``features.json`` and ``gate-state.json``. Three of them (memo,
``features.json``, gate state) used to be written in place with ``write_text``:
an interrupted write left a torn file, and a torn gate state reads as "no
active breaker". A failed write also deleted the signoff and memo that were
there before, and a close interrupted after the breaker was cleared could not
be completed with the same command. Now:

1. every record is replaced whole by the one shared evidence writer
   (:mod:`signoff_writer`), the breaker last;
2. a failed write or a Ctrl-C puts the earlier records back, ``features.json``
   first, on a disk that stays full too, and a retry completes. When a step of
   that fails as well, no ``--note`` is left only in a hidden copy;
3. a process killed at any point leaves each record old or new, never torn, and
   the earlier memo, signoff and side-car still on disk;
4. links are refused before anything is written;
5. read back from disk, the five records agree for every terminal reason;
6. a latest auditor envelope or a gate state that cannot be read closes
   nothing: the verdict before it is never used in its place, and a torn gate
   state, or one with malformed gates, is not "no active breaker";
7. closing again, after a failed write too, keeps what the operator wrote, word
   for word: the memo, every ``--note``, and the evidence note with its class;
8. a close that was interrupted under another reason ends with records that
   agree, whatever replaced ``features.json`` before the retry;
9. stopped after any single change to the file system, in the retry and in the
   rollback too, the next close knows whether ``features.json`` was replaced: it
   changes the class in the note then and only then when a close wrote it;
10. clearing the breaker approves nothing else.

Run: PYTHONPATH=scripts pytest \\
  scripts/dontpanic_orchestrate/tests/test_dpn009ab_close_records.py
"""

from __future__ import annotations

import errno
import itertools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2]))

from dontpanic_orchestrate import (  # noqa: E402
    closeout,
    gate_pause,
    operations_guidance,
    plan_loader,
    signed_off_finalizer,
    signoff_writer,
)
from dontpanic_orchestrate.agent_conventions.schemas.v1_0.models.signoff_model import (  # noqa: E402
    Signoff,
)
from dontpanic_orchestrate.tests import test_f002_operator_finish_close as f002  # noqa: E402
from dontpanic_orchestrate.tests import test_signed_off_finalizer as fin  # noqa: E402
from dontpanic_orchestrate.tests import test_v3_f004_close_operator_resolved as f004  # noqa: E402

PLAN_ID = "2026-12-30-180-infra-dpn009ab-close"
BREAKER = "breaker:no_progress"
NOTE = "ran it by hand"
NO_PROGRESS = "spec_ambiguity"  # run_close_out
FINISHES = ["signed_off_adjacent", "staging_blocked", "operator_verified"]  # run_operator_finish
REASONS = [NO_PROGRESS, *FINISHES]

MEMO = "evidence/closeout-memo-F001.md"
SIGNOFF = f"audit/signoff-{PLAN_ID}.json"
SIDE_CAR = f"audit/operator-resolution-{PLAN_ID}-F001.json"
FEATURES = "features.json"
GATE = "audit/gate-state.json"
RECORDS = [MEMO, SIGNOFF, SIDE_CAR, FEATURES, GATE]  # in commit order
RATIONALE = "The operator's own rationale.\n" * 1000
EARLIER_NOTE = "load test on staging, ticket 12"
CLASSES = sorted(closeout.KNOWN_CLOSEOUT_CLASSES | closeout.TERMINAL_FINISH_CLASSES)


def _make_plan(root: Path, reason: str, *, breaker: bool = True) -> Path:
    """A plan whose F001 stopped in the way ``reason`` describes."""
    plan = f002._make_plan(root, PLAN_ID)
    f002._write_round(
        plan,
        auditor_status="signed_off" if reason == "signed_off_adjacent" else "needs_changes",
    )
    if reason == "staging_blocked":
        f002._write_patch_completeness_fail(plan)
    if breaker:
        assert gate_pause.add_breaker(plan, BREAKER, plan_id=PLAN_ID, reason="synthetic")
    return plan


def _seed_prior_records(plan: Path) -> None:
    """Evidence from before this close: the operator's own memo text, the
    stopped volley's signoff, and an earlier side-car with its ``--note``."""
    (plan / "evidence").mkdir(exist_ok=True)
    (plan / MEMO).write_text(f"---\nfeature_id: F001\n---\n\n{RATIONALE}")
    (plan / SIGNOFF).write_text('{"signoff": false, "next_action": "remediate"}\n')
    side_car = {"feature_id": "F001", "class": "earlier", "note": EARLIER_NOTE}
    (plan / SIDE_CAR).write_text(json.dumps(side_car) + "\n")


def _assert_prior_words_in_memo(plan: Path) -> None:
    memo = (plan / MEMO).read_text()
    assert (memo.count(RATIONALE), memo.count(EARLIER_NOTE)) == (1, 1)


def _argv(plan: Path, reason: str, note: str | None = NOTE) -> list[str]:
    argv = ["close", "--operator-resolved", str(plan), "F001", "--reason", reason]
    return argv if note is None else [*argv, "--note", note]


def _close(plan: Path, reason: str) -> closeout.CloseoutResult:
    """The entry point the CLI calls for ``reason``."""
    common: dict[str, Any] = {
        "plan_dir": plan,
        "plan_id": PLAN_ID,
        "feature_id": "F001",
        "tier": "trivial",
        "agents_in_panel": ["claude", "codex"],
    }
    if reason == NO_PROGRESS:
        return closeout.run_close_out(reason_class=reason, **common)
    return closeout.run_operator_finish(terminal_class=reason, note=NOTE, **common)


def _run_cli(argv: list[str]) -> tuple[int, str]:
    """Exit code and stderr. An error that escapes the CLI is exit 1 and a
    traceback, as it is for the operator."""
    try:
        rc, _out, err = f004._run_cli(argv)
    except Exception as exc:
        return 1, f"Traceback: {exc!r}"
    return rc, err


def _refusal_to_finalize(plan: Path) -> tuple[str | None, str]:
    """The refusal code (``None`` for any other error) and message."""
    try:
        signed_off_finalizer.finalize_signed_off_feature(
            plan, plan_id=fin.PLAN_ID, feature_id="F001"
        )
    except Exception as exc:
        return getattr(exc, "code", None), str(exc)
    return None, "finalized"


def _bytes(plan: Path) -> dict[str, bytes | None]:
    return {r: (plan / r).read_bytes() if (plan / r).exists() else None for r in RECORDS}


def _assert_prior_records_on_disk(plan: Path, before: dict[str, bytes | None]) -> None:
    """The earlier memo, signoff and side-car can still be read, in place or
    set aside next to it."""
    for rel in (MEMO, SIGNOFF, SIDE_CAR):
        name = Path(rel).name
        copies = [plan / rel, *(plan / rel).parent.glob(f".{name}.*.prior")]
        assert before[rel] in [p.read_bytes() for p in copies], rel


def _feature(plan: Path) -> dict[str, Any]:
    return json.loads((plan / FEATURES).read_text())["features"][0]


def _approvals(plan: Path) -> int:
    history = json.loads((plan / GATE).read_text()).get("history") or []
    return sum((h.get("action"), h.get("gate")) == ("approve", BREAKER) for h in history)


def _assert_records_agree(plan: Path, reason: str, note: str | None = None) -> None:
    """Reopen the plan: every record names F001 and ``reason``, once. ``note`` is the
    evidence note when it is the operator's own."""
    assert plan_loader.load(plan).plan_id == PLAN_ID
    finish = reason in FINISHES

    head = (plan / MEMO).read_text().split("---\n")[1]
    memo = dict(line.split(": ", 1) for line in head.splitlines())
    assert memo.get("status") == ("operator_finished" if finish else "operator_resolved")
    assert (memo["plan_id"], memo["feature_id"]) == (PLAN_ID, "F001")
    assert memo["reason_class"] == reason

    side_car = json.loads((plan / SIDE_CAR).read_text())
    assert (side_car["plan_id"], side_car["feature_id"]) == (PLAN_ID, "F001")
    assert (side_car["class"], side_car["memo"], side_car["resolved"]) == (reason, MEMO, True)
    assert side_car.get("terminal_class") == (reason if finish else None)

    signoff = json.loads((plan / SIGNOFF).read_text())
    Signoff.model_validate({k: v for k, v in signoff.items() if k != "audit_digests"})
    assert (signoff["task_id"], signoff["signoff"]) == (PLAN_ID, True)
    assert signoff["next_action"] == "merge"
    kind = "terminal" if finish else "class"
    assert f"({kind}={reason})" in signoff["signoff_reason"] and MEMO in signoff["signoff_reason"]
    assert ("no_progress" in signoff["signoff_reason"]) is not finish

    if (plan / GATE).exists():  # parsed here: gate_pause reads a torn file as "no breaker"
        gate = json.loads((plan / GATE).read_text())
        assert BREAKER not in (gate.get("active_breakers") or [])

    feature = _feature(plan)
    assert feature["passes"] is True and feature["verified_by"] == ["operator"]
    notes = [r["note"] for r in feature["evidence_refs"] if r["uri"] == MEMO]
    assert notes == [note or f"operator_resolved close-out (class={reason})"]


def _assert_retry_succeeds_exactly_once(plan: Path, reason: str) -> None:
    rc, _out, err = f004._run_cli(_argv(plan, reason))
    assert rc == 0, err
    _assert_records_agree(plan, reason)
    assert _approvals(plan) == 1

    done = f004._rr3_snapshot(plan)
    rc, _out, err = f004._run_cli(_argv(plan, reason))
    if reason == NO_PROGRESS:
        assert rc == 3 and "not currently active" in err
        assert f004._rr3_snapshot(plan) == done
    else:  # no breaker needed: a refresh, nothing is applied twice
        assert rc == 0, err
        _assert_records_agree(plan, reason)
        assert _approvals(plan) == 1


def _before_each_write(monkeypatch: pytest.MonkeyPatch, hook: Callable[[str], Any]) -> None:
    """Call ``hook`` with a record's file name when the shared writer starts to
    write its replacement: a new hidden file in the same directory."""
    real, new_file = os.open, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW

    def _open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        temp = re.fullmatch(r"\.(.+)\.[0-9a-f]+\.tmp", str(path))
        if temp and flags & new_file == new_file and "dir_fd" in kwargs:
            hook(temp[1])
        return real(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", _open)


# ───────────────────────── 1. one writer, breaker last ─────────────────────────


@pytest.mark.parametrize("reason", REASONS)
def test_every_record_goes_through_the_shared_writer_breaker_last(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    before = f004._rr3_snapshot(plan)
    written: list[str] = []
    _before_each_write(monkeypatch, written.append)

    result = _close(plan, reason)

    assert result.breaker_cleared and result.features_passes_flipped
    assert written == [Path(record).name for record in RECORDS]
    after = f004._rr3_snapshot(plan)
    changed = {rel for rel in after if after[rel] != before.get(rel)}
    assert changed == set(RECORDS)  # nothing written any other way, nothing left set aside


# ───────────────────────── 2. failed writes ─────────────────────────


def _fail_writes(monkeypatch: pytest.MonkeyPatch, record: str, *, and_later: bool) -> None:
    """ENOSPC when ``record`` is written, and for every write after it when
    ``and_later`` (so the earlier records cannot be written back)."""
    failing = False

    def _full(name: str) -> None:
        nonlocal failing
        hit = name == Path(record).name
        failing = failing or (hit and and_later)
        if hit or failing:
            raise OSError(errno.ENOSPC, "No space left on device (injected)")

    _before_each_write(monkeypatch, _full)


@pytest.mark.parametrize("record", RECORDS)
@pytest.mark.parametrize("reason", REASONS)
def test_failed_write_keeps_prior_evidence_and_retry_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, record: str
) -> None:
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    before, prior = f004._rr3_snapshot(plan), _bytes(plan)

    with monkeypatch.context() as m:
        _fail_writes(m, record, and_later=False)
        with pytest.raises(OSError, match="injected"):
            _close(plan, reason)

    assert BREAKER in gate_pause.active_breakers(plan)
    after = f004._rr3_snapshot(plan)
    if record == GATE:  # the feature is closed out; only the clear is left to do
        assert after[GATE] == before[GATE]
        assert _feature(plan)["passes"] is True
        _assert_prior_records_on_disk(plan, prior)
    else:
        assert after == before
    _assert_retry_succeeds_exactly_once(plan, reason)
    _assert_prior_words_in_memo(plan)


@pytest.mark.parametrize("record", [MEMO, SIGNOFF, SIDE_CAR, FEATURES])
@pytest.mark.parametrize("reason", REASONS)
def test_disk_that_stays_full_keeps_prior_evidence_and_retry_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, record: str
) -> None:
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    before = f004._rr3_snapshot(plan)

    with monkeypatch.context() as m:
        _fail_writes(m, record, and_later=True)
        with pytest.raises(OSError, match="injected"):
            _close(plan, reason)

    assert f004._rr3_snapshot(plan) == before
    _assert_retry_succeeds_exactly_once(plan, reason)
    _assert_prior_words_in_memo(plan)


@pytest.mark.parametrize("record", [MEMO, SIGNOFF, SIDE_CAR, FEATURES])
def test_full_disk_during_a_second_finish_keeps_the_first_with_no_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: str
) -> None:
    """The feature passes already and the operator has filled in the memo."""
    why = "\nWhy I accepted it: see ticket 12.\n"
    plan = _make_plan(tmp_path, "signed_off_adjacent", breaker=False)
    _close(plan, "signed_off_adjacent")
    (plan / MEMO).write_text((plan / MEMO).read_text() + why)
    before = f004._rr3_snapshot(plan)

    with monkeypatch.context() as m:
        _fail_writes(m, record, and_later=True)
        with pytest.raises(OSError, match="injected"):
            _close(plan, "operator_verified")

    assert f004._rr3_snapshot(plan) == before
    _assert_records_agree(plan, "signed_off_adjacent")
    _close(plan, "operator_verified")
    _assert_records_agree(plan, "operator_verified")
    assert why in (plan / MEMO).read_text()


@pytest.mark.parametrize("reason", REASONS)
def test_prior_evidence_survives_when_it_cannot_be_put_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    before = _bytes(plan)

    def _no_rename(*_args: Any, **_kwargs: Any) -> None:
        raise OSError(errno.EIO, "Input/output error (injected)")

    with monkeypatch.context() as m:
        _before_each_write(m, lambda name: name == FEATURES and m.setattr(os, "rename", _no_rename))
        with pytest.raises(OSError, match="injected"):
            _close(plan, reason)

    assert BREAKER in gate_pause.active_breakers(plan)
    assert _feature(plan)["passes"] is False
    _assert_prior_records_on_disk(plan, before)
    _assert_retry_succeeds_exactly_once(plan, reason)
    _assert_prior_records_on_disk(plan, before)


@pytest.mark.parametrize("reason", FINISHES)
def test_feature_that_cannot_be_put_back_keeps_its_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    """Ctrl-C once the feature passes, and ``features.json`` cannot be renamed
    back: the evidence of the pass must not go."""
    plan = _make_plan(tmp_path, reason, breaker=False)
    _seed_prior_records(plan)
    before = _bytes(plan)
    real = os.rename

    def _rename(src: str, dst: str, **kwargs: Any) -> None:
        if dst == FEATURES and src.endswith(".prior"):
            raise OSError(errno.EIO, "Input/output error (injected)")
        real(src, dst, **kwargs)
        if dst == FEATURES:
            raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr(os, "rename", _rename)
        with pytest.raises(KeyboardInterrupt):
            _close(plan, reason)

    _assert_records_agree(plan, reason)
    _assert_prior_records_on_disk(plan, before)
    _close(plan, reason)
    _assert_records_agree(plan, reason)


def test_missing_feature_is_refused_with_prior_evidence_and_breaker_kept(tmp_path: Path) -> None:
    """F001 was audited but is not in ``features.json``: this used to surface
    only after the breaker had been cleared."""
    plan = _make_plan(tmp_path, NO_PROGRESS)
    _seed_prior_records(plan)
    (plan / FEATURES).write_text((plan / FEATURES).read_text().replace('"F001"', '"F002"'))
    before = f004._rr3_snapshot(plan)

    with pytest.raises(closeout.CloseoutError, match="'F001' not found"):
        _close(plan, NO_PROGRESS)

    assert f004._rr3_snapshot(plan) == before


def test_failed_breaker_trip_keeps_the_active_breakers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate state has one writer, so every other gate change is whole too."""
    plan = _make_plan(tmp_path, NO_PROGRESS)
    with monkeypatch.context() as m:
        _fail_writes(m, GATE, and_later=False)
        with pytest.raises(OSError, match="injected"):
            gate_pause.add_breaker(plan, "breaker:wall_clock", plan_id=PLAN_ID)
    assert gate_pause.active_breakers(plan) == [BREAKER]


# ───────────────────────── 3. interrupted closes (real processes) ─────────────────────────

_SHORT_WRITE_CHILD = """
import resource, signal, sys
from dontpanic_orchestrate import cli
limit, how, argv = int(sys.argv[1]), sys.argv[2], sys.argv[3:]
signal.signal(signal.SIGXFSZ, signal.SIG_DFL if how == "killed" else signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))
sys.exit(cli.main(argv))
"""

_SIGNAL_CHILD = """
import os, signal, sys
from dontpanic_orchestrate import cli
signum, name, when, argv = int(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]
signal.signal(signal.SIGINT, signal.default_int_handler)
real = os.rename
def stop():  # once
    os.rename = real
    os.kill(os.getpid(), signum)
def rename(src, dst, **kwargs):
    if dst == name and when == "before":
        stop()
    real(src, dst, **kwargs)
    if dst == name:
        stop()
os.rename = rename
sys.exit(cli.main(argv))
"""


def _child(script: str, *argv: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(HERE.parents[2]), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-c", script, *argv], env=env, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("how", ["failed", "killed"])
@pytest.mark.parametrize("reason", [NO_PROGRESS, "operator_verified"])
@pytest.mark.parametrize("record", [MEMO, FEATURES, GATE])
def test_write_cut_short_by_the_kernel_never_tears_a_record(
    tmp_path: Path, record: str, reason: str, how: str
) -> None:
    """The kernel stops the file at a size limit part-way through ``record``,
    and the write fails or the process dies there. No code is patched, so the
    old in-place writes are caught as well."""
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    limit = 512  # the memo, the first record, is longer
    if record != MEMO:  # of the new records, make only ``record`` longer than the limit
        limit = 65536
        data = json.loads((plan / record).read_text())
        if record == GATE:
            data["history"] += [{"action": "pause", "gate": "x" * 50, "at": "", "actor": ""}] * 1000
        else:
            data["features"][0]["description"] = "x" * 100000
        (plan / record).write_text(json.dumps(data, indent=2) + "\n")
    before = _bytes(plan)

    child = _child(_SHORT_WRITE_CHILD, str(limit), how, *_argv(plan, reason))

    assert child.returncode == (-signal.SIGXFSZ if how == "killed" else 1), child.stderr
    assert how == "killed" or f"[Errno {errno.EFBIG}]" in child.stderr
    assert BREAKER in gate_pause.active_breakers(plan)
    assert _feature(plan)["passes"] is (record == GATE)
    assert (plan / record).read_bytes() == before[record]
    if how == "failed" and record != GATE:
        assert _bytes(plan) == before
    _assert_prior_records_on_disk(plan, before)
    _assert_retry_succeeds_exactly_once(plan, reason)


@pytest.mark.parametrize("reason", REASONS)
@pytest.mark.parametrize("killed_at", [*RECORDS, "after the last"])
def test_killed_between_records_then_restarted(tmp_path: Path, killed_at: str, reason: str) -> None:
    """SIGKILL once ``killed_at`` is fully written to its temp file but not yet
    in place. Everything before it is new, everything from it on is untouched."""
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    before = _bytes(plan)
    last = killed_at not in RECORDS
    name, when = (Path(GATE).name, "after") if last else (Path(killed_at).name, "before")

    child = _child(_SIGNAL_CHILD, str(int(signal.SIGKILL)), name, when, *_argv(plan, reason))

    assert child.returncode == -signal.SIGKILL, child.stderr
    replaced = [r for r in RECORDS if (plan / r).read_bytes() != before[r]]
    assert replaced == (RECORDS if last else RECORDS[: RECORDS.index(killed_at)])
    for rel in (SIGNOFF, SIDE_CAR, FEATURES, GATE):
        assert isinstance(json.loads((plan / rel).read_text()), dict)
    # The feature passes only with all its evidence in place, and the breaker
    # goes only once the feature passes.
    assert _feature(plan)["passes"] is (GATE == killed_at or last)
    assert (BREAKER in gate_pause.active_breakers(plan)) is not last
    _assert_prior_records_on_disk(plan, before)

    if last and reason == NO_PROGRESS:  # complete: nothing left to retry
        _assert_records_agree(plan, reason)
        assert _approvals(plan) == 1
        rc, _out, err = f004._run_cli(_argv(plan, reason))
        assert rc == 3 and "not currently active" in err
    else:
        _assert_retry_succeeds_exactly_once(plan, reason)
    _assert_prior_words_in_memo(plan)


@pytest.mark.parametrize(
    ("reason", "breaker"),  # run_close_out needs the breaker
    [*((r, True) for r in REASONS), *((r, False) for r in FINISHES)],
)
@pytest.mark.parametrize("record", RECORDS)
def test_ctrl_c_right_after_a_record_is_replaced(
    tmp_path: Path, record: str, reason: str, breaker: bool
) -> None:
    """SIGINT as soon as ``record`` is in place. Up to and including the feature
    that passes, everything is put back: with no active breaker, nothing else
    would stop a pass whose evidence is gone."""
    plan = _make_plan(tmp_path, reason, breaker=breaker)
    if breaker:  # without: a first close, so putting back means removing
        _seed_prior_records(plan)
    before = f004._rr3_snapshot(plan)
    (plan / "evidence").mkdir(exist_ok=True)

    child = _child(
        _SIGNAL_CHILD, str(int(signal.SIGINT)), Path(record).name, "after", *_argv(plan, reason)
    )

    if record == GATE:  # the last one: the close is complete
        assert child.returncode == (-signal.SIGINT if breaker else 0), child.stderr
        _assert_records_agree(plan, reason)
        return
    assert child.returncode == -signal.SIGINT, child.stderr
    assert f004._rr3_snapshot(plan) == {**before, "evidence": "<dir>"}
    assert _feature(plan)["passes"] is False
    rc, _out, err = f004._run_cli(_argv(plan, reason))
    assert rc == 0, err
    _assert_records_agree(plan, reason)


# ───────────────────────── 4. links ─────────────────────────


@pytest.mark.parametrize("linked", [MEMO, FEATURES, GATE, "evidence"])
@pytest.mark.parametrize("reason", REASONS)
def test_linked_record_is_refused_before_anything_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, linked: str
) -> None:
    """(The signoff, the side-car and ``audit/`` are covered by DPN-012b/c.)"""
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.rename(plan / linked, outside / "target")
    os.symlink(outside / "target", plan / linked)
    before, outside_before = f004._rr3_snapshot(plan), f004._rr3_snapshot(outside)
    _before_each_write(monkeypatch, lambda name: pytest.fail(f"{name} is written"))

    rc, _out, err = f004._run_cli(_argv(plan, reason))

    assert rc == 3 and err.startswith("[close] REFUSED: ") and "symlink" in err
    assert f004._rr3_snapshot(plan) == before
    assert f004._rr3_snapshot(outside) == outside_before


@pytest.mark.parametrize("reason", REASONS)
def test_gate_state_linked_during_the_close_keeps_the_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    plan = _make_plan(tmp_path, reason)
    outside = tmp_path / "gate-state.json"
    before = (plan / GATE).read_bytes()
    rename = os.rename

    def _rename_then_link(src: Any, dst: Any, **kwargs: Any) -> None:
        rename(src, dst, **kwargs)
        if dst == FEATURES:
            rename(plan / GATE, outside)
            os.symlink(outside, plan / GATE)

    with monkeypatch.context() as m:
        m.setattr(os, "rename", _rename_then_link)
        rc, err = _run_cli(_argv(plan, reason))

    assert rc == 3 and "still active" in err and "symlink" in err
    assert outside.read_bytes() == before
    os.replace(outside, plan / GATE)
    _assert_retry_succeeds_exactly_once(plan, reason)


@pytest.mark.parametrize("linked", ["gate-state.json", "gate-state.corrupt.json"])
def test_other_gate_changes_refuse_links_too(tmp_path: Path, linked: str) -> None:
    """Including the backup made when the gate state on disk is corrupt."""
    plan = _make_plan(tmp_path, NO_PROGRESS)
    corrupt = b"{not json \xff"
    (plan / GATE).write_bytes(corrupt)
    outside = tmp_path / "outside.json"
    outside.write_bytes(corrupt)
    (plan / "audit" / linked).unlink(missing_ok=True)
    os.symlink(outside, plan / "audit" / linked)

    with pytest.raises(signoff_writer.SignoffWriteError, match="symlink"):
        gate_pause.add_breaker(plan, "breaker:wall_clock", plan_id=PLAN_ID)

    assert outside.read_bytes() == corrupt
    assert (plan / GATE).read_bytes() == corrupt


def test_finalizer_refuses_linked_features_json(tmp_path: Path) -> None:
    """The finalizer shares the ``features.json`` flip."""
    plan = fin._plan_dir(tmp_path)
    fin._clear_pre_merge(plan)
    outside = tmp_path / "features.json"
    os.rename(plan / FEATURES, outside)
    os.symlink(outside, plan / FEATURES)
    before = outside.read_bytes()

    code, message = _refusal_to_finalize(plan)

    assert code == "signoff_unreadable" and "symlink" in message
    assert outside.read_bytes() == before


# ───────────────────────── 5. the records agree after reopening ─────────────────────────


@pytest.mark.parametrize(
    ("reason", "breaker"),  # run_close_out needs the breaker
    [*((r, True) for r in REASONS), *((r, False) for r in FINISHES)],
)
def test_reopened_records_agree_on_the_terminal_reason(
    tmp_path: Path, reason: str, breaker: bool
) -> None:
    plan = _make_plan(tmp_path, reason, breaker=breaker)

    rc, _out, err = f004._run_cli(_argv(plan, reason))

    assert rc == 0, err
    _assert_records_agree(plan, reason)
    assert (plan / GATE).exists() is breaker  # no gate state is invented
    side_car = json.loads((plan / SIDE_CAR).read_text())
    assert side_car.get("note") == (NOTE if reason in FINISHES else None)
    if reason == "staging_blocked":
        gate_block = "audit/patch-completeness-0.json"
        assert side_car["evidence"] == gate_block
        assert gate_block in json.loads((plan / SIGNOFF).read_text())["signoff_reason"]


def test_closing_again_under_another_reason_updates_every_record(tmp_path: Path) -> None:
    plan = _make_plan(tmp_path, "signed_off_adjacent", breaker=False)
    _close(plan, "signed_off_adjacent")
    _close(plan, "operator_verified")
    _assert_records_agree(plan, "operator_verified")


@pytest.mark.parametrize("note", ["my own words", "operator_resolved close-out (class=None)"])
def test_hand_written_evidence_note_is_kept(tmp_path: Path, note: str) -> None:
    plan = _make_plan(tmp_path, "operator_verified", breaker=False)
    data = json.loads((plan / FEATURES).read_text())
    ref = {"type": "file", "uri": MEMO, "note": note}
    data["features"][0]["evidence_refs"] = [ref]
    (plan / FEATURES).write_text(json.dumps(data))

    _close(plan, "operator_verified")

    assert _feature(plan)["evidence_refs"] == [ref]


def test_replaced_records_keep_their_permissions(tmp_path: Path) -> None:
    """``features.json`` is shared plan source; closing must not make it
    readable by its owner only."""
    plan = _make_plan(tmp_path, NO_PROGRESS)
    for rel in (FEATURES, GATE):
        (plan / rel).chmod(0o664)
    _close(plan, NO_PROGRESS)
    assert [stat.S_IMODE((plan / rel).stat().st_mode) for rel in (FEATURES, GATE)] == [0o664] * 2


# ───────────────────────── 6. a latest audit or a gate state that cannot be read ─────────────────────────


def _add_torn_audit(plan: Path, cut: str, *, latest: bool = True) -> Path:
    """An ``-i1`` ``needs_changes`` envelope whose write was cut short, newer
    (``latest``) or older than the whole ``-i0`` one."""
    envelope = f002._write_audit_envelope(plan, iteration=1, audit_status="needs_changes")
    whole = envelope.read_text().replace("synthetic auditor envelope", "still broken — see §2")
    data = whole.encode()
    end = {"empty": 0, "half": len(data) // 2, "inside a character": data.index("—".encode()) + 1}
    envelope.write_bytes(data[: end[cut]])
    first = (plan / "audit" / "codex-auditor-F001-i0.json").stat().st_mtime
    os.utime(envelope, (first + (60 if latest else -60),) * 2)
    return envelope


@pytest.mark.parametrize("cut", ["empty", "half", "inside a character"])
@pytest.mark.parametrize("reason", REASONS)
def test_torn_latest_audit_closes_nothing_until_it_is_replaced(
    tmp_path: Path, reason: str, cut: str
) -> None:
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    torn = _add_torn_audit(plan, cut)
    before = f004._rr3_snapshot(plan)

    rc, _out, err = f004._run_cli(_argv(plan, reason))

    assert rc == 3 and err.startswith("[close] REFUSED: the latest auditor envelope ")
    assert torn.name in err and "Traceback" not in err
    assert f004._rr3_snapshot(plan) == before
    assert BREAKER in gate_pause.active_breakers(plan)

    # The audit is run again and says what this terminal reason needs.
    status = "signed_off" if reason == "signed_off_adjacent" else "needs_changes"
    f002._write_audit_envelope(plan, iteration=1, audit_status=status)
    _assert_retry_succeeds_exactly_once(plan, reason)


def test_whole_latest_needs_changes_still_refuses_signed_off_adjacent(tmp_path: Path) -> None:
    plan = _make_plan(tmp_path, "signed_off_adjacent")
    envelope = f002._write_audit_envelope(plan, iteration=1, audit_status="needs_changes")
    os.utime(envelope, (envelope.stat().st_mtime + 60,) * 2)
    before = f004._rr3_snapshot(plan)

    rc, _out, err = f004._run_cli(_argv(plan, "signed_off_adjacent"))

    assert rc == 3 and "'needs_changes', not 'signed_off'" in err
    assert f004._rr3_snapshot(plan) == before


@pytest.mark.parametrize("reason", REASONS)
def test_older_torn_audit_does_not_block_the_close(tmp_path: Path, reason: str) -> None:
    plan = _make_plan(tmp_path, reason)
    _add_torn_audit(plan, "half", latest=False)
    _assert_retry_succeeds_exactly_once(plan, reason)


def test_finalizer_and_what_now_do_not_fall_back_either(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """They read the latest verdict through the same function."""
    monkeypatch.setenv("JARVIS_QUOTA_STATE_PATH", str(tmp_path / "no-quota.json"))
    plan = fin._plan_dir(tmp_path)
    fin._clear_pre_merge(plan)

    def _offered() -> set[str]:
        try:
            guidance = operations_guidance.collect_state(
                plan, plan_id=fin.PLAN_ID, feature_id="F001"
            )
        except closeout.CloseoutError as exc:
            pytest.fail(f"what-now stopped: {exc}")
        return {choice.kind for choice in guidance.choices}

    assert operations_guidance.KIND_FINALIZE in _offered()
    _add_torn_audit(plan, "half")
    before = f004._rr3_snapshot(plan)

    assert operations_guidance.KIND_FINALIZE not in _offered()
    code, message = _refusal_to_finalize(plan)
    assert code == "not_signed_off" and "cannot be read" in message
    assert f004._rr3_snapshot(plan) == before


@pytest.mark.parametrize("torn", ["empty", "half", "inside a character", "byte order mark", "list"])
@pytest.mark.parametrize("reason", REASONS)
def test_torn_gate_state_closes_nothing_until_it_is_restored(
    tmp_path: Path, reason: str, torn: str
) -> None:
    """It recorded an active breaker. :mod:`gate_pause` reads it as "no gates"."""
    plan = _make_plan(tmp_path, reason)
    _seed_prior_records(plan)
    whole = (plan / GATE).read_text().replace("synthetic", "still stuck — see §2").encode()
    (plan / GATE).write_bytes(
        {
            "empty": b"",
            "half": whole[: len(whole) // 2],
            "inside a character": whole[: whole.index("—".encode()) + 1],
            "byte order mark": b"\xef\xbb\xbf" + whole,
            "list": b"[]\n",
        }[torn]
    )
    _assert_closes_nothing_until_gate_state_is(whole, plan, reason)


def _assert_closes_nothing_until_gate_state_is(whole: bytes, plan: Path, reason: str) -> None:
    before = f004._rr3_snapshot(plan)

    for flags in ([], ["--allow-missing-breaker"]):
        rc, err = _run_cli([*_argv(plan, reason), *flags])
        assert (rc, err[:33]) == (3, "[close] REFUSED: the gate state /")
        assert GATE in err
        assert f004._rr3_snapshot(plan) == before

    (plan / GATE).write_bytes(whole)
    _assert_retry_succeeds_exactly_once(plan, reason)


def _features_replaced(plan: Path, how: str) -> None:
    """``features.json`` becomes another file; F001 stays as it is there."""
    f001 = _feature(plan)
    inode = (plan / FEATURES).stat().st_ino
    if how == "another feature closed":
        f002_closed_by = json.dumps(json.loads((plan / FEATURES).read_text())["features"][1])
        argv = _argv(plan, next(r for r in FINISHES if f"class={r}" not in f002_closed_by))
        argv[argv.index("F001")] = "F002"
        rc, err = _run_cli(argv)
        assert rc == 0, err
    else:
        saved = plan / "features.json.new"
        saved.write_bytes((plan / FEATURES).read_bytes())
        os.replace(saved, plan / FEATURES)
    assert _feature(plan) == f001 and (plan / FEATURES).stat().st_ino != inode


GATE_ACTIONS = [  # what gate_pause records about one gate
    "approve",
    "resume_all",
    "legacy_upfront_pre_merge",
    "defer_trip",
    "defer_clear",
    "pre_resume_after_child_arm",
    "pre_resume_after_child_clear",
]


@pytest.mark.parametrize(
    "malformed",
    [
        {"active_breakers": BREAKER},
        {"active_breakers": {BREAKER: True}},
        {"active_breakers": None},
        {"active_breakers": [[BREAKER]]},
        {"active_breakers": [{"gate": BREAKER}]},
        {"active_breakers": ["no_progress"]},
        {"active_breakers": ["pre_merge"]},
        {"pause_gates": BREAKER},
        {"pause_gates": [{"gate": BREAKER}]},
        {"pause_gates": [[BREAKER]]},
        {"pause_gates": [BREAKER, None]},
        {"pause_gates": [""]},
        {"pause_gates": ["no_progress"]},
        {"pause_gates": ["breaker:no_progres"]},
        {"history": {"action": "breaker_trip", "gate": BREAKER}},
        {"history": [BREAKER]},
        {"history": [None]},
        {"history": [{"gate": BREAKER}]},
        {"history": [{"action": "", "gate": BREAKER}]},
        {"history": [{"action": " ", "gate": BREAKER}]},
        *({"history": [{"action": action}]} for action in GATE_ACTIONS),
        {"history": [{"action": "approve", "gate": " "}]},
        {"history": [{"action": "breaker_trip"}]},
        {"history": [{"action": "breaker_trip", "gate": [BREAKER]}]},
        {"history": [{"action": "breaker_trip", "gate": "pre_merge"}]},
        {"history": [{"action": "approve", "gate": "no_progress"}]},
        {"history": [{"action": "pause", "pause_gates": BREAKER}]},
        {"history": [{"action": "pause", "pause_gates": [{"gate": BREAKER}]}]},
        {"history": [{"action": "breaker_trip", "gate": BREAKER, "reason": "\ud800"}]},
        {"active_defers": 1},
        {"active_defers": [["defer:quota"]]},
        {"active_pre_resume_after_children": [{}]},
        {"cleared_gates": 1},
        {"cleared_gates": [{"gate": BREAKER}]},
    ],
    ids=json.dumps,
)
@pytest.mark.parametrize(
    ("reason", "breaker"),  # run_close_out needs the breaker
    [*((r, True) for r in REASONS), *((r, False) for r in FINISHES)],
)
def test_malformed_gates_close_nothing_until_they_are_restored(
    tmp_path: Path, reason: str, breaker: bool, malformed: dict[str, Any]
) -> None:
    """Valid JSON, but in a form that :mod:`gate_pause` never writes. It does not
    recognise a breaker there, or fails on it after the feature passes."""
    plan = _make_plan(tmp_path, reason)
    if not breaker:
        assert gate_pause.approve_gate(plan, BREAKER, plan_id=PLAN_ID)
    gate_pause.record_pause(plan, plan_id=PLAN_ID, pause_gates=[BREAKER])
    _seed_prior_records(plan)
    whole = (plan / GATE).read_bytes()
    (plan / GATE).write_text(json.dumps({**json.loads(whole), **malformed}))
    _assert_closes_nothing_until_gate_state_is(whole, plan, reason)


@pytest.mark.parametrize(
    "extra",
    [
        {"history": [{"action": "legacy_clear"}, {"action": "manual_signoff", "gate": "ours"}]},
        {"history": [{"action": "approve", "gate": "breakers_checked_by_hand"}]},
        {"pause_gates": ["pre_merge", "defer:quota", "pre_resume_after_child:breaker-1", BREAKER]},
        {"cleared_gates": ["our_own_review"], "active_defers": ["defer:quota"]},
        {"cleared_gates": None},
    ],
    ids=json.dumps,
)
@pytest.mark.parametrize("reason", REASONS)
def test_gate_states_from_real_plans_still_close(
    tmp_path: Path, reason: str, extra: dict[str, Any]
) -> None:
    """Own gate names, hand-written events and pauses on other gates are fine."""
    plan = _make_plan(tmp_path, reason)
    state = json.loads((plan / GATE).read_text())
    (plan / GATE).write_text(json.dumps({**state, **extra}))
    _assert_retry_succeeds_exactly_once(plan, reason)


# ───────────────────────── 7. the operator's own words ─────────────────────────

HEADING = "## Rationale (operator — fill in)\n"
DECISION = "## Operator decision\n"
MEMO_EDITS = {  # how the operator changes the memo a close wrote
    "under the heading": lambda memo: memo.replace(HEADING, f"{HEADING}\n{RATIONALE}"),
    "heading renamed": lambda memo: memo.replace(HEADING, f"## Rationale\n\n{RATIONALE}"),
    "at the end": lambda memo: memo + RATIONALE,
    "in the front matter": lambda memo: memo.replace("closed_at: ", f"{RATIONALE}closed_at: "),
    "next to the closing time": lambda memo: (
        re.sub("(closed_at: .*)", r"\1 (night shift)", memo) + RATIONALE
    ),
    "in the decision": lambda memo: memo.replace(DECISION, f"{DECISION}\n{RATIONALE}"),
    "memo rewritten": lambda _memo: f"---\nfeature_id: F001\n---\n\n{RATIONALE}",
}
IN_PLACE = ["under the heading", "heading renamed", "at the end"]  # below what a close writes


def _without_closed_at(memo: str) -> list[str]:
    return [line for line in memo.splitlines() if not line.startswith("closed_at: ")]


@pytest.mark.parametrize("edit", MEMO_EDITS)
@pytest.mark.parametrize("reason", REASONS)
def test_retry_after_a_full_disk_keeps_the_operators_rationale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, edit: str
) -> None:
    """The same close again, on a disk that stays full, and again once there is
    space: the retry succeeds, and the rationale is still in the memo."""
    plan = _make_plan(tmp_path, reason)
    argv = [*_argv(plan, reason), "--allow-missing-breaker"]
    assert f004._run_cli(argv)[0] == 0
    edited = MEMO_EDITS[edit]((plan / MEMO).read_text())
    assert RATIONALE in edited
    (plan / MEMO).write_text(edited)
    before = f004._rr3_snapshot(plan)

    with monkeypatch.context() as m:
        _fail_writes(m, SIDE_CAR, and_later=True)
        with pytest.raises(OSError, match="injected"):
            f004._run_cli(argv)
    assert f004._rr3_snapshot(plan) == before

    for _ in range(2):  # a further close adds nothing
        rc, _out, err = f004._run_cli(argv)
        assert rc == 0, err
        _assert_records_agree(plan, reason)
        memo = (plan / MEMO).read_text()
        assert memo.count(RATIONALE) == 1
        if edit in IN_PLACE:
            assert _without_closed_at(memo) == _without_closed_at(edited)
        else:
            assert edited in memo
    assert not list(plan.rglob("*.prior"))  # nothing is left only in a set-aside copy


def test_untouched_memo_is_the_same_after_closing_again(tmp_path: Path) -> None:
    plan = _make_plan(tmp_path, "operator_verified", breaker=False)
    memos = []
    for _ in range(3):
        _close(plan, "operator_verified")
        memos.append(_without_closed_at((plan / MEMO).read_text()))
    assert memos[0] == memos[1] == memos[2]


def _finish(plan: Path, reason: str, note: str | None) -> str:
    """Finish through the CLI and return the memo."""
    rc, _out, err = f004._run_cli(_argv(plan, reason, note))
    assert rc == 0, err
    _assert_records_agree(plan, reason)
    assert json.loads((plan / SIDE_CAR).read_text()).get("note") == note
    return (plan / MEMO).read_text()


def _finish_on_a_full_disk(
    monkeypatch: pytest.MonkeyPatch, plan: Path, reason: str, note: str | None
) -> None:
    before = f004._rr3_snapshot(plan)
    with monkeypatch.context() as m:
        _fail_writes(m, SIDE_CAR, and_later=True)
        with pytest.raises(OSError, match="injected"):
            f004._run_cli(_argv(plan, reason, note))
    assert f004._rr3_snapshot(plan) == before


@pytest.mark.parametrize("earlier", [EARLIER_NOTE, "operator"])  # the memo has the word anyway
@pytest.mark.parametrize(
    ("reason", "note"),  # operator_verified needs a note
    [*((r, NOTE) for r in FINISHES), ("signed_off_adjacent", None), ("staging_blocked", None)],
)
def test_retry_after_a_full_disk_keeps_the_earlier_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, note: str | None, earlier: str
) -> None:
    """``--note`` is the operator's rationale too, and for two of the reasons
    only the side-car has it. The records follow the new one, and the memo keeps
    the one before it."""
    plan = _make_plan(tmp_path, reason, breaker=False)
    _finish(plan, reason, earlier)
    _finish_on_a_full_disk(monkeypatch, plan, reason, note)

    memos = [_finish(plan, reason, note) for _ in range(2)]

    assert memos[0].count(f"\n\n{earlier}\n") == 1
    assert earlier == "operator" or earlier not in memos[0].partition(HEADING)[0]
    assert _without_closed_at(memos[1]) == _without_closed_at(memos[0])
    assert not list(plan.rglob("*.prior"))  # nothing is left only in a set-aside copy


@pytest.mark.parametrize("heading", ["## Rationale\n", HEADING], ids=["short", "the template's"])
@pytest.mark.parametrize("reason", FINISHES)
def test_note_with_a_rationale_heading_is_kept_word_for_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str, heading: str
) -> None:
    note = f"Checked by hand.\n\n{heading}\nIt is ticket 12.\nclosed_at: noon\n\n{heading}\nDone."
    plan = _make_plan(tmp_path, reason, breaker=False)
    _finish(plan, reason, EARLIER_NOTE)

    longer = f"{note} Looked again."  # starts like the one before it
    for given in (note, note, longer):  # the operator_verified memo has the note at once
        assert (given in _finish(plan, reason, given)) is (reason == "operator_verified")
    (plan / MEMO).write_text((plan / MEMO).read_text() + RATIONALE)
    _finish_on_a_full_disk(monkeypatch, plan, reason, NOTE)
    memo = _finish(plan, reason, NOTE)

    assert f"\n\n{note}\n" in memo and f"\n\n{longer}\n" in memo
    assert RATIONALE in memo and EARLIER_NOTE in memo


@pytest.mark.parametrize("cut", [slice(0, -20), slice(0, 0)], ids=["cut short", "empty"])
def test_side_car_that_cannot_be_parsed_does_not_lose_its_note(tmp_path: Path, cut: slice) -> None:
    """Side-cars used to be written in place."""
    plan = _make_plan(tmp_path, "staging_blocked", breaker=False)
    _finish(plan, "staging_blocked", EARLIER_NOTE)
    torn = (plan / SIDE_CAR).read_text()[cut]
    (plan / SIDE_CAR).write_text(torn)
    assert torn in _finish(plan, "staging_blocked", NOTE)


@pytest.mark.parametrize("again", ["the same reason", "another reason"])
@pytest.mark.parametrize("reason", REASONS)
def test_closing_again_keeps_text_added_to_the_evidence_note(
    tmp_path: Path, reason: str, again: str
) -> None:
    plan = _make_plan(tmp_path, reason)
    assert f004._run_cli(_argv(plan, reason))[0] == 0
    data = json.loads((plan / FEATURES).read_text())
    ref = data["features"][0]["evidence_refs"][0]
    added = " — checked with QA on 12 May (class=mine)"
    ref["note"] += added
    (plan / FEATURES).write_text(json.dumps(data))

    if again == "another reason":
        reason = "operator_verified" if reason != "operator_verified" else "operator_judgment"
    rc, _out, err = f004._run_cli([*_argv(plan, reason), "--allow-missing-breaker"])

    assert rc == 0, err
    ref["note"] = f"operator_resolved close-out (class={reason}){added}"
    assert _feature(plan)["evidence_refs"] == [ref]


def _generated(reason: str) -> str:
    """The evidence note as a close writes it."""
    return f"operator_resolved close-out (class={reason})"


def _write_note(plan: Path, note: str, saved: str = "in place") -> str:
    """The operator writes the evidence note, in an editor that saves in place or in
    one that saves a new file over the old one."""
    data = json.loads((plan / FEATURES).read_text())
    refs = data["features"][0].setdefault("evidence_refs", [])
    if not any(ref["uri"] == MEMO for ref in refs):
        refs.append({"type": "file", "uri": MEMO})
    next(ref for ref in refs if ref["uri"] == MEMO)["note"] = note
    target = plan / (FEATURES if saved == "in place" else "features.json.new")
    target.write_text(json.dumps(data))
    os.replace(target, plan / FEATURES)
    return note


def _edit_class(plan: Path, written: str, added: str = "") -> str:
    """The operator changes the class in the evidence note a close wrote."""
    return _write_note(plan, _generated(written) + added)


@pytest.mark.parametrize(
    ("reason", "edited"),
    [(r, c) for r in REASONS for c in (*CLASSES, f"{r}_QA12", f"QA12_{r}", "QA12") if c != r],
)
def test_closing_again_keeps_a_class_the_operator_wrote(
    tmp_path: Path, reason: str, edited: str
) -> None:
    """Also when a close could have written that class: this one did not."""
    plan = _make_plan(tmp_path, reason)
    assert f004._run_cli(_argv(plan, reason))[0] == 0
    note = _edit_class(plan, edited)

    for _ in range(2):
        rc, _out, err = f004._run_cli([*_argv(plan, reason), "--allow-missing-breaker"])
        assert rc == 0, err
        assert [ref["note"] for ref in _feature(plan)["evidence_refs"]] == [note]


@pytest.mark.parametrize("earlier", CLASSES)
def test_every_generated_class_follows_the_new_reason(tmp_path: Path, earlier: str) -> None:
    plan = _make_plan(tmp_path, "signed_off_adjacent", breaker=False)
    f002._write_patch_completeness_fail(plan)
    new = "operator_judgment" if earlier == "operator_verified" else "operator_verified"
    for reason in (earlier, new, earlier):
        rc, _out, err = f004._run_cli([*_argv(plan, reason), "--allow-missing-breaker"])
        assert rc == 0, err
        _assert_records_agree(plan, reason)


@pytest.mark.parametrize("edited", [None, "unknown"])
@pytest.mark.parametrize("kills", [1, 2])
@pytest.mark.parametrize("killed_after", [MEMO, SIGNOFF, SIDE_CAR])
def test_class_after_a_killed_close_under_another_reason(
    tmp_path: Path, killed_after: str, kills: int, edited: str | None
) -> None:
    """SIGKILL as soon as ``killed_after`` is replaced: the note is still from the
    close before. The same command completes the close, and the class follows it
    unless the operator had changed it."""
    plan = _make_plan(tmp_path, "signed_off_adjacent", breaker=False)
    _close(plan, "signed_off_adjacent")
    note = _edit_class(plan, edited) if edited else None

    def _kill_then_retry(argv: list[str]) -> list[str]:
        for _ in range(kills):
            child = _child(
                _SIGNAL_CHILD, str(int(signal.SIGKILL)), Path(killed_after).name, "after", *argv
            )
            assert child.returncode == -signal.SIGKILL, child.stderr
        rc, _out, err = f004._run_cli(argv)
        assert rc == 0, err
        return [ref["note"] for ref in _feature(plan)["evidence_refs"]]

    notes = _kill_then_retry(_argv(plan, "operator_verified"))
    if note is None:
        _assert_records_agree(plan, "operator_verified")
    else:
        assert notes == [note]

    # Now the operator writes the class of the first close. The copies the
    # killed close left are still there, and must not be taken for its note.
    assert list(plan.glob("audit/.operator-resolution-*.prior"))
    note = _edit_class(plan, "signed_off_adjacent")
    assert f004._run_cli(_argv(plan, "operator_verified"))[0] == 0
    assert [ref["note"] for ref in _feature(plan)["evidence_refs"]] == [note]
    argv = [*_argv(plan, NO_PROGRESS), "--allow-missing-breaker"]
    assert _kill_then_retry(argv) == [note]


@pytest.mark.parametrize(
    "note",
    [
        "operator_resolved close-out (class=signed_off_adjacent, see ticket 12)",
        "By hand; was operator_resolved close-out (class=signed_off_adjacent)",
    ],
)
def test_rewritten_evidence_note_is_kept_as_it_is(tmp_path: Path, note: str) -> None:
    plan = _make_plan(tmp_path, "signed_off_adjacent", breaker=False)
    _close(plan, "signed_off_adjacent")
    data = json.loads((plan / FEATURES).read_text())
    data["features"][0]["evidence_refs"][0]["note"] = note
    (plan / FEATURES).write_text(json.dumps(data))

    _close(plan, "operator_verified")

    assert [ref["note"] for ref in _feature(plan)["evidence_refs"]] == [note]


# ───────────────────────── 8. features.json replaced before the retry ─────────────────────────

REPLACED = ["another feature closed", "saved as a new file"]
SAVED = ["in place", "as a new file"]
CLOSED_AGAIN = list(zip(REASONS, [*REASONS[1:], REASONS[0]], strict=True))


def _two_feature_plan(root: Path, reason: str | None) -> Path:
    """F001 was closed under ``reason``, F002 can be finished; every reason is allowed."""
    plan = f002._make_plan(root, PLAN_ID, ["F001", "F002"])
    for feature_id in ("F001", "F002"):
        f002._write_round(plan, auditor_status="signed_off", feature_id=feature_id)
    f002._write_patch_completeness_fail(plan)
    if reason:
        _again(plan, reason)
        _assert_records_agree(plan, reason)
    return plan


def _again(plan: Path, reason: str) -> list[str]:
    """Close F001; the notes in ``features.json`` afterwards."""
    rc, err = _run_cli([*_argv(plan, reason), "--allow-missing-breaker"])
    assert rc == 0, err
    return [ref["note"] for ref in _feature(plan)["evidence_refs"]]


def _killed(plan: Path, reason: str, record: str, when: str, note: str = NOTE) -> None:
    argv = [*_argv(plan, reason, note), "--allow-missing-breaker"]
    child = _child(_SIGNAL_CHILD, str(int(signal.SIGKILL)), Path(record).name, when, *argv)
    assert child.returncode == -signal.SIGKILL, child.stderr


@pytest.mark.parametrize("replaced", REPLACED)
@pytest.mark.parametrize(
    ("record", "when"),
    [(MEMO, "after"), (SIGNOFF, "after"), (SIDE_CAR, "after"), (FEATURES, "before")],
)
@pytest.mark.parametrize(("first", "second"), CLOSED_AGAIN)
def test_records_agree_when_features_json_was_replaced_before_the_retry(
    tmp_path: Path, first: str, second: str, record: str, when: str, replaced: str
) -> None:
    plan = _two_feature_plan(tmp_path, first)
    _killed(plan, second, record, when)
    _features_replaced(plan, replaced)
    for _ in range(2):
        _again(plan, second)
        _assert_records_agree(plan, second)


@pytest.mark.parametrize("last", REASONS)
@pytest.mark.parametrize("replaced", REPLACED)
@pytest.mark.parametrize("got_to_features", [None, 0, 1])
def test_records_agree_after_several_killed_closes(
    tmp_path: Path, got_to_features: int | None, replaced: str, last: str
) -> None:
    """Each under another reason, and the last one may go back to the first. One of
    them may have replaced ``features.json``: the note is from that one then."""
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    for i, reason in enumerate(("operator_verified", "staging_blocked", NO_PROGRESS)):
        _killed(plan, reason, FEATURES if i == got_to_features else SIDE_CAR, "after")
        _features_replaced(plan, replaced)
    _again(plan, last)
    _assert_records_agree(plan, last)


def test_no_progress_close_completes_after_another_close_cleared_the_breaker(
    tmp_path: Path,
) -> None:
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    assert gate_pause.add_breaker(plan, BREAKER, plan_id=PLAN_ID, reason="synthetic")
    _killed(plan, NO_PROGRESS, SIDE_CAR, "after")
    _features_replaced(plan, "another feature closed")
    before = f004._rr3_snapshot(plan)
    rc, _out, err = f004._run_cli(_argv(plan, NO_PROGRESS))
    assert rc == 3 and "--allow-missing-breaker" in err
    assert f004._rr3_snapshot(plan) == before
    _again(plan, NO_PROGRESS)
    _assert_records_agree(plan, NO_PROGRESS)


@pytest.mark.parametrize("replaced", REPLACED)
def test_records_agree_when_the_rollback_was_killed_too(tmp_path: Path, replaced: str) -> None:
    """Only ``features.json`` was put back: its set-aside copy is gone, and the
    other three records are from the close that failed."""
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    script = _SIGNAL_CHILD.replace(
        "os.rename = rename\n",
        "def failing(src, dst, **kwargs):\n"
        "    if dst == name and src.endswith('.tmp'):\n"
        "        raise OSError('injected')\n"
        "    rename(src, dst, **kwargs)\n"
        "os.rename = failing\n",
    )
    argv = _argv(plan, "operator_verified")
    child = _child(script, str(int(signal.SIGKILL)), FEATURES, "after", *argv)
    assert child.returncode == -signal.SIGKILL, child.stderr
    assert json.loads((plan / SIDE_CAR).read_text())["class"] == "operator_verified"
    _features_replaced(plan, replaced)
    _again(plan, "operator_verified")
    _assert_records_agree(plan, "operator_verified")


@pytest.mark.parametrize("edited", ["unknown", "operator_verified_QA12"])
@pytest.mark.parametrize("replaced", REPLACED)
@pytest.mark.parametrize("edit_first", [True, False])
def test_class_the_operator_wrote_stays_when_features_json_was_replaced(
    tmp_path: Path, edit_first: bool, replaced: str, edited: str
) -> None:
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    if edit_first:
        note = _edit_class(plan, edited)
    _killed(plan, "operator_verified", SIDE_CAR, "after")
    _features_replaced(plan, replaced)
    if not edit_first:
        note = _edit_class(plan, edited)
    for _ in range(2):
        assert _again(plan, "operator_verified") == [note]


@pytest.mark.parametrize("replaced", [None, *REPLACED])
@pytest.mark.parametrize("retry_killed_at", [None, MEMO, SIDE_CAR])
@pytest.mark.parametrize(("first", "second"), [("unknown", "operator_verified"), *CLOSED_AGAIN])
def test_annotated_first_class_stays_after_a_kill_past_features_json(
    tmp_path: Path, first: str, second: str, retry_killed_at: str | None, replaced: str | None
) -> None:
    """SIGKILL as soon as ``features.json`` is replaced: the records agree already, and
    the note is the operator's from here on, whatever the set-aside side-car says."""
    plan = _two_feature_plan(tmp_path, first)
    _killed(plan, second, FEATURES, "after")
    _assert_records_agree(plan, second)
    note = _edit_class(plan, first, " - QA12")
    if replaced:
        _features_replaced(plan, replaced)
    if retry_killed_at:
        _killed(plan, second, retry_killed_at, "after")
    for _ in range(2):
        assert _again(plan, second) == [note]
        _assert_records_agree(plan, second, note)


def test_annotated_first_class_stays_when_the_retry_was_killed_past_features_json(
    tmp_path: Path,
) -> None:
    """The first of the two killed closes did not get to ``features.json``."""
    plan = _two_feature_plan(tmp_path, "unknown")
    _killed(plan, "operator_verified", SIDE_CAR, "after")
    _killed(plan, "operator_verified", FEATURES, "after")
    _assert_records_agree(plan, "operator_verified")
    note = _edit_class(plan, "unknown", " - QA12")
    for _ in range(2):
        assert _again(plan, "operator_verified") == [note]
        _assert_records_agree(plan, "operator_verified", note)


@pytest.mark.parametrize("record", [MEMO, SIGNOFF, SIDE_CAR])
@pytest.mark.parametrize("replaced", [None, *REPLACED])
def test_text_added_after_a_kill_before_features_json_stays_and_the_class_follows(
    tmp_path: Path, replaced: str | None, record: str
) -> None:
    """The operator adds to a note that is still from the close before. (Replaced
    first: an edit in place would change a set-aside hard link as well.)"""
    plan = _two_feature_plan(tmp_path, "unknown")
    _killed(plan, "operator_verified", record, "after")
    if replaced:
        _features_replaced(plan, replaced)
    _edit_class(plan, "unknown", " - QA12")
    for _ in range(2):
        _again(plan, "operator_verified")
        note = "operator_resolved close-out (class=operator_verified) - QA12"
        _assert_records_agree(plan, "operator_verified", note)


@pytest.mark.parametrize("replaced", [None, *REPLACED])
def test_first_class_written_back_after_the_recovery_stays(
    tmp_path: Path, replaced: str | None
) -> None:
    """The copies that the killed close left are still there. They are from before
    the note that the retry wrote."""
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    _killed(plan, "operator_verified", SIDE_CAR, "after")
    _again(plan, "operator_verified")
    assert list(plan.glob("audit/.operator-resolution-*.prior"))
    note = _edit_class(plan, "signed_off_adjacent")
    if replaced:
        _features_replaced(plan, replaced)
    assert _again(plan, "operator_verified") == [note]
    _killed(plan, NO_PROGRESS, SIDE_CAR, "after")
    assert _again(plan, NO_PROGRESS) == [note]


@pytest.mark.parametrize("how", ["write fails", "killed"])
def test_first_class_written_back_after_a_failed_clear_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The close got as far as ``features.json``, so the note was its own."""
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    assert gate_pause.add_breaker(plan, BREAKER, plan_id=PLAN_ID, reason="synthetic")
    if how == "killed":
        _killed(plan, "operator_verified", GATE, "before")
    else:
        with monkeypatch.context() as m:
            _fail_writes(m, GATE, and_later=False)
            with pytest.raises(OSError, match="injected"):
                _close(plan, "operator_verified")
    assert BREAKER in gate_pause.active_breakers(plan)
    note = _edit_class(plan, "signed_off_adjacent")
    assert _again(plan, "operator_verified") == [note]
    assert gate_pause.active_breakers(plan) == []


@pytest.mark.parametrize("replaced", [None, *REPLACED])
@pytest.mark.parametrize("saved", SAVED)
@pytest.mark.parametrize(("first", "second"), [("unknown", "operator_verified"), CLOSED_AGAIN[2]])
def test_class_written_back_under_text_added_before_the_killed_close_stays(
    tmp_path: Path, first: str, second: str, saved: str, replaced: str | None
) -> None:
    """The text was there already, so once the class is written back the note reads
    exactly as before the close, although that close did replace it."""
    plan = _two_feature_plan(tmp_path, first)
    before = _write_note(plan, f"{_generated(first)} - QA12", saved)
    _killed(plan, second, FEATURES, "after")
    _assert_records_agree(plan, second, f"{_generated(second)} - QA12")
    _write_note(plan, before, saved)
    if replaced:
        _features_replaced(plan, replaced)
    for _ in range(2):
        assert _again(plan, second) == [before]
        _assert_records_agree(plan, second, before)


@pytest.mark.parametrize("replaced", [None, *REPLACED])
@pytest.mark.parametrize("saved", SAVED)
@pytest.mark.parametrize("earlier", ["", " - QA12"])
@pytest.mark.parametrize(("first", "second"), [("unknown", "operator_verified"), CLOSED_AGAIN[2]])
def test_text_added_after_a_kill_just_before_features_json_does_not_hold_the_class_back(
    tmp_path: Path, first: str, second: str, earlier: str, saved: str, replaced: str | None
) -> None:
    """The note is still from the close before, whatever was added to it since."""
    plan = _two_feature_plan(tmp_path, first)
    _write_note(plan, f"{_generated(first)}{earlier}")
    _killed(plan, second, FEATURES, "before")
    _write_note(plan, f"{_generated(first)}{earlier} - QA13", saved)
    if replaced:
        _features_replaced(plan, replaced)
    for _ in range(2):
        _again(plan, second)
        _assert_records_agree(plan, second, f"{_generated(second)}{earlier} - QA13")


@pytest.mark.parametrize("replaced", [None, *REPLACED])
@pytest.mark.parametrize("saved", SAVED)
@pytest.mark.parametrize("own", ["Checked by hand.", _generated("unknown"), _generated("mine")])
def test_own_note_written_after_a_kill_just_before_features_json_stays(
    tmp_path: Path, own: str, saved: str, replaced: str | None
) -> None:
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    _killed(plan, "operator_verified", FEATURES, "before")
    _write_note(plan, own, saved)
    if replaced:
        _features_replaced(plan, replaced)
    for reason in ("operator_verified", "operator_verified", "staging_blocked"):
        assert _again(plan, reason) == [own]
        _assert_records_agree(plan, reason, own)


def test_file_is_replaced_for_a_new_decision_and_not_for_a_refresh(tmp_path: Path) -> None:
    """That rename publishes the decision, also when the operator's own note leaves
    nothing to change in the file."""
    plan = _two_feature_plan(tmp_path, "signed_off_adjacent")
    _write_note(plan, "Checked by hand.")

    def _file() -> tuple[int, bytes]:
        return (plan / FEATURES).stat().st_ino, (plan / FEATURES).read_bytes()

    before = _file()
    _again(plan, "signed_off_adjacent")
    assert _file() == before
    _again(plan, "operator_verified")
    after = _file()
    assert after[0] != before[0] and after[1] == before[1]
    _killed(plan, "operator_verified", SIDE_CAR, "after")  # a refresh, but unfinished
    _again(plan, "operator_verified")
    assert _file()[0] != after[0] and _file()[1] == before[1]


# ───────────────────────── 9. stopped at every step ─────────────────────────
#
# What must be in the note afterwards follows from whether the close did rename its
# replacement over features.json. The process that was stopped reports that itself;
# nothing here reads the hidden files that the recovery goes by.

_STOP_SERVER = """
import json, os, signal, sys
from dontpanic_orchestrate import cli
real = {name: getattr(os, name) for name in ("open", "fchmod", "link", "rename", "unlink", "mkdir")}

def close(argv, stop, fail, events):
    changes = 0
    def after_change(name, args):
        nonlocal changes
        changes += 1
        ours = name == "rename" and args[1] == "features.json"
        if ours:  # "+": replaced by the close, "-": put back
            os.write(events, b"+" if args[0].endswith(".tmp") else b"-")
        if changes == stop:
            os.kill(os.getpid(), signal.SIGKILL)
        if ours and fail == "after" and args[0].endswith(".tmp"):
            raise KeyboardInterrupt
    def wrap(name):
        def call(*args, **kwargs):
            if name == "open" and not args[1] & os.O_CREAT:
                return real[name](*args, **kwargs)
            if fail == "before" and name == "rename" and args[1] == "features.json":
                if args[0].endswith(".tmp"):
                    raise OSError("injected")
            result = real[name](*args, **kwargs)
            after_change(name, args)
            return result
        return call
    for name in real:
        setattr(os, name, wrap(name))
    cli.main(argv)

for line in sys.stdin:
    argv, stop, fail = json.loads(line)
    read, write = os.pipe()
    pid = os.fork()
    if not pid:
        os.close(read)
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        os.dup2(1, 2)
        try:
            if stop == 0:
                os.kill(os.getpid(), signal.SIGKILL)
            close(argv, stop, fail, write)
        finally:
            os._exit(0)
    os.close(write)
    with os.fdopen(read, "rb") as pipe:
        events = pipe.read()
    killed = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    print(json.dumps([killed, events.endswith(b"+")]), flush=True)
"""

Stop = Callable[..., tuple[bool, bool]]


@pytest.fixture(scope="module")
def stop_close() -> Iterator[Stop]:
    """Close F001 in a process that is killed right after its n-th change to the file
    system (0: before the first). Returns whether it got that far, and whether
    ``features.json`` is the one it wrote. ``fail``: its rename over ``features.json``
    fails, or is followed by a Ctrl-C, so that the kill hits the rollback."""
    env = {**os.environ, "PYTHONPATH": str(HERE.parents[2]), "PYTHONDONTWRITEBYTECODE": "1"}
    argv = [sys.executable, "-c", _STOP_SERVER]
    with subprocess.Popen(
        argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as server:
        assert server.stdin and server.stdout

        def _stop(plan: Path, reason: str, n: int, fail: str | None = None) -> tuple[bool, bool]:
            close = [*_argv(plan, reason), "--allow-missing-breaker"]
            server.stdin.write(json.dumps([close, n, fail]) + "\n")
            server.stdin.flush()
            killed, published = json.loads(server.stdout.readline())
            return killed, published

        yield _stop
        server.stdin.close()


def _stopped_everywhere(
    stop_close: Stop, plan: Path, reason: str, fail: str | None = None
) -> Iterator[tuple[int, Path, bool]]:
    """``(n, copy of the plan, published)`` for a close killed after each change. The
    last one is the close that ran to its end."""
    for n in itertools.count():
        with tempfile.TemporaryDirectory(dir=plan.parent) as scratch:
            copy = _copy_plan(plan, Path(scratch) / plan.name)
            killed, published = stop_close(copy, reason, n, fail)
            _assert_no_torn_record_and_no_pass_without_evidence(copy)
            yield n, copy, published
        if not killed:
            return


def _copy_plan(plan: Path, copy: Path) -> Path:
    """Two names of one file are two names of one file in the copy, too."""
    copied: dict[int, str] = {}

    def _copy(src: str, dst: str) -> None:
        inode = os.stat(src).st_ino
        if inode in copied:
            os.link(copied[inode], dst)
        else:
            copied[inode] = dst
            shutil.copy2(src, dst)

    return Path(shutil.copytree(plan, copy, copy_function=_copy))


def _assert_no_torn_record_and_no_pass_without_evidence(plan: Path) -> None:
    for rel in (SIGNOFF, SIDE_CAR, FEATURES, GATE):
        if (plan / rel).exists():
            assert isinstance(json.loads((plan / rel).read_text()), dict)
    if _feature(plan)["passes"]:
        assert all((plan / rel).exists() for rel in (MEMO, SIGNOFF, SIDE_CAR))


def _note(plan: Path) -> str | None:
    refs = _feature(plan).get("evidence_refs") or []
    return next((ref["note"] for ref in refs if ref["uri"] == MEMO), None)


def _expected(note: str | None, decided: str | None, reason: str) -> str:
    """The note after a close under ``reason``, when ``decided`` is the class last
    published to ``features.json``."""
    if note is None:
        return _generated(reason)
    if decided and note.startswith(_generated(decided)):
        return _generated(reason) + note.removeprefix(_generated(decided))
    return note


EDITS: dict[str, Callable[[str | None, str | None, str], str | None]] = {
    "no edit": lambda note, _first, _second: note,
    "text added": lambda note, _first, _second: note and f"{note} - QA12",
    "first class": lambda _note, first, _second: _generated(first or "unknown") + " - QA12",
    "second class": lambda _note, _first, second: _generated(second) + " - QA12",
}


def _edit_and_replace(plan: Path, n: int, note: str | None) -> None:
    """The operator saves ``note``, and changes another part of the file; ``n`` varies
    how. F002 may be closed as well."""
    if note is not None:
        _write_note(plan, note, SAVED[n % 2])
    data = json.loads((plan / FEATURES).read_text())
    data["features"][1]["description"] = f"rewritten by the operator after stop {n}"
    (plan / "features.json.new").write_text(json.dumps(data))
    os.replace(plan / "features.json.new", plan / FEATURES)
    if n % 3 == 0:
        _features_replaced(plan, REPLACED[0])


def _assert_retries_end_with(
    plan: Path, reason: str, note: str | None, decided: str | None
) -> None:
    rest = json.loads((plan / FEATURES).read_text())["features"][1:]
    wanted = _expected(note, decided, reason)
    for _ in range(2):
        _again(plan, reason)
        _assert_records_agree(plan, reason, wanted)
        assert json.loads((plan / FEATURES).read_text())["features"][1:] == rest


@pytest.mark.parametrize("edit", EDITS)
@pytest.mark.parametrize(
    ("first", "second", "retry"),
    [
        ("unknown", "operator_verified", "operator_verified"),
        ("signed_off_adjacent", NO_PROGRESS, "staging_blocked"),
        (None, "operator_verified", "staging_blocked"),
    ],
)
def test_kill_at_every_step_then_edit_then_retry(
    tmp_path: Path, stop_close: Stop, first: str | None, second: str, retry: str, edit: str
) -> None:
    plan = _two_feature_plan(tmp_path, first)
    seen = []
    for n, copy, published in _stopped_everywhere(stop_close, plan, second):
        decided = second if published else first
        note = EDITS[edit](_note(copy), first, second)
        _edit_and_replace(copy, n, note)
        _assert_retries_end_with(copy, retry, note, decided)
        seen.append(published)
    assert len(seen) > 12 and seen == sorted(seen) and {*seen} == {False, True}


@pytest.mark.parametrize(
    ("before_publication", "first", "edit"),
    [
        (3, "unknown", "first class"),
        (1, "unknown", "text added"),
        (0, "unknown", "first class"),
        (1, None, "second class"),
        (0, None, "text added"),
    ],
)
def test_kill_the_retry_at_every_step_too(
    tmp_path: Path, stop_close: Stop, before_publication: int, first: str | None, edit: str
) -> None:
    """Three closes, each under another reason: the first is killed three changes or
    one change before it replaces ``features.json``, or right after that."""
    plan = _two_feature_plan(tmp_path, first)
    steps = _stopped_everywhere(stop_close, plan, "operator_verified")
    n = [published for _n, _copy, published in steps].index(True) - before_publication
    killed, published = stop_close(plan, "operator_verified", n)
    assert killed and published is (before_publication == 0)
    decided = "operator_verified" if published else first
    note = EDITS[edit](_note(plan), first, "operator_verified")
    _edit_and_replace(plan, n, note)
    followed = _expected(note, decided, "staging_blocked")
    for n, copy, published in _stopped_everywhere(stop_close, plan, "staging_blocked"):
        now = followed if published else note
        assert _note(copy) == now
        if n % 2:
            now = _generated("staging_blocked") + " - QA13"
        _edit_and_replace(copy, n, now)
        _assert_retries_end_with(
            copy, NO_PROGRESS, now, "staging_blocked" if published else decided
        )


@pytest.mark.parametrize(
    ("first", "unfinished", "fail"),
    [
        ("unknown", False, "after"),
        ("unknown", True, "before"),
        ("unknown", True, "after"),
        (None, False, "before"),
        (None, True, "after"),
    ],
)
def test_kill_the_rollback_at_every_step(
    tmp_path: Path, stop_close: Stop, first: str | None, unfinished: bool, fail: str
) -> None:
    """The rename over ``features.json`` fails, or a Ctrl-C comes right after it. The
    rollback ends with every file as it was, those of an unfinished close included."""
    plan = _two_feature_plan(tmp_path, first)
    (plan / "evidence").mkdir(exist_ok=True)
    if unfinished:
        _killed(plan, NO_PROGRESS, FEATURES, "before")
    before, before_note = f004._rr3_snapshot(plan), _note(plan)
    published = None
    for n, copy, published in _stopped_everywhere(stop_close, plan, "operator_verified", fail):
        last = f004._rr3_snapshot(copy)
        note = _expected(before_note, first, "operator_verified") if published else before_note
        assert _note(copy) == note
        now = EDITS["text added" if first else "second class"](note, first, "operator_verified")
        _edit_and_replace(copy, n, now)
        _assert_retries_end_with(
            copy, "staging_blocked", now, "operator_verified" if published else first
        )
    assert published is False and last == before


def _rolled_back(
    monkeypatch: pytest.MonkeyPatch, plan: Path, stop: str, broken: Callable[[int, str], bool]
) -> list[str]:
    """Finish F001 under ``operator_verified``, but ``features.json`` cannot be
    replaced (``"disk full"``) or a Ctrl-C comes right after that. In the rollback
    every rename and unlink for which ``broken`` is true, given its number and the
    name it changes, fails. Returns those names."""
    real, names, rolling_back = {n: getattr(os, n) for n in ("rename", "unlink")}, [], False

    def _wrapped(call: str) -> Callable[..., None]:
        def _call(path: str, *args: Any, **kwargs: Any) -> None:
            nonlocal rolling_back
            name = args[0] if call == "rename" else path
            if rolling_back:
                names.append(name)
                if broken(len(names), name):
                    raise OSError(errno.EIO, "Input/output error (injected)")
            rolling_back = rolling_back or name == FEATURES
            if name == FEATURES and path.endswith(".tmp") and stop == "disk full":
                raise OSError(errno.ENOSPC, "No space left on device (injected)")
            real[call](path, *args, **kwargs)
            if name == FEATURES and path.endswith(".tmp"):
                raise KeyboardInterrupt

        return _call

    with monkeypatch.context() as m:
        for call in real:
            m.setattr(os, call, _wrapped(call))
        with pytest.raises(OSError if stop == "disk full" else KeyboardInterrupt) as error:
            f004._run_cli(_argv(plan, "operator_verified"))
        if stop == "disk full":
            assert isinstance(error.value, OSError) and error.value.errno == errno.ENOSPC
    return names


def _missing_notes(plan: Path, *notes: str) -> list[str]:
    memo = (plan / MEMO).read_text() if (plan / MEMO).exists() else ""
    side = json.loads((plan / SIDE_CAR).read_text()) if (plan / SIDE_CAR).exists() else {}
    return [note for note in notes if note not in memo and note != side.get("note")]


def _assert_retries_need_no_copy_for(plan: Path, *notes: str) -> None:
    """The same command twice, and once more when every hidden file is gone."""
    # Run through cleanup even if an earlier step already lost the rationale.
    missing = {}
    for attempt in (1, 2, 3):
        if attempt == 3:
            for hidden in [*plan.rglob(".*.prior"), *plan.rglob(".*.tmp")]:
                hidden.unlink()
            missing["after cleanup"] = _missing_notes(plan, *notes)
        _again(plan, "operator_verified")
        _assert_records_agree(plan, "operator_verified")
        missing[f"retry {attempt}"] = _missing_notes(plan, *notes)
    assert not any(missing.values()), missing


@pytest.mark.parametrize("replaced", [None, *REPLACED])
@pytest.mark.parametrize("stop", ["disk full", "Ctrl-C"])
@pytest.mark.parametrize("first", ["signed_off_adjacent", "staging_blocked"])
@pytest.mark.parametrize("restore", ["EIO", "success"])
def test_rationale_stays_when_the_side_car_cannot_be_put_back(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
    stop: str,
    replaced: str | None,
    restore: str,
) -> None:
    """Only the side-car starts with the note. If it cannot be restored, the
    new memo must carry the note through both retries and cleanup."""
    plan = _two_feature_plan(tmp_path, None)
    assert EARLIER_NOTE not in _finish(plan, first, EARLIER_NOTE)
    before = _bytes(plan)

    side_car = Path(SIDE_CAR).name
    calls = _rolled_back(
        monkeypatch, plan, stop, lambda _n, name: restore == "EIO" and name == side_car
    )
    assert side_car in calls

    after = _bytes(plan)
    if restore == "success":
        assert after == before
    else:
        assert json.loads((plan / SIDE_CAR).read_text())["class"] == "operator_verified"
        assert after[SIGNOFF] == before[SIGNOFF] and after[FEATURES] == before[FEATURES]
    if replaced:
        _features_replaced(plan, replaced)
    _assert_retries_need_no_copy_for(plan, EARLIER_NOTE)
    if restore == "EIO":
        assert EARLIER_NOTE.encode() in (after[MEMO] or b"")


@pytest.mark.parametrize("stop", ["disk full", "Ctrl-C"])
def test_memo_goes_back_when_the_side_car_that_stays_replaced_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """The first close: there was no ``--note`` to keep the new memo for."""
    plan = _two_feature_plan(tmp_path, None)
    (plan / "evidence").mkdir()
    (plan / MEMO).write_text(f"---\nfeature_id: F001\n---\n\n{RATIONALE}")
    before = _bytes(plan)

    side_car = Path(SIDE_CAR).name
    assert side_car in _rolled_back(monkeypatch, plan, stop, lambda _n, name: name == side_car)

    after = _bytes(plan)
    assert [rel for rel in RECORDS if after[rel] != before[rel]] == [SIDE_CAR]
    _assert_retries_need_no_copy_for(plan, RATIONALE)


@pytest.mark.parametrize("stop", ["disk full", "Ctrl-C"])
@pytest.mark.parametrize("unfinished", [False, True])
@pytest.mark.parametrize("first", ["signed_off_adjacent", None])
def test_no_rationale_is_lost_when_any_step_of_the_rollback_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: str | None,
    unfinished: bool,
    stop: str,
) -> None:
    """Each step in turn, also when an unfinished close with a ``--note`` of its own
    was there before."""
    plan = _two_feature_plan(tmp_path, None)
    (plan / "evidence").mkdir(exist_ok=True)
    notes = []
    if first:
        _finish(plan, first, EARLIER_NOTE)
        notes.append(EARLIER_NOTE)
    if unfinished:
        notes.append("not finished, ticket 13")
        _killed(plan, "staging_blocked", FEATURES, "before", notes[-1])
    before = _bytes(plan)
    for n in itertools.count(1):
        with tempfile.TemporaryDirectory(dir=tmp_path) as scratch:
            copy = _copy_plan(plan, Path(scratch) / plan.name)
            names = _rolled_back(monkeypatch, copy, stop, lambda k, _name, n=n: k == n)
            _assert_no_torn_record_and_no_pass_without_evidence(copy)
            assert not _missing_notes(copy, *notes)
            if len(names) < n:  # nothing failed
                assert _bytes(copy) == before
                break
            _assert_retries_need_no_copy_for(copy, *notes)
    assert n > 6


@pytest.mark.parametrize("record", [MEMO, SIGNOFF, SIDE_CAR, FEATURES])
@pytest.mark.parametrize("first", ["signed_off_adjacent", None])
def test_full_disk_during_the_retry_leaves_every_file_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str | None, record: str
) -> None:
    """Also what the killed close left, so the next retry finds the same."""
    plan = _two_feature_plan(tmp_path, first)
    _killed(plan, "staging_blocked", FEATURES, "before")
    before = f004._rr3_snapshot(plan)
    with monkeypatch.context() as m:
        _fail_writes(m, record, and_later=True)
        with pytest.raises(OSError, match="injected"):
            _close(plan, "operator_verified")
    assert f004._rr3_snapshot(plan) == before
    _again(plan, "operator_verified")
    _assert_records_agree(plan, "operator_verified")


@pytest.mark.parametrize("unfinished", [False, True])
@pytest.mark.parametrize("first", ["signed_off_adjacent", None])
def test_ctrl_c_right_after_a_copy_is_made_leaves_every_file_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: str | None, unfinished: bool
) -> None:
    """No copy stays either, except those of an unfinished close from before."""
    plan = _two_feature_plan(tmp_path, first)
    (plan / "evidence").mkdir(exist_ok=True)
    if unfinished:
        _killed(plan, "staging_blocked", FEATURES, "before")
    before = f004._rr3_snapshot(plan)
    real, copies_left = os.link, 0

    def _link(*args: Any, **kwargs: Any) -> None:
        nonlocal copies_left
        real(*args, **kwargs)
        copies_left -= 1
        if not copies_left:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "link", _link)
    for n in itertools.count(1):
        copies_left = n
        try:
            _close(plan, "operator_verified")
        except KeyboardInterrupt:
            assert f004._rr3_snapshot(plan) == before
        else:
            break
    assert n > 2
    _assert_records_agree(plan, "operator_verified")


def _notes(plan: Path) -> dict[str, str]:
    features = json.loads((plan / FEATURES).read_text())["features"]
    return {f["id"]: ref["note"] for f in features for ref in f.get("evidence_refs") or []}


@pytest.mark.parametrize("retried", [("F001", "F002"), ("F002", "F001")], ids="-".join)
@pytest.mark.parametrize("when", [*itertools.product(["before", "after"], repeat=2)], ids="-".join)
@pytest.mark.parametrize("closed", [True, False])
def test_unfinished_closes_of_two_features_do_not_mix(
    tmp_path: Path, closed: bool, when: tuple[str, str], retried: tuple[str, str]
) -> None:
    """Both were killed, right before or right after they replaced the one
    ``features.json``, and the operator added to both notes."""
    plan = _two_feature_plan(tmp_path, "unknown" if closed else None)
    decided = {"F001": "unknown", "F002": "signed_off_adjacent"} if closed else {}
    reasons = {"F001": "operator_verified", "F002": "staging_blocked"}

    def _argv_of(feature_id: str, reason: str) -> list[str]:
        argv = [*_argv(plan, reason), "--allow-missing-breaker"]
        argv[argv.index("F001")] = feature_id
        return argv

    if closed:
        assert _run_cli(_argv_of("F002", decided["F002"])) == (0, "")
    for (feature_id, reason), killed in zip(reasons.items(), when, strict=True):
        argv = [str(int(signal.SIGKILL)), FEATURES, killed, *_argv_of(feature_id, reason)]
        child = _child(_SIGNAL_CHILD, *argv)
        assert child.returncode == -signal.SIGKILL, child.stderr
        if killed == "after":
            decided[feature_id] = reason
    data = json.loads((plan / FEATURES).read_text())
    for feature in data["features"]:
        for ref in feature.get("evidence_refs") or []:
            ref["note"] += " - QA12"
    (plan / FEATURES).write_text(json.dumps(data))

    for feature_id in retried * 2:
        wanted, reason = _notes(plan), reasons[feature_id]
        wanted[feature_id] = _expected(wanted.get(feature_id), decided.get(feature_id), reason)
        rc, err = _run_cli(_argv_of(feature_id, reason))
        assert rc == 0, err
        assert _notes(plan) == wanted
        side_car = plan / SIDE_CAR.replace("F001", feature_id)
        assert json.loads(side_car.read_text())["class"] == reason
        decided[feature_id] = reason


@pytest.mark.parametrize("when", ["before", "after"])
def test_copies_a_killed_close_left_can_be_deleted_once_the_next_one_is_done(
    tmp_path: Path, when: str
) -> None:
    """Any of them, for example only those next to ``features.json``."""
    plan = _two_feature_plan(tmp_path, "unknown")
    _killed(plan, "operator_verified", FEATURES, when)
    _again(plan, "operator_verified")
    for left in plan.glob(".features.json.*"):
        left.unlink()
    _again(plan, "staging_blocked")
    _assert_records_agree(plan, "staging_blocked")


@pytest.mark.parametrize("unfinished", [False, True])
def test_cleanup_that_fails_does_not_make_a_finished_close_unfinished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unfinished: bool
) -> None:
    """The set-aside side-car cannot be removed or renamed. So the ``features.json``
    that goes with it stays too, and the next close takes the note for its own."""
    plan = _two_feature_plan(tmp_path, "unknown")
    if unfinished:
        _killed(plan, "staging_blocked", SIDE_CAR, "after")
    kept = set(plan.glob(".features.json.*.prior"))
    real = {name: getattr(os, name) for name in ("rename", "unlink")}

    def _stuck(name: str) -> Callable[..., None]:
        def _call(path: Any, *args: Any, **kwargs: Any) -> None:
            if str(path).startswith(".operator-resolution-") and _feature_is("operator_verified"):
                raise OSError(errno.EIO, "Input/output error (injected)")
            real[name](path, *args, **kwargs)

        return _call

    def _feature_is(reason: str) -> bool:
        return _note(plan) == _generated(reason)

    with monkeypatch.context() as m:
        for name in real:
            m.setattr(os, name, _stuck(name))
        _again(plan, "operator_verified")
    _assert_records_agree(plan, "operator_verified")
    assert len({*plan.glob(".features.json.*.prior")} - kept) == 1
    note = _edit_class(plan, "unknown", " - QA12")
    for _ in range(2):
        assert _again(plan, "operator_verified") == [note]


# ───────────────────────── 10. clearing the breaker approves nothing else ─────────────────────────


@pytest.mark.parametrize(
    "cleared",
    [
        {"pre_merge": False},
        {"pre_merge": False, "pre_impl": True},
        {"pre_impl": False, "pre_merge": True},
        {"pre_merge": False, BREAKER: True},
        {},
    ],
    ids=json.dumps,
)
@pytest.mark.parametrize("reason", REASONS)
def test_clearing_the_breaker_approves_no_other_gate(
    tmp_path: Path, reason: str, cleared: dict[str, bool]
) -> None:
    """``cleared_gates`` in the legacy form ``{gate: cleared or not}``."""
    plan = _make_plan(tmp_path, reason)
    state = {**json.loads((plan / GATE).read_text()), "cleared_gates": cleared}
    state |= {"paused_at": "2026-12-30T00:00:00Z", "pause_gates": [BREAKER, "pre_merge"]}
    (plan / GATE).write_text(json.dumps(state))

    def _approved() -> dict[str, bool]:
        stages = gate_pause.LIFECYCLE_STAGES
        return {s: gate_pause.is_stage_completed(plan, s, feature_id="F002") for s in stages}

    before = _approved()
    assert before == {s: cleared.get(s, False) for s in before}

    assert f004._run_cli(_argv(plan, reason))[0] == 0

    after = json.loads((plan / GATE).read_text())
    assert after["cleared_gates"] == {g: v for g, v in cleared.items() if g != BREAKER}
    assert _approved() == before
    assert ("paused_at" in after) is not cleared.get("pre_merge", False)
    _assert_records_agree(plan, reason)


@pytest.mark.parametrize("pending", gate_pause.LIFECYCLE_STAGES)
@pytest.mark.parametrize("reason", REASONS)
def test_clearing_the_breaker_does_not_make_a_staged_gate_state_legacy(
    tmp_path: Path, reason: str, pending: str
) -> None:
    """The plan-wide ``pre_merge`` approves no feature in the staged schema. Here
    only ``pending_stage`` shows that schema, and clearing the breaker drops it."""
    plan = _make_plan(tmp_path, reason)
    state = json.loads((plan / GATE).read_text())
    state |= {"cleared_gates": ["pre_merge"], "pending_stage": pending, "pause_gates": [BREAKER]}
    (plan / GATE).write_text(json.dumps(state))
    assert not gate_pause.is_stage_completed(plan, "pre_merge", feature_id="F002")

    assert f004._run_cli(_argv(plan, reason))[0] == 0

    assert "pending_stage" not in json.loads((plan / GATE).read_text())
    assert not gate_pause.is_stage_completed(plan, "pre_merge", feature_id="F002")
    _assert_records_agree(plan, reason)

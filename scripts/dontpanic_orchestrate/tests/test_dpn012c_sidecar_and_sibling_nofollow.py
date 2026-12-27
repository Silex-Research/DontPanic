"""DPN-012c (#107) — the last two link-following paths left after DPN-012b.

1. ``run_close_out`` / ``run_operator_finish`` wrote the operator-resolution
   side-car with a plain ``write_text``, so a link at the file, or an
   ``audit/`` swapped to a link after the signoff was committed, redirected the
   write outside the plan. It is now refused (:class:`closeout.CloseoutError`,
   CLI exit 3) with the signoff and memo rolled back.
2. The finalizer checked a sibling plan dir with ``is_symlink()`` and then
   reopened it by path, so a sibling swapped to a link in between was read
   outside the plans root. Siblings are now opened no-follow relative to one
   plans-root fd, and everything is read through that fd. A signoff ``audits``
   entry that would leave the sibling (absolute, ``..``, through a link)
   disqualifies it.
3. The shared evidence read leaked its fd when the file was a directory.

Run: PYTHONPATH=scripts pytest \\
  scripts/dontpanic_orchestrate/tests/test_dpn012c_sidecar_and_sibling_nofollow.py
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve()
sys.path.insert(0, str(HERE.parents[2]))

from dontpanic_orchestrate import (  # noqa: E402
    closeout,
    gate_pause,
    signed_off_finalizer,
    signoff_writer,
)
from dontpanic_orchestrate.tests import test_dp003_signoff_integrity as dp3  # noqa: E402
from dontpanic_orchestrate.tests import test_v3_f004_close_operator_resolved as f004  # noqa: E402

repo = dp3.repo

# ───────────────────────── 1. operator-resolution side-car ─────────────────────────

PLAN_ID = "2026-05-11-912-infra-dpn012c-sidecar"
CLOSE_PATHS = ["run_close_out", "run_operator_finish"]


@pytest.fixture
def plan_dir(tmp_path: Path) -> Path:
    """A plan either close path accepts: audited F001, active no_progress breaker."""
    plan = f004._make_plan(tmp_path, PLAN_ID)
    f004._seed_no_progress_state(plan, PLAN_ID)
    return plan


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    d = tmp_path / "dpn012c-outside"
    d.mkdir()
    return d


def _close(close_path: str, plan_dir: Path) -> closeout.CloseoutResult:
    common: dict[str, Any] = {
        "plan_dir": plan_dir,
        "plan_id": PLAN_ID,
        "feature_id": "F001",
        "tier": "trivial",
        "agents_in_panel": ["claude", "codex"],
    }
    if close_path == "run_close_out":
        return closeout.run_close_out(reason_class="spec_ambiguity", **common)
    return closeout.run_operator_finish(
        terminal_class="operator_verified", note="verified by hand", **common
    )


def _link_sidecar_file(plan_dir: Path, outside: Path) -> Path:
    target = outside / "resolution-target.json"
    target.write_bytes(b'{"outside": "original"}\n')
    link = closeout.operator_resolution_path(plan_dir, PLAN_ID, "F001")
    os.symlink(target, link)
    return link


def _assert_memo_and_flip_rolled_back(plan_dir: Path, features_before: bytes) -> None:
    assert not (plan_dir / closeout.closeout_memo_relpath("F001")).exists()
    assert (plan_dir / "features.json").read_bytes() == features_before


@pytest.mark.parametrize("close_path", CLOSE_PATHS)
def test_linked_sidecar_file_refused_and_rolled_back(
    plan_dir: Path, outside: Path, close_path: str
) -> None:
    link = _link_sidecar_file(plan_dir, outside)
    outside_before = f004._rr3_snapshot(outside)
    features_before = (plan_dir / "features.json").read_bytes()

    with pytest.raises(closeout.CloseoutError, match="symlink"):
        _close(close_path, plan_dir)

    assert f004._rr3_snapshot(outside) == outside_before
    assert link.is_symlink()
    assert not signoff_writer.signoff_path(plan_dir, PLAN_ID).exists()
    _assert_memo_and_flip_rolled_back(plan_dir, features_before)
    assert "breaker:no_progress" in gate_pause.active_breakers(plan_dir)


@pytest.mark.parametrize("close_path", CLOSE_PATHS)
def test_audit_dir_linked_before_sidecar_write_refused_and_rolled_back(
    plan_dir: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, close_path: str
) -> None:
    """``audit/`` becomes a link right after the signoff is committed (a link
    there from the start is already refused by the signoff write). The outside
    dir holds a same-named signoff, which the rollback must not delete."""
    real_audit = plan_dir / "audit"
    (outside / "audit").mkdir()
    signoff_writer.signoff_path(outside, PLAN_ID).write_bytes(b'{"outside": "original"}\n')
    outside_before = f004._rr3_snapshot(outside)
    features_before = (plan_dir / "features.json").read_bytes()
    commit = closeout._commit_plan_signoff

    def _commit_then_swap(*args: Any, **kwargs: Any) -> None:
        commit(*args, **kwargs)
        os.rename(real_audit, plan_dir / "audit-moved")
        os.symlink(outside / "audit", real_audit)

    monkeypatch.setattr(closeout, "_commit_plan_signoff", _commit_then_swap)

    with pytest.raises(closeout.CloseoutError, match="symlink"):
        _close(close_path, plan_dir)

    assert real_audit.is_symlink()
    assert f004._rr3_snapshot(outside) == outside_before
    _assert_memo_and_flip_rolled_back(plan_dir, features_before)


@pytest.mark.parametrize("reason", ["spec_ambiguity", "operator_verified"])
def test_cli_close_reports_linked_sidecar_as_refused(
    plan_dir: Path, outside: Path, reason: str
) -> None:
    _link_sidecar_file(plan_dir, outside)
    outside_before = f004._rr3_snapshot(outside)

    rc, _out, err = f004._run_cli(
        ["close", "--operator-resolved", str(plan_dir), "F001", "--reason", reason, "--note", "ok"]
    )

    assert rc == 3, err
    assert err.startswith("[close] REFUSED: ") and "symlink" in err
    assert f004._rr3_snapshot(outside) == outside_before


@pytest.mark.parametrize("close_path", CLOSE_PATHS)
def test_other_sidecar_write_error_still_rolls_back_and_propagates(
    plan_dir: Path, close_path: str
) -> None:
    """Control: an ordinary ``OSError`` keeps its type and the same rollback."""
    closeout.operator_resolution_path(plan_dir, PLAN_ID, "F001").mkdir()
    features_before = (plan_dir / "features.json").read_bytes()

    with pytest.raises(IsADirectoryError):
        _close(close_path, plan_dir)

    assert not signoff_writer.signoff_path(plan_dir, PLAN_ID).exists()
    _assert_memo_and_flip_rolled_back(plan_dir, features_before)


# ───────────────────────── 2. sibling plan dirs ─────────────────────────


def test_sibling_swapped_to_link_after_enumeration_refused(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only satisfied successor is replaced by a link to an outside copy
    after the plans root was listed and before the sibling is opened."""
    succ = dp3._successor(repo, "satisfied")
    child = dp3._superseded_child_with_signoff(repo)
    outside = repo.parent / "dpn012c-outside"

    def _list_then_swap(entries: Any) -> list[Any]:
        listed = builtins.sorted(entries)
        os.rename(succ, outside)
        os.symlink(outside, succ)
        return listed

    # The finalizer's only ``sorted`` call orders the plans-root listing.
    monkeypatch.setattr(signed_off_finalizer, "sorted", _list_then_swap, raising=False)

    dp3._assert_refused(child, dp3.CHILD_ID, "child_not_satisfied")
    assert succ.is_symlink()


AUDITOR = "codex-auditor-F001-i0.json"


def _edit_json(path: Path, **changes: Any) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def _spoil_plan(succ: Path) -> None:
    plan_md = succ / "plan.md"
    plan_md.write_text(plan_md.read_text().replace("parent acceptance #1", "parent acceptance #2"))


def _spoil_features(succ: Path) -> None:
    """A second feature that was never audited."""
    _edit_json(
        succ / "features.json",
        features=[dp3._feature("F001", "Audited."), dp3._feature("F002", "Not audited.")],
    )


def _spoil_signoff(succ: Path) -> None:
    _edit_json(signoff_writer.signoff_path(succ, dp3._SUCCESSOR_ID), signoff=False)


def _spoil_side_car(succ: Path) -> None:
    _edit_json(dp3._side_car(succ, dp3._SUCCESSOR_ID), return_condition_status="blocked")


def _spoil_audit_listing(succ: Path) -> None:
    """A later, blocked auditor envelope."""
    dp3._blocked_auditor_envelope(
        succ, dp3._SUCCESSOR_ID, iteration=1, newer_than=succ / "audit" / AUDITOR
    )


def _spoil_envelope_verdict(succ: Path) -> None:
    _edit_json(succ / "audit" / AUDITOR, audit_status="blocked")


def _spoil_envelope_digest(succ: Path) -> None:
    """Still signed_off, but no longer the bytes the signoff recorded."""
    _edit_json(succ / "audit" / AUDITOR, summary="Overwritten in place.")


def _spoil_audits_entry(succ: Path) -> None:
    """The entry the signoff lists no longer names the auditor envelope."""
    (succ / "audit" / "listed.json").unlink()


@pytest.mark.parametrize(
    "spoil",
    [
        None,
        _spoil_plan,
        _spoil_features,
        _spoil_signoff,
        _spoil_side_car,
        _spoil_audit_listing,
        _spoil_envelope_verdict,
        _spoil_envelope_digest,
        _spoil_audits_entry,
    ],
)
def test_sibling_swapped_to_link_after_open_is_never_read(
    repo: Path, monkeypatch: pytest.MonkeyPatch, spoil: Any
) -> None:
    """The sibling is replaced by a link to a fully satisfied outside copy
    once its evaluation has begun. Each case spoils ONE file of the real
    sibling, so reading just that file back through the path would accept.
    ``None`` is the control: the unspoiled real sibling still counts."""
    succ = dp3._successor(repo, "satisfied")
    # The signoff lists the envelope under a hard-link alias (accepted since
    # DPN-012b), so resolving the entry needs the directory, not just its name.
    os.link(succ / "audit" / AUDITOR, succ / "audit" / "listed.json")
    digest = "sha256:" + hashlib.sha256((succ / "audit" / AUDITOR).read_bytes()).hexdigest()
    _edit_json(
        signoff_writer.signoff_path(succ, dp3._SUCCESSOR_ID),
        audits=["audit/listed.json"],
        audit_digests={"audit/listed.json": digest},
    )
    child = dp3._superseded_child_with_signoff(repo)
    outside = repo.parent / "dpn012c-outside"
    shutil.copytree(succ, outside)
    (outside / "audit" / "listed.json").unlink()
    os.link(outside / "audit" / AUDITOR, outside / "audit" / "listed.json")
    if spoil is not None:
        spoil(succ)
    evaluate = signed_off_finalizer._is_satisfied_successor

    def _swap_then_evaluate(sibling_dir: Path, *args: Any, **kwargs: Any) -> bool:
        if sibling_dir.name == succ.name:
            os.rename(succ, repo.parent / "dpn012c-real")
            os.symlink(outside, succ)
        return evaluate(sibling_dir, *args, **kwargs)

    monkeypatch.setattr(signed_off_finalizer, "_is_satisfied_successor", _swap_then_evaluate)

    if spoil is None:
        fin = signed_off_finalizer.finalize_signed_off_feature(
            child, plan_id=dp3.CHILD_ID, feature_id="F001"
        )
        assert fin.features_passes_flipped is True
    else:
        dp3._assert_refused(child, dp3.CHILD_ID, "child_not_satisfied")
    assert succ.is_symlink()


def _entry_absolute(succ: Path, outside: Path) -> str:
    return str(outside / AUDITOR)


def _entry_parent(succ: Path, outside: Path) -> str:
    return os.path.relpath(outside / AUDITOR, succ)


def _entry_inner_parent(succ: Path, outside: Path) -> str:
    return f"audit/../audit/{AUDITOR}"


def _entry_linked_dir(succ: Path, outside: Path) -> str:
    os.symlink(outside, succ / "linked")
    return f"linked/{AUDITOR}"


def _entry_linked_file(succ: Path, outside: Path) -> str:
    os.symlink(outside / AUDITOR, succ / "audit" / "listed.json")
    return "audit/listed.json"


@pytest.mark.parametrize("beside_valid_entry", [False, True])
@pytest.mark.parametrize(
    "make_entry",
    [_entry_absolute, _entry_parent, _entry_inner_parent, _entry_linked_dir, _entry_linked_file],
)
def test_audits_entry_leaving_the_sibling_is_refused_before_lookup(
    repo: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_entry: Any,
    beside_valid_entry: bool,
) -> None:
    """``outside`` holds a hard link to the sibling's envelope, so an entry
    that is looked up there matches. It is refused even when the signoff also
    lists the envelope properly: the successor is disqualified, not just the
    entry."""
    succ = dp3._successor(repo, "satisfied")
    envelope = succ / "audit" / AUDITOR
    os.link(envelope, outside / AUDITOR)
    entry = make_entry(succ, outside)
    assert os.path.samefile(succ / entry, envelope)
    digest = "sha256:" + hashlib.sha256(envelope.read_bytes()).hexdigest()
    audits = [f"audit/{AUDITOR}", entry] if beside_valid_entry else [entry]
    _edit_json(
        signoff_writer.signoff_path(succ, dp3._SUCCESSOR_ID),
        audits=audits,
        audit_digests=dict.fromkeys(audits, digest),
    )
    child = dp3._superseded_child_with_signoff(repo)
    looked_up: list[str] = []
    real_stat = os.stat

    def _recording_stat(path: Any, *args: Any, dir_fd: int | None = None, **kwargs: Any) -> Any:
        if dir_fd is not None:
            looked_up.append(os.fspath(path))
        return real_stat(path, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(os, "stat", _recording_stat)

    dp3._assert_refused(child, dp3.CHILD_ID, "child_not_satisfied")
    assert AUDITOR in looked_up  # the evaluation did reach the audits entries
    assert entry not in looked_up


# ───────────────────────── 3. the shared evidence read ─────────────────────────


def _open_fds() -> set[int]:
    found = set()
    for fd in range(1024):
        try:
            os.fstat(fd)
        except OSError:
            continue
        found.add(fd)
    return found


def test_reading_a_directory_as_evidence_leaks_no_fd(tmp_path: Path) -> None:
    (tmp_path / "audit" / "signoff.json").mkdir(parents=True)
    before = _open_fds()
    for _ in range(5):
        with pytest.raises(IsADirectoryError):
            signoff_writer._safe_read_bytes(tmp_path, "audit", "signoff.json")
    assert _open_fds() == before


def test_reading_a_file_or_fifo_as_evidence_leaks_no_fd(tmp_path: Path) -> None:
    """Control: the paths that already closed the fd still do."""
    (tmp_path / "file.json").write_bytes(b"{}")
    os.mkfifo(tmp_path / "fifo.json")
    before = _open_fds()
    assert signoff_writer._safe_read_bytes(tmp_path, "file.json") == b"{}"
    assert signoff_writer._safe_read_bytes(tmp_path, "fifo.json") is None
    assert _open_fds() == before

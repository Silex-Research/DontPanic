"""Slice F. Synthetic grants, clocks and process handles. No system services."""

import os
import plistlib
import subprocess
from dataclasses import replace
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker import priority_ipc
from dontpanic_orchestrate.muse_broker.containment import Containment, StopFence, TurnControls
from dontpanic_orchestrate.muse_broker.control_directory import (
    VERSION,
    ControlDirectory,
    ExposureVerdicts,
)
from dontpanic_orchestrate.muse_broker.emergency_controls import EmergencySignals
from dontpanic_orchestrate.muse_broker.local_proxy import Unavailable
from dontpanic_orchestrate.muse_broker.local_usage import Attempt
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.runtime_guard import INVENTORY, Inventory, watch
from dontpanic_orchestrate.muse_broker.watchdog import LeaseWatchdog

from .test_muse_broker_deploy import Box
from .test_muse_broker_local_proxy import SOURCE, supervisor
from .test_muse_broker_local_usage import RULES, A, B, Rig, key
from .test_muse_broker_scoped_jobs import BOT, Lane, dispatch

SCOPED = ("cancel_task", "logout", "refresh_replay", "grant_expiry", "revocation", "DISABLE")
KILLS = ("KILL", "secret", "billing", "usage_stop", "global_stop", "pause_all", "accounting")
EXPIRY = ("DISARM", "deadline", "missing_window", "changed_window", "heartbeat", "clock")
HARD = ("LOCKDOWN", "drift", "unknown", "damaged", "unwritable", "isolation", "mapping")
LOSS = ("broker", "worker")


class Installation:
    def __init__(self, root):
        self.control = root / "control"
        self.control.mkdir()
        self.write("STATE", VERSION.decode().strip())
        self.write("REVOKE-all", "1" * 32)
        self.write("OPENED", "1000")
        self.write("WINDOW", "1800 staging")
        self.write("HEARTBEAT", "1800 1000")
        self.store = ControlDirectory(self.control, os.geteuid())
        self.r = Rig(root.resolve() / "ledger")
        assert self.r.feed()
        self.wall, self.tick = 1000, 10
        self.log = []
        self.broker = self.worker = self.tick
        self.watch = LeaseWatchdog(
            self.store,
            clock=lambda: self.wall,
            monotonic=lambda: self.tick,
            pulses=lambda _: (self.broker, self.worker),
            expire=lambda: self.stop("KILL"),
            lockdown=lambda: self.stop("LOCKDOWN"),
            lost=lambda k: self.auth.cancel(k.principal, k.job_id),
            max_age=1,
        )
        self.verdict = ExposureVerdicts(self.store, RULES, lambda: self.wall, lambda: self.tick)
        self.verdict.publish(self.store.snapshot(), None, self.wall, self.tick)
        self.service = Lane(root / "jobs")
        self.auth = self.service.service
        self.sink = Containment(self.r.s, discard=Mock(), stop=self.stop, alert=self.log.append)
        self.auth.bind_controls(StopFence(self.verdict, pins=lambda: True), self.sink)
        self.sync()
        self.service.now += 1
        self.signals = EmergencySignals(self.stop)
        self.r.observe.side_effect = self.signals.accounted

    def write(self, name, value):
        (self.control / name).write_text(value + "\n")

    def stop(self, marker):
        self.log.append(marker)
        self.write("CLOSED", "CLOSED")
        self.write("REVOKE-all", "2" * 32)
        self.write(marker, marker)

    def sync(self):
        self.auth.apply_stops(self.store.snapshot().stops)
        self.auth.sweep()

    def inject(self, signal, k):
        if signal == "cancel_task":
            self.auth.cancel(A, k.job_id)
        elif signal in ("logout", "refresh_replay"):
            self.auth.end_session(A, A, signal)
        elif signal == "grant_expiry":
            self.service.tick += 601
        elif signal == "revocation":
            self.auth.revoke("disabled", A)
        elif signal == "DISABLE":
            self.write("DISABLE-" + A, "disabled")
            self.write("REVOKE-" + A, "3" * 32)
        elif signal == "KILL":
            self.stop(signal)
        elif signal == "accounting":
            for _ in range(3):
                self.signals.accounted("accounting_unavailable")
        elif signal == "pause_all":
            self.r.shared = 9000
            assert self.r.s.my_usage(A, "claude").code == "pause_all"
        elif signal == "damaged":
            self.write("STATE", "damaged")
        elif signal in ("DISARM", "missing_window"):
            (self.control / "WINDOW").unlink()
        elif signal == "changed_window":
            self.write("WINDOW", "1801 staging")
            self.write("HEARTBEAT", "1801 1000")
        elif signal == "deadline":
            self.wall = 1800
        elif signal == "heartbeat":
            self.write("HEARTBEAT", "1800 989")
        elif signal == "clock":
            self.wall -= 1
        elif signal in LOSS:
            setattr(self, signal, self.tick - 2)
        else:
            self.signals.signal(signal)
        if signal in (*EXPIRY, *LOSS, "damaged"):
            assert not self.watch(k)
        if signal != "damaged":
            self.sync()


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setattr(priority_ipc, "peer_uid", lambda _: 10)
    rig = Installation(tmp_path)
    yield rig
    rig.auth.close()
    for store in rig.r.stores:
        store.close()


@pytest.mark.parametrize("phase", ["before_dispatch", "mid_stream", "tests", "result", "apply"])
@pytest.mark.parametrize("signal", SCOPED + KILLS + EXPIRY + HARD + LOSS)
def test_stop_boundaries(site, phase, signal):
    h, r = site.service, site.r
    h.start()
    k = Attempt(A, h.job, 1, key().attempt_id)
    assert site.watch(k)
    slot = "test" if phase == "tests" else "fast"
    if phase == "before_dispatch":
        assert r.queue(k).allowed
    else:
        r.launch(k, slot)
        r.wait(25)
    waiting = key(B, 2)
    assert r.queue(waiting).allowed
    if phase in ("result", "apply"):
        assert r.finish(k).allowed
    effect = Mock()
    site.inject(signal, k)
    if signal in KILLS + EXPIRY:
        assert site.log == ["KILL"]
    elif signal in HARD:
        assert site.log == ["LOCKDOWN"]
    else:
        assert site.log == []
    with pytest.raises((Denied, OSError)):
        site.auth.effect(A, k.job_id, effect)
    with pytest.raises((Denied, OSError)):
        dispatch(h.dispatcher(BOT), h.bot, effect)
    effect.assert_not_called()
    if signal == "damaged":
        # A dead broker cannot write. Recovery applies the persisted generation.
        site.write("STATE", VERSION.decode().strip())
        site.sync()
    if phase == "before_dispatch":
        assert r.s.status(k).phase == "done"
        assert r.allowance().local_gpu_minutes_used == 0
    else:
        if phase not in ("result", "apply"):
            assert r.s.status(k).phase == "revoked"
            assert not r.finish(k).allowed
        assert r.finish(k).code == "already_settled"
        assert r.s.status(k).actual_ms == 25
    if signal in SCOPED + LOSS:
        assert r.s.status(waiting).phase == "queued"


@pytest.mark.parametrize("actor", [A, B])
def test_scope_persists_lift_never_restores_work(site, actor):
    h = site.service
    a, b = h.submit(), h.submit(who=B)
    first, second = (a, b) if actor == A else (b, a)
    peer = B if actor == A else A
    site.write("DISABLE-" + actor, "disabled")
    site.write("REVOKE-" + actor, "3" * 32)
    site.sync()
    assert h.service.queue_state(actor, first) == "cancelled"
    assert h.service.next_queued(peer) == second
    site.write("REVOKE-" + actor, "4" * 32)
    (site.control / ("DISABLE-" + actor)).unlink()
    site.sync()
    with pytest.raises(Denied):
        h.service.effect(actor, first, lambda: 1)


def test_revoke_session_does_not_cancel_other_session(site, monkeypatch):
    h = site.service
    job = h.submit()
    original = h.external
    monkeypatch.setattr(h, "external", lambda **kw: original(**(kw | {"sid": "other"})))
    other = h.submit(key="fixture2")
    h.service.end_session(A, A, "logout")
    assert h.service.queue_state(A, job) == "cancelled"
    assert h.service.next_queued(A) == other
    with pytest.raises(Denied):
        h.service.login(original(sid=A), ("ask",))


def test_cleanup_retry_across_restart_preserves_reservation(site):
    h, r = site.service, site.r
    h.start()
    k = replace(key(), job_id=h.job)
    r.launch(k)
    r.abort.side_effect = OSError()
    with pytest.raises(Denied):
        h.service.cancel(A, h.job)
    assert site.log[-1] == "LOCKDOWN"
    h.service.close()
    h.service = site.auth = h.restart()
    r.abort.side_effect = None
    site.sink.scheduler = r.restart()
    site.auth.bind_controls(StopFence(site.verdict, pins=lambda: True), site.sink)
    assert r.abort.call_count >= 2
    assert r.s.status(k).phase == "revoked"
    with pytest.raises(Denied):
        site.sink.reconcile(k, empty=lambda _: False)
    assert r.s.claim().code == "busy"
    reserved = RULES.limits["profiles"]["fast"]["active_seconds"] * 1000
    for _ in range(2):
        assert site.sink.reconcile(k, empty=lambda _: True) == reserved
    assert r.allowance().local_gpu_minutes_used == 1


def test_one_accounting_event_per_operation(site):
    for code in ["accounting_unavailable"] * 2 + ["subscription_cutoff", "usage_unknown"]:
        site.signals.accounted(code)
    assert not site.log
    site.signals.accounted(None)
    site.signals.accounted("accounting_unavailable")
    site.signals.accounted("accounting_unavailable")
    assert not site.log
    site.signals.accounted("accounting_unavailable")
    assert site.log == ["KILL"]


@pytest.mark.parametrize("failure", ["broker", "worker", "hang", "unload", "inventory"])
def test_independent_forced_test_cleanup(site, failure):
    r = site.r
    k = key()
    assert r.queue(k, "test").allowed and r.s.claim().allowed
    site.watch._on_loss = lambda key: site.sink(key.principal, key.job_id)
    child = Mock()
    child.poll.side_effect = lambda: -9 if child.kill.called else None

    def wait(timeout):
        if child.kill.called:
            return -9
        if failure in LOSS:
            setattr(site, failure, 0)
        else:
            site.tick += 2
        raise subprocess.TimeoutExpired("test", timeout)

    child.wait.side_effect = wait
    if failure == "unload":
        child.terminate.side_effect = OSError
    controls = TurnControls(
        k,
        None,
        r.s,
        authority=lambda *_: True,
        health=Mock(),
        empty=lambda _: failure != "inventory",
        alive=site.watch,
        lockdown=lambda: site.stop("LOCKDOWN"),
    )
    with pytest.raises(Unavailable):
        supervisor.supervise_test(controls, lambda: child, supervisor.time.monotonic() + 5)
    child.kill.assert_called_once()
    if failure in ("unload", "inventory"):
        assert "LOCKDOWN" in site.log
    else:
        assert r.s.status(k).phase == "done" and not controls.current(None)


def test_supervisor_inventory_dies_with_producer(site):
    inv = Inventory(site.store, RULES, clock=lambda: site.wall, monotonic=lambda: site.tick)
    hooks = dict(inspect=lambda _: True, pins=lambda: True, reconciled=lambda: True)
    inv.publish(B, **hooks)
    assert inv.verify("DISABLE-user-a")
    for command in ("KILL", "DISABLE-user-b", "REOPEN", "LOCKDOWN"):
        with pytest.raises(Denied):
            inv.verify(command)
    site.tick += 2

    def wait(delay):
        site.tick += delay
        if site.log:
            raise InterruptedError

    with pytest.raises(InterruptedError):
        watch(
            load=lambda: inv, stop=lambda: site.stop("LOCKDOWN"), ticks=lambda: site.tick, wait=wait
        )
    assert site.log == ["LOCKDOWN"]
    inv.publish(None, **hooks)
    assert inv.verify("LOCKDOWN")
    (site.control.parent / INVENTORY).chmod(0o666)
    with pytest.raises(PermissionError):
        inv.verify("LOCKDOWN")


def test_checkpoint_is_single_use_and_generation_bound(tmp_path):
    box = Box(tmp_path)
    box.ok("KILL")
    receipt = box.base / "CHECKPOINT"
    old = receipt.read_bytes()
    box.ok("CLEAR")
    box.arm()
    box.ok("REOPEN")
    assert not receipt.exists()
    box.ok("KILL")
    box.ok("CLEAR")
    good = receipt.read_bytes()
    receipt.write_bytes(old)
    assert box.run("REOPEN").returncode == 1 and box.label == "CLOSED"
    receipt.write_bytes(good)
    receipt.chmod(0o666)
    assert box.run("REOPEN").returncode == 1
    receipt.chmod(0o600)
    box.ok("REOPEN")


def test_unverified_lockdown_blocks_reopen_and_unloads_every_runtime_unit(tmp_path):
    box = Box(tmp_path)
    box.stub("launchctl", "exit 1")
    assert box.run("LOCKDOWN").returncode == 1
    calls = box.calls.read_text()
    units = list((SOURCE / "launchd").glob("*.plist"))
    assert len(units) == 6
    for path in units:
        unit = plistlib.loads(path.read_bytes())
        assert unit["Label"] == path.stem and not unit["AbandonProcessGroup"]
        assert ("bootout system/" + path.stem in calls) == (not path.stem.endswith(".guard"))
    box.ok("CLEAR")
    box.arm()
    assert box.run("REOPEN").returncode == 1 and box.label == "CLOSED"


@pytest.mark.parametrize(
    "mode", ["success", "broker", "worker", "hung", "late", "unload", "uncertain"]
)
def test_bound_turn_through_independent_supervisor(site, monkeypatch, mode):
    """Drive a real B dispatch, C meter, D supervisor and E verdict with fake pipes."""
    from dontpanic_orchestrate.muse_broker.lane_idempotency import payload_digest
    from dontpanic_orchestrate.muse_broker.lane_protocol import encode_frame
    from dontpanic_orchestrate.muse_broker.local_proxy import Lease, runtime_spec

    from .test_muse_broker_scoped_jobs import reply

    h, r = site.service, site.r
    h.start()
    k = replace(key(), job_id=h.job)
    assert r.queue(k).allowed and r.s.claim().allowed
    lease = Lease(
        A,
        RULES.digest,
        h.scratch,
        h.job,
        h.bot["request_id"],
        1,
        "model_infer",
        payload_digest(h.bot["payload"]),
        "fast",
        1,
        40,
    )
    child = Mock()
    child.poll.side_effect = lambda: 0 if child.kill.called or mode in ("success", "late") else None
    child.wait.side_effect = lambda timeout: 0 if child.poll() == 0 else timed_out()

    def timed_out():
        raise subprocess.TimeoutExpired("launcher", 1)

    if mode == "unload":
        child.terminate.side_effect = OSError
    launcher = Mock()
    launcher.start.return_value = child
    pipe = Mock()
    pipe.reader = 100
    pipe.read.return_value = b"X"

    def frame(until):
        if not pipe.send.called:
            site.verdict.publish(
                site.store.snapshot(), k.attempt_id, site.wall, site.tick, principal=A
            )
            return encode_frame({"ready": payload_digest(runtime_spec(RULES, "fast"))})
        r.wait(20)
        if mode in LOSS:
            setattr(site, mode, 0)
        if mode in ("hung", "unload", "uncertain"):
            site.write("DISABLE-user-a", "disabled")
        return b"buffered"

    pipe.frame.side_effect = frame
    monkeypatch.setattr(supervisor, "Pipe", lambda *_: pipe)
    monkeypatch.setattr(
        supervisor, "time", Mock(monotonic=lambda: site.tick, time=lambda: site.wall)
    )
    monkeypatch.setattr(
        supervisor, "os", Mock(pipe=lambda: (4, 5), write=lambda *_: 1, read=lambda *_: b"")
    )

    def empty(_):
        site.verdict.publish(site.store.snapshot(), None, site.wall, site.tick)
        return mode != "uncertain"

    controls = TurnControls(
        k,
        lease,
        r.s,
        authority=h.service.turn_current,
        health=lambda _: supervisor.Health(site.tick, 1, 64 << 30, 150 << 30, 48 << 30, True),
        empty=empty,
        alive=site.watch,
        lockdown=lambda: site.stop("LOCKDOWN"),
    )
    runtime = supervisor.Supervisor(controls, launcher)

    def run(_):
        assert runtime.run(RULES, lease, b"fixture") == b"buffered"
        if mode == "late":
            site.stop("KILL")
        return reply(h.bot)

    if mode == "success":
        assert dispatch(h.dispatcher(BOT), h.bot, run) == reply(h.bot)
    else:
        with pytest.raises((Denied, Unavailable)):
            dispatch(h.dispatcher(BOT), h.bot, run)
        if mode != "late":
            child.kill.assert_called_once()
    launcher.start.assert_called_once()
    if mode in ("uncertain", "unload"):
        assert "LOCKDOWN" in site.log
    if mode == "uncertain":
        assert r.s.status(k).phase == "revoked" and r.s.claim().code == "busy"
    else:
        assert r.s.status(k).actual_ms == 20
        assert r.finish(k).code == "already_settled"


def test_current_pins_and_empty_accounting_are_required_to_reopen(site):
    inventory = Inventory(site.store, RULES, clock=lambda: site.wall, monotonic=lambda: site.tick)
    site.write("CLOSED", "CLOSED")
    for pins, settled in [(False, True), (True, False), (True, True)]:
        inventory.publish(
            None,
            inspect=lambda _: True,
            pins=lambda pins=pins: pins,
            reconciled=lambda settled=settled: settled,
        )
        if not pins or not settled:
            with pytest.raises(Denied):
                inventory.verify("REOPEN")
    assert inventory.verify("REOPEN")
    site.write("REVOKE-all", "4" * 32)
    with pytest.raises(Denied):
        inventory.verify("REOPEN")


def test_refused_boot_refunds_only_unspent_reservation(site):
    r = site.r
    k = key()
    assert r.queue(k, "test").allowed and r.s.claim().allowed
    controls = TurnControls(
        k,
        None,
        r.s,
        authority=lambda *_: False,
        health=Mock(),
        empty=Mock(),
        alive=site.watch,
        lockdown=Mock(),
    )
    assert not controls.claim(None)
    assert r.s.status(k).actual_ms == 0
    other = key(B)
    r.launch(other)
    assert not r.s.release_unused(other).allowed
    assert r.s.status(other).phase == "active"


def test_independent_sampler_can_confirm_exit_without_broker(site):
    inventory = Inventory(site.store, RULES, clock=lambda: site.wall, monotonic=lambda: site.tick)
    site.write("CLOSED", "CLOSED")
    with pytest.raises(InterruptedError):
        inventory.sample(
            lambda: None,
            inspect=lambda _: True,
            pins=lambda: True,
            reconciled=Mock(side_effect=OSError),
            wait=Mock(side_effect=InterruptedError),
        )
    assert inventory.verify("LOCKDOWN", routes=lambda: False)
    with pytest.raises(Denied):
        inventory.verify("LOCKDOWN", routes=lambda: True)
    with pytest.raises(Denied):
        inventory.verify("REOPEN", routes=lambda: False)


@pytest.mark.parametrize("mode", ["public", "staging"])
def test_reopen_checks_current_routes(site, mode):
    inventory = Inventory(site.store, RULES, clock=lambda: site.wall, monotonic=lambda: site.tick)
    site.write("CLOSED", "CLOSED")
    site.write("WINDOW", "1800 " + mode)
    inventory.publish(None, inspect=lambda _: True, pins=lambda: True, reconciled=lambda: True)
    assert inventory.verify("REOPEN", routes=lambda: mode == "public")
    with pytest.raises(Denied):
        inventory.verify("REOPEN", routes=lambda: mode != "public")


def test_expiry_failure_invalidates_a_prior_kill_receipt(tmp_path):
    box = Box(tmp_path)
    box.arm()
    box.ok("REOPEN")
    box.ok("KILL")
    receipt = box.base / "CHECKPOINT"
    assert receipt.is_file()
    box.stub("tailscale", "exit 1")
    assert box.run("EXPIRE", uid=None).returncode == 1
    assert box.label == "LOCKDOWN" and not receipt.exists()
    box.ok("CLEAR")
    assert box.run("REOPEN").returncode == 1

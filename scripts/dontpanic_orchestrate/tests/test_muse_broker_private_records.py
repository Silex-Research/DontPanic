"""Offline WO-7 isolation, retention, replay and aggregate disclosure tests."""

import json
from concurrent.futures import ThreadPoolExecutor
from secrets import token_hex
from threading import Barrier
from unittest.mock import Mock

import pytest

from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.private_records import (
    DAY,
    MAX_BYTES,
    RETENTION,
    PrivateRecords,
    SweepReceipt,
    UserKeys,
)

A, B = "user-a", "user-b"
PROJECT = "a" * 32
TEXT = "private content 🌊"
NAME = "plans.md"
HIDDEN = {"suppressed": True, "count": None}


def shown(n):
    return {"suppressed": False, "count": n}


@pytest.fixture(scope="module")
def keys():
    def generate(actor):
        password = token_hex(24)
        return UserKeys.unlock(UserKeys.generate(actor, password), password)

    return generate(A), generate(B)


@pytest.fixture
def clock():
    return Mock(return_value=100.5)


@pytest.fixture
def store(keys, clock):
    return PrivateRecords(tuple(k.public() for k in keys), clock)


def write(store, actor=A, note=False, **changes):
    fields = dict(record_kind="prompt", project_id=PROJECT, content=TEXT)
    if note:
        fields.update(record_kind="project_note", note_name=NAME)
    return store.store(actor, **(fields | changes))


def replay(store, owner, metadata, clock):
    grant = owner.consent(metadata.record_id, "review", clock)
    return store.replay(owner.user_id, metadata.record_id, "review", grant)


def flip(data):
    return bytes([data[0] ^ 1]) + data[1:]


def test_local_unlock():
    password = token_hex(24)
    bundle = UserKeys.generate(A, password)
    user = UserKeys.unlock(bundle, password)
    assert password not in repr((bundle, user))
    for bad, phrase in [
        (bundle, token_hex(24)),
        (bundle._replace(user_id=B), password),
        (bundle._replace(ciphertext=flip(bundle.ciphertext)), password),
    ]:
        with pytest.raises(Denied, match="^denied$"):
            UserKeys.unlock(bad, phrase)
    for actor, phrase in [("", password), (A, " ")]:
        with pytest.raises(Denied):
            UserKeys.generate(actor, phrase)


def test_registration(keys, clock):
    first, second = [k.public() for k in keys]
    for invalid in [
        first,
        second._replace(user_id=""),
        second._replace(encryption=first.encryption),
        second._replace(signing=first.signing),
        keys[1],
    ]:
        with pytest.raises(Denied):
            PrivateRecords((first, invalid), clock)
    with pytest.raises(Denied):
        write(PrivateRecords((first,), clock), B)


@pytest.mark.parametrize("note", [False, True])
def test_authenticated_envelope(store, keys, clock, note):
    owner, other = keys
    metadata = write(store, note=note)
    record = replay(store, owner, metadata, clock)
    second = replay(store, owner, write(store, note=note), clock)
    assert record.ephemeral != second.ephemeral
    assert owner.decrypt(record, clock) == (NAME if note else None, TEXT)
    assert record.expires_at == clock.return_value + 90 * 86400
    assert record.metadata() == metadata and metadata in store.export(A, A)
    with pytest.raises(Denied):
        other.decrypt(record, clock)
    changes = [
        dict(schema_version=2),
        dict(user_id=B),
        dict(record_id=token_hex(16)),
        dict(record_kind="prompt" if note else "project_note"),
        dict(project_id=token_hex(16)),
        dict(category="code"),
        dict(created_at=record.created_at - 1),
        dict(expires_at=record.expires_at + 1),
        dict(created_at=record.created_at - 1, expires_at=record.expires_at - 1),
        dict(key_id=other.public().key_id),
        dict(ephemeral=other.public().encryption),
        dict(nonce=flip(record.nonce)),
        dict(ciphertext=flip(record.ciphertext)),
        dict(sealed_name=flip(record.sealed_name) if note else b"x"),
    ]
    for change in changes:
        with pytest.raises(Denied, match="^denied$"):
            owner.decrypt(record._replace(**change), clock)
    for envelope in store._records.values():
        assert TEXT.encode() not in envelope.ciphertext
        assert NAME.encode() not in envelope.sealed_name


def test_only_consented_replay_releases_envelope(store, keys, clock):
    owner = keys[0]
    receipt = write(store, note=True, category="code")
    rid = receipt.record_id
    listing = store.list_records(A, A)
    exported = store.export(A, A)
    assert listing == exported == (receipt,)
    for result in (receipt, store.read(A, rid), *listing, *exported):
        assert result._asdict() == dict(
            record_id=rid,
            record_kind="project_note",
            project_id=PROJECT,
            category="code",
            created_at=clock(),
            expires_at=clock() + RETENTION,
        )
        with pytest.raises(Denied):
            owner.decrypt(result, clock)
    assert store.audit(A) == ()
    with pytest.raises(Denied, match="^denied$"):
        store.replay(A, rid, "review")
    envelope = replay(store, owner, receipt, clock)
    assert owner.decrypt(envelope, clock) == (NAME, TEXT)
    assert [event.outcome for event in store.audit(A)] == ["denied", "allowed"]
    outputs = (
        receipt,
        store.read(A, rid),
        listing,
        exported,
        store.audit(A),
        store.owner_report(),
        store.run_expiry_sweep(),
        store.last_sweep,
    )
    json.dumps(outputs)
    for field in ("ciphertext", "sealed_name", "nonce", "ephemeral"):
        material = getattr(envelope, field)
        assert material
        for result in (*outputs, envelope):
            for rendered in (repr(result), str(result)):
                assert field not in rendered and repr(material) not in rendered


def test_foreign_and_missing_records_deny_identically(store, keys, clock):
    for rid in (write(store, B).record_id, token_hex(16)):
        grant = keys[0].consent(rid, "review", clock)
        for method, args in (
            (store.read, (A, rid)),
            (store.delete, (A, rid)),
            (store.replay, (A, rid, "review", grant)),
        ):
            with pytest.raises(Denied, match="^denied$") as error:
                method(*args)
            assert error.value.status == 403
        assert store.audit(A)[-1].outcome == "denied"


@pytest.mark.parametrize(
    "name",
    ["", "..", "x..y", "../x", "x/y", "/x", "x\\y", "x\0y", "x\n", "a" * 97, ".hidden", None],
)
def test_name(store, name):
    with pytest.raises(Denied):
        write(store, note=True, note_name=name)


@pytest.mark.parametrize(
    "changes",
    [
        dict(extra=TEXT),
        dict(note_name=NAME),
        dict(content=""),
        dict(content="é" * MAX_BYTES),
        dict(content="\ud800"),
        dict(project_id=""),
        dict(project_id=PROJECT + "\n"),
        dict(record_kind="other"),
        dict(category=TEXT),
        dict(user_id=B),
    ],
)
def test_invalid_fields(store, changes):
    with pytest.raises(Denied, match="^denied$"):
        write(store, **changes)
    assert not store.list_records(A, A)


def test_isolation(store, keys, clock):
    rid = write(store, B, True).record_id
    own, foreign = [k.consent(rid, "review", clock) for k in keys]
    for attempt in [
        lambda: store.read(A, rid),
        lambda: store.list_records(A, B),
        lambda: store.export(A, B),
        lambda: store.delete(A, rid),
        lambda: store.replay(A, rid, "review", own),
        lambda: store.replay(A, rid, "review", foreign),
        lambda: store.replay(B, rid, "review", own),
        lambda: store.replay(B, rid, "review", own._replace(user_id=B)),
        lambda: write(store, ""),
        lambda: store.read(A, rid + "\0"),
    ]:
        with pytest.raises(Denied):
            attempt()
    assert not store.export(A, A)
    store.revoke(A, foreign.grant_id)
    assert store.replay(B, rid, "review", foreign).metadata() == store.read(B, rid)
    store.delete(B, rid)
    assert not store.list_records(B, B)
    with pytest.raises(Denied):
        store.read(B, rid)


def test_expiry_before_sweep(store, keys, clock):
    record = write(store)
    envelope = replay(store, keys[0], record, clock)
    clock.return_value += DAY
    kept = write(store, B, True)
    kept_envelope = replay(store, keys[1], kept, clock)
    clock.return_value = record.expires_at - 1
    grant = keys[0].consent(record.record_id, "resume", clock)
    assert store.read(A, record.record_id) == record
    assert store.run_expiry_sweep() == SweepReceipt(clock.return_value, HIDDEN, HIDDEN)
    clock.return_value += 1
    assert store.run_expiry_sweep() is None
    assert store.list_records(A, A) == store.export(A, A) == ()
    for action in [
        lambda: store.read(A, record.record_id),
        lambda: store.replay(A, record.record_id, "resume", grant),
        lambda: keys[0].decrypt(envelope, clock),
    ]:
        with pytest.raises(Denied):
            action()
    assert store.run_expiry_sweep(force=True) == SweepReceipt(clock.return_value, HIDDEN, HIDDEN)
    assert store._records == {kept.record_id: kept_envelope}
    assert store.run_expiry_sweep(force=True).purged == HIDDEN
    assert store.last_sweep == clock.return_value
    assert store.export(B, B) == (kept,)
    clock.return_value += DAY
    assert store.run_expiry_sweep() == SweepReceipt(clock.return_value, HIDDEN, HIDDEN)
    assert not store._records


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 6])
def test_single_kind_purge_is_suppressed(store, clock, count):
    for _ in range(count):
        write(store)
    clock.return_value += RETENTION
    receipt = store.run_expiry_sweep(force=True)
    assert receipt.purged == HIDDEN
    assert receipt.remaining == HIDDEN
    assert not store._records


@pytest.mark.parametrize(
    "notes, prompts, total",
    [(6, 0, HIDDEN), (5, 4, HIDDEN), (6, 2, HIDDEN), (4, 1, HIDDEN), (5, 5, shown(10))],
)
def test_sweep_cannot_reveal_hidden_prompt_by_subtraction(store, clock, notes, prompts, total):
    for _ in range(notes):
        write(store, B, True)
    for _ in range(prompts):
        write(store)
    assert store.owner_report() == {
        "prompt": HIDDEN if prompts < 5 else shown(prompts),
        "project_note": HIDDEN if notes < 5 else shown(notes),
        "total": total,
    }
    assert store.run_expiry_sweep(force=True) == SweepReceipt(clock(), HIDDEN, total)
    clock.return_value += RETENTION
    assert store.run_expiry_sweep() == SweepReceipt(clock(), total, HIDDEN)
    assert not store._records


def test_failed_sweep(store, clock, monkeypatch):
    write(store)
    clock.return_value += RETENTION

    class Broken(dict):
        def items(self):
            yield from super().items()
            raise OSError(TEXT)

    monkeypatch.setattr(store, "_records", Broken(store._records))
    with pytest.raises(Denied, match="^denied$") as exc:
        store.run_expiry_sweep()
    assert exc.value.status == 503
    assert store.last_sweep is None and len(store._records) == 1


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), -1, True, 10**400, None, 99]
)
def test_bad_clock(store, clock, bad):
    record = write(store)
    clock.return_value = bad
    for action in [
        lambda: write(store),
        lambda: store.read(A, record.record_id),
        lambda: store.export(A, A),
        store.run_expiry_sweep,
        store.owner_report,
    ]:
        with pytest.raises(Denied):
            action()


def test_replay_policy(store, keys, clock):
    record = write(store, note=True)
    rid = record.record_id
    other = write(store).record_id
    grant = keys[0].consent(rid, "resume", clock)
    for invalid in [
        None,
        grant._replace(grant_id=token_hex(16)),
        grant._replace(record_id=other),
        grant._replace(purpose="review"),
        grant._replace(signature=flip(grant.signature)),
        grant._replace(issued_at=0),
        grant._replace(expires_at=grant.expires_at + 1),
        grant._replace(max_uses=2),
        grant._replace(max_uses=True),
        grant._replace(grant_id=TEXT),
    ]:
        with pytest.raises(Denied):
            store.replay(A, rid, "resume", invalid)
    with pytest.raises(Denied):
        store.replay(A, other, "resume", grant)
    with pytest.raises(Denied):
        store.replay(A, rid, "review", grant)
    assert store.replay(A, rid, "resume", grant).metadata() == record
    with pytest.raises(Denied):
        store.replay(A, rid, "resume", grant)
    events = store.audit(A)
    assert [e.outcome for e in events[-2:]] == ["allowed", "denied"]
    assert events[-1].grant_id == grant.grant_id
    assert not store.audit(B)
    assert TEXT not in repr(events) and NAME not in repr(events)


def test_consent_bounds(store, keys, clock):
    rid = write(store).record_id
    for options in [
        dict(ttl=0),
        dict(ttl=3601),
        dict(max_uses=0),
        dict(max_uses=6),
        dict(max_uses=True),
    ]:
        with pytest.raises(Denied):
            keys[0].consent(rid, "review", clock, **options)
    future = keys[0].consent(rid, "review", lambda: clock() + 1)
    with pytest.raises(Denied):
        store.replay(A, rid, "review", future)
    grant = keys[0].consent(rid, "review", clock, max_uses=5)
    store.replay(A, rid, "review", grant)
    store.revoke(A, grant.grant_id)
    with pytest.raises(Denied):
        store.replay(A, rid, "review", grant)
    clock.return_value = future.expires_at
    with pytest.raises(Denied):
        store.replay(A, rid, "review", future)


@pytest.mark.parametrize("uses", [1, 3])
def test_atomic_replay(store, keys, clock, uses):
    rid = write(store).record_id
    grant = keys[0].consent(rid, "resume", clock, max_uses=uses)
    barrier = Barrier(12)

    def replay(_):
        barrier.wait(timeout=10)
        try:
            store.replay(A, rid, "resume", grant)
            return 1
        except Denied:
            return 0

    with ThreadPoolExecutor(max_workers=12) as pool:
        assert sum(pool.map(replay, range(12))) == uses


def test_report(store, clock):
    records = [write(store, B, True) for _ in range(6)]
    for count in range(7):
        if count:
            records.append(write(store))
        report = store.owner_report()
        assert report == {
            "prompt": HIDDEN if count < 5 else shown(count),
            "project_note": shown(6),
            "total": HIDDEN if count < 5 else shown(6 + count),
        }
        serialized = json.dumps(report, ensure_ascii=False)
        for value in (A, B, PROJECT, TEXT, NAME, *(r.record_id for r in records)):
            assert value not in serialized
    clock.return_value += RETENTION
    assert all(cell == HIDDEN for cell in store.owner_report().values())


def test_signed_reissue_cannot_expand_consumed_grant(store, keys, clock):
    rid = write(store).record_id
    grant = keys[0].consent(rid, "review", clock)
    store.replay(A, rid, "review", grant)
    expanded = grant._replace(max_uses=5)
    signed = expanded._replace(signature=keys[0]._signing.sign(expanded.message()))
    with pytest.raises(Denied):
        store.replay(A, rid, "review", signed)


def test_concurrent_writes_and_sweeps(store, clock):
    with ThreadPoolExecutor(max_workers=8) as pool:
        records = list(pool.map(lambda _: write(store), range(20)))
        assert len(set(records)) == 20
        assert set(store.list_records(A, A)) == set(records)
        clock.return_value += RETENTION
        receipts = list(pool.map(lambda _: store.run_expiry_sweep(), range(8)))
    assert [r for r in receipts if r] == [SweepReceipt(clock(), HIDDEN, HIDDEN)]
    assert not store._records

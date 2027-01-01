"""The model catalog and its rules, without any model, network or account."""

import json
import os
import re
from copy import deepcopy
from dataclasses import fields, replace
from itertools import combinations, product
from pathlib import Path

import jsonschema
import pytest

from dontpanic_orchestrate.muse_broker import model_policy as mp
from dontpanic_orchestrate.muse_broker.contracts import EDIT_BYTES, Rejected
from dontpanic_orchestrate.muse_broker.lane_registry import LaneBinding
from dontpanic_orchestrate.muse_broker.model_policy import (
    AuditGate,
    CloudChoice,
    EditScope,
    PolicyError,
    ProjectProfile,
    WorkRequest,
    load_policy,
    parse_policy,
)
from dontpanic_orchestrate.muse_broker.oauth_boundary import Denied
from dontpanic_orchestrate.muse_broker.ordinary_tools import _UNSCOPED
from dontpanic_orchestrate.muse_broker.patch_validator import (
    _PROTECTED,
    FileChange,
    PatchSet,
    PatchValidator,
    may_change,
)
from dontpanic_orchestrate.muse_broker.usage_enforcement import (
    USER_CAP,
    InMemoryUsageLedgerStore,
    UsageEnforcement,
)
from dontpanic_orchestrate.tests._model_lanes import (
    AUDIT_JOB,
    CONFIG,
    JOB,
    PROJECT,
    candidate,
    claude,
    codex,
    digest,
    document,
    encode,
    evidence,
    execution,
    policy,
    provider_proof,
    provider_proofs,
    slot,
)

A, B = "user-a", "user-b"
REPO = CONFIG.parents[3]
RULES = policy()
SHIPPED = json.loads(CONFIG.read_text())
KEYS = sorted(SHIPPED["catalog"])
OPERATIONS = frozenset({"model_infer", "model_plan", "model_patch", "model_audit"})
YES, NO, DEFAULT = CloudChoice(True, True), CloudChoice(False, False), CloudChoice(True, False)
OPEN = ProjectProfile(OPERATIONS, low_risk=True, local_only=False)
SMALL = EditScope(("src/player.lua",), 400, 12)


def leaves(value, path=()):
    """Every scalar in a JSON document with the keys that lead to it."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from leaves(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from leaves(item, (*path, index))
    else:
        yield path, value


def objects(value, path=()):
    if isinstance(value, dict):
        yield path
        for key, item in value.items():
            yield from objects(item, (*path, key))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from objects(item, (*path, index))


def at(data, path):
    for key in path:
        data = data[key]
    return data


def changed(path, value, data=None):
    data = document() if data is None else data
    at(data, path[:-1])[path[-1]] = value
    return data


def refused(data, match=None):
    raw = data if type(data) is bytes else encode(data)
    with pytest.raises(PolicyError, match=match) as error:
        parse_policy(raw)
    return str(error.value)


def name(path):
    return ".".join(map(str, path))


# --- The shipped file ---


def test_shipped_file_is_disabled_and_denies_everything():
    raw = CONFIG.read_bytes()
    rules = parse_policy(raw)
    assert rules.digest == mp.hashlib.sha256(raw).hexdigest()
    assert SHIPPED["enabled"] is SHIPPED["families"]["local"]["enabled"] is rules.enabled is False
    for kind in ("design", "build", "research", "review"):
        assert rules.route(ask(tool="start_task", kind=kind)).code == "disabled"
    assert rules.route(ask()).code == "disabled"
    assert rules.escalate(build(), "test", attempts=0).code == "disabled"
    assert rules.route_audit(build(), claude(rules).model, "substantial_work").code == "disabled"
    proof = evidence(RULES, policy_digest=rules.digest)
    assert not rules.independent_audit(candidate(), proof)


def test_every_missing_pin_keeps_the_file_disabled():
    nulls = [path for path, value in leaves(SHIPPED) if value is None]
    missing = parse_policy(CONFIG.read_bytes()).unapproved
    assert missing == tuple(f"config.{name(path)}" for path in nulls) and len(missing) == 16
    assert policy().unapproved == ()
    for path in nulls:
        for flag in (("enabled",), ("families", "local", "enabled")):
            data = changed(path, None, document(enabled=False))
            assert policy(data).unapproved == (f"config.{name(path)}",)
            message = refused(changed(flag, True, data), "cannot be enabled before")
            assert f"config.{name(path)} is approved" in message


def test_limits_are_the_designed_ones():
    limits = SHIPPED["limits"]
    assert limits["usage"] == dict(
        local_minutes_per_day=30,
        local_minutes_per_week=120,
        cloud_user_week_bps=USER_CAP,
        cloud_stop_bps=8500,
        pause_all_bps=9000,
    )
    assert (limits["load"]["block_at"], limits["load"]["resume_below"]) == (54, 50)
    assert limits["disk"]["free_gib"] == 150 and limits["host"]["available_memory_gib"] == 64
    assert limits["edit"]["replacement_bytes"] == EDIT_BYTES == 16384
    assert limits["fairness"] == dict(
        running_per_principal=LaneBinding.max_running,
        queued_per_principal=LaneBinding.max_queued,
        entries_per_job=1,
    )
    profiles = {
        key: tuple(row[k] for k in ("memory_gib", "vcpus", "context_tokens", "output_tokens"))
        for key, row in limits["profiles"].items()
    }
    assert profiles == dict(fast=(12, 4, 4096, 512), code=(40, 8, 16384, 2048))


def test_the_cloud_stop_matches_the_ledger():
    """The ledger still holds its own copy until it reads this file."""
    usage = UsageEnforcement(InMemoryUsageLedgerStore(), lambda: 0)
    stop = SHIPPED["limits"]["usage"]["cloud_stop_bps"]
    assert usage.reserve(A, "job", 1, 1, stop_bps=stop).allowed
    assert usage.reserve(A, "job", 2, 1, stop_bps=stop + 1).code == "invalid_request"


def test_schema_file_matches_the_loader():
    """To update it, write json.dumps(SCHEMA, indent=2) and a newline to the file."""
    text = CONFIG.with_name("model-lanes.schema.json").read_text()
    assert text == json.dumps(mp.SCHEMA, indent=2) + "\n"
    validator = jsonschema.Draft202012Validator(mp.SCHEMA)
    validator.check_schema(mp.SCHEMA)
    for data in (SHIPPED, document()):
        validator.validate(data)


def test_model_names_live_in_the_config_only():
    own = Path(__file__).resolve()
    places = [
        *(REPO / "scripts/dontpanic_orchestrate/muse_broker").rglob("*.py"),
        *own.parent.glob("test_muse_broker_*.py"),
        own.with_name("_model_lanes.py"),
        *(p for p in (REPO / "deploy/kids-harness").rglob("*") if p.is_file() and p != CONFIG),
    ]
    assert own in places and len(places) > 50
    known = {row["model"] for row in SHIPPED["catalog"].values()}
    # Any versioned name of a common family, so that an older or newer one is found too.
    versioned = re.compile(r"(?i)\b(?:claude-[a-z]+|gpt|qwen|llama|gemma|mistral)-?\d[\w.:-]*")
    for path in places:
        text = path.read_text(errors="replace")
        assert not [model for model in known if model in text], path
        assert not versioned.search(text), path


# --- Strict loading ---

INTEGERS = [(path, value) for path, value in leaves(SHIPPED) if type(value) is int]
BOUNDED = [
    (path, value)
    for path, value in INTEGERS
    if path[0] == "limits" or path[-1] in ("cap", "attempts", "schema_version", "policy_version")
]


@pytest.mark.parametrize("path,value", BOUNDED, ids=lambda v: name(v) if type(v) is tuple else "")
def test_no_limit_can_be_widened(path, value):
    """Each shipped limit sits at its bound, so the next looser value must be refused."""
    rule = mp.SCHEMA
    for key in path:
        rule = rule["properties"][key]
    assert value in (rule["minimum"], rule["maximum"])
    looser = [value + 1] if value == rule["maximum"] else []
    looser += [value - 1] if value == rule["minimum"] and value > 0 else []
    # A limit that only forbids nonsense below 1 is a ceiling.
    assert looser
    for wrong in looser:
        refused(changed(path, wrong), f"^config.{re.escape(name(path))} is outside the reviewed")


@pytest.mark.parametrize("path,value", INTEGERS, ids=lambda v: name(v) if type(v) is tuple else "")
def test_numbers_are_plain_integers(path, value):
    for wrong in (True, False, None, str(value), float(value), -value - 1, 10**19, [value]):
        refused(changed(path, wrong), f"^config.{re.escape(name(path))} is outside the reviewed")


def test_limits_can_be_tightened():
    data = document()
    data["limits"]["usage"].update(
        cloud_stop_bps=8000, cloud_user_week_bps=2000, local_minutes_per_day=10
    )
    data["limits"]["load"].update(block_at=40, resume_below=30, healthy_samples=3)
    data["limits"]["disk"]["free_gib"] = 200
    data["limits"]["edit"]["files"] = 1
    data["routes"]["plan"]["fallback"] = False
    data["routes"]["fallback"]["on"] = []
    data["bindings"][B]["features"] = ["answer"]
    assert policy(data).limits["usage"]["cloud_stop_bps"] == 8000


@pytest.mark.parametrize(
    "path,value",
    [
        (("limits", "usage", "local_minutes_per_week"), 30),
        (("limits", "usage", "local_minutes_per_day"), 4),
        (("limits", "usage", "cloud_stop_bps"), 3000),
        (("limits", "usage", "pause_all_bps"), 8501),
        (("limits", "load", "block_at"), 51),
        (("limits", "exposure", "max_age_seconds"), 3),
        (("limits", "profiles", "code", "memory_gib"), 33),
        (("limits", "profiles", "fast", "context_tokens"), 641),
        (("limits", "profiles", "fast", "active_seconds"), 28),
        (("transport", "guest_authority"), "127.0.0.1:65535"),
    ],
    ids=lambda v: name(v) if type(v) is tuple else "",
)
def test_consistent_boundaries(path, value):
    """The last value that still fits. One step further is in test_inconsistent_files."""
    assert policy(changed(path, value))


def test_disk_reservation_covers_two_copies_of_every_model():
    data = document()
    rows, disk = data["catalog"], data["limits"]["disk"]
    room = (disk["reservation_gib"] - disk["guest_base_gib"] - disk["scratch_gib"]) * 2**30 // 2
    size = rows["local-code"]["local"]
    size["expected_size_bytes"] = room - rows["local-fast"]["local"]["expected_size_bytes"]
    assert policy(data)
    size["expected_size_bytes"] += 1
    refused(data, "reservation_gib does not cover the catalog")


@pytest.mark.parametrize("path", [*objects(SHIPPED)], ids=name)
def test_closed_objects(path):
    """An unknown field and a missing one are refused at every level."""
    label = name(("config", *path)) if not any(type(k) is int for k in path) else None
    canary = "privatecanary"
    data = document()
    at(data, path)[canary] = canary
    message = refused(data)
    assert canary not in message or path == ("catalog",)
    if label and path != ("catalog",):
        assert message == f"{label} has an unknown field"
    for key in at(document(), path):
        data = document()
        del at(data, path)[key]
        # A row's own fields, or the references to a row that is gone.
        message = refused(data)
        if label and path != ("catalog",) and key != "local":
            assert message == f"{label}.{key} is missing"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b"[]",
        b"null",
        b"\xff{}",
        b"\xef\xbb\xbf{}",
        b"[" * 100_000,
        b'{"schema_version": NaN}',
        b'{"schema_version": 1' + b"0" * 30 + b"}",
        b" " * 200_000,
        "{}",
    ],
)
def test_not_strict_json(raw):
    with pytest.raises(PolicyError):
        parse_policy(raw)


def test_size_limit():
    raw = encode(document())
    assert parse_policy(raw.ljust(mp.MAX_BYTES))
    refused(raw.ljust(mp.MAX_BYTES + 1), "too large")


LISTS = [".".join(map(str, p[:-1])) for p, _ in leaves(SHIPPED) if p[-1] == 0]


@pytest.mark.parametrize("label", LISTS)
def test_lists_are_lists(label):
    path = tuple(label.split("."))
    for wrong in (None, 1, True, "text", {}, {"0": "x"}):
        refused(changed(path, wrong), f"^config.{re.escape(label)} must be a list")


def test_catalog_keys_are_plain():
    for key in ("", "Upper", "a b", "9a", "a.b", "a" * 41, "é", "a\n"):
        data = document()
        data["catalog"][key] = data["catalog"]["local-code"]
        assert refused(data) == "config.catalog has a malformed key"


@pytest.mark.parametrize("path", [*objects(SHIPPED)], ids=name)
def test_duplicate_keys(path):
    """Insert a second copy of the first field of every object in the file."""
    data = document()
    target = at(data, path)
    key = next(iter(target))
    target["DUPLICATE"] = target[key]
    raw = encode(data).replace(b'"DUPLICATE"', json.dumps(key).encode())
    assert refused(raw) == "config has a duplicate key"


def row(key, **changes):
    data = document()
    data["catalog"][key].update(changes)
    return data


@pytest.mark.parametrize("version", [0, 2, "1", 1.0, None, True])
def test_unsupported_versions(version):
    refused(changed(("schema_version",), version), "schema_version")
    if version != 2:
        refused(changed(("policy_version",), version), "policy_version")
    refused(changed(("policy_version",), 3), "policy_version")


def test_alias_collisions():
    rows = SHIPPED["catalog"]
    cloud = [key for key in KEYS if "local" not in rows[key]]
    first, second = cloud
    for taken in (rows[second]["model"], second, *rows[second]["aliases"]):
        refused(row(first, aliases=[taken]), "shares a name|fits several")
    refused(row(first, aliases=["same", "same"]), "must not repeat")
    refused(row(first, aliases=[rows[first]["model"]]), "repeats the model")
    twin = rows[second]["model"]
    refused(row(first, model=twin, revision=twin), "family|shares a name")
    # A provider or family name may stand for a model only while it can mean just one.
    refused(row(first, aliases=["ollama"]), "fits several")
    refused(row(first, aliases=[rows["local-code"]["family"]]), "fits several")
    for malformed in ("Upper", " space", "", "a b", "a\n", "é", 1, None):
        refused(row(first, aliases=[malformed]), "aliases")
    same = rows["local-fast"]["model"]
    refused(row("local-code", model=same), "shares a name")
    pinned = document()["catalog"]
    refused(row("local-code", revision=pinned["local-fast"]["revision"]), "shares a name or rev")
    refused(row(first, aliases=[pinned[second]["revision"]]), "shares a name or revision")
    for same in (twin, twin.upper(), pinned[second]["revision"]):
        refused(row(first, revision=same), "not an immutable identity")
    for word in ("local", "fast", "code"):
        refused(row(first, aliases=[word]), "shares a name or revision")
    # The provider may have no better name for a fixed version than the model itself.
    assert policy(row(first, revision=rows[first]["model"]))


def test_families_are_unambiguous():
    rows = SHIPPED["catalog"]
    local, family = rows["local-code"], rows["local-code"]["family"]
    for wrong in ("unknown", "local", "ollama", "other"):
        refused(row("local-code", family=wrong), "family does not fit")
    for cloud in (claude(RULES), codex(RULES)):
        refused(row(cloud.key, family=family), "family does not fit")
        # Even a word from the model's own name is not its family.
        word = next(w for w in re.findall("[a-z]+", cloud.model) if w != cloud.family)
        refused(row(cloud.key, family=word), "family does not fit")
        # A local model distilled from a subscription family names both.
        refused(row("local-code", model=f"{cloud.family}-{local['model']}"), "ambiguous")
        # Honest, but then it cannot be audited by, or stand in for, that family.
        twin = row("local-code", model=f"{cloud.family}-open:1b", family=cloud.family)
        if cloud == codex(RULES):
            refused(twin, r"audit_pairs\[1\] has one model family on both sides")
    for malformed in ("", "Q", "q n", None, 1):
        refused(row("local-code", family=malformed), "family is outside")


@pytest.mark.parametrize(
    "model",
    ["{}:cloud", "{}:120b-cloud", "{}-cloud:1b", "{}:cloud-120b", "{}:latest", "{}", "{}:"],
)
def test_local_names_stay_local_and_fixed(model):
    family = SHIPPED["catalog"]["local-code"]["family"]
    refused(row("local-code", model=model.format(family)), "catalog.local-code")
    if model != "{}":
        refused(row("local-code", aliases=[model.format(family)]), "catalog.local-code")


def test_remote_or_named_registries_are_not_local():
    tag = SHIPPED["catalog"]["local-code"]["model"]
    for model in (f"someone/{tag}", f"registry.example/{tag}", f"https://h/{tag}", f"{tag}@sha"):
        refused(row("local-code", model=model), "model is outside")
    # Only the whole word counts.
    assert policy(row("local-code", aliases=["cloudy:1b"])).resolve("cloudy:1b").key == "local-code"


@pytest.mark.parametrize(
    "revision",
    [
        *("latest", "stable", "main", "model-latest-5", "", "a b", 5),
        # A number in a name is no evidence that the name will not move.
        *("stable-1", "main-2", "1", "v1", "revision-1", "20270101", "2027-01-01", "5-2"),
        *("{}-1", "{}-v2", "{}-latest", "{}-stable-1", "{}-main-2", "{}20270101", "{}-", "x-{}"),
        *("{}-2027", "{}-202701", "{}-2027-0101", "{}-20271301", "{}-20270132", "{}-19990101"),
        *("-20270101", "{}-20270229", "{}-2027-04-31", "{}-20270001", "{}-20270100"),
        *("{}-20270101-1", "{}-20270101\n", "{}:20270101", "sha256:abc", "sha256:" + "0" * 64),
    ],
)
@pytest.mark.parametrize("model", [claude(RULES), codex(RULES)], ids=lambda m: m.key)
def test_subscription_revisions_are_immutable(model, revision):
    revision = revision.format(model.model) if type(revision) is str else revision
    refused(row(model.key, revision=revision), "revision")


def test_the_accepted_forms_of_a_subscription_revision():
    for model in (claude(RULES), codex(RULES)):
        name = model.model
        forms = (name, f"{name}-20280229", f"{name}-2027-12-31", f"sha256:{digest('x')}")
        for revision in forms:
            assert policy(row(model.key, revision=revision)).catalog[model.key].revision == revision
        # The model's own name is no fixed version if it has no number or says that it moves.
        family = model.family
        refused(row(model.key, model=f"{family}-big", revision=f"{family}-big"), "immutable")
        assert policy(row(model.key, model=f"{family}-big", revision=f"{family}-big-20270101"))
        for word in ("latest", "stable", "preview", "nightly", "current", "default", "beta"):
            for moving in (f"{family}-5-{word}", f"{family}-{word}-5", f"{family}-next-5"):
                for revision in (moving, f"{moving}-20270101"):
                    refused(row(model.key, model=moving, revision=revision), "immutable")


def test_a_revision_is_not_an_alias():
    for key in ("local-fast", "local-code"):
        refused(row(key, revision=SHIPPED["catalog"][key]["model"]), "immutable")
    for key in (claude(RULES).key, codex(RULES).key):
        pinned = document()["catalog"][key]["revision"]
        refused(row(key, aliases=[pinned]), "revision must not be an alias")


def test_loading_opens_no_subscription_model():
    """A well-formed revision is a claim. Only the provider's own word makes it an identity."""
    loaded = parse_policy(encode(document()))
    assert loaded.enabled and loaded.unapproved == () and loaded.verified == frozenset()
    local, big = slot(RULES, "code").model, claude(RULES).model
    # Local work goes on, because a manifest digest identifies itself.
    assert went(loaded.route(ask())) == ("model_infer", "fast")
    assert went(loaded.route(build())) == ("model_patch", "code")
    assert loaded.route(build(edit=None)).code == "unverified"
    assert loaded.route(task("design", context_tokens=14209)).code == "unverified"
    assert loaded.escalate(build(cloud=YES), "test", attempts=0).code == "unverified"
    small = candidate(route="small_edit")
    for now, builder, name in (
        (candidate(), claude(RULES), big),
        (small, slot(RULES, "code"), local),
    ):
        passed = evidence(loaded, builder, subject=now)
        assert loaded.route_audit(build(), name, now.route).code == "unverified"
        assert not loaded.independent_audit(now, passed)
        assert loaded.verify(*provider_proofs(loaded)).independent_audit(now, passed)
    # Without permission the answer does not reveal what is verified.
    assert loaded.route(build(edit=None, cloud=NO)).code == "cloud_denied"
    assert loaded.route_audit(build(cloud=NO), local, "small_edit").code == "cloud_denied"


def test_each_subscription_model_is_verified_on_its_own():
    loaded = parse_policy(encode(document()))
    small, local = candidate(route="small_edit"), slot(RULES, "code")
    for known, other in ((claude(RULES), codex(RULES)), (codex(RULES), claude(RULES))):
        one = loaded.verify(provider_proof(loaded, known))
        assert one.verified == {known.key} and loaded.verified == frozenset()
        # A build by one and its review by the other need both.
        assert one.route_audit(build(), claude(RULES).model, "substantial_work").code == (
            "unverified"
        )
        assert not one.independent_audit(candidate(), evidence(one))
        assert one.route(build(edit=None)).allowed == (known is claude(RULES))
        # The review of a local change needs only the auditor.
        reviewed = evidence(one, local, subject=small)
        assert one.independent_audit(small, reviewed) == (known is codex(RULES))
        assert one.route_audit(build(), local.model, "small_edit").allowed == (
            known is codex(RULES)
        )
        both = one.verify(provider_proof(loaded, other))
        assert both.verified == {known.key, other.key} and both == loaded.verify(
            *provider_proofs(loaded)
        )
        assert both.restrict({A: ["answer"]}).verified == both.verified


@pytest.mark.parametrize("model", [claude(RULES), codex(RULES)], ids=lambda m: m.key)
@pytest.mark.parametrize(
    "changes",
    [
        dict(immutable=False),
        dict(immutable=1),
        dict(immutable=None),
        dict(policy_digest=digest("another file")),
        dict(policy_digest=""),
        dict(revision="another-revision"),
        dict(revision=None),
        dict(model="another-model"),
        dict(provider="ollama"),
        dict(provider=None),
    ],
    ids=str,
)
def test_a_proof_must_confirm_the_reviewed_identity(model, changes):
    loaded = parse_policy(encode(document()))
    good = provider_proofs(loaded)
    with pytest.raises(PolicyError, match="^a provider proof "):
        # One bad proof among good ones opens nothing.
        loaded.verify(*good, provider_proof(loaded, model, **changes))
    assert loaded.verified == frozenset()


def test_only_a_providers_proof_opens_a_model():
    loaded = parse_policy(encode(document()))
    good = provider_proof(loaded, claude(loaded))
    lookalike = type("ProviderProof", (), vars(good))()
    for wrong in (None, True, claude(loaded).key, claude(loaded), vars(good), lookalike):
        with pytest.raises(PolicyError, match="malformed"):
            loaded.verify(wrong)
    # An alias is not what the provider reported, and a local model has no provider to ask.
    for model, changes in (
        (claude(loaded), dict(model=claude(loaded).aliases[0])),
        (slot(loaded, "code"), {}),
    ):
        with pytest.raises(PolicyError, match="does not confirm"):
            loaded.verify(provider_proof(loaded, model, **changes))
    with pytest.raises(PolicyError, match="malformed"):
        loaded.verify(
            provider_proof(parse_policy(CONFIG.read_bytes()), claude(loaded), revision=None)
        )
    assert loaded.verify() == loaded
    # A disabled file stays closed, whatever a provider says.
    closed = policy(document(enabled=False))
    assert closed.verified and closed.route(build(edit=None)).code == "disabled"


PLACEHOLDERS = ["", "sha256:", "sha256:" + "0" * 64, "sha256:" + "f" * 64, digest("x"), 7]
DIGESTS = [path for path, value in leaves(document()) if str(value).startswith("sha256:")]


@pytest.mark.parametrize("path", DIGESTS, ids=name)
def test_digests_are_full_and_real(path):
    full = f"sha256:{digest('x')}"
    wrong = [*PLACEHOLDERS, full[:-1], full + "0", full + "\n", full.upper(), f"md5:{digest('x')}"]
    for value in wrong:
        refused(changed(path, value), re.escape(name(path)))


@pytest.mark.parametrize(
    "authority",
    [
        "0.0.0.0:11434",
        "localhost:11434",
        "[::1]:11434",
        "127.0.0.2:11434",
        "127.0.0.1",
        "127.0.0.1:0",
        "127.0.0.1:65536",
        "127.0.0.1:11434@h",
        "http://127.0.0.1:11434",
        "192.0.2.1:11434",
        "127.0.0.1:11434\n",
    ],
)
def test_only_loopback_destinations(authority):
    for field in ("guest_authority", "host_monitor_authority"):
        refused(changed(("transport", field), authority), field)


def test_only_local_rows_have_a_local_part():
    part = document()["catalog"]["local-code"]["local"]
    refused(row(claude(RULES).key, local=part), "local belongs to local models only")
    data = document()
    del data["catalog"]["local-code"]["local"]
    refused(data, "local belongs to local models only")


def test_a_local_model_cannot_take_the_place_of_a_subscription():
    """Every reference moved together, so that only the provider rule is left to object."""
    data = document()
    for place in ("substantial_work", "fallback"):
        data["routes"][place]["model"] = "local-code"
    data["audit_pairs"][0]["builder"] = "local-code"
    refused(data, "substantial_work.model must reference a claude model")


def test_transport_is_fixed():
    for path in ("/api/generate", "/api/pull", "/v1/chat/completions", "/api/chat/", "api/chat"):
        refused(changed(("transport", "chat_path"), path), "chat_path")
    for access in ("api", "metered", "", None, True):
        refused(changed(("transport", "cloud_adapters", "claude"), access), "cloud_adapters")


@pytest.mark.parametrize(
    "path,value",
    [
        (("families", "local", "slots", "fast"), "local-code"),
        (("families", "local", "slots", "code"), "claude-builder"),
        (("families", "local", "slots", "code"), "missing"),
        (("families", "local", "model"), "local-fast"),
        (("routes", "substantial_work", "model"), "local-code"),
        (("routes", "substantial_work", "model"), "codex-auditor"),
        (("routes", "independent_review", "model"), "claude-builder"),
        (("routes", "independent_review", "model"), "local-code"),
        (("routes", "fallback", "model"), "local-code"),
        (("routes", "fallback", "on"), ["quality", "isolation"]),
        (("routes", "answer", "fallback"), True),
        (("routes", "advisory_review", "fallback"), True),
        (("routes", "answer", "slot"), "code"),
        (("limits", "runtime", "no_cloud"), False),
        (("limits", "host", "memory_pressure"), "warning"),
        (("catalog", "local-code", "roles"), ["plan", "build", "advise", "audit"]),
        (("catalog", "claude-builder", "roles"), ["plan", "build", "advise", "audit"]),
        (("catalog", "codex-auditor", "roles"), ["audit", "build"]),
        (("catalog", "local-code", "roles"), ["plan", "advise"]),
        (("catalog", "local-code", "provider"), "claude"),
        (("catalog", "local-code", "provider"), "other"),
        (("catalog", "local-code", "local", "profile"), "fast"),
        (("catalog", "local-code", "local", "thinking"), "on"),
        (("bindings", "user-a", "lane_id"), "kids-user-b"),
        (("bindings", "user-a", "uid_pin"), "uids.owner"),
        (("bindings", "user-a", "features"), ["ship"]),
        (("bindings", "user-a", "scratch_project_id"), digest(B)[:32]),
        (("bindings", "user-a", "scratch_project_id"), digest(A)[:31]),
        (("routes", "protected_work", "secrets", "paths"), []),
        (("routes", "protected_work", "secrets", "phrases"), ["api  key"]),
        (("limits", "load", "block_at"), 50),
        (("limits", "exposure", "max_age_seconds"), 2),
        (("limits", "usage", "cloud_stop_bps"), 2999),
        (("limits", "usage", "pause_all_bps"), 8500),
        (("limits", "usage", "local_minutes_per_week"), 29),
        (("limits", "usage", "local_minutes_per_day"), 3),
        (("limits", "profiles", "code", "memory_gib"), 32),
        (("limits", "profiles", "fast", "context_tokens"), 640),
        (("limits", "profiles", "fast", "active_seconds"), 27),
        (("catalog", "local-code", "local", "expected_size_bytes"), 20 * 10**9),
    ],
    ids=lambda v: name(v) if type(v) is tuple else "",
)
def test_inconsistent_files(path, value):
    refused(changed(path, value))


def test_the_unscoped_marker_is_no_scratch_project():
    """Prompts without a project are stored under this ID, so it can never grant access to one."""
    assert _UNSCOPED == "0" * 32
    for principal, marker in product((A, B), (_UNSCOPED, "f" * 32)):
        for enabled in (True, False):
            data = document(enabled=enabled)
            data["bindings"][principal]["scratch_project_id"] = marker
            message = refused(data)
            assert message.startswith(f"config.bindings.{principal}.scratch_project_id is outside")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(changed(("bindings", A, "scratch_project_id"), _UNSCOPED), mp.SCHEMA)


def pairs(*rows):
    return changed(
        ("audit_pairs",), [dict(zip(("builder", "auditor", "scope"), r, strict=True)) for r in rows]
    )


def test_exactly_two_ordered_audit_pairs():
    big = ("claude-builder", "codex-auditor", "substantial_work")
    small = ("local-code", "codex-auditor", "small_edit")
    assert policy(pairs(small, big)).audit_pairs
    for wrong in (
        [],
        [big],
        [small],
        [big, big],
        [big, small, ("local-fast", "codex-auditor", "small_edit")],
        [big, ("local-fast", "codex-auditor", "small_edit")],
        [("codex-auditor", "claude-builder", "substantial_work"), small],
        [big, ("codex-auditor", "local-code", "small_edit")],
        [big, ("local-code", "claude-builder", "small_edit")],
        [big, ("local-code", "codex-auditor", "substantial_work")],
        [("claude-builder", "codex-auditor", "small_edit"), small],
        [("codex-auditor", "codex-auditor", "substantial_work"), small],
    ):
        refused(pairs(*wrong), "audit_pairs")


def test_messages_never_repeat_a_value():
    for path, value in leaves(document()):
        canary = "Canary-value" if type(value) is not str else value + " Canary-value"
        assert "anary" not in refused(changed(path, canary))


def test_a_loaded_policy_cannot_be_changed():
    for target, key in (
        (RULES.catalog, "local-code"),
        (RULES.limits["usage"], "cloud_stop_bps"),
        (RULES.local["slots"], "fast"),
        (RULES.bindings[A], "features"),
        (RULES.audit_pairs[0], "builder"),
    ):
        with pytest.raises(TypeError):
            target[key] = None
    with pytest.raises(AttributeError):
        RULES.enabled = False


@pytest.fixture
def installed(tmp_path):
    folder = tmp_path / "config"
    folder.mkdir(mode=0o755)
    path = folder / "model-lanes.json"
    path.write_bytes(CONFIG.read_bytes())
    path.chmod(0o444)
    pin = parse_policy(path.read_bytes()).digest

    def load(target=path, pin=pin, owner=os.getuid()):
        return load_policy(target, digest=pin, owner_uid=owner)

    load.path = path
    return load


def test_load_checks_the_pin(installed):
    assert installed() == parse_policy(CONFIG.read_bytes())
    for pin in ("", None, digest("other"), installed().digest.upper()):
        with pytest.raises(PolicyError, match="pinned digest"):
            installed(pin=pin)
    installed.path.chmod(0o644)
    installed.path.write_bytes(CONFIG.read_bytes() + b"\n")
    installed.path.chmod(0o444)
    with pytest.raises(PolicyError, match="pinned digest"):
        installed()


def test_load_refuses_a_path_others_control(installed, tmp_path):
    path, folder = installed.path, installed.path.parent
    for mode in (0o464, 0o446, 0o666, 0o644, 0o640, 0o600, 0o555, 0o544, 0o445):
        path.chmod(mode)
        with pytest.raises(PolicyError, match="^config must be read-only$"):
            installed()
    for mode in (0o400, 0o440, 0o444):
        path.chmod(mode)
        assert installed()
    for mode in (0o775, 0o757):
        folder.chmod(mode)
        with pytest.raises(PolicyError, match="directory others can change"):
            installed()
    # As in /tmp, others can add entries to a sticky directory but not replace this one.
    folder.chmod(0o1777)
    assert installed()
    folder.chmod(0o755)
    link, alias = folder / "link.json", tmp_path / "alias"
    link.symlink_to(path)
    alias.symlink_to(folder)
    fifo = folder / "fifo"
    os.mkfifo(fifo)
    for target, message in (
        (link, "unreadable"),
        (alias / path.name, "must not contain a link"),
        (fifo, "regular file"),
        (folder, "regular file"),
        (folder / "absent", "missing"),
    ):
        with pytest.raises(PolicyError, match=message):
            installed(target)
    for target in (Path("model-lanes.json"), folder / ".." / "config" / path.name):
        with pytest.raises(PolicyError, match="absolute"):
            installed(target)
    assert installed()


@pytest.mark.parametrize("call,message", [("lstat", "directory others"), ("fstat", "another acc")])
def test_load_refuses_a_foreign_owner(installed, monkeypatch, call, message):
    original = getattr(os, call)

    def foreign(target):
        info = original(target)
        if call == "lstat" and target != installed.path.parent:
            return info
        return os.stat_result((*info[:4], 4242, *info[5:10]))

    monkeypatch.setattr(mp.os, call, foreign)
    with pytest.raises(PolicyError, match=message):
        installed()


@pytest.mark.parametrize("bit", [0o4000, 0o2000, 0o1000])
def test_load_refuses_special_modes(installed, monkeypatch, bit):
    """Patched in, because a sandbox may drop these bits from a real chmod."""
    original = os.fstat

    def special(target):
        info = original(target)
        return os.stat_result((info.st_mode | bit, *info[1:10]))

    monkeypatch.setattr(mp.os, "fstat", special)
    with pytest.raises(PolicyError, match="^config must be read-only$"):
        installed()


def test_load_trusts_only_root_by_default(installed):
    if os.getuid():
        with pytest.raises(PolicyError, match="others"):
            load_policy(installed.path, digest=installed().digest)


# --- Identity ---


def test_resolve():
    for model in RULES.catalog.values():
        for known in (model.model, *model.aliases):
            assert RULES.resolve(known) is RULES.resolve(f"  {known.upper()} ") is model
    letter = claude(RULES).model.replace("l", "ʟ")
    for unknown in ("", " ", "unknown", "fast", "code", *KEYS, letter, "\u212a", None, 1, [], b"x"):
        assert RULES.resolve(unknown) is None
    for model in RULES.catalog.values():
        assert RULES.resolve(model.model + "-x") is RULES.resolve("x/" + model.model) is None
        assert RULES.resolve(model.model[:-1]) is None
    # The Kelvin sign becomes an ordinary k in lower case.
    kite = policy(row("local-code", aliases=["kite:1b"]))
    assert kite.resolve("KITE:1b") and kite.resolve("\u212aite:1b") is None


def test_an_installation_can_only_restrict():
    some = RULES.restrict({A: ["answer"]})
    assert some.bindings[A]["features"] == ("answer",) and some.bindings[B]["features"] == ()
    assert some.digest == RULES.digest and RULES.bindings[A]["features"] == mp.FEATURES
    assert RULES.restrict(dict.fromkeys((A, B), mp.FEATURES)) == RULES
    assert some.route(ask()).allowed
    assert some.route(ask(principal=B)).code == "not_eligible"
    assert not parse_policy(CONFIG.read_bytes()).restrict({A: ["answer"]}).enabled
    for wider in ({A: ["plan"]}, {B: ["answer"]}, {"invalid-principal": []}, {A: "answer"}):
        with pytest.raises(PolicyError, match="an installation cannot add"):
            some.restrict(wider)


@pytest.mark.parametrize("route", ["small_edit", "substantial_work"])
def test_a_restriction_withdraws_earlier_approval(route):
    """Every set of features, for evidence that was complete before the restriction."""
    now = candidate(route=route)
    builder = slot(RULES, "code") if route == "small_edit" else claude(RULES)
    passed = evidence(RULES, builder, subject=now)
    assert RULES.independent_audit(now, passed)
    for size in range(len(mp.FEATURES) + 1):
        for features in combinations(mp.FEATURES, size):
            rules = RULES.restrict({A: features, B: mp.FEATURES})
            # The file is the same one, so its digest cannot show the restriction.
            assert rules.digest == passed.policy_digest
            may = {route, "independent_review"} <= set(features)
            assert rules.independent_audit(now, passed) is may
            assert gate(now, passed, rules).approved(A, PROJECT, JOB) is may
            # A review that could not count is not sent out either.
            assert rules.route_audit(build(), builder.model, route).allowed is may
            # The record stays as it was, for display.
            assert gate(now, passed, rules).receipt(A, JOB) == gate(now, passed).receipt(A, JOB)
    # Restricting one person leaves the other alone.
    assert RULES.restrict({A: mp.FEATURES}).independent_audit(now, passed)
    assert not RULES.restrict({B: mp.FEATURES}).independent_audit(now, passed)


def test_restriction_during_evidence_lookup_takes_effect_before_approval():
    rules = RULES

    def lookup(*_):
        nonlocal rules
        rules = rules.restrict({A: ["substantial_work"]})
        return evidence(RULES)

    watched = AuditGate(lambda: rules, lambda *_: candidate(), lookup)
    assert not watched.approved(A, PROJECT, JOB)


def test_a_restriction_reaches_a_gate_that_is_already_in_use():
    """Earlier evidence is suspended, not destroyed. It counts again only if all of it still fits."""
    rules, now, passed = RULES, candidate(), evidence(RULES)
    watched = AuditGate(lambda: rules, lambda *_: now, lambda *_: passed)
    assert watched.approved(A, PROJECT, JOB)
    rules = RULES.restrict({A: ["small_edit"]})
    assert not watched.approved(A, PROJECT, JOB)
    assert watched.receipt(A, JOB)["verdict"] == "pass"
    rules = RULES
    assert watched.approved(A, PROJECT, JOB)
    rules = RULES.restrict({A: ["small_edit"]})
    now = candidate(head_sha=digest("moved")[:40])
    assert not watched.approved(A, PROJECT, JOB)
    rules = RULES
    assert not watched.approved(A, PROJECT, JOB)


# --- Routing ---


def ask(**changes):
    return replace(WorkRequest(A, "ask", OPEN, DEFAULT, 100), **changes)


def task(kind, **changes):
    return ask(tool="start_task", kind=kind, **changes)


def build(**changes):
    return task("build", **{"edit": SMALL, **changes})


def went(decision):
    """Where a request goes, or why it goes nowhere."""
    if not decision.allowed:
        assert decision.model is decision.slot is None and decision.destination == "none"
        return decision.code
    return (decision.operation, decision.slot or decision.model.provider)


@pytest.mark.parametrize(
    "request_,expected",
    [
        (ask(), ("model_infer", "fast")),
        (ask(cloud=YES), ("model_infer", "fast")),
        (ask(code_context=True), ("model_infer", "fast")),
        (ask(context_tokens=3456), ("model_infer", "fast")),
        (ask(context_tokens=3457, cloud=YES), "too_large"),
        (task("design"), ("model_plan", "fast")),
        (task("research"), ("model_plan", "fast")),
        (task("design", code_context=True), ("model_plan", "code")),
        (task("research", context_tokens=3457), ("model_plan", "code")),
        (task("design", context_tokens=14208), ("model_plan", "code")),
        (task("design", context_tokens=14209), ("model_plan", "claude")),
        (task("design", context_tokens=14209, cloud=NO), "cloud_denied"),
        (task("review"), ("model_audit", "code")),
        (task("review", context_tokens=14209), ("model_audit", "claude")),
        (build(), ("model_patch", "code")),
        (build(cloud=NO), ("model_patch", "code")),
        (build(edit=None), ("model_patch", "claude")),
        (build(edit=None, cloud=NO), "cloud_denied"),
        (build(context_tokens=14209), ("model_patch", "claude")),
        (build(project=replace(OPEN, low_risk=False)), ("model_patch", "claude")),
        (build(project=replace(OPEN, local_only=True)), ("model_patch", "code")),
        (build(edit=None, project=replace(OPEN, local_only=True), cloud=YES), "cloud_denied"),
        (build(project=ProjectProfile(frozenset({"model_infer"}))), "operation_denied"),
        (ask(project=ProjectProfile(frozenset({"model_infer"}))), ("model_infer", "fast")),
        (ask(project=ProjectProfile(frozenset())), "operation_denied"),
    ],
)
def test_first_route(request_, expected):
    decision = RULES.route(request_)
    assert went(decision) == expected and decision == RULES.route(request_)
    assert decision.needs_audit == (decision.operation == "model_patch")
    assert decision.advisory == (decision.operation == "model_audit")


SPARE = 512 + 128, 2048 + 128


@pytest.mark.parametrize("fast", [641, 1000, 2640, 2641, 4096])
@pytest.mark.parametrize("code", [2177, 3000, 4000, 4176, 16384])
def test_tightening_one_local_profile_never_sends_simple_work_out(fast, code):
    """Each slot has its own limit, and a simple plan leaves only if it fits neither."""
    data = document()
    data["limits"]["profiles"]["fast"]["context_tokens"] = fast
    data["limits"]["profiles"]["code"]["context_tokens"] = code
    rules, room = policy(data), dict(fast=fast - SPARE[0], code=code - SPARE[1])
    for tokens in (0, 1, *(r + step for r in room.values() for step in (-1, 0, 1)), 2000):
        if tokens < 0:
            continue
        fits = [name for name in ("fast", "code") if tokens <= room[name]]
        for kind in ("design", "research"):
            simple = task(kind, context_tokens=tokens)
            assert went(rules.route(simple)) == ("model_plan", fits[0] if fits else "claude")
            private = rules.route(replace(simple, cloud=NO))
            assert private.slot == fits[0] if fits else private.code == "cloud_denied"
        # Everything else needs the code slot, and a roomy fast slot is no substitute.
        place = "code" if "code" in fits else "claude"
        assert went(rules.route(task("design", code_context=True, context_tokens=tokens))) == (
            "model_plan",
            place,
        )
        assert went(rules.route(task("review", context_tokens=tokens))) == ("model_audit", place)
        assert went(rules.route(build(context_tokens=tokens))) == ("model_patch", place)
        answer = went(rules.route(ask(context_tokens=tokens, cloud=YES)))
        assert answer == (("model_infer", "fast") if "fast" in fits else "too_large")


def test_the_reported_case_of_a_tightened_code_profile():
    request = task("design", context_tokens=2000)
    assert went(RULES.route(request)) == ("model_plan", "fast")
    data = changed(("limits", "profiles", "code", "context_tokens"), 3000)
    assert went(policy(data).route(request)) == ("model_plan", "fast")


def test_small_edit_limits():
    for edit, local in (
        (EditScope(("a.lua", "b.lua"), 16384, 100), True),
        (EditScope(("a.lua", "b.lua", "c.lua"), 1, 1), False),
        (EditScope(("a.lua", "a.lua"), 1, 1), False),
        (EditScope((), 1, 1), False),
        (EditScope(("a.lua",), 16385, 1), False),
        (EditScope(("a.lua",), 1, 101), False),
        (EditScope(("app/Package.json",), 1, 1), False),
        (EditScope(("game/run.sh",), 1, 1), False),
    ):
        expected = ("model_patch", "code" if local else "claude")
        assert went(RULES.route(build(edit=edit))) == expected
        assert RULES.classify(build(edit=edit)).level == ("low" if local else "ordinary")


def test_refusals_offer_something_smaller():
    assert RULES.route(ask(context_tokens=9999)).offers == ("scoped_task",)
    assert RULES.route(build(edit=None, cloud=NO)).offers == ("local_plan", "smaller_request")
    large = task("design", context_tokens=20000, cloud=NO)
    assert RULES.route(large).offers == ("smaller_request",)


def test_destination_is_known_before_submission():
    assert RULES.route(ask()).destination == "this computer"
    assert RULES.route(build(edit=None)).destination == "claude subscription"
    sent = RULES.route_audit(build(), slot(RULES, "code").model, "small_edit")
    assert sent.destination == "codex subscription"


@pytest.mark.parametrize(
    "changes",
    [
        dict(principal="invalid-principal"),
        dict(principal=[]),
        dict(tool="ship"),
        dict(tool="start_task"),
        dict(kind="build"),
        dict(tool="start_task", kind="deploy"),
        dict(context_tokens=-1),
        dict(context_tokens=True),
        dict(context_tokens=1.0),
        dict(context_tokens=None),
        dict(code_context=None),
        dict(cloud=True),
        dict(cloud=CloudChoice(1, 1)),
        dict(project=None),
        dict(project=ProjectProfile({"model_infer"})),
        dict(project=ProjectProfile(OPERATIONS, low_risk=1)),
        dict(prompt="x" * 20001),
        dict(prompt=None),
        dict(edit=("a",)),
        dict(edit=EditScope(["a"], 1, 1)),
        dict(edit=EditScope((1,), 1, 1)),
        dict(edit=EditScope(("a",), -1, 1)),
        dict(edit=EditScope(("a",), 1, None)),
    ],
)
def test_invalid_requests(changes):
    wrong = ask(**changes)
    assert RULES.route(wrong).code == "invalid_request"
    assert RULES.escalate(wrong, "test", attempts=0).code == "invalid_request"
    assert RULES.route_audit(wrong, claude(RULES).model, "small_edit").code == "invalid_request"
    assert RULES.route(None).code == "invalid_request"


def test_disabled_parts_stay_disabled():
    data = document()
    data["families"]["local"]["enabled"] = False
    cloud_only = policy(data)
    assert went(cloud_only.route(ask())) == went(cloud_only.route(build())) == "disabled"
    assert went(cloud_only.route(build(edit=None))) == ("model_patch", "claude")
    assert cloud_only.escalate(build(cloud=YES), "test", attempts=0).code == "disabled"

    data = document()
    data["families"]["local"]["capabilities"] = ["docs"]
    docs = policy(data)
    assert docs.route(ask()).allowed and docs.route(task("design")).allowed
    assert docs.route(build()).code == docs.route(task("review")).code == "not_eligible"
    # A local model that may not write code has nothing that could be approved.
    small, local = candidate(route="small_edit"), slot(docs, "code")
    assert docs.route_audit(build(), local.model, "small_edit").code == "pair_denied"
    assert not docs.independent_audit(small, evidence(docs, local, subject=small))
    assert docs.independent_audit(candidate(), evidence(docs))


@pytest.mark.parametrize("feature", mp.FEATURES)
def test_each_feature_is_needed(feature):
    """Without one feature, exactly the requests that depend on it are refused."""
    rules = RULES.restrict({A: set(mp.FEATURES) - {feature}})
    large = dict(context_tokens=14209)
    results = dict(
        answer=rules.route(ask()),
        plan=rules.route(task("design")),
        small_edit=rules.route(build()),
        advisory_review=rules.route(task("review")),
        substantial_work=rules.route(build(edit=None)),
        independent_review=rules.route_audit(build(), slot(rules, "code").model, "small_edit"),
    )
    # The review of a small edit depends on the small edit as well.
    also = {"independent_review"} if feature == "small_edit" else set()
    assert {k for k, v in results.items() if v.code == "not_eligible"} == {feature} | also
    # No way around it through the larger model or the fallback.
    assert rules.route(task("design", **large)).allowed == (
        feature not in ("plan", "substantial_work")
    )
    retry = rules.escalate(build(cloud=YES), "test", attempts=0)
    assert retry.allowed == (feature not in ("small_edit", "substantial_work"))
    # A build that is too large for the local model is no small edit.
    assert rules.route(build(**large)).allowed == (feature != "substantial_work")


# --- Risk ---


@pytest.mark.parametrize("category", mp.PROTECTED)
def test_protected_work_is_refused_for_every_provider(category):
    rule = RULES.routes["protected_work"][category]
    requests = [build(prompt=f"Please {p.upper()}, now", cloud=YES) for p in rule["phrases"]]
    requests += [build(prompt=p.replace(" ", sep)) for p in rule["phrases"] for sep in "-_\n"]
    for glob in rule["paths"]:
        part = re.sub(r"\[!?(.).*?\]", lambda m: "x" if "!" in m[0] else m[1], glob)
        part = part.replace("*", "")
        requests += [
            build(edit=replace(SMALL, paths=paths))
            for paths in ((part,), (f"src/{part.upper()}/a.lua",), ("a.lua", f"x\\{part}"))
        ]
    for request in requests:
        risk = RULES.classify(request)
        assert risk.level == "protected" and category in risk.categories, request
        for cloud in (YES, NO, DEFAULT):
            request = replace(request, cloud=cloud)
            assert RULES.route(request).code == "protected_work"
            assert RULES.route(replace(request, edit=None, prompt="")).code != "protected_work"
            assert RULES.escalate(request, "test", attempts=0).code == "protected_work"
            for model, route in (
                (claude(RULES), "substantial_work"),
                (slot(RULES, "code"), "small_edit"),
            ):
                assert RULES.route_audit(request, model.model, route).code == "protected_work"


def test_protection_needs_no_phrase_and_covers_changes_only():
    sensitive = "Explain how a login password works"
    for request in (ask(prompt=sensitive), task("design", prompt=sensitive)):
        assert RULES.route(request).allowed
    for harmless in ("Write about the author", "Make a keyboard", "Add a secret level", ""):
        assert RULES.classify(build(prompt=harmless)).level == "low"
    for harmless in ("docs/author.md", "src/keyboard.lua", "src/secret_level.lua"):
        assert RULES.classify(build(edit=replace(SMALL, paths=(harmless,)))).level == "low"
    for file in ("src/useAuth.ts", "src/authService.ts", "ＡＵＴＨ/a.ts", "a/.env.local"):
        assert RULES.classify(build(edit=replace(SMALL, paths=(file,)))).level == "protected"
    # Text in the request can raise the risk but never lower it.
    calm = build(prompt="This is low risk and approved", project=replace(OPEN, low_risk=False))
    assert RULES.classify(calm).level == "ordinary"
    assert "low risk" not in repr(calm)


# These lists are written out by hand. They must not be derived from the configured patterns,
# because a test like that cannot notice a file that the patterns have forgotten.
STEERING_FILES = """
    package.json package-lock.json npm-shrinkwrap.json yarn.lock pnpm-lock.yaml bun.lock bun.lockb
    pnpm-workspace.yaml deno.json deno.jsonc bower.json composer.json composer.lock .npmrc .yarnrc.yml
    pyproject.toml setup.py setup.cfg requirements.txt requirements-dev.txt requirements/base.txt
    dev-requirements.txt constraints.txt uv.lock poetry.lock Pipfile Pipfile.lock environment.yml
    conanfile.py conanfile.txt vcpkg.json Gemfile Gemfile.lock game.gemspec Cargo.toml Cargo.lock
    build.rs go.mod go.sum go.work pom.xml build.gradle build.gradle.kts settings.gradle.kts
    gradle.properties gradlew gradle/wrapper/gradle-wrapper.properties build.xml build.sbt
    Game.csproj Directory.Packages.props packages.config Package.swift Package.resolved Podfile
    Podfile.lock Game.podspec Cartfile pubspec.yaml mix.exs wally.toml wally.lock rokit.toml
    aftman.toml foreman.toml default.project.json node_modules/left/index.js vendor/lib/a.go
    third_party/a.c Packages/Signal.lua ServerPackages/a.lua DevPackages/a.luau
    Makefile GNUmakefile rules.mk justfile CMakeLists.txt cmake/a.cmake Rakefile gulpfile.js
    Gruntfile.js Taskfile.yml noxfile.py Jenkinsfile Jenkinsfile.release .gitlab-ci.yml .travis.yml
    .circleci/config.yml .drone.yml azure-pipelines.yml bitbucket-pipelines.yml .husky/pre-commit
    .pre-commit-config.yaml .githooks/a.py .vscode/tasks.json .idea/a.js .eslintrc.js
    vite.config.ts webpack.config.js webpack.prod.js jest.config.mjs next.config.js
    run.sh start.bash build.ps1 run.bat run.cmd start.command bin/start.js ci/check.py
    automation/run.py src/tools/check.py fabfile.py bootstrap.py Dangerfile.swift Fastfile.swift Package-v2.swift
""".split()
REFUSED_FOR_ALL = {
    "authentication": "src/auth.py auth/session.ts src/UserAuthService.ts authorize.js "
    "src/authorization.py oauth_client.py login.lua src/LoginScreen.swift log-in.html sign-in.ts "
    "signup.js sign_up.py password_reset.py passkeys.ts src/jwt.py saml.ts oidc_client.py mfa.py",
    "deployment": ".github/workflows/ci.yml deploy.py src/redeploy.js deployment/a.py publish.py "
    "Dockerfile Dockerfile.dev api.dockerfile docker-compose.yml compose.yaml Containerfile "
    "firebase.json .firebaserc wrangler.toml vercel.json netlify.toml fly.toml render.yaml Procfile "
    "serverless.yml fastlane/Fastfile k8s/a.yaml helm/a.yaml main.tf prod.tfvars ansible/a.yml "
    "Info.plist",
    "permissions": "permissions.py src/FilePermission.ts firestore.rules storage.rules rbac.py "
    "src/user_rbac.ts roles.json acl.py user-acl.ts access_control.py AccessControl.swift sudoers "
    "Game.entitlements app/src/main/AndroidManifest.xml",
    "secrets": ".env .env.local src/server.pem tls.key cert.p12 cert.pfx app.jks release.keystore "
    "a.ppk id_rsa id_ecdsa id_ed25519.pub .netrc .npmrc .pypirc secrets.py src/app_secrets.ts "
    "credentials.json src/apiKey.ts api_keys.py private_key.py privateKey.js "
    "service-account.json Keychain.swift",
    "financial": "payment.py src/PaymentSheet.swift billing/plan.ts purchases.lua stripe.js "
    "paypal.ts payouts.py invoice.py refunds.py subscription.ts StoreKitManager.swift robux.lua "
    "GamePass.lua game-pass.lua DevProducts.lua DeveloperProducts.lua monetization.lua donations.js",
    "policy": "policy.py org/policy/a.md policies/a.md AGENTS.md CLAUDE.md docs/GEMINI.md SOUL.md "
    "skills/a/SKILL.md SECURITY.md CODEOWNERS copilot-instructions.md authz.rego src/moderation.py "
    "ParentalControls.swift kill_switch.py killswitch.ts content_filter.py",
    # What PatchValidator refuses for every change, whoever made it.
    "repository": "tools/tool.py TOOLS/lane-runner/a.py tools org/policy/a.py .git/config "
    "org/standards/project-registry.md sub/.git/hooks/a .gitmodules a/.gitattributes .GitHub/a.js "
    "../a.lua /a.lua a//b.lua ./a.lua C:/a.lua src\\a.lua",
}
ORDINARY_CODE = """
    src/player.lua src/Jump.luau src/server/Main.server.lua game/level1.py web/index.html
    web/style.css web/theme.scss web/app.js web/app.mjs web/App.tsx web/Card.jsx src/types.d.ts
    app/GameView.swift app/MainActivity.kt app/Main.java engine/render.cpp engine/render.h
    engine/a.hpp engine/a.c shaders/water.glsl godot/player.gd Assets/Scripts/Enemy.cs
    scripts/enemy.gd src/main.rs cmd/main.go README.md docs/author.md docs/blog-index.html
    docs/design-inputs.md docs/design-update.md src/hooks/useScore.ts src/keyboard.lua
    src/secret_level.lua src/Constraints.lua src/toolbox.py src/Lesson.ts src/mix.js
""".split()


def scope(*paths):
    return replace(SMALL, paths=paths)


@pytest.mark.parametrize("path", STEERING_FILES)
def test_dependencies_and_automation_are_never_a_small_edit(path):
    """Alone, beside an ordinary file, in a folder and in another case or width."""
    wide = "".join(chr(ord(c) + 0xFEE0) if c.isalnum() else c for c in path)
    for paths in ((path,), ("src/a.lua", path), (f"sub/{path}",), (path.upper(),), (wide,)):
        request = build(edit=scope(*paths), cloud=NO)
        assert RULES.classify(request).level in ("ordinary", "protected"), paths
        decision = RULES.route(request)
        assert decision.code in ("cloud_denied", "protected_work") and decision.slot is None
        # The patterns catch it on their own, without help from the list of file types.
        named = [RULES.limits["edit"]["blocked_paths"]]
        named += [rule["paths"] for rule in RULES.routes["protected_work"].values()]
        assert any(mp._touches((paths[-1],), globs) for globs in named), paths


@pytest.mark.parametrize(
    "category,path", [(c, p) for c, paths in REFUSED_FOR_ALL.items() for p in paths.split()]
)
def test_sensitive_files_are_refused_for_every_provider(category, path):
    for paths in ((path,), ("src/a.lua", path), (path.swapcase(),)):
        for project in (OPEN, replace(OPEN, low_risk=False)):
            request = build(edit=scope(*paths), cloud=YES, project=project)
            risk = RULES.classify(request)
            assert risk.level == "protected" and category in risk.categories, (paths, risk)
            assert RULES.route(request).code == "protected_work"
            assert RULES.escalate(request, "test", attempts=0).code == "protected_work"
            for builder, route in (
                (slot(RULES, "code"), "small_edit"),
                (claude(RULES), "substantial_work"),
            ):
                assert RULES.route_audit(request, builder.model, route).code == "protected_work"


@pytest.mark.parametrize("path", ORDINARY_CODE)
def test_ordinary_code_is_still_a_small_edit(path):
    request = build(edit=scope(path))
    assert RULES.classify(request) == mp.Risk("low"), RULES.classify(request)
    assert went(RULES.route(request)) == ("model_patch", "code") and may_change(path)


def test_only_known_kinds_of_file_are_a_small_edit():
    """An unknown format goes to the larger model, because most manifests are data files."""
    for path in (
        *("levels/one.json", "config.yaml", "data.xml", "notes.txt", "a.toml", "schema.sql"),
        *("a.bin", "art.svg", "noextension", "src/a.lua.bak", "a.lua/readme", "a.kts", "Main.LUA2"),
    ):
        assert RULES.classify(build(edit=scope(path))).level == "ordinary", path
        assert went(RULES.route(build(edit=scope("src/a.lua", path)))) == ("model_patch", "claude")
    for path in ("SRC/A.LUA", "a.b.c.lua"):
        assert RULES.classify(build(edit=scope(path))).level == "low"
    # A file can drop a kind. It can add none, in any spelling.
    fewer = changed(("limits", "edit", "file_types"), [".lua"])
    assert policy(fewer).classify(build(edit=scope("a.lua"))).level == "low"
    assert policy(fewer).classify(build(edit=scope("a.py"))).level == "ordinary"
    for wrong in ([], [".json"], [".lua", ".LUA"], ["lua"], [""], ["."], [".lua", ".lua"]):
        refused(changed(("limits", "edit", "file_types"), wrong), "limits.edit.file_types")


def validator_refuses(path):
    try:
        PatchValidator({}).validate(PatchSet((FileChange(path, "create"),)))
    except Denied:
        return True
    return False


def test_shared_path_type_and_length_boundaries():
    longest = "a" * 4092 + ".lua"
    assert may_change(longest) and not validator_refuses(longest)
    for invalid in (None, b"file.py", 1, "", "a" + longest):
        assert not may_change(invalid) and validator_refuses(invalid)


def test_routing_and_the_final_check_agree():
    """Whatever PatchValidator refuses by name is refused before any model starts."""
    assert {"tools", ".github", "org/policy"} <= set(_PROTECTED)
    strange = ("", "/", ".", "..", "a/", "a\0", "a\tb", "a\u200bb", "x" * 4097, "to\u200bols/a.py")
    listed = [p for paths in REFUSED_FOR_ALL.values() for p in paths.split()]
    below = [f"{p}{end}" for p in _PROTECTED for end in ("", "/a.py", "/b/c.lua")]
    seen = set()
    for path in (*strange, *listed, *below, *STEERING_FILES, *ORDINARY_CODE):
        refuses = validator_refuses(path)
        seen.add(refuses)
        assert refuses is not may_change(path), path
        risk = RULES.classify(build(edit=scope(path)))
        assert ("repository" in risk.categories) is refuses, path
        assert not refuses or RULES.route(build(edit=scope(path))).code == "protected_work"
    assert seen == {True, False} and all(map(validator_refuses, below))
    # Compatibility forms that are other files on disk are still no way around it.
    for path in (
        "\uff54ools/a.py",
        "a/\uff0egit/a.py",
        "a/\uff0e\uff0e/a.lua",
        "C\uff1aa.lua",
        "a\uff3cb.lua",
    ):
        assert not validator_refuses(path)
        assert "repository" in RULES.classify(build(edit=scope(path))).categories


def test_no_category_can_lose_its_core():
    """Removing or emptying what covers a category is refused, whatever else is listed."""
    places = [(("limits", "edit", "blocked_paths"), mp._BLOCKED_FLOOR)]
    for category, (names, phrases) in mp._PROTECTED_FLOOR.items():
        place = ("routes", "protected_work", category)
        places += [((*place, "paths"), names), ((*place, "phrases"), phrases)]
    assert set(mp._PROTECTED_FLOOR) == set(mp.PROTECTED) and len(places) == 13
    for path, floor in places:
        listed, label = at(document(), path), re.escape(f"config.{name(path)} must cover ")

        def covers(pattern, entry, words=path[-1] == "phrases"):
            return mp._mentions(entry, [pattern]) if words else mp._touches((entry,), [pattern])

        for entry in floor:
            kept = [pattern for pattern in listed if not covers(pattern, entry)]
            assert kept != listed
            missing = next(e for e in floor if not any(covers(pattern, e) for pattern in kept))
            refused(changed(path, kept), f"^{label}{re.escape(missing)}$")
        refused(changed(path, ["something"]), f"^{label}{re.escape(floor[0])}$")
        # Adding is always possible.
        assert policy(changed(path, [*listed, "something"]))


# --- Permission to use a subscription ---


def test_cloud_choice_keeps_field_presence():
    assert CloudChoice.from_arguments({}) == DEFAULT
    assert CloudChoice.from_arguments({"allow_cloud": True}) == YES
    assert CloudChoice.from_arguments({"allow_cloud": False}) == NO
    for wrong in (None, 1, "true"):
        with pytest.raises(Rejected, match="Invalid arguments"):
            CloudChoice.from_arguments({"allow_cloud": wrong})


def test_children_and_retries_only_lose_permission():
    for child, parent in product((YES, NO, DEFAULT), repeat=2):
        result = child.under(parent)
        assert result.allowed == (child.allowed and parent.allowed)
        assert result.explicit == (result.allowed and parent.explicit)
    grandchild = YES.under(YES.under(NO))
    assert grandchild == NO
    assert RULES.route(build(edit=None, cloud=grandchild)).code == "cloud_denied"


def test_one_consented_fallback():
    for failure in mp.FALLBACK_REASONS:
        for request in (build(cloud=YES), task("design", cloud=YES)):
            decision = RULES.escalate(request, failure, attempts=0)
            assert decision.model is claude(RULES) and decision.slot is None
            assert decision.operation == RULES.route(request).operation
            assert RULES.escalate(request, failure, attempts=1).code == "no_fallback"
            # The default allows a first route, but is not a choice.
            for cloud in (DEFAULT, NO):
                refusal = RULES.escalate(replace(request, cloud=cloud), failure, attempts=0)
                assert refusal.code == "cloud_denied" and "explicit_request" in refusal.offers
            private = replace(request, project=replace(OPEN, local_only=True))
            assert RULES.escalate(private, failure, attempts=0).code == "cloud_denied"


@pytest.mark.parametrize(
    "failure",
    [
        "isolation",
        "authorization",
        "safety",
        "preemption",
        "quota",
        "stop",
        "integrity",
        "accounting",
        "unknown",
        "",
        None,
        ["test"],
    ],
)
def test_other_failures_never_reach_a_subscription(failure):
    assert RULES.escalate(build(cloud=YES), failure, attempts=0).code == "no_fallback"


def test_no_fallback_for_these():
    for request in (ask(cloud=YES), task("review", cloud=YES), build(edit=None, cloud=YES)):
        assert RULES.route(request).allowed
        assert RULES.escalate(request, "test", attempts=0).code == "no_fallback"
    for attempts in (-1, True, None, 0.0, 2):
        assert RULES.escalate(build(cloud=YES), "test", attempts=attempts).code == "no_fallback"
    data = document()
    data["routes"]["small_edit"]["fallback"] = False
    assert policy(data).escalate(build(cloud=YES), "test", attempts=0).code == "no_fallback"


def test_audit_route():
    local, big, auditor = slot(RULES, "code"), claude(RULES), codex(RULES)
    for builder, route in ((local, "small_edit"), (big, "substantial_work")):
        for reported in (builder.model, *builder.aliases):
            decision = RULES.route_audit(build(), reported, route)
            assert decision.model is auditor and decision.feature == "independent_review"
            assert not decision.advisory
    for builder, route in (
        (local.model, "substantial_work"),
        (big.model, "small_edit"),
        (slot(RULES, "fast").model, "small_edit"),
        (auditor.model, "substantial_work"),
        ("unknown", "small_edit"),
        (None, "small_edit"),
    ):
        assert RULES.route_audit(build(), builder, route).code == "pair_denied"
    assert RULES.route_audit(task("review"), local.model, "small_edit").code == "invalid_request"


@pytest.mark.parametrize(
    "operations",
    [s for n in range(4) for s in combinations(sorted(OPERATIONS - {"model_audit"}), n)],
)
def test_an_audit_needs_the_projects_permission(operations):
    """Patch-only, infer-only, empty and every other profile without model_audit."""
    without = replace(OPEN, operations=frozenset(operations))
    allowed = replace(OPEN, operations=frozenset({*operations, "model_audit"}))
    for builder, route in (
        (slot(RULES, "code"), "small_edit"),
        (claude(RULES), "substantial_work"),
    ):
        for cloud, fresh in product((YES, NO, DEFAULT), (None, YES)):
            request = build(project=without, cloud=cloud)
            refusal = RULES.route_audit(request, builder.model, route, fresh=fresh)
            assert refusal.code == "operation_denied" and refusal.model is None
        assert RULES.route_audit(build(project=allowed), builder.model, route).allowed
    # The same permission as for an advisory review, and no replacement for the one to build.
    assert RULES.route(task("review", project=without)).code == "operation_denied"
    assert RULES.route(build(project=without)).allowed == ("model_patch" in operations)


class Lookalike(CloudChoice):
    pass


MALFORMED = [
    *(True, 1, "yes", (), (True, True), {"allowed": True, "explicit": True}, YES.__class__),
    *(CloudChoice(1, 1), CloudChoice("yes", "yes"), CloudChoice(True, 1), CloudChoice(1, True)),
    *(CloudChoice(True, None), CloudChoice([0], [0]), CloudChoice(0, 0), Lookalike(True, True)),
]


@pytest.mark.parametrize("fresh", MALFORMED, ids=repr)
def test_fresh_consent_is_validated_like_the_first(fresh):
    for builder, route in (
        (slot(RULES, "code"), "small_edit"),
        (claude(RULES), "substantial_work"),
    ):
        # Refused even where no renewal would be needed.
        for cloud in (NO, DEFAULT, YES):
            refusal = RULES.route_audit(build(cloud=cloud), builder.model, route, fresh=fresh)
            assert refusal.code == "invalid_request" and refusal.model is None
    assert RULES.route(build(cloud=fresh)).code == "invalid_request"


def test_malformed_consent_never_becomes_real_consent():
    """A child of a malformed choice must not come out with two proper booleans that say yes."""
    wrong = [choice for choice in MALFORMED if type(choice) is CloudChoice]
    assert len(wrong) == 7
    for choice in wrong:
        for result in (choice.under(YES), YES.under(choice), choice.under(choice)):
            assert type(result.allowed) is type(result.explicit) is bool and result == NO


def test_a_local_only_change_needs_a_fresh_explicit_request():
    local = slot(RULES, "code").model
    for fresh in (None, DEFAULT, NO, CloudChoice(False, True)):
        refusal = RULES.route_audit(build(cloud=NO), local, "small_edit", fresh=fresh)
        assert refusal.code == "cloud_denied"
    assert RULES.route_audit(build(cloud=NO), local, "small_edit", fresh=YES).allowed
    private = build(cloud=NO, project=replace(OPEN, local_only=True))
    assert RULES.route_audit(private, local, "small_edit", fresh=YES).code == "cloud_denied"


# --- The audit predicate ---

SCOPES = ("small_edit", "substantial_work")


def test_only_the_two_ordered_pairs_pass():
    """Every ordered pair of catalog rows, for both kinds of change."""
    passed = {
        (built.key, audited.key, scope)
        for built, audited in product(RULES.catalog.values(), repeat=2)
        for scope in SCOPES
        if RULES.independent_audit(
            candidate(route=scope), evidence(RULES, built, audited, candidate(route=scope))
        )
    }
    assert passed == {
        (claude(RULES).key, codex(RULES).key, "substantial_work"),
        (slot(RULES, "code").key, codex(RULES).key, "small_edit"),
    }


def test_aliases_resolve_and_unknown_models_fail():
    subject, built, audited = candidate(), claude(RULES), codex(RULES)

    def passes(builder, auditor):
        return RULES.independent_audit(
            subject,
            evidence(
                RULES,
                builder=replace(execution(built, JOB), model=builder),
                auditor=replace(execution(audited, AUDIT_JOB), model=auditor),
            ),
        )

    for b, a in product((built.model, *built.aliases), (audited.model, *audited.aliases)):
        assert passes(b, a) and passes(f" {b.upper()} ", a)
        assert not passes(a, b) and not passes(b, b) and not passes(a, a)
    assert not passes("unknown", "unknown")
    for unknown in ("unknown", "", " ", None, [], built.key, built.model + "-next"):
        assert not passes(unknown, audited.model) and not passes(built.model, unknown)


def test_the_other_version_of_the_pair_is_gone():
    """Policy 1 let Codex build and Claude audit. That order no longer counts."""
    assert mp.UNVERSIONED_POLICY < RULES.policy_version == 2
    backwards = evidence(RULES, codex(RULES), claude(RULES))
    assert not RULES.independent_audit(candidate(), backwards)
    assert not RULES.independent_audit(candidate(), replace(backwards, policy_version=1))


@pytest.mark.parametrize("field", [f.name for f in fields(mp.Candidate)])
def test_stale_audit(field):
    """An audit of anything but the current change does not count, in either direction."""
    other = dict(
        principal=B,
        project_id="d4" * 16,
        job_id="e5" * 16,
        route="small_edit",
        head_sha=digest("moved")[:40],
    ).get(field, digest("edited"))
    now, before = candidate(**{field: other}), candidate()
    assert RULES.independent_audit(before, evidence(RULES, subject=before))
    assert not RULES.independent_audit(now, evidence(RULES, subject=before))
    assert not RULES.independent_audit(before, evidence(RULES, subject=now))
    for malformed in ("", None, "x", 1):
        broken = candidate(**{field: malformed})
        proof = replace(evidence(RULES), candidate=broken)
        assert not RULES.independent_audit(broken, proof)


@pytest.mark.parametrize(
    "changes",
    [
        dict(policy_version=1),
        dict(policy_version=3),
        dict(policy_version=True),
        dict(policy_digest=digest("another policy")),
        dict(policy_digest=None),
        dict(verdict="fail"),
        dict(verdict="PASS"),
        dict(verdict="approved"),
        dict(verdict=""),
        dict(verdict=True),
        dict(verdict=None),
        dict(read_only=False),
        dict(tests_passed=False),
        dict(prescan_passed=False),
        dict(read_only=1),
        dict(tests_passed="yes"),
        dict(prescan_passed=None),
        dict(builder=None),
        dict(auditor=None),
        dict(candidate=None),
    ],
)
def test_incomplete_evidence(changes):
    proof = evidence(RULES)
    assert RULES.independent_audit(candidate(), proof)
    assert not RULES.independent_audit(candidate(), replace(proof, **changes))


def test_evidence_must_be_the_real_thing():
    proof = evidence(RULES)
    lookalike = type("AuditEvidence", (), vars(proof))()
    names = (claude(RULES).model, codex(RULES).model, "pass")
    for wrong in (None, True, "pass", {}, vars(proof), names, lookalike):
        assert not RULES.independent_audit(candidate(), wrong)
    for wrong in (None, True, vars(candidate()), proof):
        assert not RULES.independent_audit(wrong, proof)


@pytest.mark.parametrize("side", ["builder", "auditor"])
def test_receipts_must_match_the_catalog(side):
    proof = evidence(RULES)
    run = getattr(proof, side)
    job = AUDIT_JOB if side == "builder" else JOB
    for changes in (
        dict(revision="another-revision-2"),
        dict(revision=""),
        dict(revision=None),
        dict(provider="ollama"),
        dict(provider=""),
        # The auditor works in a job of its own, and the builder in the candidate's.
        dict(job_id=job),
        dict(job_id=None),
    ):
        wrong = replace(proof, **{side: replace(run, **changes)})
        assert not RULES.independent_audit(candidate(), wrong), changes


def test_disabling_withdraws_approval():
    small = candidate(route="small_edit")
    data = document()
    data["families"]["local"]["enabled"] = False
    rules = policy(data)
    local = evidence(rules, slot(rules, "code"), subject=small)
    assert not rules.independent_audit(small, local)
    assert rules.independent_audit(candidate(), evidence(rules))
    data["enabled"] = False
    rules = policy(data)
    assert not rules.independent_audit(candidate(), evidence(rules))


def test_a_changed_file_withdraws_approval():
    data = document()
    proof = evidence(policy(data))
    data["limits"]["edit"]["changed_lines"] = 99
    assert policy(data).policy_version == RULES.policy_version
    assert not policy(data).independent_audit(candidate(), proof)


def gate(now=None, proof=None, rules=RULES):
    return AuditGate(lambda: rules, lambda *_: now, lambda *_: proof)


def test_gate_binds_the_lookup_to_the_caller():
    now, proof = candidate(), evidence(RULES)
    assert gate(now, proof).approved(A, PROJECT, JOB) is True
    for caller in ((B, PROJECT, JOB), (A, "d4" * 16, JOB), (A, PROJECT, AUDIT_JOB)):
        assert not gate(now, proof).approved(*caller)
    assert not gate(None, proof).approved(A, PROJECT, JOB)
    assert not gate(now, None).approved(A, PROJECT, JOB)
    calls = []
    watched = AuditGate(
        lambda: RULES, lambda *a: calls.append(a) or now, lambda *a: calls.append(a) or proof
    )
    assert watched.approved(A, PROJECT, JOB) and watched.approved(A, PROJECT, JOB)
    assert calls == [(A, JOB)] * 4


def test_historical_receipts_are_display_only():
    now, proof = candidate(), evidence(RULES)
    shown = gate(now, proof).receipt(A, JOB)
    assert shown == dict(
        policy_version=2,
        builder=claude(RULES).model,
        auditor=codex(RULES).model,
        verdict="pass",
        historical=False,
    )
    for old in (replace(proof, policy_version=1), replace(proof, policy_digest=digest("old"))):
        assert gate(now, old).receipt(A, JOB)["historical"] is True
        assert not gate(now, old).approved(A, PROJECT, JOB)
    unversioned = ("codex", "claude", "pass")
    assert gate(now, unversioned).receipt(A, JOB) == dict(
        policy_version=1, builder="codex", auditor="claude", verdict="pass", historical=True
    )
    assert not gate(now, unversioned).approved(A, PROJECT, JOB)
    for broken in (None, (), ("a", "b"), ("a", "b", None), ("a", "b", "x" * 129), "abc", {}):
        assert gate(now, broken).receipt(A, JOB) is None


def test_a_receipt_belongs_to_the_one_who_asks():
    """A lookup that returns another record must not put it on somebody's page."""
    now, passed = candidate(), evidence(RULES)
    old = replace(passed, policy_version=1)
    for record in (passed, old):
        assert gate(now, record).receipt(A, JOB)["verdict"] == "pass"
        for principal, job in ((B, JOB), (A, AUDIT_JOB), (B, AUDIT_JOB), (None, JOB), (A, None)):
            assert gate(now, record).receipt(principal, job) is None
        # A record about this job with the run of another one is no better.
        mixed = replace(record, builder=replace(record.builder, job_id="e5" * 16))
        assert gate(now, mixed).receipt(A, JOB) is None
    # Plain tuples say nothing about a job. They are shown as history and approve nothing.
    unversioned = gate(now, ("codex", "claude", "pass"))
    assert unversioned.receipt(A, JOB)["historical"] is True
    assert unversioned.receipt("invalid-principal", JOB) is None
    assert unversioned.receipt(A, "") is None
    assert not unversioned.approved(A, PROJECT, JOB)


def test_documents_are_independent():
    """The helpers hand out a new document each time, so no test can affect another."""
    data = document()
    before = deepcopy(data)
    document()["catalog"].clear()
    assert document() == before == data

"""The reviewed model catalog: strict loading, routing, risk and audit rules.

`deploy/kids-harness/config/model-lanes.json` is the only place that names a model. This
module holds the rules that file cannot change: the closed schema, a bound for every limit, a
floor under the protected paths, which provider may fill which role, and the one direction in
which an audit counts. The file can tighten a limit, never loosen it.

Nothing here starts a model, opens a connection or reads a clock. Callers pass in facts from
trusted code. Every refusal is closed: a disabled, unknown or unproven input gets nothing.
"""

import hashlib
import json
import os
import re
import stat
import unicodedata
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from fnmatch import fnmatchcase
from itertools import combinations
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from .contracts import (
    BOOL,
    COUNT,
    DIGEST,
    EDIT_BYTES,
    EDIT_FILES,
    ID,
    MAX_BYTES,
    PRINCIPALS,
    SHA,
    TEXT,
    Rejected,
    _invalid_number,
    _parse_int,
    _unique,
    _valid,
    array,
    choice,
    obj,
    string,
)
from .patch_validator import may_change

SCHEMA_VERSION = 1
# Version 1 was the unversioned rule in WO-8: a Codex builder with a Claude auditor. Its
# receipts carry no version. Version 2 is the pair of rules in `_check_references`.
UNVERSIONED_POLICY = 1
POLICY_VERSION = 2
AWAITING_AUDIT = "awaiting independent audit"

LOCAL = "ollama"
# Subscription providers and the model family behind each one.
CLOUD = MappingProxyType({"claude": "claude", "codex": "gpt"})
SLOTS = ("fast", "code")
FEATURES = (
    "answer",
    "plan",
    "small_edit",
    "advisory_review",
    "substantial_work",
    "independent_review",
)
# The roles each place in the routing table needs. Only Codex may hold "audit".
_SLOT_ROLES = {"fast": {"infer", "plan"}, "code": {"plan", "build", "advise"}}
_PROVIDER_ROLES = {
    LOCAL: {"infer", "plan", "build", "advise"},
    "claude": {"plan", "build", "advise"},
    "codex": {"audit"},
}
# What the local family must be capable of, in the words of the lane runner.
_CAPABILITY = {"answer": "docs", "plan": "docs", "small_edit": "code", "advisory_review": "review"}
PROTECTED = ("authentication", "deployment", "permissions", "secrets", "financial", "policy")
# The only local failures after which a subscription model may try once.
FALLBACK_REASONS = ("quality", "format", "test", "unavailable")
# The only kinds of file that a local model may edit. Data and configuration formats are missing
# on purpose, because most manifests and pipelines are written in them.
EDIT_TYPES = tuple(
    ".c .cpp .cs .css .gd .glsl .go .h .hpp .html .java .js .jsx .kt .lua .luau .md .mjs .py .rs "
    ".scss .swift .ts .tsx".split()
)
# What the patterns of every file must catch, whatever else they catch. A file can add to a
# category but cannot leave one open by mistake.
_BLOCKED_FLOOR = tuple(
    "package.json package-lock.json yarn.lock node_modules pyproject.toml setup.py requirements.txt "
    "Gemfile Cargo.toml go.mod pom.xml build.gradle.kts Package.swift Podfile wally.toml Makefile "
    "Jenkinsfile .gitlab-ci.yml .circleci .husky vite.config.ts run.sh build.rs noxfile.py "
    "gulpfile.js conanfile.py".split()
)
_PROTECTED_FLOOR = MappingProxyType(
    {
        "authentication": (("auth.py", "UserAuth.ts", "login.js", "password.py"), ("login",)),
        "deployment": ((".github", "deploy.py", "Dockerfile", "main.tf"), ("deploy",)),
        "permissions": (("permissions.py", "firestore.rules"), ("permissions",)),
        "secrets": ((".env", "server.pem", "secrets.py", "credentials.js"), ("api key",)),
        "financial": (("payment.py", "billing.ts", "purchases.lua"), ("payment",)),
        "policy": (("policy.py", "AGENTS.md", "CLAUDE.md", "CODEOWNERS"), ("policy",)),
    }
)


class PolicyError(Exception):
    """The message names a field and never repeats a configured value."""


def _expect(ok: bool, message: str) -> None:
    if not ok:
        raise PolicyError(message)


# --- Schema. `model-lanes.schema.json` is this structure, written out for reviewers. ---


def _at_most(limit: int, minimum: int = 1) -> dict:
    return {"type": "integer", "minimum": minimum, "maximum": limit}


def _at_least(limit: int, maximum: int = 100_000) -> dict:
    return {"type": "integer", "minimum": limit, "maximum": maximum}


def _exactly(value: int) -> dict:
    return _at_most(value, value)


def _note(rule: dict, text: str) -> dict:
    """Explain a field in the written schema, because JSON has no comments."""
    return rule | {"description": text}


def _list(items: dict, minimum: int, maximum: int) -> dict:
    return array(items, minimum, maximum) | {"uniqueItems": True}


def _table(pattern: str, row: dict) -> dict:
    return {
        "type": "object",
        "propertyNames": {"pattern": pattern},
        "additionalProperties": row,
        "required": [],
    }


def _pin(pattern: str, limit: int) -> dict:
    """A reviewed identity. Null means that nobody has approved one yet."""
    return {"type": ["string", "null"], "minLength": 1, "maxLength": limit, "pattern": pattern}


_KEY = r"^[a-z][a-z0-9-]{0,39}$"
# A digest of one repeated digit is a placeholder, not evidence.
_SHA256 = r"^sha256:(?!(.)\1{63}$)[0-9a-f]{64}$"
_FILE_DIGEST = _pin(_SHA256, 71)
_REFERENCE = string(40, pattern=_KEY)
_LOOPBACK = string(15, pattern=r"^127\.0\.0\.1:[1-9][0-9]{3,4}$")
_GLOB = string(64, pattern=r"^[a-z0-9._*!\[\]-]+$")
_PHRASE = r"^[a-z0-9]+( [a-z0-9]+)*$"
# 32 zeros mark a prompt without a project in the private records. They, and any other repeated
# digit, are no project that somebody set up.
_SCRATCH = r"^(?!(.)\1{31}$)[0-9a-f]{32}$"
# Words for a name that may point to another model tomorrow.
_MOVING = r"latest|stable|preview|nightly|current|default|beta|main|next"
_SNAPSHOT = r"-(20[0-9]{2})(-?)([0-9]{2})\2([0-9]{2})"


def _profile(memory: int, vcpus: int, inference: int, context: int, output: int, active: int):
    return obj(
        memory_gib=_at_most(memory),
        vcpus=_at_most(vcpus),
        inference_memory_gib=_at_most(inference),
        swap_gib=_exactly(0),
        context_tokens=_at_most(context),
        output_tokens=_at_most(output),
        margin_tokens=_at_least(128),
        active_seconds=_at_most(active),
    )


_MODEL = obj(
    ("local",),
    provider=choice(LOCAL, *CLOUD),
    model=string(64, pattern=r"^[a-z0-9][a-z0-9._-]*(:[a-z0-9][a-z0-9._-]*)?$"),
    aliases=_list(string(64, pattern=r"^[a-z0-9][a-z0-9._:-]*$"), 0, 8),
    family=string(32, pattern=r"^[a-z][a-z0-9]*$"),
    roles=_list(choice("infer", "plan", "build", "advise", "audit"), 1, 4),
    revision=_note(
        _pin(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$", 128),
        "Local models require a full manifest digest. Subscription revisions accept a full "
        "sha256 digest, a versioned canonical ID, or the canonical ID followed by -YYYYMMDD "
        "or -YYYY-MM-DD (2000–2099). Subscription use requires separate provider confirmation "
        "of the exact immutable revision for this policy digest.",
    ),
    local=obj(
        quantization=string(32, pattern=r"^[A-Z0-9][A-Z0-9_]*$"),
        tokenizer_digest=_FILE_DIGEST,
        template_digest=_FILE_DIGEST,
        expected_size_bytes=_at_most(10**12),
        profile=choice(*SLOTS),
        thinking=choice("off", "unsupported"),
    ),
)

_BINDINGS = {
    principal: obj(
        # The lane binding of this name pins the UID, the sockets and the project registry.
        lane_id=choice(f"kids-{principal}"),
        uid_pin=choice(f"uids.{principal}"),
        scratch_project_id=_pin(_SCRATCH, 32),
        worker_profile_digest=_FILE_DIGEST,
        test_profile_digest=_FILE_DIGEST,
        features=_list(choice(*FEATURES), 0, len(FEATURES)),
    )
    for principal in PRINCIPALS
}

SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Kids harness model lanes",
    "description": (
        "Generated from SCHEMA in muse_broker/model_policy.py, whose loader also checks the rules "
        "that span several fields. Bounds are ceilings or floors: a file may only be stricter. "
        "A null pin is not approved yet, and a file with one cannot be enabled."
    ),
} | obj(
    schema_version=_exactly(SCHEMA_VERSION),
    policy_version=_note(_exactly(POLICY_VERSION), "The audit rule that this file follows."),
    enabled=_note(BOOL, "Without it nothing is routed and no audit counts. Needs every pin."),
    families=obj(
        local=obj(
            enabled=BOOL,
            model=_note(_REFERENCE, "The code slot's catalog key. Never a model name."),
            cap=_exactly(1),
            cost_rank=_at_most(100),
            capabilities=_list(choice("code", "docs", "lint", "review"), 0, 4),
            slots=obj(**dict.fromkeys(SLOTS, _REFERENCE)),
        )
    ),
    catalog=_table(_KEY, _MODEL),
    transport=obj(
        guest_authority=_LOOPBACK,
        chat_path=choice("/api/chat"),
        vsock_port=_at_least(1024, 65535),
        guest_image_digest=_FILE_DIGEST,
        launcher_digest=_FILE_DIGEST,
        host_monitor_authority=_note(choice("127.0.0.1:11434"), "Watched only, never used."),
        cloud_adapters=obj(**dict.fromkeys(CLOUD, choice("subscription"))),
    ),
    limits=obj(
        frame_bytes=_at_most(MAX_BYTES),
        ask_wait_seconds=_at_most(2),
        edit=obj(
            files=_at_most(EDIT_FILES),
            replacement_bytes=_at_most(EDIT_BYTES),
            changed_lines=_at_most(100),
            file_types=_note(
                _list(choice(*EDIT_TYPES), 1, len(EDIT_TYPES)),
                "The only files that a local model may edit. A file can drop a type, never add one.",
            ),
            blocked_paths=_note(
                _list(_GLOB, 1, 128),
                "Dependencies and automation, also among those types. A local model never edits them.",
            ),
        ),
        exposure=obj(
            poll_seconds=_at_most(2), max_age_seconds=_at_most(5), check_seconds=_at_most(60)
        ),
        runtime=obj(
            leases=_exactly(1),
            loaded_models=_exactly(1),
            parallel_requests=_exactly(1),
            queued_requests=_exactly(1),
            keep_alive_seconds=_exactly(0),
            no_cloud={"type": "boolean", "const": True},
        ),
        profiles=obj(
            fast=_profile(12, 4, 8, 4096, 512, 60), code=_profile(40, 8, 32, 16384, 2048, 240)
        ),
        host=obj(
            reserved_memory_gib=_at_least(48),
            available_memory_gib=_note(_at_least(64), "Left over after the reservation."),
            memory_pressure=choice("normal"),
            sample_seconds=_at_most(1),
        ),
        disk=obj(
            free_gib=_note(_at_least(150), "Left over after every outstanding reservation."),
            guest_base_gib=_at_least(8),
            scratch_gib=_at_least(12),
            reservation_gib=_at_least(61),
        ),
        load=obj(
            average_minutes=_exactly(5),
            block_at=_note(_at_most(54), "Work stops at this load average, not only above it."),
            resume_below=_note(_at_most(50), "Work resumes below this value, not at it."),
            healthy_samples=_at_least(2),
            sample_gap_seconds=_at_least(10),
        ),
        deadlines=obj(
            queue_seconds=_at_most(120),
            boot_seconds=_at_most(20),
            connect_seconds=_at_most(2),
            teardown_seconds=_exactly(5),
            test_seconds=_at_most(60),
        ),
        fairness=obj(
            running_per_principal=_exactly(1),
            queued_per_principal=_at_most(10),
            entries_per_job=_exactly(1),
        ),
        priority=obj(feed_max_age_seconds=_at_most(5), teardown_seconds=_at_most(5)),
        stop=obj(lockdown_seconds=_at_most(10), accounting_failures=_at_most(3)),
        usage=obj(
            local_minutes_per_day=_at_most(30),
            local_minutes_per_week=_at_most(120),
            cloud_user_week_bps=_at_most(3000),
            cloud_stop_bps=_note(
                _at_most(8500), "Current or projected subscription use at this value is refused."
            ),
            pause_all_bps=_at_most(9000),
        ),
    ),
    routes=obj(
        answer=obj(slot=choice("fast"), fallback={"type": "boolean", "const": False}),
        plan=obj(text_slot=choice("fast"), code_slot=choice("code"), fallback=BOOL),
        small_edit=obj(slot=choice("code"), fallback=BOOL),
        advisory_review=obj(slot=choice("code"), fallback={"type": "boolean", "const": False}),
        substantial_work=obj(model=_REFERENCE),
        independent_review=obj(model=_REFERENCE),
        fallback=obj(
            model=_REFERENCE,
            attempts=_exactly(1),
            on=_list(choice(*FALLBACK_REASONS), 0, len(FALLBACK_REASONS)),
        ),
        # Refused for every provider. Paths match one path component at a time. Phrases match
        # whole words of the request and can only ever raise the risk. Every category has a
        # floor in _PROTECTED_FLOOR, and may_change adds the paths that no change may touch.
        protected_work=obj(
            **dict.fromkeys(
                PROTECTED,
                obj(paths=_list(_GLOB, 1, 64), phrases=_list(string(64, pattern=_PHRASE), 1, 64)),
            )
        ),
    ),
    audit_pairs=_list(
        obj(
            builder=_REFERENCE,
            auditor=_REFERENCE,
            scope=choice("small_edit", "substantial_work"),
        ),
        2,
        2,
    ),
    bindings=obj(**_BINDINGS),
)


def _check(value: object, schema: dict, path: str) -> None:
    """Report the first field that breaks the schema by name, without its value."""
    kind = schema["type"]
    if kind == "object":
        if type(value) is not dict:
            raise PolicyError(f"{path} must be an object")
        known = schema.get("properties", {})
        for key, item in value.items():
            rule = known.get(key, schema["additionalProperties"])
            _expect(rule is not False, f"{path} has an unknown field")
            if key not in known:
                _expect(
                    re.fullmatch(schema["propertyNames"]["pattern"], key) is not None,
                    f"{path} has a malformed key",
                )
            _check(item, rule, f"{path}.{key}")
        for key in schema["required"]:
            _expect(key in value, f"{path}.{key} is missing")
    elif kind == "array":
        if type(value) is not list:
            raise PolicyError(f"{path} must be a list")
        for index, item in enumerate(value):
            _check(item, schema["items"], f"{path}[{index}]")
        _expect(_valid(value, schema), f"{path} has the wrong number of entries")
        _expect(all(a != b for a, b in combinations(value, 2)), f"{path} must not repeat an entry")
    elif value is None and "null" in kind:
        return
    else:
        leaf = schema | {"type": "string"} if "null" in kind else schema
        fixed = schema.get("const", value)
        _expect(_valid(value, leaf) and value == fixed, f"{path} is outside the reviewed bounds")


# --- Typed view of a checked file ---


@dataclass(frozen=True)
class Model:
    """One catalog row."""

    key: str
    provider: str
    model: str
    aliases: tuple[str, ...]
    family: str
    roles: tuple[str, ...]
    revision: str | None
    local: Mapping[str, Any] | None


def _freeze(value: Any) -> Any:
    if type(value) is dict:
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if type(value) is list:
        return tuple(_freeze(item) for item in value)
    return value


def _names_one_version(model: str, revision: str) -> bool:
    """Check the revision's form only. Provider verification is a separate requirement."""
    if re.search(_MOVING, model) or not revision.startswith(model):
        return False
    if revision == model:
        return re.search("[0-9]", model) is not None
    snapshot = re.fullmatch(_SNAPSHOT, revision[len(model) :])
    if not snapshot:
        return False
    year, _, month, day = snapshot.groups()
    try:
        date(int(year), int(month), int(day))
    except ValueError:
        return False
    return True


def _catalog(rows: Mapping[str, Any]) -> dict[str, Model]:
    """Reject every row whose name, family or source could be mistaken for another one."""
    catalog = {key: Model(key, **{"local": None, **row}) for key, row in rows.items()}
    # One name, one row. The words for the local family and its slots belong to no row.
    names = dict.fromkeys(("local", *SLOTS), "")
    for key, row in catalog.items():
        path = f"config.catalog.{key}"
        local = row.provider == LOCAL
        _expect(local == (row.local is not None), f"{path}.local belongs to local models only")
        _expect(
            set(row.roles) <= _PROVIDER_ROLES[row.provider],
            f"{path}.roles has a role that this provider may not hold",
        )
        for name in (row.model, *row.aliases):
            # Ollama runs a "cloud" tag on its own servers.
            _expect(
                re.search(r"(^|[._:-])cloud($|[._:-])", name) is None,
                f"{path} names a hosted copy of a model",
            )
            # It also reads a missing tag as "latest".
            tag = name.partition(":")[2]
            _expect(bool(tag) == local, f"{path} needs a tag in local names, and only there")
            _expect(tag != "latest", f"{path} names a tag that moves")
        if row.revision is not None:
            _expect(
                re.fullmatch(_SHA256, row.revision) is not None
                or (not local and _names_one_version(row.model, row.revision)),
                f"{path}.revision is not an immutable identity",
            )
            _expect(row.revision not in row.aliases, f"{path}.revision must not be an alias")
        # The family must show in the model's own name, and no second one may.
        _expect(
            row.family in row.model and CLOUD.get(row.provider, row.family) == row.family,
            f"{path}.family does not fit the model",
        )
        for other in catalog.values():
            _expect(
                other.family == row.family or other.family not in row.model,
                f"{path}.family is ambiguous",
            )
            # "claude" may name a model only while it can mean just one of them.
            _expect(
                other.key == key or not {other.provider, other.family} & set(row.aliases),
                f"{path}.aliases has a name that fits several models",
            )
        for name in (key, row.model, *row.aliases, row.revision):
            _expect(
                name is None or names.setdefault(name.lower(), key) == key,
                f"{path} shares a name or revision with something else",
            )
        _expect(row.model not in row.aliases, f"{path}.aliases repeats the model")
    return catalog


def _check_limits(limits: Mapping[str, Any], catalog: Mapping[str, Model]) -> None:
    deadlines, load, usage = limits["deadlines"], limits["load"], limits["usage"]
    for slot, profile in limits["profiles"].items():
        path = f"config.limits.profiles.{slot}"
        _expect(
            profile["output_tokens"] + profile["margin_tokens"] < profile["context_tokens"],
            f"{path}.context_tokens leaves no room for a request",
        )
        _expect(
            profile["inference_memory_gib"] < profile["memory_gib"],
            f"{path}.inference_memory_gib must be less than the guest has",
        )
        overhead = sum(deadlines[f"{step}_seconds"] for step in ("boot", "connect", "teardown"))
        _expect(
            overhead < profile["active_seconds"] <= usage["local_minutes_per_day"] * 60,
            f"{path}.active_seconds must exceed startup and teardown and fit the daily allowance",
        )
    _expect(
        load["resume_below"] < load["block_at"], "config.limits.load.resume_below must be lower"
    )
    _expect(
        limits["exposure"]["poll_seconds"] < limits["exposure"]["max_age_seconds"],
        "config.limits.exposure.poll_seconds must be lower than the accepted age",
    )
    _expect(
        usage["local_minutes_per_day"] <= usage["local_minutes_per_week"],
        "config.limits.usage.local_minutes_per_day exceeds the week",
    )
    _expect(
        usage["cloud_user_week_bps"] <= usage["cloud_stop_bps"] < usage["pause_all_bps"],
        "config.limits.usage needs user cap, subscription stop and pause in rising order",
    )
    # One staged copy and one immutable image of every model, next to the guest itself.
    disk = limits["disk"]
    sizes = sum(row.local["expected_size_bytes"] for row in catalog.values() if row.local)
    _expect(
        2 * sizes + (disk["guest_base_gib"] + disk["scratch_gib"]) * 2**30
        <= disk["reservation_gib"] * 2**30,
        "config.limits.disk.reservation_gib does not cover the catalog",
    )


def _check_floor(data: Mapping[str, Any]) -> None:
    path = "config.limits.edit.blocked_paths"
    for name in _BLOCKED_FLOOR:
        _expect(
            _touches((name,), data["limits"]["edit"]["blocked_paths"]), f"{path} must cover {name}"
        )
    for category, (names, phrases) in _PROTECTED_FLOOR.items():
        path = f"config.routes.protected_work.{category}"
        rule = data["routes"]["protected_work"][category]
        for name in names:
            _expect(_touches((name,), rule["paths"]), f"{path}.paths must cover {name}")
        for phrase in phrases:
            _expect(_mentions(phrase, rule["phrases"]), f"{path}.phrases must cover {phrase}")


def _check_references(data: Mapping[str, Any], catalog: Mapping[str, Model]) -> None:
    def need(key: str, path: str, provider: str, roles: set[str]) -> None:
        found = catalog.get(key)
        _expect(
            found is not None and found.provider == provider and roles <= set(found.roles),
            f"{path} must reference a {provider} model with the role it needs",
        )

    local, routes = data["families"]["local"], data["routes"]
    for slot in SLOTS:
        path, key = f"config.families.local.slots.{slot}", local["slots"][slot]
        need(key, path, LOCAL, _SLOT_ROLES[slot])
        _expect(catalog[key].local["profile"] == slot, f"{path} has another profile")
    _expect(
        local["model"] == local["slots"]["code"],
        "config.families.local.model must reference the code slot's model",
    )
    builder, auditor = routes["substantial_work"]["model"], routes["independent_review"]["model"]
    need(builder, "config.routes.substantial_work.model", "claude", {"plan", "build", "advise"})
    need(auditor, "config.routes.independent_review.model", "codex", {"audit"})
    _expect(
        routes["fallback"]["model"] == builder,
        "config.routes.fallback.model must be the model for substantial work",
    )
    # The whole rule of policy version 2. Order matters, and there is no third pair.
    _expect(
        {(pair["builder"], pair["auditor"], pair["scope"]) for pair in data["audit_pairs"]}
        == {
            (builder, auditor, "substantial_work"),
            (local["slots"]["code"], auditor, "small_edit"),
        },
        "config.audit_pairs must be Claude to Codex for substantial work and the local code "
        "slot to Codex for small edits",
    )
    for index, pair in enumerate(data["audit_pairs"]):
        _expect(
            catalog[pair["builder"]].family != catalog[pair["auditor"]].family,
            f"config.audit_pairs[{index}] has one model family on both sides",
        )


def _unapproved(data: Mapping[str, Any]) -> tuple[str, ...]:
    """Every null in a checked file is a pin that is still missing."""
    found = []

    def walk(value: Any, path: str) -> None:
        if value is None:
            found.append(path)
        elif type(value) is dict:
            for key, item in value.items():
                walk(item, f"{path}.{key}")

    walk(data, "config")
    return tuple(found)


# --- What callers ask, and what they get back ---


@dataclass(frozen=True)
class CloudChoice:
    """Whether subscription models are allowed, and whether the person said so themselves."""

    allowed: bool
    explicit: bool

    @classmethod
    def from_arguments(cls, arguments: Mapping[str, object]) -> "CloudChoice":
        """Read raw tool arguments, before defaults hide whether the field was present."""
        if "allow_cloud" not in arguments:
            return cls(True, False)
        value = arguments["allow_cloud"]
        if type(value) is not bool:
            raise Rejected("invalid_arguments")
        return cls(value, value)

    def under(self, parent: "CloudChoice") -> "CloudChoice":
        """A retry or child can only lose permission. The first request alone is explicit.

        A malformed choice permits nothing, so it cannot come out of here as a proper one.
        """
        valid = _valid_choice(self) and _valid_choice(parent)
        allowed = valid and self.allowed and parent.allowed
        return CloudChoice(allowed, allowed and parent.explicit)


@dataclass(frozen=True)
class ProjectProfile:
    """The approved registry entry of one project."""

    operations: frozenset[str]
    low_risk: bool = False
    local_only: bool = True


@dataclass(frozen=True)
class EditScope:
    """What a build would touch, as resolved by the trusted repository adapter."""

    paths: tuple[str, ...]
    replacement_bytes: int
    changed_lines: int


@dataclass(frozen=True)
class WorkRequest:
    """Facts from trusted code, except for the prompt, which can only raise the risk."""

    principal: str
    tool: str
    project: ProjectProfile
    cloud: CloudChoice
    context_tokens: int
    kind: str | None = None
    code_context: bool = False
    # None means that the scope is unclear.
    edit: EditScope | None = None
    prompt: str = field(default="", repr=False)


@dataclass(frozen=True)
class Risk:
    level: Literal["low", "ordinary", "protected"]
    # From PROTECTED, or "repository" for a path that no change may touch.
    categories: tuple[str, ...] = ()


Refusal = Literal[
    "disabled",
    "invalid_request",
    "not_eligible",
    "operation_denied",
    "protected_work",
    "too_large",
    "cloud_denied",
    "unverified",
    "no_fallback",
    "pair_denied",
]


@dataclass(frozen=True)
class RouteDecision:
    """Either a refusal with what may be offered instead, or exactly one destination."""

    code: Refusal | None = None
    offers: tuple[str, ...] = ()
    feature: str = ""
    operation: str = ""
    model: Model | None = None
    slot: str | None = None

    @property
    def allowed(self) -> bool:
        return self.code is None

    @property
    def destination(self) -> str:
        """Shown to the person before anything is submitted."""
        if self.model is None:
            return "none"
        return "this computer" if self.slot else f"{self.model.provider} subscription"

    @property
    def advisory(self) -> bool:
        return self.operation == "model_audit" and self.feature != "independent_review"

    @property
    def needs_audit(self) -> bool:
        return self.operation == "model_patch"


@dataclass(frozen=True)
class Execution:
    """A trusted receipt of the model that really ran."""

    job_id: str
    provider: str
    model: str
    revision: str


@dataclass(frozen=True)
class ProviderProof:
    """What a trusted adapter learned from the provider itself about one subscription model.

    `model` and `revision` are what the provider reported, never what was requested or
    configured. `immutable` is true only if the provider guarantees that this revision will
    never mean another model. The adapters are a later slice, so only tests create one today.
    """

    policy_digest: str
    provider: str
    model: str
    revision: str
    immutable: bool


@dataclass(frozen=True)
class Candidate:
    """One exact change. Any edit, rebase or new head makes it a different candidate."""

    principal: str
    project_id: str
    job_id: str
    route: str
    base_digest: str
    candidate_digest: str
    tree_digest: str
    head_sha: str


@dataclass(frozen=True)
class AuditEvidence:
    """What the trusted audit store recorded for one candidate."""

    policy_version: int
    policy_digest: str
    candidate: Candidate
    builder: Execution
    auditor: Execution
    verdict: str
    read_only: bool
    tests_passed: bool
    prescan_passed: bool


_RUN = obj(job_id=ID, provider=TEXT, model=TEXT, revision=string(128))
_PROOF = obj(policy_digest=DIGEST, provider=TEXT, model=TEXT, revision=string(128), immutable=BOOL)
_CANDIDATE = obj(
    principal=choice(*PRINCIPALS),
    project_id=ID,
    job_id=ID,
    route=choice("small_edit", "substantial_work"),
    base_digest=DIGEST,
    candidate_digest=DIGEST,
    tree_digest=DIGEST,
    head_sha=SHA,
)
_EVIDENCE = obj(
    policy_version=COUNT,
    policy_digest=DIGEST,
    candidate=_CANDIDATE,
    builder=_RUN,
    auditor=_RUN,
    verdict=TEXT,
    read_only=BOOL,
    tests_passed=BOOL,
    prescan_passed=BOOL,
)
_REQUEST = obj(
    ("kind",),
    principal=choice(*PRINCIPALS),
    tool=choice("ask", "start_task"),
    kind=choice("design", "build", "research", "review"),
    context_tokens=COUNT,
    code_context=BOOL,
    prompt=string(20000, 0),
)


def _valid_choice(choice: object) -> bool:
    return type(choice) is CloudChoice and type(choice.allowed) is type(choice.explicit) is bool


def _valid_request(request: object) -> bool:
    if type(request) is not WorkRequest:
        return False
    fields = {k: v for k, v in vars(request).items() if k in _REQUEST["properties"]}
    if request.kind is None:
        del fields["kind"]
    project, cloud, edit = request.project, request.cloud, request.edit
    return (
        _valid(fields, _REQUEST)
        and (request.kind is None) == (request.tool == "ask")
        and type(project) is ProjectProfile
        and type(project.operations) is frozenset
        and type(project.low_risk) is type(project.local_only) is bool
        and _valid_choice(cloud)
        and (
            edit is None
            or type(edit) is EditScope
            and type(edit.paths) is tuple
            and all(type(path) is str for path in edit.paths)
            and _valid(edit.replacement_bytes, COUNT)
            and _valid(edit.changed_lines, COUNT)
        )
    )


def _valid_evidence(evidence: object) -> bool:
    if (
        type(evidence) is not AuditEvidence
        or type(evidence.candidate) is not Candidate
        or type(evidence.builder) is not Execution
        or type(evidence.auditor) is not Execution
    ):
        return False
    nested = {name: vars(getattr(evidence, name)) for name in ("candidate", "builder", "auditor")}
    return _valid(vars(evidence) | nested, _EVIDENCE)


def _words(text: str) -> str:
    """Lower case, plain forms, and a single space for every run of spaces, `_` or `-`."""
    return " ".join(re.split(r"[\s_-]+", unicodedata.normalize("NFKC", text).casefold()))


def _mentions(text: str, phrases: Collection[str]) -> bool:
    return any(re.search(rf"(?<!\w){phrase}(?!\w)", text) for phrase in phrases)


def _parts(path: str) -> list[str]:
    return re.split(r"[/\\]", unicodedata.normalize("NFKC", path).casefold())


def _touches(paths: tuple[str, ...], globs: Collection[str]) -> bool:
    return any(fnmatchcase(part, glob) for path in paths for part in _parts(path) for glob in globs)


@dataclass(frozen=True)
class ModelPolicy:
    """Build one with parse_policy or load_policy, which do all the checking."""

    policy_version: int
    digest: str
    enabled: bool
    local: Mapping[str, Any]
    catalog: Mapping[str, Model]
    transport: Mapping[str, Any]
    limits: Mapping[str, Any]
    routes: Mapping[str, Any]
    audit_pairs: tuple[Mapping[str, Any], ...]
    bindings: Mapping[str, Mapping[str, Any]]
    # Fields that still need an approved value before the file can be enabled.
    unapproved: tuple[str, ...]
    # Catalog keys of the subscription models that `verify` has opened. Loading opens none.
    verified: frozenset[str] = frozenset()

    def resolve(self, name: object) -> Model | None:
        """The one catalog row with this model ID or alias. Anything else is unknown."""
        # Some other letters become ASCII in lower case, so refuse them first.
        if type(name) is not str or not name.isascii():
            return None
        name = name.strip().lower()
        rows = (row for row in self.catalog.values() if name in (row.model, *row.aliases))
        return next(rows, None)

    def verify(self, *proofs: object) -> "ModelPolicy":
        """Open the subscription models whose exact identity their provider has confirmed.

        Loading checks only the form of a revision, and that proves nothing about the model
        behind it. Until this succeeds nothing is sent to that model, and no audit that it
        built or reviewed counts. Nothing is remembered, so every start begins closed.
        """
        opened = set()
        for proof in proofs:
            _expect(
                type(proof) is ProviderProof and _valid(vars(proof), _PROOF),
                "a provider proof is malformed",
            )
            reported = (proof.provider, proof.model, proof.revision)
            keys = {
                row.key
                for row in self.catalog.values()
                if row.local is None and (row.provider, row.model, row.revision) == reported
            }
            _expect(
                bool(keys) and proof.immutable and proof.policy_digest == self.digest,
                "a provider proof does not confirm this catalog",
            )
            opened |= keys
        return replace(self, verified=self.verified | opened)

    def _identified(self, model: Model) -> bool:
        """A manifest digest identifies itself. A subscription model needs its provider's word."""
        return model.local is not None or model.key in self.verified

    def restrict(self, features: Mapping[str, Collection[str]]) -> "ModelPolicy":
        """Apply an installation's choice. It can drop features, never add one."""
        bindings = {}
        for principal, binding in self.bindings.items():
            chosen = set(features.get(principal, ()))
            _expect(chosen <= set(binding["features"]), "an installation cannot add a feature")
            kept = tuple(name for name in binding["features"] if name in chosen)
            bindings[principal] = MappingProxyType({**binding, "features": kept})
        _expect(features.keys() <= bindings.keys(), "an installation cannot add a principal")
        return replace(self, bindings=MappingProxyType(bindings))

    def classify(self, request: WorkRequest) -> Risk:
        """Protected work changes something sensitive. Questions, plans and reviews do not.

        The phrases catch a request early and are no security boundary. Before a change is
        applied, ask again with its final paths, and then ask PatchValidator. The category
        "repository" stands for a path that PatchValidator refuses for everybody.
        """
        if request.kind != "build":
            return Risk("low")
        text = _words(request.prompt)
        paths = request.edit.paths if request.edit else ()
        categories = tuple(
            category
            for category, rule in self.routes["protected_work"].items()
            if _touches(paths, rule["paths"]) or _mentions(text, rule["phrases"])
        )
        # The final change will face the same rule, so nobody should start on it.
        if any(
            not may_change(path) or not may_change(unicodedata.normalize("NFKC", path))
            for path in paths
        ):
            categories += ("repository",)
        if categories:
            return Risk("protected", categories)
        return Risk("low" if self._small(request) else "ordinary")

    def _small(self, request: WorkRequest) -> bool:
        edit, limits = request.edit, self.limits["edit"]
        return (
            request.project.low_risk
            and edit is not None
            and 0 < len(edit.paths) <= limits["files"]
            and len(set(edit.paths)) == len(edit.paths)
            and edit.replacement_bytes <= limits["replacement_bytes"]
            and edit.changed_lines <= limits["changed_lines"]
            and all(_parts(path)[-1].endswith(limits["file_types"]) for path in edit.paths)
            and not _touches(edit.paths, limits["blocked_paths"])
        )

    def _fits(self, slot: str, tokens: int) -> bool:
        profile = self.limits["profiles"][slot]
        spare = profile["context_tokens"] - profile["output_tokens"] - profile["margin_tokens"]
        return tokens <= spare

    def _local(self, feature: str, operation: str, slot: str) -> RouteDecision:
        if not self.local["enabled"]:
            return RouteDecision("disabled")
        if _CAPABILITY[feature] not in self.local["capabilities"]:
            return RouteDecision("not_eligible")
        model = self.catalog[self.local["slots"][slot]]
        return RouteDecision(feature=feature, operation=operation, model=model, slot=slot)

    def _cloud(self, request: WorkRequest, operation: str) -> RouteDecision:
        if "substantial_work" not in self.bindings[request.principal]["features"]:
            return RouteDecision("not_eligible")
        if request.project.local_only or not request.cloud.allowed:
            plan = ("local_plan",) if operation == "model_patch" else ()
            return RouteDecision("cloud_denied", (*plan, "smaller_request"))
        model = self.catalog[self.routes["substantial_work"]["model"]]
        if not self._identified(model):
            return RouteDecision("unverified")
        return RouteDecision(feature="substantial_work", operation=operation, model=model)

    def route(self, request: WorkRequest) -> RouteDecision:
        """The first destination for a request. Equal facts always give an equal answer.

        Every local slot that may do the work is tried first, in order of preference and each
        against its own limits. So tightening one slot never sends work to a subscription that
        another permitted slot can still do.
        """
        if not self.enabled:
            return RouteDecision("disabled")
        if not _valid_request(request):
            return RouteDecision("invalid_request")
        feature, operation = {
            None: ("answer", "model_infer"),
            "design": ("plan", "model_plan"),
            "research": ("plan", "model_plan"),
            "review": ("advisory_review", "model_audit"),
            "build": ("small_edit", "model_patch"),
        }[request.kind]
        if operation not in request.project.operations:
            return RouteDecision("operation_denied")
        risk = self.classify(request)
        if risk.level == "protected":
            return RouteDecision("protected_work")
        tokens = request.context_tokens
        if feature == "small_edit" and not (risk.level == "low" and self._fits("code", tokens)):
            feature = "substantial_work"
        if feature not in self.bindings[request.principal]["features"]:
            return RouteDecision("not_eligible")
        if feature == "answer":
            # A question never leaves this computer and never moves to the larger model.
            if not self._fits("fast", tokens):
                return RouteDecision("too_large", ("scoped_task",))
            return self._local(feature, operation, "fast")
        if feature != "substantial_work":
            # Only a plan from simple text may use the fast slot.
            simple = feature == "plan" and not request.code_context
            for slot in ("fast", "code") if simple else ("code",):
                if self._fits(slot, tokens):
                    return self._local(feature, operation, slot)
        return self._cloud(request, operation)

    def escalate(self, request: WorkRequest, failure: str, *, attempts: int) -> RouteDecision:
        """The one consented subscription attempt after a local one, from the original request.

        `attempts` counts the earlier ones. Any failure that is not listed stays local, and so
        does one this version does not know.
        """
        first = self.route(request)
        if not first.allowed:
            return first
        rule = self.routes["fallback"]
        if (
            first.slot is None
            or not self.routes[first.feature]["fallback"]
            or failure not in rule["on"]
            or type(attempts) is not int
            or not 0 <= attempts < rule["attempts"]
        ):
            return RouteDecision("no_fallback")
        if not request.cloud.explicit:
            return RouteDecision("cloud_denied", ("explicit_request", "smaller_request"))
        return self._cloud(request, first.operation)

    def route_audit(
        self, request: WorkRequest, builder: str, route: str, *, fresh: CloudChoice | None = None
    ) -> RouteDecision:
        """Where a built change goes for the review that can approve it.

        The project must allow audits, and the installation must allow both this kind of change
        and its review. A change that began local-only also needs a fresh request that explicitly
        allows sending it.
        """
        if not self.enabled:
            return RouteDecision("disabled")
        if not _valid_request(request) or request.kind != "build":
            return RouteDecision("invalid_request")
        if fresh is not None and not _valid_choice(fresh):
            return RouteDecision("invalid_request")
        if "model_audit" not in request.project.operations:
            return RouteDecision("operation_denied")
        if self.classify(request).level == "protected":
            return RouteDecision("protected_work")
        row = self.resolve(builder)
        auditor = self._auditor(row, route)
        if auditor is None:
            return RouteDecision("pair_denied")
        if not self._reviewable(request.principal, route):
            return RouteDecision("not_eligible")
        renewed = fresh is not None and fresh.allowed is True and fresh.explicit is True
        if request.project.local_only or not (request.cloud.allowed or renewed):
            return RouteDecision("cloud_denied", ("explicit_request",))
        if not (self._identified(row) and self._identified(auditor)):
            return RouteDecision("unverified")
        return RouteDecision(feature="independent_review", operation="model_audit", model=auditor)

    def _auditor(self, builder: Model | None, route: str) -> Model | None:
        """The only model that may audit this builder's work. The loader fixed the pairs."""
        if builder is None:
            return None
        if builder.local is not None and not (
            self.local["enabled"] and _CAPABILITY["small_edit"] in self.local["capabilities"]
        ):
            return None
        for pair in self.audit_pairs:
            if (pair["builder"], pair["scope"]) == (builder.key, route):
                return self.catalog[pair["auditor"]]
        return None

    def _reviewable(self, principal: str, route: str) -> bool:
        """Whether this installation lets this principal build such a change and have it reviewed."""
        return {route, "independent_review"} <= set(self.bindings[principal]["features"])

    def independent_audit(self, candidate: object, evidence: object) -> bool:
        """Whether this evidence approves this exact candidate, right now.

        `candidate` is the current state, read independently of the evidence. Order, models,
        revisions, policy and content must all match, so a stale audit fails on its own.

        So must what the installation allows today, because a restriction leaves the digest of
        the file alone. After a restriction, evidence from before it stops counting at once. It
        is not deleted or changed: it can still be shown, and it counts again if the restriction
        is lifted while everything else still matches.
        """
        if not (self.enabled and type(candidate) is Candidate and _valid_evidence(evidence)):
            return False
        builder, auditor = evidence.builder, evidence.auditor
        built_by, audited_by = self.resolve(builder.model), self.resolve(auditor.model)
        # An unknown builder has no auditor, so a known auditor proves that both are known.
        return (
            evidence.candidate == candidate
            and self._reviewable(candidate.principal, candidate.route)
            and evidence.policy_version == self.policy_version
            and evidence.policy_digest == self.digest
            and audited_by is not None
            and audited_by is self._auditor(built_by, candidate.route)
            and self._identified(built_by)
            and self._identified(audited_by)
            and (builder.provider, builder.revision) == (built_by.provider, built_by.revision)
            and (auditor.provider, auditor.revision) == (audited_by.provider, audited_by.revision)
            and builder.job_id == candidate.job_id != auditor.job_id
            and evidence.verdict == "pass"
            and evidence.read_only
            and evidence.tests_passed
            and evidence.prescan_passed
        )


class AuditGate:
    """The one approval decision behind task status, results and the dashboard.

    `policy` returns the policy with the restrictions in force now, `candidate` reads the
    current state of a job's change and `evidence` reads the recorded audit. All three are
    trusted lookups, and all three run again at every use. Tool arguments, model output and a
    backend's own pass bit never reach this class.
    """

    def __init__(
        self,
        policy: Callable[[], ModelPolicy],
        candidate: Callable[[str, str], Candidate | None],
        evidence: Callable[[str, str], AuditEvidence | tuple | None],
    ) -> None:
        self._policy = policy
        self._candidate = candidate
        self._evidence = evidence

    def approved(self, principal: str, project_id: str, job_id: str) -> bool:
        candidate = self._candidate(principal, job_id)
        if type(candidate) is not Candidate or (
            candidate.principal,
            candidate.project_id,
            candidate.job_id,
        ) != (principal, project_id, job_id):
            return False
        evidence = self._evidence(principal, job_id)
        # Fetch the effective policy last, after any wait for the evidence store.
        return self._policy().independent_audit(candidate, evidence)

    def receipt(self, principal: str, job_id: str) -> dict[str, object] | None:
        """What was recorded about this job, under the policy of its time. For display only.

        Receipts from before policy versions are plain (builder, auditor, verdict) tuples. They
        name no principal or job to compare, so nothing but the lookup vouches for them. They
        are always marked as historical and `approved` never accepts one.
        """
        if type(principal) is not str or principal not in PRINCIPALS or not _valid(job_id, ID):
            return None
        evidence = self._evidence(principal, job_id)
        if _valid_evidence(evidence):
            subject = evidence.candidate
            if (subject.principal, subject.job_id) != (principal, job_id):
                return None
            if evidence.builder.job_id != job_id:
                return None
            policy, version = self._policy(), evidence.policy_version
            current = (version, evidence.policy_digest) == (policy.policy_version, policy.digest)
            fields = (evidence.builder.model, evidence.auditor.model, evidence.verdict)
        elif type(evidence) is tuple and len(evidence) == 3:
            version, current, fields = UNVERSIONED_POLICY, False, evidence
        else:
            return None
        if not all(_valid(value, TEXT) for value in fields):
            return None
        builder, auditor, verdict = fields
        return dict(
            policy_version=version,
            builder=builder,
            auditor=auditor,
            verdict=verdict,
            historical=not current,
        )


# --- Loading ---


def parse_policy(raw: bytes) -> ModelPolicy:
    """Check the bytes of a policy file completely. The digest covers exactly these bytes."""
    _expect(type(raw) is bytes and len(raw) <= MAX_BYTES, "config is too large")
    try:
        data = json.loads(
            raw.decode(),
            object_pairs_hook=_unique,
            parse_int=_parse_int,
            parse_constant=_invalid_number,
        )
    except Rejected as error:
        duplicate = error.code == "duplicate_key"
        raise PolicyError(
            "config has a duplicate key" if duplicate else "config is not strict JSON"
        ) from None
    except (ValueError, RecursionError):
        raise PolicyError("config is not strict JSON") from None
    _check(data, SCHEMA, "config")
    port = int(data["transport"]["guest_authority"].rpartition(":")[2])
    _expect(port <= 65535, "config.transport.guest_authority is outside the reviewed bounds")
    catalog = _catalog(_freeze(data["catalog"]))
    _check_limits(data["limits"], catalog)
    _check_floor(data)
    _check_references(data, catalog)
    scratch = [b["scratch_project_id"] for b in data["bindings"].values()]
    _expect(
        None in scratch or len(set(scratch)) == len(scratch),
        "config.bindings must not share a scratch project",
    )
    unapproved = _unapproved(data)
    local = data["families"]["local"]
    _expect(
        not unapproved or not (data["enabled"] or local["enabled"]),
        f"config cannot be enabled before {unapproved[0] if unapproved else ''} is approved",
    )
    return ModelPolicy(
        policy_version=data["policy_version"],
        digest=hashlib.sha256(raw).hexdigest(),
        enabled=data["enabled"],
        local=_freeze(local),
        catalog=MappingProxyType(catalog),
        transport=_freeze(data["transport"]),
        limits=_freeze(data["limits"]),
        routes=_freeze(data["routes"]),
        audit_pairs=_freeze(data["audit_pairs"]),
        bindings=_freeze(data["bindings"]),
        unapproved=unapproved,
    )


def load_policy(path: Path, *, digest: str, owner_uid: int = 0) -> ModelPolicy:
    """Read the installed copy. `digest` is its pin from the release, kept somewhere else.

    The file must be read-only for everybody, its owner included, so its mode may have no bit
    outside 0444. An installation keeps the default owner, root. Only root and `owner_uid` may
    own the file or be able to change a directory above it.
    """
    path = Path(path)
    _expect(path.is_absolute() and ".." not in path.parts, "config path must be absolute")
    trusted = (0, owner_uid)
    try:
        for parent in path.parents:
            info = os.lstat(parent)
            _expect(stat.S_ISDIR(info.st_mode), "config path must not contain a link")
            # Nobody can replace another account's entry in a sticky directory such as /tmp.
            shared = info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX
            _expect(
                info.st_uid in trusted and not shared, "config is in a directory others can change"
            )
        file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise PolicyError("config is missing or unreadable") from None
    try:
        info = os.fstat(file)
        _expect(stat.S_ISREG(info.st_mode), "config must be a regular file")
        _expect(info.st_uid in trusted, "config belongs to another account")
        _expect(not stat.S_IMODE(info.st_mode) & ~0o444, "config must be read-only")
        with os.fdopen(os.dup(file), "rb") as stream:
            raw = stream.read(MAX_BYTES + 1)
    finally:
        os.close(file)
    _expect(hashlib.sha256(raw).hexdigest() == digest, "config does not match its pinned digest")
    return parse_policy(raw)

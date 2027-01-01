"""Synthetic policies and audit evidence for the kids harness tests.

Model names always come from the reviewed config, never from a test. The pins and the providers'
proofs are made up, because the shipped file has no pins yet and is disabled.
"""

import json
from hashlib import sha256
from pathlib import Path

from dontpanic_orchestrate.muse_broker.model_policy import (
    AuditEvidence,
    Candidate,
    Execution,
    Model,
    ModelPolicy,
    ProviderProof,
    parse_policy,
)

CONFIG = Path(__file__).resolve().parents[3] / "deploy/kids-harness/config/model-lanes.json"
JOB, AUDIT_JOB, PROJECT = "a1" * 16, "b2" * 16, "c3" * 16


def digest(label: str) -> str:
    return sha256(label.encode()).hexdigest()


def document(*, enabled: bool = True) -> dict:
    """The shipped file as a dict, with every pin filled in."""
    data = json.loads(CONFIG.read_text())
    data["enabled"] = data["families"]["local"]["enabled"] = enabled
    for key, row in data["catalog"].items():
        row["revision"] = f"{row['model']}-20270101"
        if "local" in row:
            row["revision"] = f"sha256:{digest(key)}"
            row["local"]["tokenizer_digest"] = f"sha256:{digest('tokenizer')}"
            row["local"]["template_digest"] = f"sha256:{digest('template')}"
    for name in ("guest_image_digest", "launcher_digest"):
        data["transport"][name] = f"sha256:{digest(name)}"
    for principal, binding in data["bindings"].items():
        binding["scratch_project_id"] = digest(principal)[:32]
        for name in ("worker_profile_digest", "test_profile_digest"):
            binding[name] = f"sha256:{digest(name)}"
    return data


def encode(data: dict) -> bytes:
    return json.dumps(data).encode()


def provider_proof(rules: ModelPolicy, model: Model, /, **changes) -> ProviderProof:
    """What a provider adapter would report if the model is the reviewed one."""
    fields = dict(
        policy_digest=rules.digest,
        provider=model.provider,
        model=model.model,
        revision=model.revision,
        immutable=True,
    )
    return ProviderProof(**fields | changes)


def provider_proofs(rules: ModelPolicy) -> list[ProviderProof]:
    """One for every subscription model that has a pin."""
    cloud = (row for row in rules.catalog.values() if row.local is None and row.revision)
    return [provider_proof(rules, row) for row in cloud]


def policy(data: dict | None = None) -> ModelPolicy:
    """A loaded file whose subscription models have been confirmed."""
    rules = parse_policy(encode(document() if data is None else data))
    return rules.verify(*provider_proofs(rules))


def claude(rules: ModelPolicy) -> Model:
    return rules.catalog[rules.routes["substantial_work"]["model"]]


def codex(rules: ModelPolicy) -> Model:
    return rules.catalog[rules.routes["independent_review"]["model"]]


def slot(rules: ModelPolicy, name: str) -> Model:
    return rules.catalog[rules.local["slots"][name]]


def candidate(**changes) -> Candidate:
    fields = dict(
        principal="user-a",
        project_id=PROJECT,
        job_id=JOB,
        route="substantial_work",
        base_digest=digest("base"),
        candidate_digest=digest("candidate"),
        tree_digest=digest("tree"),
        head_sha=digest("head")[:40],
    )
    return Candidate(**fields | changes)


def execution(model: Model, job_id: str, **changes) -> Execution:
    fields = dict(
        job_id=job_id, provider=model.provider, model=model.model, revision=model.revision
    )
    return Execution(**fields | changes)


def evidence(
    rules: ModelPolicy,
    builder: Model | None = None,
    auditor: Model | None = None,
    subject: Candidate | None = None,
    **changes,
) -> AuditEvidence:
    """A complete pass, by default from the substantial-work builder to its auditor."""
    subject = candidate() if subject is None else subject
    fields = dict(
        policy_version=rules.policy_version,
        policy_digest=rules.digest,
        candidate=subject,
        builder=execution(builder or claude(rules), subject.job_id),
        auditor=execution(auditor or codex(rules), AUDIT_JOB),
        verdict="pass",
        read_only=True,
        tests_passed=True,
        prescan_passed=True,
    )
    return AuditEvidence(**fields | changes)

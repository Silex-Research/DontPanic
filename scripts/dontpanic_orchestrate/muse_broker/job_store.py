"""Queue, submission identities and execution fences in the broker's transaction.

Only AuthorizationService owns a connection. All decisions here run under its
BEGIN IMMEDIATE, including the caller's grant update. No request or response
bodies, credentials or model names belong in these tables.
"""

import math
import sqlite3
from dataclasses import dataclass, replace

from .contracts import Rejected, _valid
from .lane_idempotency import payload_digest
from .lane_protocol import _STEPS
from .model_policy import CloudChoice, ModelPolicy, WorkRequest
from .oauth_boundary import require


@dataclass(frozen=True)
class Plan:
    tool: str
    operation: str
    role: str
    feature: str
    slot: str | None
    policy_digest: str
    binding_digest: str
    generation: str
    original_cloud: bool | None
    requested_cloud: bool | None
    effective_cloud: bool
    parent: str | None
    start_digest: str
    payload_digest: str
    base_digest: str | None
    request_key: str
    # Older grants have no proof that trusted restrictions allowed explicit fallback.
    explicit_cloud: bool = False


class JobStore:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.execute("""CREATE TABLE IF NOT EXISTS lane_queue(
            seq INTEGER PRIMARY KEY AUTOINCREMENT, p TEXT NOT NULL, job TEXT UNIQUE NOT NULL,
            tool TEXT NOT NULL, key_hash TEXT NOT NULL, fingerprint TEXT NOT NULL,
            state TEXT NOT NULL, queued REAL NOT NULL, expires REAL NOT NULL,
            tick REAL NOT NULL, timeout REAL NOT NULL, UNIQUE(p,tool,key_hash))""")
        db.execute("""CREATE TABLE IF NOT EXISTS lane_claims(
            p TEXT NOT NULL, job TEXT NOT NULL, direction TEXT NOT NULL, turn INTEGER NOT NULL,
            fingerprint TEXT NOT NULL, state TEXT NOT NULL, result_hash TEXT,
            PRIMARY KEY(p, job, direction, turn))""")

    def previous(self, principal, plan, fingerprint):
        row = self.db.execute(
            "SELECT job,fingerprint FROM lane_queue WHERE p=? AND tool=? AND key_hash=?",
            (principal, plan.tool, plan.request_key),
        ).fetchone()
        if row and row[1] != fingerprint:
            raise Rejected("idempotency_conflict")
        return row[0] if row else None

    def expire(self, now, tick):
        require(all(type(t) in (float, int) and math.isfinite(t) for t in (now, tick)), 503)
        self.db.execute(
            "UPDATE lane_queue SET state='retryable' WHERE state='queued' "
            "AND (expires<=? OR queued>? OR tick>? OR tick+timeout<=?)",
            (now, now, tick, tick),
        )

    def enqueue(self, p, job, plan, fingerprint, policy: ModelPolicy, now, tick, deadline):
        self.expire(now, tick)
        count = self.db.execute(
            "SELECT count(*) FROM lane_queue WHERE p=? AND state='queued'", (p,)
        ).fetchone()[0]
        require(count < policy.limits["fairness"]["queued_per_principal"])
        timeout = policy.limits["deadlines"]["queue_seconds"]
        self.db.execute(
            "INSERT INTO lane_queue VALUES(NULL,?,?,?,?,?,'queued',?,?,?,?)",
            (
                p,
                job,
                plan.tool,
                plan.request_key,
                fingerprint,
                now,
                min(now + timeout, deadline),
                tick,
                timeout,
            ),
        )

    def pending(self, p):
        """For the trusted scheduler only. Starting still compares the head atomically."""
        row = self.db.execute(
            "SELECT job FROM lane_queue WHERE p=? AND state='queued' ORDER BY seq LIMIT 1", (p,)
        ).fetchone()
        return row[0] if row else None

    def state(self, p, job):
        row = self.db.execute(
            "SELECT state FROM lane_queue WHERE p=? AND job=?", (p, job)
        ).fetchone()
        require(row is not None)
        return row[0]

    def start(self, p, job, policy: ModelPolicy):
        head = self.pending(p)
        count = self.db.execute(
            "SELECT count(*) FROM lane_queue WHERE p=? AND state='running'", (p,)
        ).fetchone()[0]
        require(head == job and count < policy.limits["fairness"]["running_per_principal"])
        self.db.execute("UPDATE lane_queue SET state='running' WHERE job=?", (job,))

    def close_job(self, p, job, state):
        self.db.execute(
            "UPDATE lane_queue SET state=? WHERE p=? AND job=? AND state IN ('queued','running','paused')",
            (state, p, job),
        )

    def claim(self, key):
        return self.db.execute(
            "SELECT fingerprint,state,result_hash FROM lane_claims "
            "WHERE p=? AND job=? AND direction=? AND turn=?",
            key,
        ).fetchone()

    def spend(self, key, fingerprint):
        self.db.execute(
            "INSERT INTO lane_claims VALUES(?,?,?,?,?,'spent',NULL)", (*key, fingerprint)
        )

    def complete(self, key, fingerprint, state, result_hash):
        changed = self.db.execute(
            "UPDATE lane_claims SET state=?, result_hash=? WHERE p=? AND job=? "
            "AND direction=? AND turn=? AND fingerprint=? AND state='spent'",
            (state, result_hash, *key, fingerprint),
        )
        require(changed.rowcount == 1)


def binding_digest(registry, principal, project):
    lane = registry.binding(principal)
    repo, profile = registry.project(principal, project)
    return payload_digest(
        {
            "lane": vars(lane)
            | {"roles": sorted(lane.roles), "allowed_repos": sorted(lane.allowed_repos)},
            "repo": repo,
            "profile": vars(profile) | {"operations": sorted(profile.operations)},
        }
    )


def freeze(
    policy,
    registry,
    principal,
    project,
    tool,
    arguments,
    work,
    payload,
    generation,
    parent,
    read_repo,
):
    """Trusted, already resolved broker facts only. Hash private material before storage."""
    repo, profile = registry.project(principal, project)
    lane = registry.binding(principal)
    require(policy.enabled and policy.local["enabled"] and policy.digest == lane.policy_digest)
    require(
        type(work) is WorkRequest
        and work.principal == principal
        and work.project == profile
        and work.tool == tool
        and work.kind == arguments.get("kind")
        and work.prompt == arguments["prompt"]
        and len(work.prompt.encode()) <= 32768
    )
    if tool == "ask":
        require(project == arguments.get("project_id", registry.scratch(principal)))
    else:
        require(project == arguments["project_id"] and repo is not None)
    choice = CloudChoice.from_arguments(arguments)
    original = arguments.get("allow_cloud")
    if parent:
        choice = choice.under(CloudChoice(parent.cloud, parent.plan.explicit_cloud))
        original = parent.plan.original_cloud
    # Trusted installation/client restrictions may only lower the raw ceiling.
    require(
        type(work.cloud) is CloudChoice
        and type(work.cloud.allowed) is bool
        and type(work.cloud.explicit) is bool
    )
    allowed = choice.allowed and work.cloud.allowed and not profile.local_only and tool != "ask"
    explicit = allowed and choice.explicit and work.cloud.explicit
    work = replace(work, cloud=CloudChoice(allowed, explicit))
    decision = policy.route(work)
    require(decision.allowed)
    op = decision.operation
    role = {
        "model_infer": "infer",
        "model_plan": "plan",
        "model_patch": "build",
        "model_audit": "advise",
    }[op]
    require(role in lane.roles and role in decision.model.roles)
    require(
        type(read_repo) is bool
        and (
            not read_repo
            or (repo is not None and "repo_read" in profile.operations and tool != "ask")
        )
    )
    start = {"prompt": work.prompt}
    if tool == "ask":
        require(payload == start)
    else:
        start.update(kind="audit" if role == "advise" else role, allow_cloud=allowed)
        if role == "build":
            start["base_digest"] = payload.get("base_digest")
    require(_valid(payload, _STEPS[op]))
    return Plan(
        tool,
        op,
        role,
        decision.feature,
        decision.slot,
        policy.digest,
        binding_digest(registry, principal, project),
        generation,
        original,
        arguments.get("allow_cloud"),
        allowed,
        parent.job_id if parent else None,
        payload_digest(start),
        payload_digest(payload),
        payload.get("base_digest"),
        payload_digest({"key": arguments["idempotency_key"]}),
        explicit_cloud=work.cloud.explicit,
    )

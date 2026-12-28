"""Deterministic fixtures only. All links are relative, all effects in memory."""

from dataclasses import dataclass, field
from hashlib import sha256
from threading import RLock

from .contracts import JOB_STATUS, PRINCIPALS, Rejected

STAMP = "2000-01-01T00:00:00Z"
OWNERS = {"design": "planner", "research": "planner", "build": "builder", "review": "auditor"}


def lookup(records, key):
    if key not in records:
        raise Rejected("not_found")
    return records[key]


@dataclass
class Job:
    thread: dict
    cloud: bool
    status: str = "queued"
    tokens: int = 0
    pr: int | None = None
    tests_passed: bool = False
    audit_passed: bool = False
    head_current: bool = False
    merged: bool = False


@dataclass
class Registry:
    principal: str
    projects: dict = field(default_factory=dict)
    threads: dict = field(default_factory=dict)
    jobs: dict[str, Job] = field(default_factory=dict)
    pulls: dict[tuple[str, int], Job] = field(default_factory=dict)
    shares: set = field(default_factory=set)
    minutes: int = 0
    tokens: int = 0
    sequence: int = 0
    current: str | None = None
    lock: RLock = field(default_factory=RLock, init=False, repr=False, compare=False)

    def identifier(self, length=32):
        self.sequence += 1
        return sha256(f"{self.principal}/{self.sequence}".encode()).hexdigest()[:length]

    def start(self, args, thread):
        if thread is None:
            role = OWNERS[args["kind"]]
            tid = self.identifier()
            thread = dict(
                thread_id=tid,
                number=len(self.threads) + 1,
                name=args["prompt"][:80],
                project=args["project_id"],
                owner_role=role,
                owner_model="fake-" + role,
                updated=STAMP,
                status="active",
            )
            self.threads[tid] = thread
        else:
            thread["status"] = "active"
        self.current = thread["thread_id"]
        jid = self.identifier()
        self.jobs[jid] = Job(thread, args["allow_cloud"])
        return dict(job_id=jid, status="queued", estimate_tokens=1, trace_id=self.identifier())

    def _finish_thread_if_ready(self, thread):
        """Called under self.lock after a job reaches a terminal state."""
        statuses = {job.status for job in self.jobs.values() if job.thread is thread}
        if "done" in statuses and statuses.isdisjoint(("queued", "running", "paused")):
            thread["status"] = "done"

    def open_thread(self, threads, ref):
        matches = [t for t in threads if str(t["number"]) == ref]
        if not matches:
            matches = [t for t in threads if t["name"] == ref]
        if not matches:
            raise Rejected("not_found")
        if len(matches) > 1:
            raise Rejected("ambiguous_thread")
        thread = matches[0]
        self.current = thread["thread_id"]
        tokens = sum(j.tokens for j in self.jobs.values() if j.thread is thread)
        details = {k: v for k, v in thread.items() if k not in ("number", "project", "updated")}
        return dict(
            **details,
            brief="Fixture thread.",
            pending_decisions=[],
            tokens_used=tokens,
            dashboard_url=f"/threads/{thread['thread_id']}",
        )

    def call(self, name, a):
        with self.lock:
            return self._call(name, a)

    def _call(self, name, a):
        # Resolve every supplied reference within this registry before any effect.
        pid = a.get("project_id")
        project = lookup(self.projects, pid) if pid else None
        thread = lookup(self.threads, a["thread_id"]) if "thread_id" in a else None
        if thread and pid and thread["project"] != pid:
            raise Rejected("not_found")
        job = lookup(self.jobs, a["job_id"]) if "job_id" in a else None
        pull = lookup(self.pulls, (pid, a["pr_number"])) if "pr_number" in a else None

        if name == "ask":
            self.minutes += 1
            return dict(
                answer="Fixture answer.", model="fake-local", tokens=1, trace_id=self.identifier()
            )
        if name == "new_project":
            pid = self.identifier()
            result = dict(project_id=pid, kind=a["kind"], repo_url=f"/projects/{pid}")
            self.projects[pid] = dict(**result, name=a["name"], open_prs=0)
            return result
        if name == "list_projects":
            return dict(projects=[p.copy() for p in self.projects.values()])
        if name == "start_task":
            return self.start(a, thread)
        if name in ("list_threads", "open_thread"):
            threads = [t for t in self.threads.values() if not pid or t["project"] == pid]
            if name == "open_thread":
                return self.open_thread(threads, a["ref"])
            status = a.get("status")
            return dict(
                threads=[t.copy() for t in threads if status is None or t["status"] == status]
            )
        if name == "export_thread":
            slug = f"{thread['number']}-task"
            files = ["THREAD.md"]
            if a["include_transcript"]:
                files.append("TRANSCRIPT.md")
            return dict(
                branch=f"muse/{slug}",
                files=[f"threads/{slug}/{f}" for f in files],
                commit_sha=self.identifier(40),
                how_to_continue="Read the exported brief.",
            )
        if name == "task_status":
            return dict(status=job.status, step=job.status, tokens_so_far=job.tokens)
        if name == "task_result":
            if job.status != "done":
                raise Rejected("not_ready")
            if "cursor" in a:  # The fake has a single page.
                raise Rejected("not_found")
            return dict(
                summary="Fixture result.",
                tests=dict(
                    passed=int(job.tests_passed),
                    failed=int(not job.tests_passed),
                    details_excerpt="Fixture tests.",
                ),
                pr_url=f"/projects/{job.thread['project']}/pull/{job.pr}",
                builder_model="fake-builder" if job.cloud else "fake-local",
                auditor_model="fake-auditor",
                audit_verdict="pass" if job.audit_passed else "fail",
            )
        if name == "cancel_task":
            if job.status in ("queued", "running", "paused"):
                job.status = "cancelled"
                self._finish_thread_if_ready(job.thread)
            return dict(status=job.status)
        if name == "ship":
            if pull.merged or not (pull.tests_passed and pull.audit_passed and pull.head_current):
                return dict(
                    merged=False, reason="An open change with current passing checks is required."
                )
            pull.merged = True
            project["open_prs"] -= 1
            project["last_shipped"] = STAMP
            return dict(merged=True, merge_sha=self.identifier(40))
        if name == "share":
            what = a["what"]
            target = (pid, what, a.get("thread_id"), a.get("pr_number"))
            if a["revoke"]:
                self.shares.discard(target)
            else:
                self.shares.add(target)
            return dict(
                shared=target in self.shares,
                visible_to=["guardian"] if target in self.shares else [],
            )
        if name == "my_usage":
            return dict(
                period_end=STAMP,
                local_gpu_minutes_used=self.minutes,
                cloud_tokens_used=self.tokens,
                cloud_cap=1000,
                remaining=max(0, 1000 - self.tokens),
                cloud_available=self.tokens < 1000,
            )
        raise Rejected("unknown_tool")


class FakeBackend:
    def __init__(self):
        self._registries = {p: Registry(p) for p in PRINCIPALS}

    def call(self, principal, name, args):
        """Internal entry point for validated, default-filled arguments."""
        return self._registries[principal].call(name, args)

    def advance_job(
        self, principal, job_id, status, *, tests_passed=True, audit_passed=True, head_current=True
    ):
        """Test-only. Completing a job creates the next project-local fake PR."""
        state = self._registries[principal]
        with state.lock:
            job = lookup(state.jobs, job_id)
            if status not in JOB_STATUS["enum"] or job.status in ("done", "failed", "cancelled"):
                raise ValueError("Invalid transition.")
            if status != "done":
                job.status = status
                if status in ("failed", "cancelled"):
                    state._finish_thread_if_ready(job.thread)
                return
            pid = job.thread["project"]
            number = 1 + sum(project == pid for project, _ in state.pulls)
            state.pulls[pid, number] = job
            state.projects[pid]["open_prs"] += 1
            job.pr = number
            job.tests_passed = tests_passed
            job.audit_passed = audit_passed
            job.head_current = head_current
            job.tokens = 1
            if job.cloud:
                state.tokens += 1
            else:
                state.minutes += 1
            job.thread["pr_url"] = f"/projects/{pid}/pull/{number}"
            job.status = status
            state._finish_thread_if_ready(job.thread)

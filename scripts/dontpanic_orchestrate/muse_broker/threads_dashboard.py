"""Offline thread views. Keep one service for the lifetime of the fake backend.

Only call() is a tool boundary. The other methods are local views and fixture
operations. All projections are data, never markup. Keys stay with the reader.
"""

from contextlib import suppress
from dataclasses import dataclass, field
from functools import wraps

from .contracts import (
    ID,
    PRINCIPALS,
    THREAD,
    THREAD_STATUS,
    Rejected,
    _valid,
    array,
    obj,
    string,
    validate_arguments,
    validate_result,
)
from .fake_backend import FakeBackend
from .model_policy import AWAITING_AUDIT, AuditGate
from .oauth_boundary import Denied, require
from .ordinary_tools import OrdinaryTools, audit_step
from .private_records import ConsentGrant, PrivateRecords
from .redaction import redact_text

_FIELDS = dict(
    name=THREAD["name"],
    brief=string(2700, 0),
    status=THREAD_STATUS,
    pending_decisions=array(string(3000)),
)
_UPDATE = obj(tuple(_FIELDS), **_FIELDS)


class AmbiguousThread(Rejected):
    def __init__(self, choices):
        super().__init__("ambiguous_thread")
        self.choices = choices


@dataclass
class _Context:
    parent: str | None = None
    brief: str = "Fixture thread."
    pending_decisions: list[str] = field(default_factory=list)
    prompts: dict[str, str] = field(default_factory=dict)  # job -> record
    turns: int = 0


class _Writes:
    """Capture the exact WO-7 receipt under the caller's registry lock.

    Comparing lists before and after a write could attach an unrelated prompt.
    """

    def __init__(self, records):
        self.records = records
        self.receipts = {}

    def store(self, actor, **fields):
        receipt = self.records.store(actor, **fields)
        if receipt.record_kind == "prompt":
            self.receipts[actor] = receipt.record_id
        return receipt


def _arguments(name, args):
    args = validate_arguments(name, args)
    require(all(type(v) is not str or not v or v.isprintable() for v in args.values()))
    return args


def _thread(lane, tid):
    require(_valid(tid, ID) and tid in lane.threads)
    return lane.threads[tid]


def _header(t):
    return f"Thread #{t['number']} {t['name']}, {t['owner_model']} {t['status']}"


def _guarded(method):
    """Check identity before lookup and discard private exception context."""

    @wraps(method)
    def guarded(self, principal, *args, **kwargs):
        require(type(principal) is str and principal in PRINCIPALS)
        error = Denied()
        with suppress(Exception):
            lane = self._backend._registries[principal]
            with lane.lock:
                stopped = self._check(principal)
                require(stopped is None or stopped is False)
                result = method(self, lane, *args, **kwargs)
                if not isinstance(result, AmbiguousThread):
                    return result
                error = result
        raise error

    return guarded


class ThreadsDashboard:
    def __init__(
        self,
        backend: FakeBackend,
        records: PrivateRecords,
        usage,
        emergency_check,
        *,
        audit: AuditGate | None = None,
    ):
        self._backend = backend
        self._records = records
        self._writes = _Writes(records)
        self._check = emergency_check
        self._audit = audit
        self._ordinary = OrdinaryTools(backend, self._writes, usage, emergency_check, audit=audit)
        self._contexts = {p: {} for p in PRINCIPALS}

    @_guarded
    def call(self, lane, tool_name, args):
        require(type(tool_name) is str)
        if tool_name not in ("list_threads", "open_thread"):
            if tool_name == "start_task":
                return self._start(lane, _arguments(tool_name, args))
            return self._ordinary.call(lane.principal, tool_name, args)

        args = _arguments(tool_name, args)
        if tool_name == "list_threads":
            return self._list(lane, args)
        rows = self._list(lane, {k: v for k, v in args.items() if k != "ref"})["threads"]
        ref = args["ref"]
        matches = [t for t in rows if str(t["number"]) == ref]
        if not matches:
            matches = [t for t in rows if t["name"] == ref]
        require(matches)
        if len(matches) == 1:
            thread = matches[0]
            result = self._open(lane, thread)
            lane.current = thread["thread_id"]
            return result
        choices = [t["number"] for t in matches]
        return AmbiguousThread(choices)

    def _start(self, lane, args, parent=None):
        actor = lane.principal
        # Only a fresh WO-8 execution writes a receipt. Replays must not
        # reparent an existing thread, append messages or change the binding.
        if "thread_id" in args:
            require(args["thread_id"] in self._contexts[actor])
        self._writes.receipts.pop(actor, None)
        result = self._ordinary.call(actor, "start_task", args)
        thread = lane.jobs[result["job_id"]].thread
        tid = thread["thread_id"]
        contexts = self._contexts[actor]
        receipt = self._writes.receipts.pop(actor, None)
        if receipt:
            if "thread_id" not in args:
                contexts[tid] = _Context(parent)
            contexts[tid].prompts[result["job_id"]] = receipt
            contexts[tid].turns = 0
        elif "thread_id" not in args:
            require(contexts[tid].parent == parent)
        return result

    @_guarded
    def start_child(self, lane, parent_id, args):
        args = _arguments("start_task", args)
        parent = _thread(lane, parent_id)
        require(parent["project"] == args["project_id"])
        require(self._contexts[lane.principal][parent_id].parent is None)
        require("thread_id" not in args and args["kind"] in ("design", "review"))
        current = lane.current
        try:
            return self._start(lane, args, parent_id)
        finally:
            lane.current = current

    @_guarded
    def child_turn(self, lane, job_id, summary):
        """Record a rolling model summary for the latest fake handoff."""
        require(_valid(job_id, ID))
        job = lane.jobs[job_id]
        context = self._contexts[lane.principal][job.thread["thread_id"]]
        require(context.parent is not None and job_id == next(reversed(context.prompts)))
        require(job.status in ("queued", "running") and context.turns < 8)
        require(_valid(summary, string(2700)) and summary.isprintable())
        require("@" not in summary and redact_text(summary) == summary)
        context.brief = summary
        context.turns += 1
        partial = context.turns == 8
        job.status = "paused" if partial else "running"
        if partial:
            job.thread["status"] = "waiting_on_you"
        return dict(turns=context.turns, partial=partial, summary=summary)

    @_guarded
    def update(self, lane, thread_id, fields):
        """Local fixture input for display metadata and model summaries only."""
        thread = _thread(lane, thread_id)
        context = self._contexts[lane.principal][thread_id]
        require(_valid(fields, _UPDATE))
        for value in fields.values():
            for text in value if type(value) is list else [value]:
                require(
                    not text
                    or (text.isprintable() and "@" not in text and redact_text(text) == text)
                )
        if "name" in fields:
            require(not fields["name"].isdecimal())
            thread["name"] = fields["name"]
        if "status" in fields:
            thread["status"] = fields["status"]
        if "brief" in fields:
            context.brief = fields["brief"]
        if "pending_decisions" in fields:
            context.pending_decisions = fields["pending_decisions"].copy()

    def _list(self, lane, args):
        result = lane.call("list_threads", args)
        # Raw fake tasks may have prompt-derived titles. Only managed tasks
        # have safe titles and exact receipt provenance.
        result["threads"] = [
            t for t in result["threads"] if t["thread_id"] in self._contexts[lane.principal]
        ]
        validate_result("list_threads", result)
        return result

    def _tokens(self, lane, tid):
        return sum(lane.jobs[jid].tokens for jid in self._contexts[lane.principal][tid].prompts)

    def _open(self, lane, thread):
        tid = thread["thread_id"]
        context = self._contexts[lane.principal][tid]
        result = {k: thread[k] for k in THREAD if k in thread}
        result.update(
            brief=_header(thread) + "\n" + context.brief,
            pending_decisions=context.pending_decisions.copy(),
            tokens_used=self._tokens(lane, tid),
            dashboard_url=f"/threads/{tid}",
        )
        validate_result("open_thread", result)
        return result

    def _row(self, lane, thread):
        row = thread.copy()
        row["tokens_used"] = self._tokens(lane, thread["thread_id"])
        row["pr_label"] = "#" + thread["pr_url"].rsplit("/", 1)[1] if "pr_url" in thread else None
        return row

    @_guarded
    def dashboard(self, lane, filters):
        rows = self._list(lane, _arguments("list_threads", filters))["threads"]
        return [self._row(lane, t) for t in rows]

    def _results(self, lane, thread):
        url = f"/threads/{thread['thread_id']}"
        result = dict(
            audit=AWAITING_AUDIT,
            # What an earlier audit recorded. It never decides the field above.
            audit_receipt=None,
            audit_url=url + "#audit",
            tests=None,
            playtest=None,
            playtest_url=url + "#playtest",
            summary=None,
        )
        context = self._contexts[lane.principal][thread["thread_id"]]
        if context.turns == 8:
            result.update(partial=True, summary=context.brief)
            return result
        if "pr_url" not in thread:
            return result
        job = lane.pulls[thread["project"], int(thread["pr_url"].rsplit("/", 1)[1])]
        require(job.thread is thread and job.status == "done")
        jid = next(key for key in reversed(context.prompts) if lane.jobs[key] is job)
        data = lane.call("task_result", {"job_id": jid})
        validate_result("task_result", data)
        result.update(tests=data["tests"], summary=data["summary"])
        result["audit"] = audit_step(self._audit, lane.principal, jid, job)
        if self._audit is not None:
            result["audit_receipt"] = self._audit.receipt(lane.principal, jid)
        return result

    @_guarded
    def board(self, lane, project_id):
        args = _arguments("list_threads", dict(project_id=project_id))
        groups = {s: [] for s in THREAD_STATUS["enum"]}
        for t in self._list(lane, args)["threads"]:
            row = self._row(lane, t)
            row.update(self._results(lane, lane.threads[t["thread_id"]]))
            groups[t["status"]].append(row)
        return groups

    @_guarded
    def detail(self, lane, thread_id, *, grant=None):
        """A review grant releases one encrypted message for user-side decryption."""
        thread = _thread(lane, thread_id)
        contexts = self._contexts[lane.principal]
        context = contexts[thread_id]
        result = self._open(lane, thread)
        children = []
        for tid, child in contexts.items():
            if child.parent == thread_id:
                t = lane.threads[tid]
                require(t["project"] == thread["project"])
                children.append(self._row(lane, t) | self._results(lane, t))
        result.update(self._results(lane, thread))
        result.update(children=children, prompt_ids=list(context.prompts.values()))
        if grant is not None:
            require(type(grant) is ConsentGrant and grant.record_id in context.prompts.values())
            result["message"] = self._records.replay(
                lane.principal, grant.record_id, "review", grant
            )
        return result

    def owner_view(self):
        """Internal aggregate only. Never registered as a tool."""
        counts = dict.fromkeys(THREAD_STATUS["enum"], 0)
        contributors = {status: set() for status in counts}
        for principal in PRINCIPALS:
            for status in self._statuses(principal):
                counts[status] += 1
                contributors[status].add(principal)

        cells = {}
        for status, count in counts.items():
            hidden = count < 5 or len(contributors[status]) < 2
            cells[status] = dict(suppressed=hidden, count=None if hidden else count)

        # Every visible status already has two contributors. Withhold the
        # total if any status is hidden to prevent recovery by subtraction.
        hidden = any(cell["suppressed"] for cell in cells.values())
        cells["total"] = dict(suppressed=hidden, count=None if hidden else sum(counts.values()))
        return cells

    @_guarded
    def _statuses(self, lane):
        return [lane.threads[tid]["status"] for tid in self._contexts[lane.principal]]

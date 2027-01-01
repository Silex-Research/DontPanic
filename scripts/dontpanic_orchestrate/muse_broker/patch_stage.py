"""One private worker workspace per build. Selection is a single volatile pointer.

No checkout mutation, archive extraction, shell, patch program or publication.
The broker supplies the pinned directory descriptor and approved project scope.
Only the separate confined runner sees the trial tree, never the base directory.
"""

import json
import os
import re
import secrets
import stat
import threading
import unicodedata
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Protocol

from .contracts import ID, MAX_BYTES, _valid, validate_model_result
from .lane_idempotency import payload_digest
from .lane_protocol import decode_frame
from .lane_registry import LaneRegistry
from .local_scheduler import LocalScheduler
from .local_usage import Attempt
from .model_policy import Candidate, EditScope, Execution, _touches
from .oauth_boundary import Denied, require
from .patch_validator import (
    FileChange,
    PatchSet,
    PatchValidator,
    _text,
    changed_lines,
    validate_names,
)
from .provider_adapters import Controls, Task, clean, exact
from .repo_transfer import Snapshot, SourceFile, tree_digest


@dataclass(frozen=True)
class ProjectScope:
    principal: str
    project_id: str
    repo_id: int
    allowed: frozenset[str]
    protected: frozenset[str]
    symlinks: frozenset[str]
    # Separately approved Claude paths, never an extension of the allowed set.
    substantial: frozenset[str] = frozenset()


# A release can add more exclusions. These automation/dependency names stay
# excluded even if a later catalog loses a pattern but still passes A's examples.
_STEERING = tuple(
    """
    .* *requirements* *packages third_party vendor node_modules .githooks .husky
    tools ci bin automation project-registry.md build.* buildbot* gulpfile* gruntfile* noxfile*
    fabfile.py bootstrap.py setup.py package*swift dangerfile.* fastfile.*
    *.config.* webpack* conanfile* *gradle* jenkinsfile* *makefile* taskfile*
    justfile* rakefile* composer.* pipfile* gemfile* podfile* cartfile* packages.*
    go.work* pubspec.* turbo.* rollup.* esbuild.* precommit.* pre-commit.*
    postinstall.* preinstall.* install.* vite.* pnpm-* wally.* cargo.* bazel.*
""".split()
)


def check_paths(paths, policy, route, work, scope):
    limits = policy.limits["edit"]
    allowed = scope.allowed if route.slot else scope.substantial
    validate_names(paths)
    require(
        set(paths) <= allowed
        and all(path.casefold().endswith(limits["file_types"]) for path in paths)
    )
    if work.edit is not None:
        require(set(paths) <= set(work.edit.paths))
    require(not _touches(paths, (*_STEERING, *limits["blocked_paths"])))
    require(policy.classify(replace(work, edit=EditScope(paths, 0, 0))).level != "protected")


@dataclass(frozen=True)
class BuildResult:
    """Read from the authenticated proxy/connector result store, never a worker reply."""

    task: Task
    execution: Execution
    frame: bytes = field(repr=False)  # encoded model_patch result only


@dataclass(frozen=True)
class Tested:
    candidate: Candidate
    patch_id: str
    builder: Execution
    context: str = field(repr=False)
    checks: "CheckResult"


@dataclass(frozen=True)
class OfflineLimits:
    profile_digest: str
    deadline_ms: int
    cpu_seconds: int
    disk_bytes: int
    output_bytes: int


@dataclass(frozen=True)
class CheckResult:
    tree_digest: str
    tests_passed: bool
    prescan_passed: bool


class ConfinedChecks(Protocol):
    """Trusted supervisor, never a script selected by the repository.

    Verify the pinned test profile and negative probes before handing over any
    data. Run the fixed offline suite and deterministic scan in a separate
    process with no IPC, sockets, credentials or inherited descriptors. Enforce
    all limits, poll tick at least every second and reap on every outcome.
    """

    def ready(self, key: Attempt, limits: OfflineLimits) -> bool: ...
    def run(
        self, key: Attempt, directory: int, limits: OfflineLimits, tick: Callable[[], None]
    ) -> CheckResult: ...
    def empty(self, key: Attempt) -> bool: ...


_DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_FILE = os.O_NOFOLLOW | os.O_NONBLOCK


@contextmanager
def _opened(parent, name, flags):
    fd = os.open(name, flags, 0o600, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _private(fd, uid):
    info = os.fstat(fd)
    require(
        stat.S_ISDIR(info.st_mode) and info.st_uid == uid and stat.S_IMODE(info.st_mode) == 0o700
    )
    return info.st_dev, info.st_ino


def _layout(files):
    root = {}
    for file in files:
        here = root
        *parts, name = file.path.split("/")
        for part in parts:
            here = here.setdefault(part, {})
        here[name] = file.content
    return root


def _tree(fd, layout, uid, *, write=False):
    """Check all entries, modes, links and preimages. Never traverse an observed name."""
    device, _ = _private(fd, uid)
    if not write:
        require(set(os.listdir(fd)) == layout.keys())
    for name, value in layout.items():
        if type(value) is dict:
            if write:
                os.mkdir(name, 0o700, dir_fd=fd)
            with _opened(fd, name, _DIR) as child:
                require(os.fstat(child).st_dev == device)
                _tree(child, value, uid, write=write)
            continue
        flags = _FILE | (os.O_WRONLY | os.O_CREAT | os.O_EXCL if write else os.O_RDONLY)
        if not write:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        with _opened(fd, name, flags) as source:
            info = os.fstat(source)
            require(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == uid
                and info.st_dev == device
                and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600
            )
            if write:
                require(os.write(source, value) == len(value))
            else:
                require(info.st_size == len(value))
                actual = os.read(source, len(value) + 1)
                require(sha256(actual).digest() == sha256(value).digest())
                require(
                    os.fstat(source).st_ctime_ns == info.st_ctime_ns
                    and os.path.samestat(info, os.stat(name, dir_fd=fd, follow_symlinks=False))
                )


def _discard(parent, name):
    """Remove only our disposable tree, never follow a link swapped by a test."""
    with _opened(parent, name, _DIR) as directory:
        for item in os.listdir(directory):
            if stat.S_ISDIR(os.stat(item, dir_fd=directory, follow_symlinks=False).st_mode):
                _discard(directory, item)
            else:
                os.unlink(item, dir_fd=directory)
    os.rmdir(name, dir_fd=parent)


def _content(text, policy, work):
    """Classify both preimage and replacement, including identifiers and width variants."""
    text = unicodedata.normalize("NFKC", text)
    require(not any(unicodedata.category(c) in ("Cf", "Cs") for c in text))
    expanded = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text)
    tokens = re.findall(r"[^\W_]+", expanded.casefold())
    require(policy.classify(replace(work, prompt=" ".join(tokens))).level != "protected")
    # Path-only sensitive identifiers also occur in ordinary source files.
    require(
        not set(tokens).intersection(
            {
                "jwt",
                "oidc",
                "saml",
                "rbac",
                "acl",
                "chmod",
                "sudo",
                "stripe",
                "paypal",
                "payout",
                "apikey",
                "credentials",
                "keychain",
                "moderation",
                "webhook",
                "secrets",
                "oauth",
            }
        )
    )
    require(
        not re.search(
            r"(?im)^#!|\b(?:npm|pnpm|yarn|pip3?|cargo|gem|brew|bun)\s+(?:install|add|update|run)\b"
            r"|\b(?:dependencies|devdependencies|postinstall|preinstall|workflows?)\s*[\"']?\s*[:=]"
            r"|\b(?:os\.system|subprocess\.|child_process|execsync|runtimeservice)\b",
            text,
        )
    )


@dataclass(frozen=True)
class _Proposal:
    patch_id: str
    result: BuildResult
    files: tuple[SourceFile, ...]
    candidate: Candidate


class PatchStage:
    def __init__(
        self,
        task: Task,
        registry: LaneRegistry,
        controls: Controls,
        scope: ProjectScope,
        source: Snapshot,
        root_fd: int,
        built: Callable[[Task], BuildResult],
        head: Callable[[Task], str],
        *,
        excerpts: dict[str, tuple[int, int]],
    ):
        self.task, self.registry, self.controls = task, registry, controls
        self.scope, self.source, self._built, self._head = scope, source, built, head
        self._uid = registry.binding(task.principal).uid
        self._lock = threading.Lock()
        self._proposal = self._selected = self._base = None
        policy, route = self._current()
        require(
            route.needs_audit
            and task.plan.base_digest == source.base_digest
            and "repo_read" in task.work.project.operations
            and source.commit == registry.binding(task.principal).pinned_commit
        )
        repo = registry.resolve(task.principal, task.project_id)
        require(
            (scope.principal, scope.project_id, scope.repo_id)
            == (task.principal, task.project_id, repo[0])
        )
        require(
            all(
                type(paths) is frozenset
                for paths in (scope.allowed, scope.protected, scope.symlinks, scope.substantial)
            )
        )
        require(scope.substantial <= scope.allowed)
        require(0 < len(source.files) <= 128 and len(source.wire()) <= MAX_BYTES)
        require(
            len(set(source.handles)) == len(source.handles) == len(source.files)
            and all(_valid(h, ID) for h in source.handles)
        )
        paths = tuple(f.path for f in source.files)
        # The commit digest identifies preimages, not the random handle mapping.
        # Reconstruct B's exact approved payload before resolving any handle.
        context = source.payload(task.work.prompt, excerpts)
        require(payload_digest(context) == task.plan.payload_digest)
        self._handles = {
            handle: f
            for handle, f in zip(source.handles, source.files, strict=True)
            if f.path in excerpts
        }
        self._digests = {f.path: sha256(f.content).hexdigest() for f in source.files}
        self._validator = PatchValidator(
            self._digests, symlinks=scope.symlinks, protected=scope.protected
        )
        check_paths(paths, policy, route, self.task.work, self.scope)
        self._validator.validate(
            PatchSet(
                tuple(
                    FileChange(f.path, "modify", self._digests[f.path], f.content, f.mode)
                    for f in source.files
                )
            )
        )
        for f in source.files:
            require(f.mode == "100644")
            clean(_text(f.content), controls, task.principal)
        _private(root_fd, self._uid)
        require(not os.listdir(root_fd))
        self._root = os.dup(root_fd)

    def close(self):
        with self._lock:
            if self._root is not None:
                os.close(self._root)
                self._root = None

    def _current(self):
        policy = self.controls.policy()
        route = self.task.route(policy, self.registry)
        require(
            self._head(self.task) == self.source.commit and self.controls.current(self.task) is True
        )
        return policy, route

    def stage_manifest(self, manifest_id, manifest, chunks):
        with self._lock:
            require(self._base is None)
            self._current()
            self.source.receive(
                manifest,
                chunks,
                principal=self.task.principal,
                project_id=self.task.project_id,
                job_id=self.task.job_id,
                repo_id=self.scope.repo_id,
                manifest_id=manifest_id,
                current=lambda: self.controls.current(self.task),
            )
            self._base = self._create(self.source.files)
            return {"manifest_id": manifest_id}

    def _create(self, files):
        name = secrets.token_hex(16)
        os.mkdir(name, 0o700, dir_fd=self._root)
        try:
            with _opened(self._root, name, _DIR) as fd:
                identity = _private(fd, self._uid)
                _tree(fd, _layout(files), self._uid, write=True)
                _tree(fd, _layout(files), self._uid)
                self._current()
                return name, identity
        except Exception:
            _discard(self._root, name)
            raise

    def _verify(self, ref, files):
        require(ref is not None)
        name, identity = ref
        with _opened(self._root, name, _DIR) as fd:
            require(_private(fd, self._uid) == identity)
            _tree(fd, _layout(files), self._uid)

    def _validate(self, built, patch_id):
        policy, route = self._current()
        task, source = self.task, self.source
        require(
            type(built) is BuildResult
            and built.task == task
            and exact(built.execution, route.model, task.job_id)
        )
        require(len(built.frame) - 4 <= policy.limits["frame_bytes"])
        result = decode_frame(built.frame)
        validate_model_result("model_patch", result, {"base_digest": source.base_digest})
        require(result["tokens"] > 0)
        if route.slot:
            require(result["tokens"] <= policy.limits["profiles"][route.slot]["output_tokens"])
        limits = policy.limits["edit"]
        handles = self._handles
        changes, replacements = [], {}
        lines = size = 0
        for edit in result["replacements"]:
            require(edit["file"] in handles)
            old = handles[edit["file"]]
            content = edit["text"].encode()
            require(old.content != content)
            clean(edit["text"], self.controls, task.principal)
            for data in (old.content, content):
                _content(_text(data), policy, task.work)
            lines += changed_lines(old.content, content, limits["changed_lines"] - lines)
            size += len(content)
            replacements[old.path] = content
            changes.append(
                FileChange(old.path, "modify", self._digests[old.path], content, old.mode)
            )
        self._validator.validate(PatchSet(tuple(changes)))
        paths = tuple(sorted(replacements))
        check_paths(paths, policy, route, self.task.work, self.scope)
        risk = policy.classify(replace(task.work, edit=EditScope(paths, size, lines)))
        require(risk.level != "protected" and (not route.slot or risk.level == "low"))
        require(len(changes) <= limits["files"] and size <= limits["replacement_bytes"])
        files = tuple(replace(f, content=replacements.get(f.path, f.content)) for f in source.files)
        delta = payload_digest({path: sha256(replacements[path]).hexdigest() for path in paths})
        candidate = Candidate(
            task.principal,
            task.project_id,
            task.job_id,
            route.feature,
            source.base_digest,
            delta,
            tree_digest(source.commit, files),
            source.commit,
        )
        return _Proposal(patch_id, built, files, candidate)

    def propose(self):
        with self._lock:
            require(self._proposal is None)
            self._verify(self._base, self.source.files)
            proposal = self._validate(self._built(self.task), secrets.token_hex(16))
            with self.controls.fence(self.task):
                self._current()
                self._proposal = proposal
            return dict(patch_id=proposal.patch_id, base_digest=self.source.base_digest)

    def _check(self, trial, proposal, key, scheduler, runner):
        require(
            type(key) is Attempt
            and (key.principal, key.job_id) == (self.task.principal, self.task.job_id)
        )
        start = scheduler.advance(key, "test")
        if not start.allowed or start.key != key:
            scheduler.finish(key, verified_exit=True, success=False)
            raise Denied()
        passed = launched = False
        try:
            policy, _ = self._current()
            limits = OfflineLimits(
                policy.bindings[key.principal]["test_profile_digest"],
                start.deadline_ms,
                policy.limits["deadlines"]["test_seconds"],
                policy.limits["disk"]["scratch_gib"] * 2**30,
                policy.limits["frame_bytes"],
            )
            if runner.ready(key, limits) is not True:
                self.controls.incident(key.principal, "unverified_isolation")
                raise Denied()

            def tick():
                require(scheduler.advance(key, "tick").allowed)
                self._current()

            with _opened(self._root, trial[0], _DIR) as directory:
                require(_private(directory, self._uid) == trial[1])
                tick()
                launched = True
                result = runner.run(key, directory, limits, tick)
                tick()
                passed = (
                    type(result) is CheckResult
                    and result.tree_digest == proposal.candidate.tree_digest
                    and result.tests_passed is True
                    and result.prescan_passed is True
                )
        finally:
            empty = not launched
            try:
                if launched:
                    empty = runner.empty(key) is True
            finally:
                settled = scheduler.finish(key, verified_exit=empty, success=passed)
                if not empty:
                    self.controls.incident(key.principal, "unverified_isolation")
        require(passed and empty and settled.allowed)
        return result

    def apply_patch(
        self,
        patch_id,
        base_digest,
        *,
        key: Attempt,
        scheduler: LocalScheduler,
        runner: ConfinedChecks,
    ):
        """Called by the authenticated apply command with C's claimed test lease."""
        with self._lock:
            require(
                type(key) is Attempt
                and (key.principal, key.job_id) == (self.task.principal, self.task.job_id)
            )
            require(scheduler.status(key).phase == "reserved")
            try:
                proposal = self._proposal
                require(
                    proposal
                    and self._selected is None
                    and proposal.patch_id == patch_id
                    and base_digest == self.source.base_digest
                )
                self._verify(self._base, self.source.files)
                require(self._validate(proposal.result, patch_id) == proposal)
                trial = self._create(proposal.files)
            except Exception:
                scheduler.finish(key, verified_exit=True, success=False)
                raise
            try:
                checks = self._check(trial, proposal, key, scheduler, runner)
                with self.controls.fence(self.task):
                    self._verify(self._base, self.source.files)
                    self._verify(trial, proposal.files)
                    require(self._validate(proposal.result, patch_id) == proposal)
                    self._current()
                    self._selected = trial, checks
            except Exception:
                self._selected = None
                _discard(self._root, trial[0])
                raise
            return dict(patch_id=patch_id, base_digest=base_digest)

    def tested(self, task: Task) -> Tested:
        """Fresh private lookup. No filesystem path or approval bit leaves the worker."""
        with self._lock:
            require(task == self.task and self._selected is not None)
            proposal = self._proposal
            self._current()
            self._verify(self._base, self.source.files)
            trial, checks = self._selected
            self._verify(trial, proposal.files)
            changes = [
                dict(path=a.path, before=a.content.decode(), after=b.content.decode())
                for a, b in zip(self.source.files, proposal.files, strict=True)
                if a != b
            ]
            self._current()
            return Tested(
                proposal.candidate,
                proposal.patch_id,
                proposal.result.execution,
                json.dumps(changes, ensure_ascii=False, separators=(",", ":")),
                checks,
            )

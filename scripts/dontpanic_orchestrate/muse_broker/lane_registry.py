"""Offline pinned lane policy and atomic, per-principal FIFO slots."""

import re
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from threading import Lock
from typing import Protocol

from .contracts import PRINCIPALS
from .oauth_boundary import require

Repo = tuple[int, str]


@dataclass(frozen=True)
class LaneBinding:
    lane_id: str
    principal: str
    uid: int
    socket_path: str
    github_org: str
    installation_id: int
    registry_id: str
    allowed_repos: frozenset[Repo]
    roles: frozenset[str]
    policy_digest: str
    pinned_commit: str
    max_running: int = 1
    max_queued: int = 10


def _positive(value: int) -> bool:
    return type(value) is int and value > 0


def _name(value: str) -> bool:
    return (
        type(value) is str
        and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", value) is not None
        and not value.casefold().startswith("silex")
    )


class LaneRegistry:
    """Resolve projects only through the trusted project index supplied with the policy."""

    def __init__(
        self,
        bindings: tuple[LaneBinding, ...],
        projects: Mapping[str, Repo],
        *,
        policy_digest: str,
        pinned_commit: str,
    ):
        require(
            type(policy_digest) is str
            and re.fullmatch("[a-f0-9]{64}", policy_digest) is not None
            and type(pinned_commit) is str
            and re.fullmatch("[a-f0-9]{40}", pinned_commit) is not None
        )
        self._lanes: dict[str, LaneBinding] = {}
        ids: set[int] = set()
        names: set[str] = set()
        for lane in bindings:
            require(
                lane.principal in PRINCIPALS
                and lane.principal not in self._lanes
                and lane.lane_id == f"kids-{lane.principal}"
                and _positive(lane.uid)
                and _positive(lane.installation_id)
                and type(lane.socket_path) is str
                and re.fullmatch(r"(/[-A-Za-z0-9_][-A-Za-z0-9_.]*)+", lane.socket_path) is not None
                and _name(lane.github_org)
                and _name(lane.registry_id)
                and type(lane.roles) is frozenset
                and bool(lane.roles)
                and all(type(role) is str and role.strip() for role in lane.roles)
                and type(lane.allowed_repos) is frozenset
                and bool(lane.allowed_repos)
                and type(lane.max_running) is type(lane.max_queued) is int
                and lane.max_running == 1
                and lane.max_queued == 10
                and lane.policy_digest == policy_digest
                and lane.pinned_commit == pinned_commit
            )
            for other in self._lanes.values():
                require(
                    lane.uid != other.uid
                    and lane.installation_id != other.installation_id
                    and lane.socket_path.casefold() != other.socket_path.casefold()
                    and lane.github_org.casefold() != other.github_org.casefold()
                    and lane.registry_id.casefold() != other.registry_id.casefold()
                )
            for repo in lane.allowed_repos:
                require(type(repo) is tuple and len(repo) == 2)
                number, full = repo
                require(
                    _positive(number)
                    and number not in ids
                    and type(full) is str
                    and full.casefold() not in names
                )
                org, _, name = full.partition("/")
                require(org.casefold() == lane.github_org.casefold() and _name(name))
                ids.add(number)
                names.add(full.casefold())
            self._lanes[lane.principal] = lane
        require(set(self._lanes) == set(PRINCIPALS))
        self._projects = dict(projects)
        for repo in self._projects.values():
            require(
                type(repo) is tuple
                and len(repo) == 2
                and _positive(repo[0])
                and any(repo in lane.allowed_repos for lane in bindings)
            )

    def binding(self, principal: str) -> LaneBinding:
        require(principal in PRINCIPALS)
        return self._lanes[principal]

    def resolve(self, principal: str, project_id: str) -> Repo:
        lane = self.binding(principal)
        repo = self._projects.get(project_id)
        require(repo in lane.allowed_repos)
        return repo


@dataclass
class Slots:
    running: str | None
    queued: list[str]


class SlotStore(Protocol):
    def transaction(self, principal: str) -> AbstractContextManager[Slots]: ...


class InMemorySlotStore:
    def __init__(self):
        self._slots = {p: Slots(None, []) for p in PRINCIPALS}
        self._locks = {p: Lock() for p in PRINCIPALS}

    @contextmanager
    def transaction(self, principal: str) -> Iterator[Slots]:
        with self._locks[principal]:
            yield self._slots[principal]


class LaneScheduler:
    def __init__(self, registry: LaneRegistry, store: SlotStore):
        self._registry = registry
        self._store = store

    def enqueue(self, principal: str, job_id: str) -> None:
        lane = self._registry.binding(principal)
        with self._store.transaction(principal) as slots:
            require(
                type(job_id) is str
                and bool(job_id)
                and job_id != slots.running
                and job_id not in slots.queued
                and len(slots.queued) < lane.max_queued
            )
            slots.queued.append(job_id)

    def start(self, principal: str) -> str:
        self._registry.binding(principal)
        with self._store.transaction(principal) as slots:
            require(slots.running is None and bool(slots.queued))
            slots.running = slots.queued.pop(0)
            return slots.running

    def finish(self, principal: str, job_id: str) -> None:
        self._registry.binding(principal)
        with self._store.transaction(principal) as slots:
            require(slots.running is not None and slots.running == job_id)
            slots.running = None

    def cancel(self, principal: str, job_id: str) -> None:
        self._registry.binding(principal)
        with self._store.transaction(principal) as slots:
            if slots.running is not None and slots.running == job_id:
                slots.running = None
            else:
                require(job_id in slots.queued)
                slots.queued.remove(job_id)

"""One setup preview for a project, written only after the operator confirms.

``dontpanic projects add NAME PATH --onboard`` runs this. :func:`plan_setup`
compares what :mod:`intake.discovery` finds with what is already configured and
returns every setting and every write together; :func:`apply_setup` performs
exactly the writes that were shown.

Each setting says where its value comes from:

- ``confirmed``: already in the project's or the operator's configuration. Kept
  as it is, even when this run would propose something else.
- ``detected``: read from the repository on this run.
- ``suggested``: DontPanic's proposal. Nothing in the repository states it.
- ``chosen``: given by the operator for this run (``--set KEY=VALUE``).

A setting becomes ``confirmed`` by being written to the existing configuration
files, so no other record of the operator's answers is needed. A Firebase
project whose environment is unclear is asked about and never written.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from dontpanic_orchestrate import agent_surface, architecture_hook, plan_target
from dontpanic_orchestrate import environments_loader as el
from dontpanic_orchestrate import global_config as gc
from dontpanic_orchestrate import project_config as pc
from dontpanic_orchestrate import projects_registry as pr
from dontpanic_orchestrate import repo_onboarding as ro
from dontpanic_orchestrate import role_assignment as ra
from dontpanic_orchestrate import worker_profiles as wp
from dontpanic_orchestrate.config import resolvers
from dontpanic_orchestrate.config.worker_profiles import (
    harness_missing_capabilities_for_role,
    normalize_harness,
)
from dontpanic_orchestrate.intake import discovery

CONFIRMED = "confirmed"
DETECTED = discovery.DETECTED
SUGGESTED = discovery.SUGGESTED
CHOSEN = "chosen"

HOOK = "architecture_hook"
_ENV_KEYS = tuple(f"env.{tier}" for tier in el.DECLARABLE_TIERS)
_LIST_KEYS = ("human_gates", "protected_paths")
CHOICE_KEYS = (
    *_ENV_KEYS,
    "default_target_env",
    *_LIST_KEYS,
    "implementer",
    "auditor",
    "plans_dir",
    HOOK,
)
"""Settings an operator can choose with ``--set KEY=VALUE`` or at the prompt."""

SUGGESTED_GATES = ("pre_impl", "pre_merge")


class SetupError(ValueError):
    """Setup cannot go ahead. Raised before anything is written, unless the
    message says which files were."""


class SetupChangedError(SetupError):
    """What the operator confirmed is no longer what would happen. Nothing was
    written; ``setup`` is the new preview."""

    def __init__(self, setup: Setup) -> None:
        super().__init__(
            "the project changed since the preview; nothing was written. "
            "Check the new preview, then run setup again with the same choices"
        )
        self.setup = setup


@dataclass(frozen=True)
class SetupRequest:
    """What the operator asked for."""

    name: str
    path: Path
    choices: Mapping[str, str] = field(default_factory=dict)
    relink: bool = False  # --force: the name may move to this path
    notes: str | None = None


@dataclass(frozen=True)
class Setting:
    key: str
    value: Any
    source: str
    reason: str
    proposal: Setting | None = None  # beside a confirmed value: what this run found instead


@dataclass(frozen=True)
class AgentRow:
    """One registered worker and the roles it may hold."""

    name: str
    roles: tuple[str, ...]


@dataclass(frozen=True)
class Setup:
    """Everything the operator is asked to confirm, and nothing else is written."""

    request: SetupRequest
    root: Path
    config: Mapping[str, Any]  # the project config that the writes start from; not shown
    facts: discovery.ProjectFacts
    settings: tuple[Setting, ...]
    agents: tuple[AgentRow, ...]
    questions: tuple[str, ...]
    warnings: tuple[str, ...]
    files: ro.OnboardingPlan
    registered: bool
    registry_changes: Mapping[str, tuple[str | None, str]]  # entry field: saved value, new value

    def setting(self, key: str) -> Setting | None:
        return next((s for s in self.settings if s.key == key), None)

    @property
    def installs_hook(self) -> bool:
        hook = self.setting(HOOK)
        return hook is not None and hook.value == "install"

    @property
    def has_writes(self) -> bool:
        return bool(
            self.files.writes or self.registry_changes or not self.registered or self.installs_hook
        )


# ──────────────────────────────  planning  ──────────────────────────────


def parse_choices(pairs: list[str]) -> dict[str, str]:
    """``["plans_dir=plans"]`` → ``{"plans_dir": "plans"}``. Values are checked
    by :func:`plan_setup`, where the project is known."""
    choices: dict[str, str] = {}
    for pair in pairs:
        key, separator, value = pair.partition("=")
        key = key.strip()
        if not separator or key not in CHOICE_KEYS:
            raise SetupError(
                f"expected KEY=VALUE with one of {', '.join(CHOICE_KEYS)}; got {pair!r}"
            )
        choices[key] = value.strip()
    return choices


def plan_setup(request: SetupRequest) -> Setup:
    """Work out the whole setup for one project. Reads only.

    Raises :class:`SetupError` when the project cannot be set up safely: a
    configuration file that does not load, a name already used for another path,
    a plans directory outside the project, or an invalid choice.
    """
    root = _real(request.path)
    if not root.is_dir():
        raise SetupError(f"path does not exist or is not a directory: {root}")
    registered, registry_changes, others = _registry_changes(request, root)
    warnings = [f"This path is already registered as {', '.join(others)}."] if others else []
    config_path = pc.project_config_read_path(root)
    config_outside = _links_out(root, config_path)
    config = {} if config_outside else _load(config_path, pc.ProjectConfig) or {}
    if config_outside:
        warnings.append(
            f"{config_path.relative_to(root)} links outside the project, so it was not read and "
            "stays as it is. Settings that belong in it are shown here and not saved."
        )
    global_raw = _load(gc.config_path(), gc.GlobalConfig) or {}
    facts = discovery.discover_project(root)
    if facts.scan_truncated:
        warnings.append(
            "The scan stopped at its size limit, so detection is incomplete. "
            "Something not listed here may still exist."
        )

    # Setup writes default_target_env whenever it writes environments, so where the
    # config has it, an environment that is missing was left out. A config that
    # links out of the project cannot hold that answer, and after a scan that
    # stopped early another file may map the same environment differently.
    answered = bool(config.get("default_target_env")) or config_outside or facts.scan_truncated
    environments, env_questions, env_warnings = _environment_settings(
        root, facts, request.choices, answered
    )
    warnings += env_warnings
    tiers = [s.key.removeprefix("env.") for s in environments]
    roles, role_updates, role_warnings = _role_settings(
        None if config_outside else root, config, global_raw, request.choices
    )
    warnings += role_warnings
    target = _scalar(
        "default_target_env",
        config,
        request.choices,
        Setting(
            "default_target_env",
            next((t for t in ("dev", "staging") if t in tiers), pc.DEFAULT_TARGET_ENV),
            SUGGESTED,
            "plans that name no environment use it",
        ),
    )
    if target.value not in el.DECLARABLE_TIERS:
        warnings.append(
            "default_target_env in the project config is not one of "
            f"{', '.join(el.DECLARABLE_TIERS)}, so no plan can target it. Kept as it is."
        )
    settings = [
        *environments,
        target,
        _gates(config, request.choices, tiers),
        _protected_paths(root, config, request.choices, facts, bool(environments)),
        *roles,
        _plans_dir(root, config, request.choices, facts),
    ]
    updates = {
        s.key: list(s.value) if s.key in _LIST_KEYS else s.value
        for s in settings
        if s.source != CONFIRMED and s.key in pc.ProjectConfig.model_fields and s not in roles
    }
    hook = _hook_setting(root, registered or bool(others), request.choices)
    try:
        files = ro.plan_onboarding(
            root,
            name=request.name,
            settings={**updates, **role_updates},
            firebase_projects={
                s.key.removeprefix("env."): s.value for s in environments if s.source != CONFIRMED
            },
        )
    except ro.AmbiguousMarkersError as exc:
        raise SetupError(str(exc)) from exc
    except (OSError, RuntimeError) as exc:  # RuntimeError: a link that points at itself
        raise SetupError(f"cannot read a file that setup would change: {exc}") from exc
    return Setup(
        request=request,
        root=root,
        config=config,
        facts=facts,
        settings=(*settings, hook) if hook is not None else tuple(settings),
        agents=_agent_rows(),
        questions=tuple(env_questions),
        warnings=tuple(warnings),
        files=files,
        registered=registered,
        registry_changes=registry_changes,
    )


def _real(path: str | Path) -> Path:
    """``path`` without ``~`` and links. ``Path.resolve`` and ``Path.expanduser``
    raise for a link that points at itself and for a home that does not exist."""
    try:
        return Path(os.path.realpath(os.path.expanduser(path)))
    except ValueError:  # a null character: no file can have this name
        return Path(path)


def _links_out(root: Path, path: Path) -> bool:
    """Whether ``path`` leads outside the project. Setup neither reads nor writes
    such a file."""
    return not _real(path).is_relative_to(root)


def _load(path: Path, model: type[BaseModel]) -> dict[str, Any] | None:
    """The validated JSON object at ``path`` with only the keys it states, or
    ``None`` when there is no file. The loaders used at dispatch replace a broken
    file with defaults; writing after that would lose what it says.

    The error says where the file is wrong and what kind of problem it is. It
    never quotes a value, which can be private; pydantic's own messages do."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        model.model_validate(raw)
        return raw
    except ValidationError as exc:
        problem = "; ".join(
            f"{'.'.join(map(str, error['loc'])) or 'top level'!r} ({error['type'].replace('_', ' ')})"
            for error in exc.errors(include_input=False, include_url=False)
        )
    except json.JSONDecodeError as exc:
        problem = f"not valid JSON at line {exc.lineno}, column {exc.colno}"
    except OSError as exc:
        problem = exc.strerror or "it cannot be read"
    except (ValueError, RecursionError):
        problem = "not a readable JSON file"
    raise SetupError(f"{path} does not load: {problem}. Fix it and run setup again")


def _registry_changes(
    request: SetupRequest, root: Path
) -> tuple[bool, dict[str, tuple[str | None, str]], list[str]]:
    """Whether the name is registered, the entry fields this run changes with their
    saved and new values, and the other names this path is registered under."""
    if not pr.PROJECT_NAME_PATTERN.fullmatch(request.name):
        raise SetupError(
            f"project name {request.name!r} does not match {pr.PROJECT_NAME_PATTERN.pattern}"
        )
    registry = pr.Registry.model_validate(_load(pr.registry_path(), pr.Registry) or {})
    entries = registry.projects
    wanted = {
        "path": str(root),
        "default_implementer": request.choices.get("implementer"),
        "default_auditor": request.choices.get("auditor"),
        "notes": request.notes,
    }
    wanted = {key: value for key, value in wanted.items() if value is not None}
    others = [e.name for e in entries if e.name != request.name and _real(e.path) == root]
    entry = next((e for e in entries if e.name == request.name), None)
    if entry is None:
        return False, {key: (None, value) for key, value in wanted.items()}, others
    if _real(entry.path) == root:
        del wanted["path"]
    elif not request.relink:
        raise SetupError(
            f"project {request.name!r} already registered at {_registered_path(entry.path)}; "
            "pass --force to move it to this path"
        )
    saved = {key: getattr(entry, key) for key in wanted}
    changes = {key: (saved[key], new) for key, new in wanted.items() if saved[key] != new}
    return True, changes, others


def _registered_path(path: str) -> str:
    """A path from the registry as a message may show it. One that is not a directory
    can be any text, so it is not repeated, see :func:`_load`."""
    return repr(path) if os.path.isdir(_real(path)) else "a path that is not a directory"


def _scalar(
    key: str, config: Mapping[str, Any], choices: Mapping[str, str], proposal: Setting
) -> Setting:
    """Choice, else configured value, else proposal: the rule every setting follows."""
    if key in choices:
        return Setting(key, _choice(key, choices[key]), CHOSEN, "your choice for this run")
    if config.get(key) in (None, ""):
        return proposal
    value = config[key]
    return Setting(
        key,
        value,
        CONFIRMED,
        "in the project config",
        proposal=proposal if proposal.value != value else None,
    )


def _choice(key: str, text: str) -> Any:
    """Check and convert an operator's value for a setting with a fixed form."""
    if key == "default_target_env" and text not in el.DECLARABLE_TIERS:
        raise SetupError(f"{key} must be one of {', '.join(el.DECLARABLE_TIERS)}; got {text!r}")
    if key not in _LIST_KEYS:
        return text
    items = list(dict.fromkeys(item.strip() for item in text.split(",") if item.strip()))
    known = sorted(pc._known_gate_names())
    if key == "human_gates" and not set(items) <= set(known):
        raise SetupError(f"human_gates takes {', '.join(known)}; got {text!r}")
    return items


def _gates(config: Mapping[str, Any], choices: Mapping[str, str], tiers: list[str]) -> Setting:
    gates = list(SUGGESTED_GATES)
    reason = "a person approves before work starts and before merge"
    if "prod" in tiers:
        gates += [g for g in plan_target.PROD_REQUIRED_GATES if g not in gates]
        reason += "; prod plans also need on_escalation"
    return _scalar("human_gates", config, choices, Setting("human_gates", gates, SUGGESTED, reason))


def _protected_paths(
    root: Path,
    config: Mapping[str, Any],
    choices: Mapping[str, str],
    facts: discovery.ProjectFacts,
    has_environments: bool,
) -> Setting:
    paths = {p.path for p in facts.sensitive_paths}
    paths |= {f"{pc.PROJECT_CONFIG_DIRNAME}/", ro.AGENTS_FILENAME, ro.CLAUDE_FILENAME}
    if has_environments:
        paths.add(el.ENVIRONMENTS_FILENAME)
    setting = _scalar(
        "protected_paths",
        config,
        choices,
        Setting(
            "protected_paths",
            sorted(paths),
            SUGGESTED,
            "security rules, deploy targets, CI, secrets and agent instructions found here",
        ),
    )
    if setting.source == CHOSEN:
        for path in setting.value:
            _contained(root, path, f"protected_paths {path!r}")
    return setting


def _plans_dir(
    root: Path,
    config: Mapping[str, Any],
    choices: Mapping[str, str],
    facts: discovery.ProjectFacts,
) -> Setting:
    default = pc.DEFAULT_PLANS_DIR
    found = facts.plan_dirs
    if default in found or len(found) == 1:
        value = default if default in found else found[0]
        proposal = Setting("plans_dir", value, DETECTED, "it already holds plans")
    else:
        reason = "the usual place" if not found else f"plans exist in {', '.join(found)}"
        proposal = Setting("plans_dir", default, SUGGESTED, reason)
    setting = _scalar("plans_dir", config, choices, proposal)
    confirmed = setting.source == CONFIRMED  # then the value is not repeated, see _load
    label = "plans_dir in the project config" if confirmed else f"plans_dir {setting.value!r}"
    target = _contained(root, setting.value, label)
    if target == root:
        raise SetupError("plans_dir must be a directory inside the project, not the project itself")
    names = (ro.AGENTS_FILENAME, ro.CLAUDE_FILENAME, el.ENVIRONMENTS_FILENAME)
    # Files that setup writes: missing now, but in the way on the next run.
    written = {pc.project_config_path(root), *(root / name for name in names)}
    existing = next(p for p in (target, *target.parents) if p in written or os.path.lexists(p))
    if existing in written or not existing.is_dir():
        why = "choose one with --set" if confirmed else f"{existing.relative_to(root)} is a file"
        raise SetupError(f"{label} is not a directory: {why}")
    return setting


def _contained(root: Path, value: str, label: str) -> Path:
    """Resolve a project-relative path and refuse one that leaves the project.
    Callers may read or write plans anywhere under ``plans_dir``."""
    usable = value and not value.startswith("~") and value.isprintable()
    target = _real(root / value) if usable else None
    if target is None or not target.is_relative_to(root):
        raise SetupError(f"{label} is outside the project; choose a path inside it with --set")
    if Path(value).is_absolute():
        raise SetupError(f"{label} must be relative to the project")
    return target


def _environment_settings(
    root: Path, facts: discovery.ProjectFacts, choices: Mapping[str, str], answered: bool
) -> tuple[list[Setting], list[str], list[str]]:
    """Environments to show, open questions, and warnings.

    ``environments.json`` decides which environments plans may target, so once it
    exists, or the operator ``answered`` that there are none, nothing is added
    unless the operator chooses to.
    """
    declared: dict[str, str] = {}
    path = root / el.ENVIRONMENTS_FILENAME
    try:
        if _links_out(root, path):
            raise SetupError("it links outside the project, so it was not read")
        if (raw := _load(path, el.Environments)) is not None:
            for tier, block in el._check_declared_tiers(el.Environments.model_validate(raw)):
                declared[tier] = block.firebase_project or block.gcp_project
            answered = True
    except (SetupError, el.EnvironmentsValidationError) as exc:
        problem = f"environments.json stays as it is: {exc}"
        if any(key in choices for key in _ENV_KEYS):
            raise SetupError(problem) from exc
        return [], [], [problem]

    detected = {e.tier: e for e in facts.firebase_environments}
    settings: list[Setting] = []
    warnings: list[str] = []
    for tier, key in zip(el.DECLARABLE_TIERS, _ENV_KEYS, strict=True):
        found = detected.get(tier)
        proposal = found and Setting(key, found.project, DETECTED, found.evidence)
        if key in choices and choices[key] != declared.get(tier):
            project = choices[key]
            if tier in declared:
                raise SetupError(
                    f"environments.json already declares {tier} = {declared[tier]}; "
                    "edit that file to change it"
                )
            if project and not discovery.PROJECT_ID.fullmatch(project):
                raise SetupError(f"{key} must be a Firebase project ID; got {project!r}")
            if project:
                settings.append(Setting(key, project, CHOSEN, "your choice for this run"))
        elif tier in declared:
            if proposal is not None and proposal.value == declared[tier]:
                proposal = None
            settings.append(
                Setting(key, declared[tier], CONFIRMED, "in environments.json", proposal)
            )
        elif proposal is not None and not answered:
            settings.append(proposal)
        elif found is not None:
            warnings.append(
                f"{found.evidence} maps {tier} to {found.project}, which is not one of this "
                f"project's environments. It stays off; add it with {key}={found.project}."
            )

    settled = {s.value for s in settings}
    questions = [
        f"{ambiguity.detail}. Answer with env.dev=PROJECT, env.staging=PROJECT or env.prod=PROJECT."
        for ambiguity in facts.firebase_ambiguities
        if not settled.intersection(ambiguity.projects) and (ambiguity.projects or not settled)
    ]
    return settings, questions, warnings


def _role_settings(
    project_path: Path | None,
    config: Mapping[str, Any],
    global_raw: Mapping[str, Any],
    choices: Mapping[str, str],
) -> tuple[list[Setting], dict[str, Any], list[str]]:
    """Implementer and auditor, the config keys to write, and warnings.

    A role set in the operator's global config is confirmed there and is not
    copied into the project, so it keeps following the global value.
    ``project_path`` is ``None`` when the project's config must not be read.
    """
    project_cfg = pc.ProjectConfig.model_validate(config)
    global_cfg = gc.GlobalConfig.model_validate(global_raw)
    profiles = {**(global_cfg.worker_profiles or {}), **(project_cfg.worker_profiles or {})}
    found: dict[str, Setting] = {}
    layers: dict[str, str] = {}
    now = {r: resolvers.harness_and_model((project_cfg, global_cfg), r) for r in ra.ROLES}
    for role in ("implementer", "auditor"):
        resolved = ra.resolve_role_with_source(
            role, project_cfg=project_cfg, global_cfg=global_cfg, profiles=profiles
        )
        layers[role] = resolved.source_layer
        in_project = resolved.source_layer.startswith("project")
        same = normalize_harness(resolved.value) == normalize_harness(choices.get(role, ""))
        if role in choices and not (in_project and same):
            try:
                ra.assert_assignable(choices[role], role=role, project_path=project_path)
            except agent_surface.RegisterWorkerError as exc:
                raise SetupError(str(exc)) from exc
            found[role] = Setting(role, choices[role], CHOSEN, "your choice for this run")
        elif resolved.source_layer != "fallback":
            layer = "the project" if in_project else "your global"
            found[role] = Setting(role, resolved.value, CONFIRMED, f"in {layer} config")

    def harness(role: str) -> str | None:
        value = found[role].value if role in found else None
        return profiles[value].harness if value in profiles else value and normalize_harness(value)

    pair = {"implementer": pc.FALLBACK_IMPLEMENTER, "auditor": pc.FALLBACK_AUDITOR}
    for role, other in (("implementer", "auditor"), ("auditor", "implementer")):
        if role not in found:
            value = pair[role] if harness(other) != pair[role] else pair[other]
            reason = "a different vendor reviews the work"
            found[role] = Setting(role, value, SUGGESTED, reason)

    settings = [found["implementer"], found["auditor"]]
    warnings = [
        f"{s.key} {s.value!r} cannot be dispatched in that role. Kept as it is."
        for s in settings
        if not wp.is_dispatchable_name(s.value, project_path=project_path, role=s.key)
    ]
    if harness("implementer") == harness("auditor"):
        message = f"implementer and auditor are both {harness('auditor')}; review needs two vendors"
        if any(s.source == CHOSEN for s in settings):
            raise SetupError(message)
        warnings.append(f"{message}. Kept as they are.")

    updates: dict[str, Any] = {}
    for setting in settings:
        if setting.source == CHOSEN and layers[setting.key] == "project_roles":
            # That entry wins at dispatch, so it is the one to change. A model pinned
            # there belongs to its harness: it stays with that one and goes with another.
            block = updates.get("roles", config["roles"])
            entry, value = block[setting.key], setting.value
            if isinstance(entry, dict):
                if harness(setting.key) == now[setting.key][0]:
                    value = {**entry, "name": value}
                elif entry.get("model") not in (None, "", now[setting.key][1]):
                    warnings.append(
                        f"The model {entry['model']} pinned for {setting.key} is removed. "
                        "It is not in use now: the worker profile has its own."
                    )
            updates["roles"] = {**block, setting.key: value}
        elif setting.source != CONFIRMED:
            updates[setting.key] = setting.value
        elif not config:
            updates[setting.key] = None  # follow the global config, not the scaffold default

    if project_path is not None:  # say when a model stops applying or gets another agent
        after = pc.ProjectConfig.model_validate({**config, **updates})
        for role, old in now.items():
            new = resolvers.harness_and_model((after, global_cfg), role)
            if new != old and (new[1] or old[1]):
                was, will = (
                    f"{h} with {'model ' + m if m else 'its default model'}" for h, m in (old, new)
                )
                warnings.append(f"{role} runs on {was} now, and on {will} once this is written.")
    return settings, updates, warnings


def _hook_setting(root: Path, registered: bool, choices: Mapping[str, str]) -> Setting | None:
    """The pre-commit hook that ``projects add`` offers. ``None`` outside git.

    It is proposed when a project is first registered, under whatever name. On a
    later run a missing hook means the operator left it out or removed it, so it
    stays out.
    """
    if choices.get(HOOK, "skip") not in ("install", "skip"):
        raise SetupError(f"{HOOK} must be install or skip; got {choices[HOOK]!r}")
    if not (root / ".git").exists():
        return None
    try:
        paths = architecture_hook.HookPaths.from_repo(root)
        status = architecture_hook.status(root)
    except (OSError, ValueError) as exc:
        return Setting(HOOK, "skip", SUGGESTED, f"the git directory is not usable: {exc}")
    if status["installed"]:
        return Setting(HOOK, "installed", CONFIRMED, "already installed; left as it is")
    foreign = bool(status.get("foreign_hook_present"))
    if foreign and paths.backup_path.exists():
        return Setting(HOOK, "skip", SUGGESTED, f"{paths.backup_path.name} is in the way")
    reason = "a pre-commit hook that refreshes the architecture map"
    if foreign:
        reason += f"; your current hook still runs, as {paths.backup_path.name}"
    if HOOK in choices:
        return Setting(HOOK, choices[HOOK], CHOSEN, reason)
    if registered:
        return Setting(HOOK, "skip", SUGGESTED, f"not installed here; {HOOK}=install adds it")
    return Setting(HOOK, "install", SUGGESTED, reason)


def _agent_rows() -> tuple[AgentRow, ...]:
    return tuple(
        AgentRow(
            name,
            tuple(r for r in ra.ROLES if not harness_missing_capabilities_for_role(name, r)),
        )
        for name in ra.available_worker_executors()
    )


# ──────────────────────────────  confirming and writing  ──────────────────────────────

_PROMPT = "Write these changes? [y/N, or KEY=VALUE to change a setting] "


def confirm(
    setup: Setup, *, prompt: Callable[[str], str] = input, output: Callable[[str], None] = print
) -> tuple[Setup, bool]:
    """Ask until the operator accepts, declines, or changes a setting (which
    shows the new preview). Returns the setup that was answered."""
    while True:
        try:
            answer = prompt(_PROMPT).strip()
        except (EOFError, KeyboardInterrupt):
            return setup, False
        if "=" not in answer:
            return setup, answer.lower() in ("y", "yes")
        # "implementer=codex auditor=claude" is two choices; "a/, b/" is one value.
        pairs = re.split(r"\s+(?=[\w.]+=)", answer)
        try:
            choices = {**setup.request.choices, **parse_choices(pairs)}
            setup = plan_setup(replace(setup.request, choices=choices))
        except SetupError as exc:
            output(f"Not changed: {exc}")
        else:
            output(render_setup(setup))


def apply_setup(
    setup: Setup, *, on_write: Callable[[], None] = lambda: None
) -> tuple[pr.ProjectEntry, dict[str, object] | None]:
    """Write what ``setup`` shows: the files, the registry entry, then the hook.

    Plans again first and raises :class:`SetupChangedError` if anything shown, the
    project config, or a registry value to be replaced is different now: an edit
    saved while the prompt was open is not overwritten, also where the write itself
    would look the same.
    ``on_write`` is called just before the first write, and not when there is
    none. Returns the registry entry and the hook result.
    """
    now = plan_setup(setup.request)
    if now != setup:
        raise SetupChangedError(now)
    if setup.has_writes:
        on_write()
    fields = {key: new for key, (_, new) in setup.registry_changes.items()}
    try:
        ro.write_onboarding(setup.files)
        if setup.registered:
            entry = pr.update_project(setup.request.name, **fields)
        else:
            entry = pr.add_project(setup.request.name, **fields)
    except OSError as exc:
        raise SetupError(
            f"stopped at {exc.filename}: {exc.strerror}. Earlier files in the preview were "
            "written; running setup again is safe"
        ) from exc
    hook = setup.setting(HOOK)
    if hook is None:
        return entry, {"installed": False, "reason": "not a git repository"}
    if not setup.installs_hook:
        return entry, {"installed": hook.value == "installed", "reason": hook.reason}
    try:
        result = architecture_hook.install(setup.root, auto_regen=True)
    except OSError as exc:  # the hook is optional: report it, keep the setup
        return entry, {"installed": False, "reason": str(exc)}
    return entry, {
        "installed": True,
        "hook_path": result["hook_path"],
        "backed_up": bool(result["backed_up"]),
    }


# ──────────────────────────────  rendering  ──────────────────────────────

_MAX_ROWS = 12


def render_setup(setup: Setup) -> str:
    """The whole preview as text. Control characters in repository names are
    replaced, so a file name cannot redraw the terminal."""
    facts = setup.facts
    lines = [
        f"Setup preview for {setup.request.name} ({setup.root})",
        "",
        "Found in the repository",
    ]
    for label, values in (
        ("Languages", facts.languages),
        ("Platforms", facts.platforms),
        ("Package managers", facts.package_managers),
        ("Build systems", facts.build_systems),
        ("Test runners", facts.test_runners),
        ("CI and infrastructure", facts.infra),
        ("Firebase files", facts.firebase_files),
    ):
        lines.append(f"  {label}: {_joined(values)}")
    for purpose in ("test", "build"):
        rows = [
            f"[{c.source}] {c.command}{'' if c.directory == '.' else f' (in {c.directory})'}"
            f" - {c.evidence}"
            for c in facts.commands
            if c.purpose == purpose
        ]
        lines += _section(f"  {purpose.capitalize()} commands", rows)
    lines += _section("  Governance files", [f"{g.path} - {g.kind}" for g in facts.governance])

    lines += ["", "Settings"]
    by_key = {s.key: s for s in setup.settings}
    environments = [_setting_row(by_key[k]) for k in _ENV_KEYS if k in by_key]
    lines += _section("  Environments", environments)
    lines.append(f"    {_setting_row(by_key['default_target_env'])}")
    lines += _section("  Gates for new plans", [_setting_row(by_key["human_gates"])])
    lines += _section("  Protected paths for new plans", [_setting_row(by_key["protected_paths"])])
    lines += _section(
        "  Agent registry",
        [
            *(f"{a.name} can be {', '.join(a.roles)}" for a in setup.agents),
            _setting_row(by_key["implementer"]),
            _setting_row(by_key["auditor"]),
        ],
    )
    lines += _section("  Allowed plans directory", [_setting_row(by_key["plans_dir"])])
    if HOOK in by_key:
        lines += _section("  Git hook", [_setting_row(by_key[HOOK])])

    if setup.questions:
        lines += [
            "",
            *_section("Needs your answer (not written until you choose)", setup.questions),
        ]
    if setup.warnings or facts.problems:
        lines += ["", *_section("Check these", facts.problems, always=setup.warnings)]
    lines += ["", *_section("Changes", _change_rows(setup))]
    return "\n".join(
        "".join(c if c.isprintable() else "\N{REPLACEMENT CHARACTER}" for c in line)
        for line in lines
    )


def _change_rows(setup: Setup) -> list[str]:
    rows = []
    for action in setup.files.actions:
        verb = {"noop": "keep", "warn": "WARNING"}.get(action.action, action.action)
        path = action.path.relative_to(setup.root).as_posix()
        rows.append(f"{verb} {path} - {action.detail}")
    if not setup.registered:
        rows.append(f"register {setup.request.name} in {pr.registry_path()}")
    elif setup.registry_changes:
        changes = []
        for key, (saved, new) in setup.registry_changes.items():
            was = _registered_path(saved) if key == "path" else repr(saved)
            changes.append(f"{key} = {new}" + (f" (replaces {was})" if saved is not None else ""))
        rows.append(f"update {setup.request.name} in {pr.registry_path()} - {', '.join(changes)}")
    else:
        rows.append(f"keep {setup.request.name} in {pr.registry_path()}")
    if setup.installs_hook:
        rows.append(f"install {architecture_hook.HookPaths.from_repo(setup.root).hook_path}")
    return rows


def _setting_row(setting: Setting) -> str:
    row = f"[{setting.source}] {setting.key} = {_joined(setting.value)} - {setting.reason}"
    if (new := setting.proposal) is not None:
        row += f" (not applied: [{new.source}] {_joined(new.value)} - {new.reason})"
    return row


def _joined(value: Any) -> str:
    if isinstance(value, str):
        return value
    return ", ".join(value) or "none"


def _section(
    title: str, rows: list[str] | tuple[str, ...], *, always: tuple[str, ...] = ()
) -> list[str]:
    """``rows`` below a title, cut after :data:`_MAX_ROWS`. ``always`` is for rows
    the operator must see before confirming: they come first and are never cut."""
    indent = " " * (len(title) - len(title.lstrip()) + 2)
    shown = [*always, *rows[:_MAX_ROWS]] or ["none"]
    if len(rows) > _MAX_ROWS:
        shown.append(f"and {len(rows) - _MAX_ROWS} more (see --json)")
    return [title, *(f"{indent}{row}" for row in shown)]


def setup_to_public_dict(setup: Setup) -> dict[str, Any]:
    """The preview for ``--json``. File bodies are never included."""
    return {
        "facts": setup.facts.to_public_dict(),
        "settings": [asdict(s) for s in setup.settings],
        "agents": [{"name": a.name, "roles": list(a.roles)} for a in setup.agents],
        "questions": list(setup.questions),
        "warnings": [*setup.warnings, *setup.facts.problems],
        "changes": _change_rows(setup),
    }


__all__ = [
    "CHOICE_KEYS",
    "CHOSEN",
    "CONFIRMED",
    "DETECTED",
    "HOOK",
    "SUGGESTED",
    "AgentRow",
    "Setting",
    "Setup",
    "SetupChangedError",
    "SetupError",
    "SetupRequest",
    "apply_setup",
    "confirm",
    "parse_choices",
    "plan_setup",
    "render_setup",
    "setup_to_public_dict",
]

"""Read-only facts about one repository: language, runner, build, Firebase, governance.

:func:`discover_project` composes the existing detector
(:func:`architecture_baseline.detect_project`) with what that detector does not
report: the commands that run the tests and the build, the environment behind
each Firebase project, the governing documents, and where plans already live.

Facts are recomputed on every call and never stored. A command found written in
the repository is ``detected``; one that only follows a tool's convention is
``suggested``. A Firebase project whose environment is not stated stays
ambiguous, because guessing could point a dev plan at production.

Only files inside the repository are opened, and secret-shaped files (``.env``,
keys) are listed by name and never read.
"""

from __future__ import annotations

import json
import plistlib
import re
import shlex
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from dontpanic_orchestrate import architecture_baseline as baseline

DETECTED = "detected"
SUGGESTED = "suggested"

MAX_FILE_BYTES = 5_000_000
"""Larger files are reported and not read."""

_NOT_PROJECT_DIRS = frozenset(
    {"fixtures", "__fixtures__", "testdata", "Pods", "Carthage", "DerivedData", "third_party"}
)
"""Trees that hold other projects' files. A ``.firebaserc`` in a test fixture says
nothing about this repository."""

_EXTRA_LANGUAGES = {
    ".zig": "zig",
    ".rb": "ruby",
    ".java": "java",
    ".c": "c",
    ".cpp": "c++",
    ".cc": "c++",
    ".cs": "c#",
    ".php": "php",
    ".scala": "scala",
    ".ex": "elixir",
    ".exs": "elixir",
    ".hs": "haskell",
    ".lua": "lua",
    ".m": "objective-c",
    ".mm": "objective-c",
    ".dart": "dart",
    ".r": "r",
    ".jl": "julia",
    ".pl": "perl",
}
"""Names for the extensions the baseline detector reports only as unrecognized.
``.h`` is left out: C, C++ and Objective-C share it."""

_TIER_ALIASES = {
    "dev": "dev",
    "develop": "dev",
    "development": "dev",
    "staging": "staging",
    "stage": "staging",
    "stg": "staging",
    "prod": "prod",
    "production": "prod",
}
"""Firebase alias names that state an environment. ``default`` does not."""

PROJECT_ID = re.compile(r"[a-z][a-z0-9.:-]*[a-z0-9]")

_AGENT_DOCS = frozenset(
    {"agents.md", "claude.md", ".claude.md", "gemini.md", ".cursorrules", "copilot-instructions.md"}
)
_HIDDEN_AGENT_DOCS = (".claude/CLAUDE.md", ".cursor/rules")
_STANDARDS = re.compile(r"(.*[-_ ])?standards?")  # GLOBAL_STANDARDS.md, coding-standards.md

_RULES_FILES = frozenset({"firestore.rules", "storage.rules", "database.rules.json"})
_DEPLOY_FILES = frozenset({".firebaserc", "firebase.json", "environments.json"})
_CI_FILES = frozenset({".gitlab-ci.yml", "Jenkinsfile"})
_KEY_SUFFIXES = frozenset({".pem", ".p8", ".p12", ".jks", ".keystore"})
_ENV_SAMPLES = (".example", ".sample", ".template")

_JS_LOCKS = {
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "bun.lock": "bun",
    "bun.lockb": "bun",
    "package-lock.json": "npm",
}
_JS_RUNNERS = {
    "vitest": "vitest",
    "jest": "jest",
    "react-scripts": "jest",
    "playwright": "playwright",
    "@playwright/test": "playwright",
    "cypress": "cypress",
    "mocha": "mocha",
    "karma": "karma",
    "ava": "ava",
}
_PYTHON_PROJECT_FILES = (
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "noxfile.py",
    "pytest.ini",
    "requirements.txt",
    "requirements-dev.txt",
    "Pipfile",
)


@dataclass(frozen=True)
class Command:
    """One way to run the tests or the build, and what shows it."""

    purpose: str  # "test" | "build"
    runner: str
    command: str
    directory: str  # project-relative; "." is the root
    source: str  # DETECTED | SUGGESTED
    evidence: str


@dataclass(frozen=True)
class GovernanceFile:
    kind: str
    path: str


@dataclass(frozen=True)
class FirebaseEnvironment:
    """A Firebase project whose alias states its environment."""

    tier: str
    project: str
    evidence: str


@dataclass(frozen=True)
class FirebaseAmbiguity:
    """Firebase projects this repository names without a usable environment."""

    projects: tuple[str, ...]
    detail: str


@dataclass(frozen=True)
class SensitivePath:
    path: str
    reason: str


@dataclass(frozen=True)
class ProjectFacts:
    languages: tuple[str, ...]
    platforms: tuple[str, ...]
    package_managers: tuple[str, ...]
    build_systems: tuple[str, ...]
    test_runners: tuple[str, ...]
    infra: tuple[str, ...]
    commands: tuple[Command, ...]
    firebase_files: tuple[str, ...]
    firebase_environments: tuple[FirebaseEnvironment, ...]
    firebase_ambiguities: tuple[FirebaseAmbiguity, ...]
    governance: tuple[GovernanceFile, ...]
    plan_dirs: tuple[str, ...]
    sensitive_paths: tuple[SensitivePath, ...]
    problems: tuple[str, ...]
    scan_truncated: bool

    def to_public_dict(self) -> dict[str, Any]:
        return asdict(self)


# ──────────────────────────────  the scanned tree  ──────────────────────────────


class _Tree:
    """The bounded walk, as project-relative POSIX paths, plus contained reads."""

    def __init__(self, root: Path, scan_cap: int) -> None:
        self.root = root
        self.files: list[str] = []
        self.dirs: list[str] = []
        self.problems: list[str] = []
        entries, self.truncated = baseline._collect(root, scan_cap)
        for dirpath, dirnames, filenames in entries:
            here = PurePosixPath(dirpath.relative_to(root).as_posix())
            if _NOT_PROJECT_DIRS.intersection(here.parts):
                continue
            self.dirs.extend((here / d).as_posix() for d in dirnames if d not in _NOT_PROJECT_DIRS)
            self.files.extend((here / f).as_posix() for f in filenames)
        self._known = set(self.files)
        self._by_name: dict[str, list[str]] = {}
        for rel in self.files:
            self._by_name.setdefault(_name(rel), []).append(rel)

    def has(self, directory: str, name: str) -> bool:
        return _join(directory, name) in self._known

    def named(self, *names: str) -> list[str]:
        """Files with one of these names, nearest the root first."""
        found = [f for name in names for f in self._by_name.get(name, ())]
        return sorted(found, key=lambda f: (f.count("/"), f))

    def topmost(self, *names: str) -> list[str]:
        """Directories holding one of ``names``, without those nested under another."""
        return _outermost(_parent(f) for f in self.named(*names))

    def above(self, files: Iterable[str]) -> set[str]:
        """Every directory that holds one of ``files`` at any depth."""
        return {directory for f in files for directory in _lineage(_parent(f))}

    def read(self, rel: str) -> str:
        """The file's text, or ``""`` with a recorded problem."""
        return (self.read_bytes(rel) or b"").decode("utf-8", errors="replace")

    def read_in(self, directory: str, name: str) -> str:
        """The text of ``directory/name`` when it exists, else ``""``."""
        return self.read(_join(directory, name)) if self.has(directory, name) else ""

    def read_bytes(self, rel: str) -> bytes | None:
        path = self.root / rel
        try:
            if not path.is_file():
                raise OSError("not a regular file")
            if not path.resolve().is_relative_to(self.root):
                raise OSError("links outside the project")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise OSError(f"larger than {MAX_FILE_BYTES} bytes")
            return path.read_bytes()
        except OSError as exc:
            self.problem(f"{rel} was not read: {exc.strerror or exc}")
            return None

    def json(self, rel: str) -> dict[str, Any]:
        """The file's JSON object, or ``{}`` with a recorded problem."""
        raw = self.read_bytes(rel)
        if raw is None:
            return {}
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            data = None
        if not isinstance(data, dict):
            self.problem(f"{rel} is not a JSON object, so it was ignored")
            return {}
        return data

    def problem(self, message: str) -> None:
        if message not in self.problems:
            self.problems.append(message)


def _name(rel: str) -> str:
    return rel.rpartition("/")[2]


def _parent(rel: str) -> str:
    return rel.rpartition("/")[0] or "."


def _join(directory: str, name: str) -> str:
    return name if directory == "." else f"{directory}/{name}"


def _lineage(directory: str) -> list[str]:
    """``a/b`` → ``["a/b", "a", "."]``."""
    here = PurePosixPath(directory)
    return [here.as_posix(), *(p.as_posix() for p in here.parents)]


def _outermost(directories: Iterable[str]) -> list[str]:
    """Without those nested under another. Parents must come before children."""
    kept: dict[str, None] = {}
    for directory in directories:
        if not any(ancestor in kept for ancestor in _lineage(directory)):
            kept[directory] = None
    return list(kept)


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# ──────────────────────────────  test and build commands  ──────────────────────────────


def _javascript_commands(tree: _Tree) -> Iterable[Command]:
    for manifest in tree.named("package.json"):
        data = tree.json(manifest)
        scripts = {k: v for k, v in _mapping(data.get("scripts")).items() if isinstance(v, str)}
        directory = _parent(manifest)
        manager = _javascript_manager(tree, directory, data)
        tests = {n: s for n, s in scripts.items() if n == "test" and "no test specified" not in s}
        if not tests:
            tests = {n: s for n, s in scripts.items() if n.startswith("test:") and "watch" not in n}
        dependencies = {
            **_mapping(data.get("dependencies")),
            **_mapping(data.get("devDependencies")),
        }
        for name, script in tests.items():
            words = re.split(r"[\s;&|]+", script)
            named = [r for marker, r in _JS_RUNNERS.items() if marker in words]
            named += ["node:test"] if "node --test" in script else []
            named += [r for marker, r in _JS_RUNNERS.items() if marker in dependencies]
            yield Command(
                "test",
                named[0] if named else "package script",
                f"{manager} run {shlex.quote(name)}",
                directory,
                DETECTED,
                f'{manifest} script "{name}"',
            )
        if "build" in scripts:
            yield Command(
                "build",
                manager,
                f"{manager} run build",
                directory,
                DETECTED,
                f'{manifest} script "build"',
            )


def _javascript_manager(tree: _Tree, directory: str, manifest: dict[str, Any]) -> str:
    declared = str(manifest.get("packageManager") or "").split("@")[0]
    if declared in _JS_LOCKS.values():
        return declared
    for ancestor in _lineage(directory):
        for lock, manager in _JS_LOCKS.items():
            if tree.has(ancestor, lock):
                return manager
    return "npm"


def _python_commands(tree: _Tree) -> Iterable[Command]:
    setup_scripts = _setuptools_scripts(tree)
    manifests = (*tree.named(*_PYTHON_PROJECT_FILES), *setup_scripts)
    roots = dict.fromkeys(_parent(f) for f in manifests)
    tests_by_root: dict[str, list[str]] = {}
    for rel in tree.files:
        name = _name(rel)
        if name == "conftest.py" or re.fullmatch(r"(test_.*|.*_test)\.py", name):
            owner = next((d for d in _lineage(_parent(rel)) if d in roots), ".")
            tests_by_root.setdefault(owner, []).append(rel)

    for root in dict.fromkeys([*roots, *tests_by_root]):
        prefix = "python -m "
        for lock, runner_prefix in (
            ("uv.lock", "uv run "),
            ("poetry.lock", "poetry run "),
            ("Pipfile", "pipenv run "),
        ):
            if tree.has(root, lock):
                prefix = runner_prefix
                break
        tox = tree.read_in(root, "tox.ini")
        if "[testenv" in tox:
            yield Command("test", "tox", "tox", root, DETECTED, _join(root, "tox.ini"))
        if tree.has(root, "noxfile.py"):
            yield Command("test", "nox", "nox", root, DETECTED, _join(root, "noxfile.py"))

        tests = tests_by_root.get(root, [])
        pyproject = tree.read_in(root, "pyproject.toml")
        configured = (
            ("pytest.ini", tree.has(root, "pytest.ini")),
            ("pyproject.toml", "pytest" in pyproject),
            ("setup.cfg", "[tool:pytest]" in tree.read_in(root, "setup.cfg")),
            ("tox.ini", "[pytest]" in tox),
            ("requirements.txt", "pytest" in tree.read_in(root, "requirements.txt")),
            ("requirements-dev.txt", "pytest" in tree.read_in(root, "requirements-dev.txt")),
            ("Pipfile", "pytest" in tree.read_in(root, "Pipfile")),
        )
        evidence = [_join(root, name) for name, found in configured if found]
        evidence += [t for t in tests if _name(t) == "conftest.py"]
        if evidence:
            yield Command("test", "pytest", f"{prefix}pytest", root, DETECTED, evidence[0])
        elif tests:
            first = tree.read(tests[0])
            unittest = "unittest" in first and "pytest" not in first
            command = "python -m unittest discover" if unittest else f"{prefix}pytest"
            yield Command(
                "test",
                "unittest" if unittest else "pytest",
                command,
                root,
                SUGGESTED,
                f"{tests[0]}; no test runner is configured",
            )
        buildable = [_join(root, "pyproject.toml")] if "[build-system]" in pyproject else []
        buildable += [f for f in setup_scripts if _parent(f) == root]
        if buildable:
            command = "uv build" if prefix == "uv run " else "python -m build"
            yield Command("build", "python", command, root, SUGGESTED, buildable[0])


def _setuptools_scripts(tree: _Tree) -> list[str]:
    """``setup.py`` files that are package scripts, not modules of that name."""
    return [
        f for f in tree.named("setup.py") if re.search(r"\b(setuptools|distutils)\b", tree.read(f))
    ]


def _make_commands(tree: _Tree) -> Iterable[Command]:
    for makefile in tree.named("GNUmakefile", "Makefile", "makefile"):
        text = tree.read(makefile)
        for purpose, targets in (("test", ("test", "tests", "check")), ("build", ("build",))):
            for target in targets:
                if re.search(rf"^{target}[ \t]*:(?!=)", text, re.MULTILINE):
                    yield Command(
                        purpose,
                        "make",
                        f"make {target}",
                        _parent(makefile),
                        DETECTED,
                        f'{makefile} target "{target}"',
                    )
                    break


def _jvm_commands(tree: _Tree) -> Iterable[Command]:
    roots = tree.topmost("settings.gradle", "settings.gradle.kts") or tree.topmost(
        "build.gradle", "build.gradle.kts"
    )
    android_roots = tree.above(tree.named("AndroidManifest.xml"))
    for root in roots:
        android = root in android_roots
        wrapped = tree.has(root, "gradlew")
        gradle = "./gradlew" if wrapped else "gradle"
        source = DETECTED if wrapped else SUGGESTED
        evidence = _join(root, "gradlew") if wrapped else "Gradle build without a wrapper"
        yield Command("test", "gradle", f"{gradle} test", root, source, evidence)
        build = "assembleDebug" if android else "build"
        yield Command("build", "gradle", f"{gradle} {build}", root, source, evidence)
    for root in tree.topmost("pom.xml"):
        maven = "./mvnw" if tree.has(root, "mvnw") else "mvn"
        evidence = _join(root, "pom.xml")
        yield Command("test", "maven", f"{maven} test", root, DETECTED, evidence)
        yield Command("build", "maven", f"{maven} package", root, DETECTED, evidence)


def _xcode_commands(tree: _Tree) -> Iterable[Command]:
    containers = [
        d
        for d in tree.dirs
        if d.endswith((".xcodeproj", ".xcworkspace")) and ".xcodeproj/" not in d
    ]
    for container in containers:
        root = _parent(container)
        name = _name(container)
        flag = "-workspace" if name.endswith(".xcworkspace") else "-project"
        # With CocoaPods or a workspace, the project alone does not build.
        workspace = next(
            (d for d in containers if d.endswith(".xcworkspace") and _parent(d) == root), None
        )
        if flag == "-project" and workspace is not None:
            flag, name = "-workspace", _name(workspace)
        for scheme in tree.files:
            if _parent(scheme) != f"{container}/xcshareddata/xcschemes":
                continue
            label = PurePosixPath(scheme).stem
            target = f"{flag} {shlex.quote(name)} -scheme {shlex.quote(label)}"
            evidence = f'shared scheme "{label}"; add -destination for your simulator or device'
            if "<TestableReference" in tree.read(scheme):
                yield Command(
                    "test", "xctest", f"xcodebuild test {target}", root, SUGGESTED, evidence
                )
            yield Command("build", "xcode", f"xcodebuild build {target}", root, SUGGESTED, evidence)


def _toolchain_commands(tree: _Tree) -> Iterable[Command]:
    """Toolchains that ship their own test runner."""
    for manifest in tree.named("Package.swift"):
        root = _parent(manifest)
        if ".testTarget(" in tree.read(manifest):
            yield Command("test", "xctest", "swift test", root, DETECTED, manifest)
        yield Command("build", "swiftpm", "swift build", root, DETECTED, manifest)
    go_tests = tree.above(f for f in tree.files if f.endswith("_test.go"))
    for manifest in tree.named("go.mod"):
        root = _parent(manifest)
        if root in go_tests:
            yield Command("test", "go test", "go test ./...", root, DETECTED, manifest)
        yield Command("build", "go", "go build ./...", root, DETECTED, manifest)
    for root in tree.topmost("Cargo.toml"):
        manifest = _join(root, "Cargo.toml")
        yield Command("test", "cargo test", "cargo test", root, DETECTED, manifest)
        yield Command("build", "cargo", "cargo build", root, DETECTED, manifest)
    dart_tests = tree.above(f for f in tree.files if f.endswith("_test.dart"))
    for manifest in tree.named("pubspec.yaml"):
        root = _parent(manifest)
        if root in dart_tests:
            tool = "flutter" if _is_flutter(tree, manifest) else "dart"
            yield Command("test", f"{tool} test", f"{tool} test", root, DETECTED, manifest)
    ruby_specs = tree.above(f for f in tree.files if f.endswith("_spec.rb"))
    for manifest in tree.named("Gemfile"):
        root = _parent(manifest)
        if root in ruby_specs:
            yield Command("test", "rspec", "bundle exec rspec", root, DETECTED, manifest)


def _is_flutter(tree: _Tree, pubspec: str) -> bool:
    return re.search(r"^[ \t]*flutter:", tree.read(pubspec), re.MULTILINE) is not None


def _commands(tree: _Tree) -> tuple[Command, ...]:
    found = [
        command
        for detector in (
            _make_commands,
            _javascript_commands,
            _python_commands,
            _jvm_commands,
            _xcode_commands,
            _toolchain_commands,
        )
        for command in detector(tree)
    ]
    # Test commands first, nearest the root first; detector order breaks ties.
    return tuple(
        sorted(
            dict.fromkeys(found),
            key=lambda c: (c.purpose != "test", len(_lineage(c.directory)), c.directory),
        )
    )


def _platforms(tree: _Tree) -> tuple[str, ...]:
    found: set[str] = set()
    packages = [_mapping(tree.json(f).get("dependencies")) for f in tree.named("package.json")]
    if tree.named("AndroidManifest.xml"):
        found.add("android")
    if any("iphoneos" in tree.read(f).lower() for f in tree.named("project.pbxproj")):
        found.add("ios")
    if any(_is_flutter(tree, f) for f in tree.named("pubspec.yaml")):
        found.add("flutter")
    if any("react-native" in dependencies for dependencies in packages):
        found.add("react-native")
    return tuple(sorted(found))


# ──────────────────────────────  Firebase  ──────────────────────────────


def _firebase(
    tree: _Tree,
) -> tuple[tuple[str, ...], tuple[FirebaseEnvironment, ...], tuple[FirebaseAmbiguity, ...]]:
    files = tree.named(".firebaserc", "firebase.json")
    mentions: dict[str, list[str]] = {}  # project -> where it is named
    tiers: dict[str, dict[str, str]] = {}  # tier -> project -> where

    def mention(project: Any, where: str, tier: str | None = None) -> None:
        if not isinstance(project, str) or not PROJECT_ID.fullmatch(project):
            tree.problem(f"{where} does not name a Firebase project ID")
            return
        mentions.setdefault(project, []).append(where)
        if tier is not None:
            tiers.setdefault(tier, {}).setdefault(project, where)

    for rel in tree.named(".firebaserc"):
        for alias, project in _mapping(tree.json(rel).get("projects")).items():
            mention(project, f'{rel} alias "{alias}"', _TIER_ALIASES.get(alias.lower()))
    for rel in tree.files:
        name = _name(rel)
        if name == "google-services.json":
            files.append(rel)
            mention(_mapping(tree.json(rel).get("project_info")).get("project_id"), rel)
        elif name.startswith("GoogleService-Info") and name.endswith(".plist"):
            files.append(rel)
            try:
                plist = plistlib.loads(tree.read_bytes(rel) or b"")
            except Exception:  # noqa: BLE001 — plistlib raises parser-specific errors
                plist = None
            mention(_mapping(plist).get("PROJECT_ID"), rel)

    environments: list[FirebaseEnvironment] = []
    ambiguities: list[FirebaseAmbiguity] = []
    settled: set[str] = set()
    for tier, projects in tiers.items():
        if len(projects) > 1:
            named = ", ".join(f"{p} ({where})" for p, where in projects.items())
            ambiguities.append(
                FirebaseAmbiguity(tuple(projects), f"{tier} has more than one project: {named}")
            )
            settled.update(projects)
    for project, places in mentions.items():
        named_tiers = [tier for tier, projects in tiers.items() if project in projects]
        if project in settled:
            continue
        if len(named_tiers) == 1:
            tier = named_tiers[0]
            environments.append(FirebaseEnvironment(tier, project, tiers[tier][project]))
        elif named_tiers:
            ambiguities.append(
                FirebaseAmbiguity(
                    (project,), f"{project} is used for {' and '.join(named_tiers)} ({places[0]})"
                )
            )
        else:
            ambiguities.append(
                FirebaseAmbiguity(
                    (project,), f"{project} ({places[0]}) is not tied to dev, staging or prod"
                )
            )
    if tree.named("firebase.json") and not mentions:
        ambiguities.append(FirebaseAmbiguity((), "firebase.json is present but names no project"))
    order = ("dev", "staging", "prod")
    environments.sort(key=lambda e: order.index(e.tier))
    return tuple(dict.fromkeys(files)), tuple(environments), tuple(ambiguities)


# ──────────────────────────────  governance, plans, sensitive paths  ──────────────────────────────


def _governance(tree: _Tree, adr_markers: list[str]) -> tuple[GovernanceFile, ...]:
    found: list[GovernanceFile] = []
    for rel in tree.files:
        path = PurePosixPath(rel)
        lower = path.name.lower()
        if lower in _AGENT_DOCS:
            found.append(GovernanceFile("agent instructions", rel))
        elif path.suffix.lower() == ".md" and _STANDARDS.fullmatch(path.stem.lower()):
            found.append(GovernanceFile("standards", rel))
        elif path.name == "CODEOWNERS":
            found.append(GovernanceFile("code owners", rel))
        elif lower == "contributing.md":
            found.append(GovernanceFile("contributing guide", rel))
    found.extend(
        GovernanceFile("agent instructions", rel)
        for rel in _HIDDEN_AGENT_DOCS
        if (tree.root / rel).exists()
    )
    found.extend(
        GovernanceFile("standards", f"{d}/") for d in tree.dirs if _name(d).lower() == "standards"
    )
    # The detector marks ADR directories and single ADR files; a repository can
    # hold hundreds of the latter, so name the directory they are in.
    directories = set(tree.dirs)
    for marker in adr_markers:
        if marker in directories:
            found.append(GovernanceFile("decision records", f"{marker}/"))
        elif marker in tree._known:
            directory = _parent(marker)
            where = marker if directory == "." else f"{directory}/"
            found.append(GovernanceFile("decision records", where))
    return tuple(sorted(set(found), key=lambda g: (g.kind, g.path.count("/"), g.path)))


def _plan_dirs(tree: _Tree) -> tuple[str, ...]:
    """Directories that already hold plan directories (``plan.md`` + ``features.json``)."""
    plans = [_parent(f) for f in tree.named("features.json") if tree.has(_parent(f), "plan.md")]
    return tuple(_outermost(_parent(plan) for plan in plans if _parent(plan) != "."))


def _sensitive_paths(
    tree: _Tree, governance: tuple[GovernanceFile, ...]
) -> tuple[SensitivePath, ...]:
    found: dict[str, str] = {}
    for rel in tree.files:
        name = _name(rel)
        if name in _RULES_FILES:
            found[rel] = "Firebase security rules"
        elif name in _DEPLOY_FILES:
            found[rel] = "chooses the deploy target"
        elif name in _CI_FILES:
            found[rel] = "CI runs it with repository access"
        elif re.fullmatch(r"\.env(\..+)?", name) and not name.endswith(_ENV_SAMPLES):
            found[rel] = "may hold secrets"
        elif PurePosixPath(name).suffix in _KEY_SUFFIXES:
            found[rel] = "may hold a private key"
    if ".github/workflows" in tree.dirs:
        found[".github/workflows/"] = "CI runs it with repository access"
    for doc in governance:
        if doc.kind in ("agent instructions", "standards"):
            found[doc.path] = "governs how agents work here"
    return tuple(SensitivePath(path, found[path]) for path in sorted(found))


# ──────────────────────────────  entry point  ──────────────────────────────


def discover_project(root: Path, *, scan_cap: int | None = None) -> ProjectFacts:
    """Inspect ``root`` and report its facts. Reads only; deterministic; bounded."""
    root = Path(root).resolve()
    cap = baseline.SCAN_ENTRY_CAP if scan_cap is None else scan_cap
    profile = baseline.detect_project(root, scan_cap=cap)
    tree = _Tree(root, cap)
    commands = _commands(tree)
    firebase_files, environments, ambiguities = _firebase(tree)
    governance = _governance(tree, profile["adr"])
    languages = {*profile["languages"]}
    languages.update(
        _EXTRA_LANGUAGES[ext]
        for ext in profile["unrecognized_extensions"]
        if ext in _EXTRA_LANGUAGES
    )
    build_systems = {
        *profile["build_systems"],
        *(c.runner for c in commands if c.purpose == "build"),
    }
    if not _setuptools_scripts(tree):
        build_systems.discard("setuptools")  # some other module called setup.py
    runners = {*profile["test_frameworks"], *(c.runner for c in commands if c.purpose == "test")}
    return ProjectFacts(
        languages=tuple(sorted(languages)),
        platforms=_platforms(tree),
        package_managers=tuple(profile["package_managers"]),
        build_systems=tuple(sorted(build_systems)),
        test_runners=tuple(sorted(runners)),
        infra=tuple(profile["infra"]),
        commands=commands,
        firebase_files=firebase_files,
        firebase_environments=environments,
        firebase_ambiguities=ambiguities,
        governance=governance,
        plan_dirs=_plan_dirs(tree),
        sensitive_paths=_sensitive_paths(tree, governance),
        problems=tuple(tree.problems),
        scan_truncated=tree.truncated or profile["scan_truncated"],
    )


__all__ = [
    "DETECTED",
    "PROJECT_ID",
    "SUGGESTED",
    "Command",
    "FirebaseAmbiguity",
    "FirebaseEnvironment",
    "GovernanceFile",
    "ProjectFacts",
    "SensitivePath",
    "discover_project",
]

"""C1 Project Init + Discovery (#181): the read-only facts about a repository."""

from __future__ import annotations

import json
import os
import plistlib
import threading
from pathlib import Path

import pytest

from dontpanic_orchestrate import architecture_baseline
from dontpanic_orchestrate.intake import discovery
from dontpanic_orchestrate.tests._timing import wait_until


def _write(root: Path, files: dict[str, str | dict]) -> Path:
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content))
    return root


def _commands(facts: discovery.ProjectFacts, purpose: str = "test") -> list[tuple[str, str, str]]:
    return [(c.command, c.directory, c.source) for c in facts.commands if c.purpose == purpose]


def test_empty_repository_reports_nothing(tmp_path):
    facts = discovery.discover_project(tmp_path)
    found = {k: v for k, v in facts.to_public_dict().items() if v}
    assert found == {}


# ── languages, runners, build ───────────────────────────────────────────────


def test_python_repository(tmp_path):
    _write(
        tmp_path,
        {
            "pyproject.toml": "[build-system]\nrequires = []\n[tool.pytest.ini_options]\n",
            "uv.lock": "",
            "src/app.py": "",
            "tests/test_app.py": "import pytest\n",
        },
    )
    facts = discovery.discover_project(tmp_path)
    assert facts.languages == ("python",)
    assert facts.test_runners == ("pytest",)
    assert _commands(facts) == [("uv run pytest", ".", "detected")]
    assert _commands(facts, "build") == [("uv build", ".", "suggested")]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"pytest.ini": "", "poetry.lock": ""}, ("poetry run pytest", ".", "detected")),
        ({"requirements.txt": "pytest==8\n"}, ("python -m pytest", ".", "detected")),
        ({"api/tests/conftest.py": ""}, ("python -m pytest", ".", "detected")),
        ({"tox.ini": "[testenv]\n"}, ("tox", ".", "detected")),
        ({"noxfile.py": ""}, ("nox", ".", "detected")),
        # Test files alone do not say which runner the project uses.
        ({"test_a.py": "def test_a(): pass\n"}, ("python -m pytest", ".", "suggested")),
        (
            {"test_a.py": "import unittest\n"},
            ("python -m unittest discover", ".", "suggested"),
        ),
        (
            {"api/requirements.txt": "", "api/tests/test_a.py": "import pytest\n"},
            ("python -m pytest", "api", "suggested"),
        ),
    ],
)
def test_python_test_commands(tmp_path, files, expected):
    assert _commands(discovery.discover_project(_write(tmp_path, files))) == [expected]


def test_a_module_called_setup_is_not_a_package_script(tmp_path):
    _write(tmp_path, {"pkg/setup.py": "def setup(): ...\n"})
    facts = discovery.discover_project(tmp_path)
    assert facts.build_systems == ()
    assert _commands(facts, "build") == []

    _write(tmp_path, {"setup.py": "from setuptools import setup\n"})
    assert "setuptools" in discovery.discover_project(tmp_path).build_systems


@pytest.mark.parametrize(
    ("extra", "manager"),
    [
        ({}, "npm"),
        ({"yarn.lock": ""}, "yarn"),
        ({"pnpm-lock.yaml": ""}, "pnpm"),
        ({"bun.lock": ""}, "bun"),
    ],
)
def test_javascript_repository(tmp_path, extra, manager):
    scripts = {"test": "vitest run", "build": "vite build", "test:watch": "vitest"}
    _write(tmp_path, {"package.json": {"scripts": scripts}, "src/a.ts": "", **extra})
    facts = discovery.discover_project(tmp_path)
    assert facts.languages == ("typescript",)
    assert facts.test_runners == ("vitest",)
    assert _commands(facts) == [(f"{manager} run test", ".", "detected")]
    assert _commands(facts, "build") == [(f"{manager} run build", ".", "detected")]


def test_javascript_workspace_uses_the_root_lockfile_and_declared_manager(tmp_path):
    _write(
        tmp_path,
        {
            "yarn.lock": "",
            "a/package.json": {"scripts": {"test": "node --test"}},
            "b/package.json": {
                "packageManager": "pnpm@9.1.0",
                "scripts": {"test:unit": "run-it", "test:watch": "run-it -w"},
                "devDependencies": {"jest": "1"},
            },
        },
    )
    facts = discovery.discover_project(tmp_path)
    assert _commands(facts) == [
        ("yarn run test", "a", "detected"),
        ("pnpm run test:unit", "b", "detected"),
    ]
    assert facts.test_runners == ("jest", "node:test")


def test_the_npm_placeholder_script_is_not_a_test_command(tmp_path):
    placeholder = 'echo "Error: no test specified" && exit 1'
    _write(tmp_path, {"package.json": {"scripts": {"test": placeholder}}})
    assert _commands(discovery.discover_project(tmp_path)) == []


def test_mobile_repository(tmp_path):
    scheme = "ios/My App.xcodeproj/xcshareddata/xcschemes/"
    _write(
        tmp_path,
        {
            "ios/My App.xcodeproj/project.pbxproj": "SDKROOT = iphoneos;",
            f"{scheme}My App.xcscheme": "<TestableReference",
            f"{scheme}NoTests.xcscheme": "<Scheme",
            "ios/App/A.swift": "",
            "android/settings.gradle.kts": "",
            "android/gradlew": "",
            "android/app/build.gradle.kts": "",
            "android/app/src/main/AndroidManifest.xml": "",
            "android/app/src/main/A.kt": "",
            "android/app/src/main/B.java": "",
        },
    )
    facts = discovery.discover_project(tmp_path)
    assert facts.languages == ("java", "kotlin", "swift")
    assert facts.platforms == ("android", "ios")
    assert set(facts.test_runners) == {"gradle", "xctest"}
    target = "-project 'My App.xcodeproj' -scheme 'My App'"
    # The scheme is real but the command still needs a destination.
    assert _commands(facts) == [
        ("./gradlew test", "android", "detected"),
        (f"xcodebuild test {target}", "ios", "suggested"),
    ]
    assert ("./gradlew assembleDebug", "android", "detected") in _commands(facts, "build")
    assert {"gradle", "xcode"} <= set(facts.build_systems)


def test_a_workspace_is_used_instead_of_the_project_inside_it(tmp_path):
    _write(
        tmp_path,
        {
            "App.xcodeproj/xcshareddata/xcschemes/App.xcscheme": "<TestableReference",
            "App.xcodeproj/project.xcworkspace/contents.xcworkspacedata": "",
            "App.xcworkspace/contents.xcworkspacedata": "",
        },
    )
    assert _commands(discovery.discover_project(tmp_path)) == [
        ("xcodebuild test -workspace App.xcworkspace -scheme App", ".", "suggested")
    ]


def test_cross_platform_mobile(tmp_path):
    _write(
        tmp_path,
        {
            "flutter_app/pubspec.yaml": "dependencies:\n  flutter:\n    sdk: flutter\n",
            "flutter_app/test/a_test.dart": "",
            "rn/package.json": {"dependencies": {"react-native": "1"}},
        },
    )
    facts = discovery.discover_project(tmp_path)
    assert facts.platforms == ("flutter", "react-native")
    assert "dart" in facts.languages
    assert _commands(facts) == [("flutter test", "flutter_app", "detected")]


def test_mixed_repository_lists_every_runner_nearest_the_root_first(tmp_path):
    _write(
        tmp_path,
        {
            "Makefile": "TEST := 1\nbuild:\n\ttrue\ntest: build\n\ttrue\n",
            "api/go.mod": "",
            "api/a_test.go": "",
            "core/Cargo.toml": "",
            "core/crates/x/Cargo.toml": "",
            "jvm/pom.xml": "",
            "kit/Package.swift": ".testTarget(name: ",
            "web/package.json": {"scripts": {"test": "jest"}},
            "ruby/Gemfile": "",
            "ruby/spec/a_spec.rb": "",
        },
    )
    facts = discovery.discover_project(tmp_path)
    assert _commands(facts) == [
        ("make test", ".", "detected"),
        ("go test ./...", "api", "detected"),
        ("cargo test", "core", "detected"),
        ("mvn test", "jvm", "detected"),
        ("swift test", "kit", "detected"),
        ("bundle exec rspec", "ruby", "detected"),
        ("npm run test", "web", "detected"),
    ]
    assert _commands(facts, "build")[0] == ("make build", ".", "detected")


def test_every_unrecognized_extension_the_detector_reports_has_a_language():
    unnamed = architecture_baseline.SOURCE_LIKE_EXTRA_EXTENSIONS - set(discovery._EXTRA_LANGUAGES)
    assert unnamed == {".h"}  # shared by C, C++ and Objective-C


# ── Firebase environments ───────────────────────────────────────────────────


def _firebaserc(root: Path, aliases: dict, at: str = ".firebaserc") -> discovery.ProjectFacts:
    return discovery.discover_project(_write(root, {at: {"projects": aliases}}))


def _environments(facts: discovery.ProjectFacts) -> dict[str, str]:
    return {e.tier: e.project for e in facts.firebase_environments}


def test_named_aliases_state_their_environment(tmp_path):
    facts = _firebaserc(
        tmp_path,
        {"production": "app-p1", "development": "app-d1", "stage": "app-s1", "default": "app-d1"},
    )
    assert _environments(facts) == {"dev": "app-d1", "staging": "app-s1", "prod": "app-p1"}
    assert facts.firebase_environments[0].evidence == '.firebaserc alias "development"'
    assert facts.firebase_ambiguities == ()


@pytest.mark.parametrize(
    ("aliases", "mapped", "ambiguous"),
    [
        # "default" could be production, so its environment is never guessed.
        ({"default": "app-one"}, {}, [("app-one",)]),
        ({"default": "app-prod-1"}, {}, [("app-prod-1",)]),
        ({"dev": "app-d1", "qa": "app-qa"}, {"dev": "app-d1"}, [("app-qa",)]),
        ({"prod": "app-a", "production": "app-b"}, {}, [("app-a", "app-b")]),
        ({"dev": "app-one", "prod": "app-one"}, {}, [("app-one",)]),
    ],
)
def test_ambiguous_firebase_mappings_are_reported_not_guessed(tmp_path, aliases, mapped, ambiguous):
    facts = _firebaserc(tmp_path, aliases)
    assert _environments(facts) == mapped
    assert [a.projects for a in facts.firebase_ambiguities] == ambiguous


def test_nested_firebase_config_is_found_and_fixtures_are_ignored(tmp_path):
    _firebaserc(tmp_path, {"dev": "fixture-app"}, at="tests/fixtures/x/.firebaserc")
    facts = _firebaserc(tmp_path, {"dev": "app-d1"}, at="backend/.firebaserc")
    assert _environments(facts) == {"dev": "app-d1"}
    assert facts.firebase_files == ("backend/.firebaserc",)


def test_mobile_firebase_files_name_a_project_without_an_environment(tmp_path):
    _write(tmp_path, {"app/google-services.json": {"project_info": {"project_id": "app-a1"}}})
    (tmp_path / "GoogleService-Info.plist").write_bytes(plistlib.dumps({"PROJECT_ID": "app-i1"}))
    facts = discovery.discover_project(tmp_path)
    assert facts.firebase_environments == ()
    assert {a.projects for a in facts.firebase_ambiguities} == {("app-a1",), ("app-i1",)}


def test_firebase_json_without_a_project_is_reported(tmp_path):
    facts = discovery.discover_project(_write(tmp_path, {"firebase.json": {}}))
    assert [a.projects for a in facts.firebase_ambiguities] == [()]


# ── governance, plans, sensitive paths ──────────────────────────────────────


def test_governance_files(tmp_path):
    _write(
        tmp_path,
        {
            "AGENTS.md": "",
            "CLAUDE.md": "",
            "web/AGENTS.md": "",
            ".claude/CLAUDE.md": "",
            ".github/copilot-instructions.md": "",
            ".github/CODEOWNERS": "",
            "docs/GLOBAL_STANDARDS.md": "",
            "docs/standards-meeting-notes.md": "",
            "docs/adr/0001-x.md": "",
            "docs/adr/ADR-002-y.md": "",
            "notes/ADR-003-z.md": "",
            "notes/ADR-004-z.md": "",
        },
    )
    found = {(g.kind, g.path) for g in discovery.discover_project(tmp_path).governance}
    assert found == {
        ("agent instructions", "AGENTS.md"),
        ("agent instructions", "CLAUDE.md"),
        ("agent instructions", "web/AGENTS.md"),
        ("agent instructions", ".claude/CLAUDE.md"),
        ("agent instructions", ".github/copilot-instructions.md"),
        ("code owners", ".github/CODEOWNERS"),
        ("standards", "docs/GLOBAL_STANDARDS.md"),
        ("decision records", "docs/adr/"),
        ("decision records", "notes/"),
    }


def test_plan_directories(tmp_path):
    plan = {"plan.md": "", "features.json": "{}"}
    _write(
        tmp_path,
        {
            f"{base}/{name}": text
            for base in ("plans/a", "plans/a/evidence/b", "tests/fixtures/c")
            for name, text in plan.items()
        },
    )
    assert discovery.discover_project(tmp_path).plan_dirs == ("plans",)


def test_secret_shaped_files_are_listed_and_never_opened(tmp_path, monkeypatch):
    _write(tmp_path, {".env": "K=1", "api/.env.local": "K=1", ".env.example": "", "k/a.pem": "x"})
    opened: list[str] = []
    real = discovery._Tree.read_bytes
    monkeypatch.setattr(
        discovery._Tree, "read_bytes", lambda self, rel: opened.append(rel) or real(self, rel)
    )
    paths = {p.path for p in discovery.discover_project(tmp_path).sensitive_paths}
    assert paths == {".env", "api/.env.local", "k/a.pem"}
    assert opened == []


# ── malformed input, containment, truncation ────────────────────────────────


def test_malformed_files_are_reported_and_ignored(tmp_path):
    _write(
        tmp_path,
        {
            ".firebaserc": "{not json",
            "a/package.json": "[]",
            "b/package.json": "",
            "c/package.json": {"scripts": ["test"], "dependencies": "x"},
            "d/.firebaserc": {"projects": {"dev": 7, "prod": "Not An Id"}},
            "e/GoogleService-Info.plist": "<plist",
        },
    )
    (tmp_path / "f").mkdir()
    (tmp_path / "f/package.json").write_bytes(b"\xff\xfe\x00")
    facts = discovery.discover_project(tmp_path)
    assert facts.firebase_environments == ()
    assert _commands(facts) == []
    for rel in (".firebaserc", "a/", "b/", "d/.firebaserc", "e/", "f/"):
        assert any(p.startswith(rel) for p in facts.problems), rel


@pytest.mark.parametrize(
    "manifest", ["package.json", "pyproject.toml", "requirements.txt", "Gemfile"]
)
def test_a_manifest_outside_the_project_or_over_the_limit_is_never_opened(
    tmp_path, monkeypatch, manifest
):
    """Neither by discovery nor by the detector it composes."""
    text = '{"scripts": {"test": "jest"}, "dependencies": {"react": "1"}}'
    outside = _write(tmp_path / "outside", {manifest: text})
    repo = _write(tmp_path / "repo", {f"big/{manifest}": text, f"ok/{manifest}": text})
    os.truncate(repo / "big" / manifest, 5_000_001)
    (repo / "out").mkdir()
    (repo / "out" / manifest).symlink_to(outside / manifest)
    (repo / "in").mkdir()
    (repo / "in" / manifest).symlink_to(repo / "ok" / manifest)
    opened: set[str] = set()
    real = Path.open

    def spy(self: Path, *args, **kwargs):
        opened.add(self.parent.name)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", spy)
    profile = architecture_baseline.detect_project(repo)
    assert opened == {"in", "ok"}
    assert set(profile["app_frameworks"]) == {f"in/{manifest}", f"ok/{manifest}"}

    opened.clear()
    facts = discovery.discover_project(repo)
    assert opened == {"in", "ok"}
    assert {c.directory for c in facts.commands} <= {"in", "ok"}
    if manifest != "Gemfile":  # read only when there are specs to run
        assert set(facts.problems) == {
            f"big/{manifest} was not read: larger than 5000000 bytes",
            f"out/{manifest} was not read: links outside the project",
        }


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_a_named_pipe_does_not_block_the_scan(tmp_path):
    pipe = tmp_path / "package.json"
    os.mkfifo(pipe)
    found: list[discovery.ProjectFacts] = []
    scan = threading.Thread(
        target=lambda: found.append(discovery.discover_project(tmp_path)), daemon=True
    )
    scan.start()
    try:
        wait_until(lambda: not scan.is_alive(), "the scan is blocked on the pipe")
    finally:
        if scan.is_alive():  # end the blocked read, so the thread ends too
            os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
        pipe.unlink()
    assert found[0].problems == ("package.json was not read: not a regular file",)


def test_truncated_scan_is_flagged_and_keeps_root_facts(tmp_path):
    _write(tmp_path, {".firebaserc": {"projects": {"dev": "app-d1"}}, "z/deep/go.mod": ""})
    facts = discovery.discover_project(tmp_path, scan_cap=1)
    assert facts.scan_truncated is True
    assert _environments(facts) == {"dev": "app-d1"}
    assert discovery.discover_project(tmp_path).scan_truncated is False


def test_discovery_is_repeatable(tmp_path):
    _write(tmp_path, {"package.json": {"scripts": {"test": "jest"}}, "a.py": "", "AGENTS.md": ""})
    assert discovery.discover_project(tmp_path) == discovery.discover_project(tmp_path)

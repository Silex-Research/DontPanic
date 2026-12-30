"""The wheel's ``firebase`` extra enforces its urllib3 and pyjwt floors (DPN-002, #177).

Each test installs the built wheel into an empty virtual environment, with uv or the way
pipx does: pip installing into an environment of the app's own.

``local`` installs use an index of empty wheels that also offers a version below each
floor, so only the floor can rule that version out and no network is needed. ``real``
installs use the published packages, from uv's cache or PyPI.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from packaging.utils import canonicalize_name
from packaging.version import Version

from dontpanic_orchestrate.tests.test_wheel_standalone import wheel_path  # noqa: F401  # fixture

FLOORS = {"urllib3": "2.8.0", "pyjwt": "2.14.0"}
LOCAL_INDEX = [  # (name, version, requirements)
    ("pydantic", "2.0", []),
    ("pyyaml", "6.0", []),
    ("jsonschema", "4.0", []),
    ("firebase-admin", "7.5.0", ["urllib3", "pyjwt"]),
    ("cryptography", "50.0.1", []),
    ("urllib3", "2.7.0", []),
    ("urllib3", "2.8.0", []),
    ("pyjwt", "2.13.0", []),
    ("pyjwt", "2.14.0", []),
]
INSTALLS = [("uv", "real"), ("uv", "local"), ("pip", "local")]


def _run(*command: str | Path) -> subprocess.CompletedProcess[str]:
    # PYTHONPATH would show pip this checkout's own package as already installed.
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    return subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=600, check=False
    )


@pytest.fixture(scope="module")
def local_index(tmp_path_factory: pytest.TempPathFactory) -> Path:
    index = tmp_path_factory.mktemp("index")
    for name, version, requirements in LOCAL_INDEX:
        stem = f"{name.replace('-', '_')}-{version}"
        metadata = [f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"]
        metadata += [f"Requires-Dist: {requirement}\n" for requirement in requirements]
        with zipfile.ZipFile(index / f"{stem}-py3-none-any.whl", "w") as wheel:
            wheel.writestr(f"{stem}.dist-info/METADATA", "".join(metadata))
            wheel.writestr(
                f"{stem}.dist-info/WHEEL",
                "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
            )
            wheel.writestr(f"{stem}.dist-info/RECORD", "")
    return index


@pytest.fixture(scope="module")
def pip_python(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A Python that has pip. The environments under test do not, as with pipx."""
    venv = tmp_path_factory.mktemp("pip") / "venv"
    created = _run(sys.executable, "-m", "venv", venv)
    assert created.returncode == 0, created.stdout + created.stderr
    return venv / "bin" / "python"


@pytest.fixture
def install(wheel_path: Path, local_index: Path, pip_python: Path, tmp_path: Path):  # noqa: F811
    python = tmp_path / "venv" / "bin" / "python"
    created = _run(sys.executable, "-m", "venv", "--without-pip", tmp_path / "venv")
    assert created.returncode == 0, created.stdout + created.stderr

    def run(
        installer: str, packages: str, extra: str = "", constraint: str = ""
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        """The installer's result, and the name and version of all that is installed."""
        command: list[str | Path] = {
            "uv": ["uv", "pip", "install", "--python", python],
            "pip": [pip_python, "-m", "pip", "--isolated", "--python", python, "install"],
        }[installer]
        if packages == "local":
            command += ["--no-cache-dir", "--no-index", "--find-links", local_index]
        if constraint:
            constraints = tmp_path / "constraints.txt"
            constraints.write_text(constraint)
            command += ["--constraint", constraints]
        result = _run(*command, f"{wheel_path}{extra}")
        listed = _run(
            python,
            "-I",
            "-c",
            "import json; from importlib.metadata import distributions; "
            "print(json.dumps([(d.name, d.version) for d in distributions()]))",
        )
        return result, {canonicalize_name(n): v for n, v in json.loads(listed.stdout)}

    return run


@pytest.mark.parametrize(("installer", "packages"), INSTALLS)
def test_firebase_extra_installs_at_or_above_both_floors(install, installer, packages) -> None:
    result, installed = install(installer, packages, "[firebase]")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "firebase-admin" in installed
    for name, floor in FLOORS.items():
        assert Version(installed[name]) >= Version(floor)


@pytest.mark.parametrize("name", FLOORS)
@pytest.mark.parametrize("installer", ["uv", "pip"])
def test_constraint_below_a_floor_fails_to_resolve(install, installer, name) -> None:
    floor = FLOORS[name]
    result, installed = install(installer, "local", "[firebase]", f"{name}<{floor}")
    assert result.returncode != 0, f"installed {name} {installed.get(name)}"
    assert f"{name}>={floor}" in result.stdout + result.stderr
    assert installed == {}


@pytest.mark.parametrize(("installer", "packages"), INSTALLS)
def test_base_install_is_firebase_free(install, installer, packages) -> None:
    result, installed = install(installer, packages)
    assert result.returncode == 0, result.stdout + result.stderr
    assert {"dontpanic-orchestrate", "pydantic"} <= installed.keys()
    firebase = ("firebase", "google", "grpc", "cryptography", *FLOORS)
    assert not [name for name in installed if name.startswith(firebase)]

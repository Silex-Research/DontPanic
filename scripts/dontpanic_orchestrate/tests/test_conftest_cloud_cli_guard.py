"""Pins the autouse cloud-CLI guard in conftest.py.

Every cloud CLI here is a stub that leaves a marker file when it runs, and PATH
holds nothing else, so a broken guard cannot reach a real one.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

CLOUD_CLIS = ["gcloud", "firebase", "gsutil", "bq"]


@pytest.fixture
def stub_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    for name in CLOUD_CLIS:
        stub = directory / name
        stub.write_text('#!/bin/sh\n: > "$0.ran"\necho stub output\n')
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(directory))
    return directory


@pytest.fixture(params=["by-name", "by-path"])
def command(request: pytest.FixtureRequest, stub_bin: Path) -> list[str]:
    return ["gcloud" if request.param == "by-name" else str(stub_bin / "gcloud"), "info"]


@pytest.mark.parametrize("name", CLOUD_CLIS)
def test_unnamed_stub_in_a_temp_dir_is_blocked(stub_bin: Path, name: str):
    result = subprocess.run([name], capture_output=True, text=True)

    assert result.returncode == 1
    assert result.stderr == "cloud CLI blocked in tests"
    assert not list(stub_bin.glob("*.ran"))


def test_blocked_command_raises_with_check(stub_bin: Path, command: list[str]):
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        subprocess.run(command, check=True, capture_output=True, text=True)
    assert excinfo.value.cmd == command
    assert excinfo.value.stderr == "cloud CLI blocked in tests"

    with pytest.raises(subprocess.CalledProcessError):
        subprocess.check_output(command)
    assert not list(stub_bin.glob("*.ran"))


@pytest.mark.parametrize("launch", [subprocess.call, subprocess.check_call, None])
def test_blocked_command_cannot_be_launched_through_popen(
    stub_bin: Path, command: list[str], launch: object
):
    with pytest.raises(PermissionError, match="cloud CLI blocked in tests"):
        (launch or subprocess.Popen)(command)
    assert not list(stub_bin.glob("*.ran"))


def test_named_stub_runs(stub_bin: Path, command: list[str], cloud_cli_stubs: set[str]):
    cloud_cli_stubs.add(str(stub_bin / "gcloud"))

    assert subprocess.run(command, check=True, capture_output=True).stdout == b"stub output\n"
    assert subprocess.check_output(command) == b"stub output\n"
    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        assert process.communicate()[0] == b"stub output\n"
    assert process.returncode == 0


def test_naming_a_stub_allows_only_that_path(
    stub_bin: Path, tmp_path: Path, cloud_cli_stubs: set[str]
):
    cloud_cli_stubs.add(str(stub_bin / "gcloud"))
    other = tmp_path / "gcloud"
    other.symlink_to(stub_bin / "gcloud")

    for blocked in ("firebase", str(other)):
        with pytest.raises(PermissionError):
            subprocess.Popen([blocked])
    # The child's own PATH decides which gcloud a bare name means.
    with pytest.raises(PermissionError):
        subprocess.Popen(["gcloud"], env={"PATH": str(tmp_path)})
    assert not list(stub_bin.glob("*.ran"))


def test_other_commands_pass_through():
    command = [sys.executable, "-c", "print('ok')"]

    assert subprocess.run(command, check=True, capture_output=True, text=True).stdout == "ok\n"
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        assert process.communicate()[0] == "ok\n"

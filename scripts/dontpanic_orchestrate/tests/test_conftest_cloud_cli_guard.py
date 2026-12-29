"""Pins the autouse cloud-CLI guard in conftest.py.

Every cloud CLI here is a stub that leaves a marker file when it runs, and PATH
holds nothing else, so a broken guard cannot reach a real one.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

CLOUD_CLIS = ["gcloud", "firebase", "gsutil", "bq"]

# Ways to launch a cloud CLI that the first word of ``args`` does not reveal.
# ``start`` is subprocess.run or subprocess.Popen; the stub's path has a space.
DISGUISED_LAUNCHES = {
    "executable-str": lambda start, cli: start(["other", "info"], executable=str(cli)),
    "executable-path": lambda start, cli: start(["other", "info"], executable=cli),
    "executable-bytes": lambda start, cli: start(["other", "info"], executable=os.fsencode(cli)),
    "executable-bare-name": lambda start, cli: start(["other", "info"], executable=cli.name),
    "executable-positional": lambda start, cli: start(["other", "info"], -1, cli),
    "executable-as-shell": lambda start, cli: start("info", shell=True, executable=cli),  # noqa: S604
    "spaced-str": lambda start, cli: start(str(cli)),
    "spaced-path": lambda start, cli: start(cli),
    "spaced-bytes": lambda start, cli: start(os.fsencode(cli)),
    "spaced-shell-str": lambda start, cli: start(f"'{cli}' info", shell=True),  # noqa: S604
    "spaced-shell-list": lambda start, cli: start([f"'{cli}' info"], shell=True),  # noqa: S604
}


@pytest.fixture
def stub_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "cloud sdk"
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


@pytest.mark.parametrize("launch", DISGUISED_LAUNCHES.values(), ids=DISGUISED_LAUNCHES)
def test_disguised_launch_is_blocked_through_run(stub_bin: Path, launch: Callable):
    result = launch(subprocess.run, stub_bin / "gcloud")

    assert (result.returncode, result.stderr) == (1, b"cloud CLI blocked in tests")
    assert not list(stub_bin.glob("*.ran"))


@pytest.mark.parametrize("launch", DISGUISED_LAUNCHES.values(), ids=DISGUISED_LAUNCHES)
def test_disguised_launch_is_blocked_through_popen(stub_bin: Path, launch: Callable):
    with pytest.raises(PermissionError, match="cloud CLI blocked in tests"):
        launch(subprocess.Popen, stub_bin / "gcloud").wait()
    assert not list(stub_bin.glob("*.ran"))


@pytest.mark.parametrize("launch", DISGUISED_LAUNCHES.values(), ids=DISGUISED_LAUNCHES)
def test_disguised_launch_of_a_named_stub_runs(
    stub_bin: Path, cloud_cli_stubs: set[str], launch: Callable
):
    marker = stub_bin / "gcloud.ran"
    cloud_cli_stubs.add(str(stub_bin / "gcloud"))

    assert launch(subprocess.run, stub_bin / "gcloud").returncode == 0
    marker.unlink()
    assert launch(subprocess.Popen, stub_bin / "gcloud").wait() == 0
    marker.unlink()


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


def test_only_the_launched_program_counts(tmp_path: Path):
    tool = tmp_path / "gcloud tools" / "other"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\necho ok\n")
    tool.chmod(0o755)

    for args, options in (
        (["gcloud", "-c", "echo ok"], {"executable": "/bin/sh"}),
        (str(tool), {}),
        (tool, {}),
    ):
        assert subprocess.run(args, capture_output=True, **options).stdout == b"ok\n"
        with subprocess.Popen(args, stdout=subprocess.PIPE, **options) as process:
            assert process.communicate()[0] == b"ok\n"


def test_other_commands_pass_through():
    command = [sys.executable, "-c", "print('ok')"]

    assert subprocess.run(command, check=True, capture_output=True, text=True).stdout == "ok\n"
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as process:
        assert process.communicate()[0] == "ok\n"

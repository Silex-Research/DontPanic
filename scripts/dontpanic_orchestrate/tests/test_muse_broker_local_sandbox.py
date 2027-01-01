"""Exercise both installed profile sources without accounts, a VM or a live service."""

import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from dontpanic_orchestrate.tests._model_lanes import CONFIG

PROFILES = CONFIG.parents[1] / "local-runtime/profiles"
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt")


@pytest.mark.parametrize("role", ["worker", "test"])
@pytest.mark.parametrize("principal", ["user-a", "user-b"])
def test_sandbox(role, principal, tmp_path):
    probe = tmp_path / "probe"
    subprocess.run(
        ["/usr/bin/clang", "-Wall", "-Werror", PROFILES / "probe.c", "-o", probe],
        check=True,
        timeout=30,
    )
    sibling = "user-b" if principal == "user-a" else "user-a"
    # Short paths for Darwin sockaddr_un. The temporary parent is mode 0700.
    with tempfile.TemporaryDirectory(dir="/private/tmp") as folder:
        root = Path(folder)
        own, other = root / principal, root / sibling
        for path in (own, other):
            path.mkdir(mode=0o700)
            (path / "file").touch(mode=0o600)
        with (
            socket.socket(socket.AF_UNIX) as proxy,
            socket.socket(socket.AF_UNIX) as wrong,
            socket.socket() as loopback,
        ):
            loopback.bind(("127.0.0.1", 0))
            loopback.listen(1)
            proxy.bind(str(root / "proxy"))
            wrong.bind(str(root / "wrong"))
            proxy.listen(1)
            wrong.listen(1)
            subprocess.run(
                [
                    "/usr/bin/sandbox-exec",
                    "-D",
                    f"ENTRY={probe.resolve()}",
                    "-D",
                    f"JOB={own}",
                    "-D",
                    f"PROXY={root}/proxy",
                    "-D",
                    f"BROKER={root}/broker",
                    "-f",
                    PROFILES / f"{role}.sb",
                    probe,
                    own / "file",
                    other / "file",
                    root / "proxy",
                    root / "wrong",
                    role,
                    str(loopback.getsockname()[1]),
                    root / "broker",
                ],
                check=True,
                cwd=own,
                env={},
                close_fds=True,
                timeout=5,
            )

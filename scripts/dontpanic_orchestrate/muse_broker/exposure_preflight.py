"""Read-only preflight. Never treat a failed inspection as absence."""

import os
import stat
import sys
import time
from pathlib import Path

from .contracts import MAX_BYTES
from .control_directory import ControlDirectory, ExposureVerdicts
from .funnel_watchdog import read_routes, status_json
from .model_policy import parse_policy


def local(path: Path, control: Path) -> str:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        # Only a base installation may have no catalog. A dangling link is an error.
        if any(parent.is_symlink() for parent in path.parents) or os.path.lexists(
            control.parent / "EXPOSURE"
        ):
            raise
        return "absent"
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if info.st_uid or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) & ~0o444:
            raise PermissionError
        # The independent observer binds the reviewed digest into the verdict.
        policy = parse_policy(stream.read(MAX_BYTES + 1))
    ExposureVerdicts(ControlDirectory(control), policy, time.time, time.monotonic).check_closed()
    return "closed"


def main(args: list[str]) -> int:
    try:
        if len(args) == 2 and args[0] == "routes":
            serve, funnel = map(status_json, read_routes(args[1]))
            print("mapped" if serve or funnel else "empty")
        elif len(args) == 3 and args[0] == "local":
            print(local(Path(args[1]), Path(args[2])))
        else:
            return 1
    except Exception:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

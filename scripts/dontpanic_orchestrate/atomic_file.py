"""Replace a file in one step, so that a write that fails loses nothing."""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path


def replace_file(path: Path, content: bytes, *, new_mode: int = 0o666) -> None:
    """Store ``content`` beside ``path``, then move it into place.

    Until all of it is stored, ``path`` stays as it was, or absent. A link stays a
    link, an existing file keeps its permissions and a read-only one is refused.
    ``new_mode``, less the umask, is for a file that does not exist yet. Raises
    :class:`OSError` with ``path`` as its filename.
    """
    target = Path(os.path.realpath(path))
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    try:
        exists = target.exists()
        if exists:
            target.open("ab").close()  # raises when it is read-only
        mode = 0o600 if exists else new_mode
        try:
            with open(tmp, "xb", opener=lambda name, flags: os.open(name, flags, mode)) as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())  # a full or failing disk may say so only here
            if exists:
                shutil.copymode(target, tmp)
            os.replace(tmp, target)
        finally:
            tmp.unlink(missing_ok=True)
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror, str(path)) from exc


__all__ = ["replace_file"]

"""Replace a file in one step, so that a write that fails loses nothing."""

from __future__ import annotations

import errno
import os
import secrets
import shutil
from contextlib import ExitStack
from pathlib import Path


def replace_file(
    path: Path, content: bytes, *, new_mode: int = 0o666, backup: Path | None = None
) -> None:
    """Store ``content`` beside ``path``, then move it into place.

    Until all of it is stored, ``path`` stays as it was, or absent. A link stays a
    link, an existing file keeps its permissions and a read-only one is refused.
    ``new_mode``, less the umask, is for a file that does not exist yet. Raises
    :class:`OSError` with ``path`` as its filename. With a backup, keep the original
    entry (even a symlink) under that name and install a new file in its place.
    """
    target = Path(os.path.realpath(path)) if backup is None else path
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    try:
        preserve_mode = backup is None and target.exists()
        if preserve_mode:
            target.open("ab").close()  # raises when it is read-only
        mode = 0o600 if preserve_mode else new_mode
        with ExitStack() as cleanup:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
            cleanup.callback(tmp.unlink, missing_ok=True)
            with os.fdopen(fd, "wb") as file:
                if file.write(content) != len(content):
                    raise OSError(errno.EIO, "Incomplete write")
                file.flush()
                os.fsync(file.fileno())  # a full or failing disk may say so only here
            if preserve_mode:
                shutil.copymode(target, tmp)
            if backup is not None:
                # Keep the original live until the replacement is ready.
                os.link(target, backup, follow_symlinks=False)
                # An interrupt can arrive after the rename but before pop_all().
                # If tmp has moved, the backup is the only copy of the original.
                cleanup.callback(lambda: tmp.exists() and backup.unlink())
            os.replace(tmp, target)
            cleanup.pop_all()
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror, str(path)) from exc


__all__ = ["replace_file"]

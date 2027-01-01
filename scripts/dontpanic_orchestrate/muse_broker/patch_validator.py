"""Validate text-only changes against a trusted base before staging."""

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from hmac import compare_digest
from typing import Literal

from .oauth_boundary import Denied, require

_PROTECTED = (
    ".git",
    ".github",
    ".gitmodules",
    ".gitattributes",
    "org/policy",
    "org/standards/project-registry.md",
    "tools",
)
_HUNK = re.compile(
    r"@@ -[0-9]{1,10}(?:,([0-9]{1,10}))? \+[0-9]{1,10}(?:,([0-9]{1,10}))? @@(?: .*)?"
)


@dataclass(frozen=True)
class FileChange:
    path: str
    operation: Literal["create", "modify", "delete"]
    base_digest: str | None = None
    content: bytes = b""
    mode: str = "100644"
    symlink: bool = False


@dataclass(frozen=True)
class PatchSet:
    files: tuple[FileChange, ...]


def _text(data: bytes) -> str:
    require(type(data) is bytes)
    try:
        text = data.decode()
    except UnicodeError:
        raise Denied() from None
    require(
        not re.search(
            r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]|\r(?!\n)|GIT binary patch|Binary files .* differ",
            text,
        )
    )
    return text.replace("\r\n", "\n")


def _fold(path: str) -> str:
    return unicodedata.normalize("NFD", path).casefold()


def _prefixes(path: str):
    parts = path.split("/")
    for i in range(1, len(parts) + 1):
        yield "/".join(parts[:i])


_ALWAYS_BLOCKED = frozenset(map(_fold, _PROTECTED))


def may_change(path: object) -> bool:
    """Whether any change may touch this path, whoever wrote it.

    PatchValidator asks this about the final change. Routing asks it first, so that no model
    starts on a change that could never be accepted.
    """
    if not (
        type(path) is str
        and 0 < len(path) <= 4096
        and "\\" not in path
        and ":" not in path
        and all(unicodedata.category(c) not in ("Cc", "Cf", "Cs") for c in path)
    ):
        return False
    folded = _fold(path)
    return _ALWAYS_BLOCKED.isdisjoint(_prefixes(folded)) and not any(
        part in ("", ".", "..", ".git", ".github", ".gitmodules", ".gitattributes")
        or part.startswith((".env", "id_rsa", "id_ed25519"))
        or part.endswith((".pem", ".key"))
        for part in folded.split("/")
    )


class PatchValidator:
    def __init__(
        self,
        base: Mapping[str, str],
        *,
        symlinks: frozenset[str] = frozenset(),
        protected: frozenset[str] = frozenset(),
    ):
        self._base = dict(base)
        self._existing = {_fold(path) for path in base}
        require(len(self._existing) == len(base))
        self._blocked = {_fold(p.rstrip("/")) for p in (*protected, *symlinks)}

    def validate(self, patch: PatchSet) -> None:
        require(type(patch) is PatchSet and type(patch.files) is tuple and bool(patch.files))
        seen = set()
        for file in patch.files:
            require(
                type(file) is FileChange
                and file.symlink is False
                and file.mode in ("100644", "100755")
            )
            _text(file.content)
            path = file.path
            require(may_change(path))
            folded = _fold(path)
            require(not self._blocked.intersection(_prefixes(folded)) and folded not in seen)
            seen.add(folded)
            if file.operation == "create":
                require(file.base_digest is None and folded not in self._existing)
            else:
                require(
                    file.operation in ("modify", "delete")
                    and path in self._base
                    and type(file.base_digest) is str
                    and re.fullmatch("[a-f0-9]{64}", file.base_digest) is not None
                    and compare_digest(file.base_digest, self._base[path])
                    and (file.operation != "delete" or not file.content)
                )

    def validate_unified_diff(self, data: bytes, base_digests: Mapping[str, str]) -> None:
        """Accept simple a/b text diffs with separately supplied preimage SHA-256s.

        Parse hunk counts so content cannot masquerade as a second file header.
        Reject renames, quoted paths, mode changes and other unsupported metadata.
        """
        lines = _text(data).removesuffix("\n").split("\n")
        files = []
        i = 0
        while i < len(lines):
            git_path = mode = None
            if lines[i].startswith("diff --git "):
                header = re.fullmatch(r"diff --git a/(\S+) b/\1", lines[i])
                require(header is not None)
                git_path = header[1]
                i += 1
                if i < len(lines) and lines[i].startswith(("new file", "deleted file")):
                    require(
                        re.fullmatch(r"(new|deleted) file mode 100(644|755)", lines[i]) is not None
                    )
                    mode = "create" if lines[i].startswith("new") else "delete"
                    i += 1
                if i < len(lines) and lines[i].startswith("index "):
                    require(
                        re.fullmatch(r"index [a-f0-9]+\.\.[a-f0-9]+(?: 100(?:644|755))?", lines[i])
                        is not None
                    )
                    i += 1
            require(
                i + 1 < len(lines)
                and lines[i].startswith("--- ")
                and lines[i + 1].startswith("+++ ")
            )
            old, new = lines[i][4:], lines[i + 1][4:]
            i += 2
            require(
                (old == "/dev/null" or old.startswith("a/"))
                and (new == "/dev/null" or new.startswith("b/"))
            )
            op = "create" if old == "/dev/null" else "delete" if new == "/dev/null" else "modify"
            path = new[2:] if op == "create" else old[2:]
            require(
                not any(c.isspace() for c in path)
                and (git_path is None or git_path == path)
                and (mode is None or mode == op)
                and (new == "b/" + path or op == "delete")
            )
            files.append(FileChange(path, op, base_digests.get(path)))
            require(i < len(lines) and lines[i].startswith("@@ "))
            while i < len(lines) and lines[i].startswith("@@ "):
                match = _HUNK.fullmatch(lines[i])
                require(match is not None)
                left, right = int(match[1] or 1), int(match[2] or 1)
                require(
                    left + right > 0
                    and (op != "create" or not left)
                    and (op != "delete" or not right)
                )
                i += 1
                while left or right:
                    require(i < len(lines) and lines[i].startswith((" ", "+", "-")))
                    left -= lines[i][0] != "+"
                    right -= lines[i][0] != "-"
                    require(min(left, right) >= 0)
                    i += 1
                    if i < len(lines) and lines[i] == r"\ No newline at end of file":
                        i += 1
        self.validate(PatchSet(tuple(files)))


def validate_names(paths: tuple[str, ...]) -> None:
    """Reject ambiguous components, including parent-only collisions and file/dir aliases."""
    names = {}
    leaves = set(paths)
    require(len(leaves) == len(paths))
    for path in paths:
        require(may_change(path) and len(path.split("/")) <= 32)
        require(unicodedata.normalize("NFKC", path) == path)
        for part in path.split("/"):
            require(len(part.encode()) <= 255 and part == part.strip() and not part.endswith("."))
        for prefix in _prefixes(path):
            require(names.setdefault(_fold(prefix), prefix) == prefix)
            require(prefix == path or prefix not in leaves)


def changed_lines(before: bytes, after: bytes, limit: int) -> int:
    """Bounded shortest edit script. Count both sides, including changed line endings."""
    a, b = before.splitlines(keepends=True), after.splitlines(keepends=True)
    require(abs(len(a) - len(b)) <= limit)
    # Myers' diagonal frontier. Stop at the policy ceiling, even for repetitive text.
    frontier = {1: 0}
    for cost in range(limit + 1):
        for k in range(-cost, cost + 1, 2):
            if k == -cost or (k != cost and frontier[k - 1] < frontier[k + 1]):
                x = frontier[k + 1]
            else:
                x = frontier[k - 1] + 1
            y = x - k
            while x < len(a) and y < len(b) and a[x] == b[y]:
                x += 1
                y += 1
            if x == len(a) and y == len(b):
                return cost
            frontier[k] = x
    raise Denied()

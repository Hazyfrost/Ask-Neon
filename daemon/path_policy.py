"""One definition of which paths hold secrets and which must never be edited.

Every surface that reads or writes workspace files on behalf of a model starts
from these rules and may only add to them.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Iterable, Iterator

SECRET_DIRS = frozenset(
    {".git", ".hg", ".svn", ".ssh", ".aws", ".gnupg", ".azure", ".kube", ".secrets"}
)
SECRET_BASENAMES = frozenset(
    {
        ".npmrc", ".pypirc", ".netrc", "_netrc", ".git-credentials", ".htpasswd", ".pgpass",
        "credentials", "auth.json", "key.json", "oauth.json", "runtime.json",
        "remote_oauth_state.json",
    }
)
SECRET_PREFIXES = (".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "private_key")
SECRET_SUFFIXES = (
    ".env", ".pem", ".key", ".p8", ".p12", ".pfx", ".ppk", ".jks", ".keystore", ".kdbx",
    ".secret", ".secrets", ".token", ".credentials",
)
SECRET_WORDS = ("secret", "credential", "token", "oauth")
SOURCE_SUFFIXES = (
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".kt",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".rb", ".php", ".css", ".scss", ".html", ".vue",
    ".svelte", ".sql", ".sh", ".ps1", ".md", ".rst",
)

# Files that enforce the daemon's own safety rules, plus code that runs on its
# own (hooks). No remote or model-driven write may touch them.
FORBIDDEN_WRITE_PREFIXES = (
    "daemon/auth.py",
    "daemon/origin_guard.py",
    "daemon/path_policy.py",
    "daemon/redactor.py",
    "daemon/remote_auth.py",
    "daemon/verdict_validator.py",
    "daemon/migrations/",
    "hooks/",
    "config.json",
    "config.example.json",
)


def _components(rel_path: str) -> list[str]:
    """Lower-cased components as Windows would open them.

    ``.git.``, ``.git `` and ``.env::$DATA`` name the same files as ``.git`` and
    ``.env`` there.
    """

    parts = str(rel_path or "").replace("\\", "/").lower().split("/")
    return [clean for part in parts if (clean := part.split(":", 1)[0].rstrip(". "))]


def is_ambiguous_path(rel_path: str) -> bool:
    """True when Windows would open a different name than the one written."""

    parts = str(rel_path or "").replace("\\", "/").split("/")
    return any(":" in part or part != part.rstrip(". ") for part in parts if part)


def is_secret_dir(name: str) -> bool:
    return any(part in SECRET_DIRS for part in _components(name))


def is_secret_path(rel_path: str) -> bool:
    parts = _components(rel_path)
    if not parts:
        return False
    if any(part in SECRET_DIRS for part in parts):
        return True
    base = parts[-1]
    if base in SECRET_BASENAMES or base.startswith(SECRET_PREFIXES) or base.endswith(SECRET_SUFFIXES):
        return True
    return any(word in base for word in SECRET_WORDS) and not base.endswith(SOURCE_SUFFIXES)


def is_forbidden_write(rel_path: str) -> bool:
    rel = "/".join(_components(rel_path))
    return any(
        rel == prefix.rstrip("/") or rel.startswith(prefix.rstrip("/") + "/")
        for prefix in FORBIDDEN_WRITE_PREFIXES
    )


def _norm(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(str(path)))


def _contains(root: str, path: str) -> bool:
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def paths_overlap(a: str | os.PathLike[str], b: str | os.PathLike[str]) -> bool:
    left, right = _norm(a), _norm(b)
    return _contains(left, right) or _contains(right, left)


def _ancestors_within(root: Path, allowed_roots: Iterable[str]) -> Iterator[Path]:
    """``root`` and its parents, up to the widest allowed root containing it."""

    allowed = [_norm(item) for item in allowed_roots]
    for candidate in (root, *root.parents):
        if candidate != root and not any(_contains(item, _norm(candidate)) for item in allowed):
            return
        yield candidate


def enclosing_project(root: Path, allowed_roots: Iterable[str]) -> Path | None:
    """Return the Git project that ``root`` is merely a part of, if any.

    Treating a subdirectory as a workspace of its own would sidestep every rule
    attached to the project: write bans, user takeover and the write lock. A
    directory the user listed explicitly is its own project.
    """

    allowed = list(allowed_roots)
    if _norm(root) in {_norm(item) for item in allowed} or (root / ".git").exists():
        return None
    for parent in list(_ancestors_within(root, allowed))[1:]:
        if (parent / ".git").exists():
            return parent
    return None


def policy_views(root: Path, rel_path: str, allowed_roots: Iterable[str]) -> list[str]:
    """``rel_path`` as seen from ``root`` and from each directory above it.

    Stops at the project's Git root, so ``hooks/x`` stays recognisable when the
    workspace given is ``<project>/hooks``.
    """

    views: list[str] = []
    for ancestor in _ancestors_within(root, allowed_roots):
        prefix = root.relative_to(ancestor).as_posix()
        views.append(rel_path if prefix == "." else f"{prefix}/{rel_path}")
        if (ancestor / ".git").exists():
            break
    return views

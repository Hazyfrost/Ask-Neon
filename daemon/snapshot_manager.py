"""Git snapshot fingerprinting, symlink containment and STALE drift detection."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from daemon.config import AdvisorConfig, WorkspaceNotAllowedError, compute_workspace_id, is_path_within
from daemon.path_policy import is_ambiguous_path, is_secret_path
from daemon.proc_utils import git_hidden_env, hidden_subprocess_kwargs


class SnapshotError(RuntimeError):
    """Base class for snapshot/path sandbox errors."""


class GitCommandError(SnapshotError):
    """Raised when a read-only git command fails."""


class InvalidPathError(SnapshotError):
    """Raised for absolute paths, traversal segments or NUL bytes."""


class PathEscapeError(SnapshotError):
    """Raised when a path resolves outside its allowed workspace."""


class SymlinkEscapeError(PathEscapeError):
    """Raised when a symlink points outside the allowed workspace."""


class SensitivePathError(SnapshotError):
    """Raised for files that hold credentials or repository metadata."""


class BinaryFileError(SnapshotError):
    """Raised when read_workspace_file is asked to read a binary file."""


class FileTooLargeError(SnapshotError):
    """Raised when a workspace file exceeds the remote-read size cap."""


class ReadOutputTooLargeError(SnapshotError):
    """Raised when the selected line range exceeds the output byte cap."""


class LineTooLongError(SnapshotError):
    """Raised when a selected line exceeds the per-line character cap."""


MAX_WORKSPACE_FILE_BYTES = 2 * 1024 * 1024
MAX_WORKSPACE_READ_OUTPUT_BYTES = 256 * 1024
MAX_WORKSPACE_LINE_CHARS = 8000


BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".pyc",
        ".pyo",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".mp3",
        ".mp4",
        ".wav",
        ".avi",
        ".mov",
        ".class",
        ".jar",
        ".bin",
        ".o",
        ".obj",
        ".lib",
        ".a",
        ".db",
        ".sqlite",
        ".sqlite3",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def validate_relative_path(relative_path: str) -> str:
    """Validate and normalize a workspace-relative POSIX path."""

    if not isinstance(relative_path, str) or not relative_path.strip():
        raise InvalidPathError("relative path must be a non-empty string")
    if "\x00" in relative_path:
        raise InvalidPathError("relative path contains a NUL byte")
    normalized = relative_path.replace("\\", "/")
    if normalized.startswith("/"):
        raise InvalidPathError(f"absolute path is not allowed: {relative_path!r}")
    drive, _ = ntpath.splitdrive(normalized)
    if drive or re.match(r"^[A-Za-z]:", normalized):
        raise InvalidPathError(f"drive-qualified path is not allowed: {relative_path!r}")
    parts = normalized.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise InvalidPathError(f"path traversal or empty segment is not allowed: {relative_path!r}")
    return "/".join(parts)


def resolve_inside_workspace(workspace_root: Path, relative_path: str) -> Path:
    """Resolve a relative path and reject traversal or symlink escape."""

    rel = validate_relative_path(relative_path)
    candidate = workspace_root.joinpath(*rel.split("/"))
    resolved = Path(os.path.realpath(str(candidate)))
    if not is_path_within(resolved, workspace_root):
        raise SymlinkEscapeError(
            f"path resolves outside workspace: {rel} -> {resolved}"
        )
    return resolved


def _decode_git_path(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace").replace("\\", "/")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _is_binary_file(path: Path) -> bool:
    if path.suffix.lower() in BINARY_EXTENSIONS:
        return True
    try:
        with path.open("rb") as handle:
            sample = handle.read(8192)
    except OSError:
        return False
    return b"\x00" in sample


def _is_symlink_path(path: Path) -> bool:
    try:
        if not os.path.lexists(str(path)):
            return False
        if os.path.islink(str(path)):
            return True
        isjunction = getattr(os.path, "isjunction", None)
        if callable(isjunction):
            return bool(isjunction(str(path)))
    except OSError:
        return False
    return False


@dataclass(frozen=True)
class SnapshotEntry:
    path: str
    status: str
    staged_sha: str = ""
    working_sha256: str = ""
    original_path: str | None = None
    staged_mode: str = ""
    size: int | None = None
    is_binary: bool = False
    is_symlink: bool = False
    symlink_target: str | None = None
    is_submodule: bool = False
    submodule_sha: str | None = None

    def hash_line(self) -> str:
        return f"{self.path}|{self.status}|{self.staged_sha}|{self.working_sha256}"

    def to_manifest(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "path": self.path,
            "status": self.status,
            "staged_sha": self.staged_sha,
            "working_sha256": self.working_sha256,
            "original_path": self.original_path,
            "staged_mode": self.staged_mode,
            "size": self.size,
            "is_binary": self.is_binary,
            "is_symlink": self.is_symlink,
            "symlink_target": self.symlink_target,
            "is_submodule": self.is_submodule,
            "submodule_sha": self.submodule_sha,
        }
        return result


@dataclass(frozen=True)
class WorkspaceSnapshot:
    workspace_id: str
    workspace_path: str
    entries: tuple[SnapshotEntry, ...]
    snapshot_hash: str
    captured_at: str = field(default_factory=_utc_now_iso)

    def manifest_entries(self) -> list[dict[str, Any]]:
        return [entry.to_manifest() for entry in self.entries]


@dataclass(frozen=True)
class StaleCheckResult:
    expected_hash: str
    current_hash: str
    is_stale: bool
    drifted_files: list[str]


def entries_from_manifest(manifest: Mapping[str, Any] | str | None) -> list[SnapshotEntry]:
    """Reconstruct core SnapshotEntry records from a stored input manifest."""

    if manifest is None:
        return []
    data: Any = manifest
    if isinstance(manifest, str):
        try:
            data = json.loads(manifest)
        except (json.JSONDecodeError, TypeError):
            return []
    if not isinstance(data, Mapping):
        return []
    raw_entries = data.get("entries")
    if raw_entries is None:
        raw_entries = data.get("snapshot_entries")
    if not isinstance(raw_entries, list):
        return []
    result: list[SnapshotEntry] = []
    for item in raw_entries:
        if not isinstance(item, Mapping):
            continue
        path = item.get("path")
        status = item.get("status")
        if not isinstance(path, str) or not isinstance(status, str):
            continue
        result.append(
            SnapshotEntry(
                path=str(item.get("path", "")),
                status=str(item.get("status", "")),
                staged_sha=str(item.get("staged_sha") or ""),
                working_sha256=str(item.get("working_sha256") or ""),
                original_path=(
                    str(item["original_path"])
                    if isinstance(item.get("original_path"), str)
                    else None
                ),
                staged_mode=str(item.get("staged_mode") or ""),
                is_binary=bool(item.get("is_binary", False)),
                is_symlink=bool(item.get("is_symlink", False)),
                symlink_target=(
                    item.get("symlink_target")
                    if isinstance(item.get("symlink_target"), str)
                    else None
                ),
                is_submodule=bool(item.get("is_submodule", False)),
                submodule_sha=(
                    item.get("submodule_sha")
                    if isinstance(item.get("submodule_sha"), str)
                    else None
                ),
            )
        )
    return result


class SnapshotManager:
    """Compute deterministic Git snapshots and recheck them for STALE drift."""

    def __init__(self, config: AdvisorConfig) -> None:
        self.config = config
        self._cache_lock = threading.RLock()
        self._last_snapshots: dict[str, WorkspaceSnapshot] = {}
        self._verified_git_roots: set[str] = set()

    # ------------------------------------------------------------------
    # Workspace and git helpers
    # ------------------------------------------------------------------

    def validate_workspace(self, workspace_path: str | os.PathLike[str]) -> Path:
        return self.config.ensure_allowed_workspace(workspace_path)

    def workspace_id(self, workspace_path: str | os.PathLike[str]) -> str:
        root = self.validate_workspace(workspace_path)
        return compute_workspace_id(root)

    def _run_git(self, root: Path, args: list[str], *, timeout: int = 15) -> bytes:
        env = git_hidden_env()
        cmd = [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "gc.auto=0",
            "-C",
            str(root),
            *args,
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=timeout,
                env=env,
                **hidden_subprocess_kwargs(),
            )
        except FileNotFoundError as exc:
            raise GitCommandError("git executable not found on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise GitCommandError(f"git command timed out: {' '.join(args)}") from exc
        except OSError as exc:
            raise GitCommandError(f"failed to invoke git: {exc}") from exc
        if proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", errors="replace").strip()
            raise GitCommandError(
                f"git {' '.join(args)} failed with exit code {proc.returncode}: {stderr[:500]}"
            )
        return proc.stdout

    def _require_git_root(self, root: Path) -> Path:
        resolved_root = Path(os.path.realpath(root))
        cache_key = os.path.normcase(str(resolved_root))
        # Avoid spawning `git rev-parse` on every snapshot/recheck for a root that
        # was already verified; re-verify if its `.git` marker disappears.
        if cache_key in self._verified_git_roots and (resolved_root / ".git").exists():
            return resolved_root
        raw = self._run_git(resolved_root, ["rev-parse", "--show-toplevel"])
        toplevel = Path(os.path.realpath(raw.decode("utf-8", errors="replace").strip()))
        if os.path.normcase(str(toplevel)) != cache_key:
            raise SnapshotError(
                f"workspace must be the Git repository root: {root} (repo root is {toplevel})"
            )
        self._verified_git_roots.add(cache_key)
        return toplevel

    def _read_index_entries(self, root: Path) -> dict[str, tuple[str, str]]:
        raw = self._run_git(root, ["ls-files", "--stage", "-z"])
        result: dict[str, tuple[str, str]] = {}
        for token in raw.split(b"\0"):
            if not token:
                continue
            try:
                meta_raw, path_raw = token.split(b"\t", 1)
            except ValueError:
                continue
            meta = meta_raw.decode("ascii", errors="replace").split()
            if len(meta) < 3:
                continue
            mode, sha, stage = meta[0], meta[1], meta[2]
            if stage != "0":
                continue
            path = _decode_git_path(path_raw)
            result[path] = (mode, sha)
        return result

    def _expand_untracked_dir(self, root: Path, dir_path: str) -> list[tuple[str, str, str | None]]:
        raw = self._run_git(
            root,
            ["ls-files", "--others", "--exclude-standard", "-z", "--", dir_path],
        )
        entries: list[tuple[str, str, str | None]] = []
        for token in raw.split(b"\0"):
            if not token:
                continue
            path = _decode_git_path(token)
            if path.endswith("/"):
                continue
            entries.append((path, "??", None))
        return entries

    def _read_porcelain_entries(self, root: Path) -> list[tuple[str, str, str | None]]:
        raw = self._run_git(root, ["status", "--porcelain=v1", "-z"])
        tokens = raw.split(b"\0")
        entries: list[tuple[str, str, str | None]] = []
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            if not token:
                continue
            if len(token) < 4 or token[2:3] != b" ":
                raise SnapshotError(f"unexpected git status porcelain entry: {token[:120]!r}")
            status = token[:2].decode("ascii", errors="replace")
            path = _decode_git_path(token[3:])
            original_path: str | None = None
            if "R" in status or "C" in status:
                if index >= len(tokens):
                    raise SnapshotError("renamed git status entry is missing its original path")
                original_path = _decode_git_path(tokens[index])
                index += 1
            if status == "??" and path.endswith("/"):
                entries.extend(self._expand_untracked_dir(root, path))
            else:
                entries.append((path, status, original_path))

        # Deduplicate by path and keep deterministic ordering.
        dedup: dict[str, tuple[str, str, str | None]] = {}
        for path, status, original in entries:
            normalized = path.rstrip("/")
            if normalized not in dedup:
                dedup[normalized] = (normalized, status, original)
        return [dedup[key] for key in sorted(dedup)]

    def _read_submodule_head(self, submodule_dir: Path) -> str | None:
        git_marker = submodule_dir / ".git"
        if not git_marker.exists():
            return None
        env = git_hidden_env()
        try:
            proc = subprocess.run(
                [
                    "git",
                    "--no-optional-locks",
                    "-C",
                    str(submodule_dir),
                    "rev-parse",
                    "HEAD",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10,
                env=env,
                **hidden_subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if proc.returncode != 0:
            return None
        return proc.stdout.decode("utf-8", errors="replace").strip() or None

    # ------------------------------------------------------------------
    # Snapshot capture and STALE recheck
    # ------------------------------------------------------------------

    def capture_snapshot(self, workspace_path: str | os.PathLike[str]) -> WorkspaceSnapshot:
        root = self.validate_workspace(workspace_path)
        repo_root = self._require_git_root(root)
        workspace_id = compute_workspace_id(repo_root)
        raw_entries = self._read_porcelain_entries(repo_root)
        index_entries = self._read_index_entries(repo_root) if raw_entries else {}

        snapshot_entries: list[SnapshotEntry] = []
        for rel_path, status, original_path in raw_entries:
            rel = validate_relative_path(rel_path)
            original_rel = (
                validate_relative_path(original_path) if original_path is not None else None
            )
            abs_path = repo_root.joinpath(*rel.split("/"))
            staged_mode, staged_sha = index_entries.get(rel, ("", ""))
            stat_size: int | None = None
            is_binary = False
            is_symlink = False
            symlink_target: str | None = None
            is_submodule = False
            submodule_sha: str | None = None
            working_sha256 = ""

            if _is_symlink_path(abs_path):
                is_symlink = True
                try:
                    link_target = os.readlink(str(abs_path))
                except OSError as exc:
                    raise SnapshotError(f"failed to read symlink {rel}: {exc}") from exc
                resolved_target = Path(os.path.realpath(str(abs_path)))
                if not is_path_within(resolved_target, repo_root):
                    raise SymlinkEscapeError(
                        f"symlink escapes workspace: {rel} -> {link_target}"
                    )
                symlink_target = link_target
                # Record only the link target string; never read the target contents.
                working_sha256 = _sha256_bytes(
                    ("symlink:" + link_target).encode("utf-8", errors="surrogateescape")
                )
            elif staged_mode == "160000" or (
                abs_path.is_dir()
                and not _is_symlink_path(abs_path)
                and (abs_path / ".git").exists()
            ):
                is_submodule = True
                submodule_sha = self._read_submodule_head(abs_path)
                working_sha256 = (
                    _sha256_bytes(f"gitlink:{submodule_sha}".encode("utf-8"))
                    if submodule_sha
                    else ""
                )
            elif abs_path.is_file() and not _is_symlink_path(abs_path):
                try:
                    stat_size = abs_path.stat().st_size
                    is_binary = _is_binary_file(abs_path)
                    working_sha256 = _sha256_file(abs_path)
                except OSError as exc:
                    raise SnapshotError(f"failed to hash working file {rel}: {exc}") from exc
            # Deleted / missing entries keep working_sha256 == "".

            snapshot_entries.append(
                SnapshotEntry(
                    path=rel,
                    status=status,
                    staged_sha=staged_sha,
                    working_sha256=working_sha256,
                    original_path=original_rel,
                    staged_mode=staged_mode,
                    size=stat_size,
                    is_binary=is_binary,
                    is_symlink=is_symlink,
                    symlink_target=symlink_target,
                    is_submodule=is_submodule,
                    submodule_sha=submodule_sha,
                )
            )

        snapshot_entries.sort(key=lambda item: item.path)
        hash_payload = "\n".join(entry.hash_line() for entry in snapshot_entries)
        snapshot_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()
        snapshot = WorkspaceSnapshot(
            workspace_id=workspace_id,
            workspace_path=str(repo_root),
            entries=tuple(snapshot_entries),
            snapshot_hash=snapshot_hash,
            captured_at=_utc_now_iso(),
        )
        with self._cache_lock:
            self._last_snapshots[workspace_id] = snapshot
        return snapshot

    def check_stale(
        self,
        workspace_path: str | os.PathLike[str],
        expected_snapshot_hash: str,
        *,
        baseline_entries: Sequence[SnapshotEntry | Mapping[str, Any]] | None = None,
    ) -> StaleCheckResult:
        if not isinstance(expected_snapshot_hash, str) or not expected_snapshot_hash:
            raise ValueError("expected_snapshot_hash must be a non-empty string")
        root = self.validate_workspace(workspace_path)
        workspace_id = compute_workspace_id(root)
        with self._cache_lock:
            cached_before = self._last_snapshots.get(workspace_id)
        current = self.capture_snapshot(root)
        is_stale = current.snapshot_hash != expected_snapshot_hash
        if not is_stale:
            return StaleCheckResult(
                expected_hash=expected_snapshot_hash,
                current_hash=current.snapshot_hash,
                is_stale=False,
                drifted_files=[],
            )

        baseline: list[SnapshotEntry] | None = None
        if baseline_entries is not None:
            baseline = []
            for item in baseline_entries:
                if isinstance(item, SnapshotEntry):
                    baseline.append(item)
                elif isinstance(item, Mapping) and "path" in item and "status" in item:
                    baseline.append(
                        SnapshotEntry(
                            path=str(item["path"]),
                            status=str(item["status"]),
                            staged_sha=str(item.get("staged_sha") or ""),
                            working_sha256=str(item.get("working_sha256") or ""),
                        )
                    )
        elif cached_before is not None and cached_before.snapshot_hash == expected_snapshot_hash:
            baseline = list(cached_before.entries)
        elif cached_before is not None:
            baseline = list(cached_before.entries)

        if baseline is not None:
            base_map = {entry.path: entry.hash_line() for entry in baseline}
            current_map = {entry.path: entry.hash_line() for entry in current.entries}
            drifted_files = sorted(
                path
                for path in set(base_map) | set(current_map)
                if base_map.get(path) != current_map.get(path)
            )
        else:
            # No baseline available: report all currently changed paths as best effort.
            drifted_files = sorted(entry.path for entry in current.entries)

        return StaleCheckResult(
            expected_hash=expected_snapshot_hash,
            current_hash=current.snapshot_hash,
            is_stale=True,
            drifted_files=drifted_files,
        )

    # ------------------------------------------------------------------
    # Sandboxed file read helper
    # ------------------------------------------------------------------

    def read_workspace_file(
        self,
        workspace_path: str | os.PathLike[str],
        relative_path: str,
        *,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int | None = None,
    ) -> str:
        root = self.validate_workspace(workspace_path)
        resolved = resolve_inside_workspace(root, relative_path)
        real_rel = os.path.relpath(resolved, os.path.realpath(str(root)))
        if is_ambiguous_path(relative_path) or is_secret_path(relative_path) or is_secret_path(real_rel):
            raise SensitivePathError(f"sensitive files are not readable: {relative_path}")
        if not resolved.is_file():
            raise SnapshotError(f"not a regular workspace file: {relative_path}")
        if _is_binary_file(resolved):
            raise BinaryFileError(f"binary file is not readable: {relative_path}")
        try:
            file_size = resolved.stat().st_size
        except OSError as exc:
            raise SnapshotError(f"failed to stat {relative_path}: {exc}") from exc
        if file_size > MAX_WORKSPACE_FILE_BYTES:
            raise FileTooLargeError(
                f"file exceeds {MAX_WORKSPACE_FILE_BYTES} bytes: {relative_path}"
            )
        if isinstance(start_line, bool) or not isinstance(start_line, int) or start_line < 1:
            raise ValueError("start_line must be an integer >= 1")
        limit = self.config.max_read_lines if max_lines is None else max_lines
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("max_lines must be an integer >= 1")
        limit = min(limit, self.config.max_read_lines)
        if end_line is not None:
            if isinstance(end_line, bool) or not isinstance(end_line, int):
                raise ValueError("end_line must be an integer or None")
            if end_line < start_line:
                raise ValueError("end_line must be >= start_line")
            if end_line - start_line + 1 > limit:
                raise ValueError(f"requested line range exceeds max_lines={limit}")
            actual_end = end_line
        else:
            actual_end = start_line + limit - 1
        try:
            text = resolved.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise SnapshotError(f"failed to read {relative_path}: {exc}") from exc
        lines = text.splitlines()
        selected = lines[start_line - 1 : actual_end]
        for line in selected:
            if len(line) > MAX_WORKSPACE_LINE_CHARS:
                raise LineTooLongError(
                    f"selected line exceeds {MAX_WORKSPACE_LINE_CHARS} characters: {relative_path}"
                )
        output = "\n".join(selected)
        if len(output.encode("utf-8")) > MAX_WORKSPACE_READ_OUTPUT_BYTES:
            raise ReadOutputTooLargeError(
                f"selected output exceeds {MAX_WORKSPACE_READ_OUTPUT_BYTES} bytes: {relative_path}"
            )
        return output

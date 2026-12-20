"""Workspace isolation and dirty-safe in-place savepoints for the R15 loop.

M1 deliberately uses an in-place savepoint (backup only the phase's allowed
files) instead of ``git worktree add HEAD`` because the working tree may hold
unrelated uncommitted user changes that must never be disturbed or rolled
back.  All filesystem access is validated against the allowed workspace root.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from daemon.config import AdvisorConfig
from daemon.proc_utils import hidden_subprocess_kwargs
from daemon.redactor import redact_secrets
from daemon.snapshot_manager import (
    InvalidPathError,
    SymlinkEscapeError,
    resolve_inside_workspace,
    validate_relative_path,
)


class LoopWorkspaceError(RuntimeError):
    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message, **self.details}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_segment(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "x"))[:80]
    return cleaned or "x"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_text_info(raw: bytes) -> tuple[str, bool, bool] | None:
    """Decode UTF-8 bytes preserving BOM and newline information.

    Returns (normalized_lf_text, used_crlf, had_bom) or None if binary /
    undecodable.
    """

    if b"\x00" in raw:
        return None
    had_bom = raw.startswith(b"\xef\xbb\xbf")
    payload = raw[3:] if had_bom else raw
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return None
    used_crlf = "\r\n" in text
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    return normalized, used_crlf, had_bom


def _encode_text_info(text: str, *, used_crlf: bool, had_bom: bool) -> bytes:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if used_crlf:
        normalized = normalized.replace("\n", "\r\n")
    raw = normalized.encode("utf-8")
    if had_bom:
        raw = b"\xef\xbb\xbf" + raw
    return raw


class LoopWorkspace:
    """Path-safe workspace helpers plus in-place savepoint management."""

    def __init__(
        self,
        config: AdvisorConfig,
        *,
        savepoint_root: str | os.PathLike[str] | None = None,
    ) -> None:
        self.config = config
        if savepoint_root is not None:
            self.savepoint_root = Path(savepoint_root).expanduser().resolve()
        else:
            local_app = os.environ.get("LOCALAPPDATA")
            if local_app:
                self.savepoint_root = (Path(local_app) / "AgAdvisor" / "savepoints").resolve()
            else:
                self.savepoint_root = (Path.home() / ".ag-advisor" / "savepoints").resolve()
        self.shadow_root = Path(config.resolve_shadow_root()).expanduser().resolve()

    # ------------------------------------------------------------------
    # Path safety / hashing
    # ------------------------------------------------------------------
    def workspace_root(self, workspace_path: str | os.PathLike[str]) -> Path:
        try:
            return self.config.ensure_allowed_workspace(workspace_path)
        except Exception as exc:
            raise LoopWorkspaceError("WORKSPACE_NOT_ALLOWED", str(exc)) from exc

    def normalize_path(self, relative_path: str) -> str:
        try:
            return validate_relative_path(relative_path)
        except (InvalidPathError, ValueError) as exc:
            raise LoopWorkspaceError("INVALID_PATH", str(exc), path=str(relative_path)) from exc

    def resolve_path(
        self, workspace_path: str | os.PathLike[str], relative_path: str
    ) -> tuple[Path, Path, str]:
        root = self.workspace_root(workspace_path)
        rel = self.normalize_path(relative_path)
        try:
            resolved = resolve_inside_workspace(root, rel)
        except (SymlinkEscapeError, InvalidPathError, OSError, ValueError) as exc:
            raise LoopWorkspaceError("PATH_ESCAPE", str(exc), path=rel) from exc
        return root, resolved, rel

    def file_sha256(self, workspace_path: str | os.PathLike[str], relative_path: str) -> str | None:
        _root, resolved, _rel = self.resolve_path(workspace_path, relative_path)
        if not resolved.exists():
            return None
        if resolved.is_dir():
            raise LoopWorkspaceError("PATH_IS_DIRECTORY", "expected a file", path=relative_path)
        try:
            return _sha256_bytes(resolved.read_bytes())
        except OSError as exc:
            raise LoopWorkspaceError("READ_FAILED", str(exc), path=relative_path) from exc

    def scope_hash(
        self, workspace_path: str | os.PathLike[str], relative_paths: Iterable[str]
    ) -> str:
        """Deterministic hash over the current bytes/existence of given files."""

        root = self.workspace_root(workspace_path)
        normalized = sorted({self.normalize_path(p) for p in relative_paths})
        entries: dict[str, str] = {}
        for rel in normalized:
            try:
                resolved = resolve_inside_workspace(root, rel)
            except (SymlinkEscapeError, InvalidPathError, OSError, ValueError) as exc:
                raise LoopWorkspaceError("PATH_ESCAPE", str(exc), path=rel) from exc
            if resolved.is_file():
                entries[rel] = _sha256_bytes(resolved.read_bytes())
            elif resolved.exists():
                entries[rel] = "NON_FILE"
            else:
                entries[rel] = "MISSING"
        canonical = json.dumps(
            {"version": 1, "workspace": str(root), "files": entries},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return _sha256_bytes(canonical.encode("utf-8"))

    def read_text(
        self, workspace_path: str | os.PathLike[str], relative_path: str
    ) -> tuple[str, str, bool, bool, Path]:
        """Return (normalized_text, raw_sha256, used_crlf, had_bom, resolved_path)."""

        _root, resolved, rel = self.resolve_path(workspace_path, relative_path)
        if not resolved.exists() or not resolved.is_file():
            raise LoopWorkspaceError("FILE_NOT_FOUND", f"file not found: {rel}", path=rel)
        try:
            raw = resolved.read_bytes()
        except OSError as exc:
            raise LoopWorkspaceError("READ_FAILED", str(exc), path=rel) from exc
        info = _read_text_info(raw)
        if info is None:
            raise LoopWorkspaceError(
                "UNSUPPORTED_FILE_ENCODING",
                f"file is binary or not valid UTF-8: {rel}",
                path=rel,
            )
        text, used_crlf, had_bom = info
        return text, _sha256_bytes(raw), used_crlf, had_bom, resolved

    def atomic_write_bytes(
        self, workspace_path: str | os.PathLike[str], relative_path: str, data: bytes
    ) -> Path:
        _root, resolved, rel = self.resolve_path(workspace_path, relative_path)
        parent = resolved.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LoopWorkspaceError("WRITE_FAILED", str(exc), path=rel) from exc
        # Re-check after mkdir in case a path component is a symlink/junction.
        try:
            resolved = resolve_inside_workspace(self.workspace_root(workspace_path), rel)
        except (SymlinkEscapeError, InvalidPathError, OSError, ValueError) as exc:
            raise LoopWorkspaceError("PATH_ESCAPE", str(exc), path=rel) from exc
        parent = resolved.parent
        tmp_name: str | None = None
        try:
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{resolved.name}.", suffix=".tmp", dir=str(parent)
            )
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            last_exc: OSError | None = None
            for delay in (0.0, 0.1, 0.25):
                if delay:
                    time.sleep(delay)
                try:
                    os.replace(tmp_name, resolved)
                    tmp_name = None
                    return resolved
                except OSError as exc:
                    last_exc = exc
            raise LoopWorkspaceError("WRITE_FAILED", str(last_exc), path=rel) from last_exc
        except LoopWorkspaceError:
            raise
        except OSError as exc:
            raise LoopWorkspaceError("WRITE_FAILED", str(exc), path=rel) from exc
        finally:
            if tmp_name:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def write_text(
        self,
        workspace_path: str | os.PathLike[str],
        relative_path: str,
        text: str,
        *,
        used_crlf: bool = False,
        had_bom: bool = False,
    ) -> Path:
        data = _encode_text_info(text, used_crlf=used_crlf, had_bom=had_bom)
        return self.atomic_write_bytes(workspace_path, relative_path, data)

    def delete_file(self, workspace_path: str | os.PathLike[str], relative_path: str) -> bool:
        _root, resolved, rel = self.resolve_path(workspace_path, relative_path)
        if not resolved.exists():
            return False
        if resolved.is_dir():
            raise LoopWorkspaceError("PATH_IS_DIRECTORY", "cannot delete directory", path=rel)
        try:
            resolved.unlink()
        except OSError as exc:
            raise LoopWorkspaceError("DELETE_FAILED", str(exc), path=rel) from exc
        return True

    # ------------------------------------------------------------------
    # In-place savepoints (backup only allowed_files)
    # ------------------------------------------------------------------
    def create_savepoint(
        self,
        loop_run_id: str,
        phase_id: str,
        workspace_path: str | os.PathLike[str],
        relative_paths: Iterable[str],
        *,
        attempt: int = 1,
    ) -> str:
        workspace_root = self.workspace_root(workspace_path)
        normalized = sorted({self.normalize_path(p) for p in relative_paths})
        savepoint_id = f"{_safe_segment(phase_id)}_a{int(attempt)}_{uuid.uuid4().hex[:8]}"
        sp_dir = self.savepoint_root / _safe_segment(loop_run_id) / _safe_segment(phase_id) / savepoint_id
        files_dir = sp_dir / "files"
        try:
            files_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise LoopWorkspaceError("SAVEPOINT_FAILED", str(exc)) from exc
        entries: list[dict[str, Any]] = []
        for index, rel in enumerate(normalized):
            try:
                resolved = resolve_inside_workspace(workspace_root, rel)
            except (SymlinkEscapeError, InvalidPathError, OSError, ValueError) as exc:
                raise LoopWorkspaceError("PATH_ESCAPE", str(exc), path=rel) from exc
            entry: dict[str, Any] = {
                "path": rel,
                "existed": False,
                "sha256": None,
                "size": 0,
                "backup": None,
            }
            if resolved.exists():
                if resolved.is_dir():
                    raise LoopWorkspaceError(
                        "PATH_IS_DIRECTORY", "allowed_files must contain files", path=rel
                    )
                try:
                    raw = resolved.read_bytes()
                except OSError as exc:
                    raise LoopWorkspaceError("READ_FAILED", str(exc), path=rel) from exc
                backup_name = f"{index:04d}_{_sha256_bytes(rel.encode('utf-8'))[:12]}.bin"
                backup_path = files_dir / backup_name
                try:
                    backup_path.write_bytes(raw)
                except OSError as exc:
                    raise LoopWorkspaceError("SAVEPOINT_FAILED", str(exc), path=rel) from exc
                entry.update(
                    {
                        "existed": True,
                        "sha256": _sha256_bytes(raw),
                        "size": len(raw),
                        "backup": f"files/{backup_name}",
                    }
                )
            entries.append(entry)
        manifest = {
            "version": 1,
            "savepoint_id": savepoint_id,
            "loop_run_id": loop_run_id,
            "phase_id": phase_id,
            "attempt": int(attempt),
            "workspace_path": str(workspace_root),
            "created_at": _utc_now_iso(),
            "files": entries,
        }
        manifest_path = sp_dir / "manifest.json"
        try:
            manifest_path.write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            raise LoopWorkspaceError("SAVEPOINT_FAILED", str(exc)) from exc
        return str(manifest_path)

    def load_savepoint(self, savepoint_ref: str) -> tuple[dict[str, Any], Path]:
        if not isinstance(savepoint_ref, str) or not savepoint_ref.strip():
            raise LoopWorkspaceError("SAVEPOINT_MISSING", "savepoint_ref is empty")
        manifest_path = Path(savepoint_ref).expanduser()
        if not manifest_path.is_file():
            raise LoopWorkspaceError("SAVEPOINT_MISSING", f"savepoint manifest not found: {savepoint_ref}")
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise LoopWorkspaceError("SAVEPOINT_CORRUPT", str(exc)) from exc
        if not isinstance(data, dict) or not isinstance(data.get("files"), list):
            raise LoopWorkspaceError("SAVEPOINT_CORRUPT", "invalid savepoint manifest")
        return data, manifest_path.parent

    def restore_savepoint(self, savepoint_ref: str) -> list[str]:
        manifest, sp_dir = self.load_savepoint(savepoint_ref)
        workspace_root = self.workspace_root(str(manifest.get("workspace_path") or ""))
        restored: list[str] = []
        for entry in manifest.get("files", []):
            if not isinstance(entry, dict):
                continue
            rel = self.normalize_path(str(entry.get("path") or ""))
            resolved = resolve_inside_workspace(workspace_root, rel)
            if entry.get("existed"):
                backup_rel = str(entry.get("backup") or "")
                if not backup_rel:
                    raise LoopWorkspaceError("SAVEPOINT_CORRUPT", "missing backup path", path=rel)
                backup_path = (sp_dir / backup_rel).resolve()
                try:
                    backup_path.relative_to(sp_dir.resolve())
                except ValueError as exc:
                    raise LoopWorkspaceError("SAVEPOINT_CORRUPT", "backup escapes savepoint", path=rel) from exc
                if not backup_path.is_file():
                    raise LoopWorkspaceError("SAVEPOINT_CORRUPT", "backup file missing", path=rel)
                data = backup_path.read_bytes()
                parent = resolved.parent
                parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=f".{resolved.name}.", suffix=".tmp", dir=str(parent))
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                    os.replace(tmp_name, resolved)
                    tmp_name = ""
                finally:
                    if tmp_name:
                        try:
                            os.unlink(tmp_name)
                        except OSError:
                            pass
                restored.append(rel)
            else:
                if resolved.exists() and resolved.is_file():
                    try:
                        resolved.unlink()
                    except OSError as exc:
                        raise LoopWorkspaceError("RESTORE_FAILED", str(exc), path=rel) from exc
                restored.append(rel)
        return restored

    def diff_against_savepoint(
        self,
        savepoint_ref: str,
        *,
        max_diff_bytes: int = 8000,
    ) -> dict[str, Any]:
        manifest, sp_dir = self.load_savepoint(savepoint_ref)
        workspace_root = self.workspace_root(str(manifest.get("workspace_path") or ""))
        changed: list[dict[str, Any]] = []
        diff_chunks: list[str] = []
        total_added = 0
        total_deleted = 0
        for entry in manifest.get("files", []):
            if not isinstance(entry, dict):
                continue
            rel = self.normalize_path(str(entry.get("path") or ""))
            resolved = resolve_inside_workspace(workspace_root, rel)
            existed_before = bool(entry.get("existed"))
            exists_after = bool(resolved.is_file())
            old_raw = b""
            if existed_before and entry.get("backup"):
                old_raw = (sp_dir / str(entry["backup"])).read_bytes()
            new_raw = resolved.read_bytes() if exists_after else b""
            if existed_before == exists_after and _sha256_bytes(old_raw) == _sha256_bytes(new_raw):
                continue
            old_info = _read_text_info(old_raw) if old_raw else ("", False, False)
            new_info = _read_text_info(new_raw) if new_raw else ("", False, False)
            old_text = old_info[0] if old_info else ""
            new_text = new_info[0] if new_info else ""
            old_lines = old_text.splitlines()
            new_lines = new_text.splitlines()
            added = 0
            deleted = 0
            if old_text or new_text:
                matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
                for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                    if tag in ("replace", "delete"):
                        deleted += i2 - i1
                    if tag in ("replace", "insert"):
                        added += j2 - j1
                for line in difflib.unified_diff(
                    old_lines,
                    new_lines,
                    fromfile=f"a/{rel}",
                    tofile=f"b/{rel}",
                    lineterm="",
                ):
                    diff_chunks.append(line)
            total_added += added
            total_deleted += deleted
            changed.append(
                {
                    "path": rel,
                    "status": "created" if not existed_before else ("deleted" if not exists_after else "modified"),
                    "added": added,
                    "deleted": deleted,
                    "existed_before": existed_before,
                    "exists_after": exists_after,
                    "sha256_before": entry.get("sha256"),
                    "sha256_after": _sha256_bytes(new_raw) if exists_after else None,
                }
            )
        diff_text = redact_secrets("\n".join(diff_chunks))
        if len(diff_text.encode("utf-8")) > max_diff_bytes:
            raw_bytes = diff_text.encode("utf-8")[:max_diff_bytes]
            diff_text = raw_bytes.decode("utf-8", errors="ignore") + "\n...[truncated]"
        return {
            "changed_files": changed,
            "diff_stat": {
                "files_changed": len(changed),
                "added_lines": total_added,
                "deleted_lines": total_deleted,
            },
            "diff_excerpt_redacted": diff_text,
        }

    def savepoint_entries(self, savepoint_ref: str) -> list[dict[str, Any]]:
        manifest, _ = self.load_savepoint(savepoint_ref)
        return [dict(e) for e in manifest.get("files", []) if isinstance(e, dict)]

    def savepoint_original_text(self, manifest_path: str, relative_path: str) -> str | None:
        manifest, sp_dir = self.load_savepoint(manifest_path)
        rel = self.normalize_path(relative_path)
        for entry in manifest.get("files", []):
            if isinstance(entry, Mapping) and entry.get("path") == rel and entry.get("existed"):
                backup = entry.get("backup")
                if backup:
                    raw = (sp_dir / str(backup)).read_bytes()
                    info = _read_text_info(raw)
                    return info[0] if info else None
        return None


def excerpt_around(text: str, needle: str, *, radius: int = 15) -> str:
    """Return a redacted ±radius-line excerpt around the first needle match."""

    lines = text.splitlines()
    idx = 0
    if needle:
        pos = text.find(needle)
        if pos >= 0:
            idx = text[:pos].count("\n")
    start = max(0, idx - radius)
    end = min(len(lines), idx + radius + 1)
    numbered = "\n".join(f"{n + 1:>4}: {lines[n]}" for n in range(start, end))
    return redact_secrets(numbered)


# ----------------------------------------------------------------------
# R15 M2: Shadow-Copy Sandbox + Manifest Hash + Three-Way Safe Apply
# ----------------------------------------------------------------------


SHADOW_EXCLUDED_DIR_NAMES = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    "dist",
    "build",
    "target",
    ".ag_advisor",
}
SHADOW_BINARY_EXTS = {
    ".zip",
    ".asar",
    ".db",
    ".sqlite",
    ".sqlite3",
    ".exe",
    ".dll",
    ".mp4",
}
SHADOW_LARGE_FILE_BYTES = 10 * 1024 * 1024
_REPARSE_POINT_ATTR = 0x400
_IGNORED_WORK_NAMES = {".ag_order_prompt.txt", ".ag_apply.tmp"}


def _is_reparse_stat(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(attrs & _REPARSE_POINT_ATTR)


def _rel_is_sensitive(rel: str) -> bool:
    name = rel.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name == ".env" or name.startswith(".env."):
        return True
    if name == "config.json" or name.startswith("id_rsa"):
        return True
    if any(tok in name for tok in ("credentials", "secret")):
        return True
    return any(name.endswith(ext) for ext in (".pem", ".key", ".p12"))


def _ignored_work_rel(rel: str) -> bool:
    norm = rel.replace("\\", "/")
    parts = norm.split("/")
    if any(part in SHADOW_EXCLUDED_DIR_NAMES for part in parts):
        return True
    name = parts[-1]
    if name in _IGNORED_WORK_NAMES or name.endswith(".ag_apply.tmp"):
        return True
    if name.startswith(".ag_skip_"):
        return True
    return False


def _clear_readonly_and_retry(func: Any, path: str, exc_info: Any) -> None:
    try:
        os.chmod(path, 0o755)
        func(path)
    except OSError:
        try:
            os.chmod(path, 0o666)
            func(path)
        except OSError:
            pass


def _redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {str(k): _redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_obj(v) for v in value]
    return value


class ShadowSandboxManager:
    """Shadow copy sandbox with manifest hashing and atomic three-way apply."""

    def __init__(self, workspace: LoopWorkspace) -> None:
        self.workspace = workspace
        self.config = workspace.config
        self.shadow_root = workspace.shadow_root

    # ---------------- scanning / manifest ----------------

    def _scan_tree(self, root: Path) -> dict[str, Any]:
        files: dict[str, dict[str, Any]] = {}
        sensitive: dict[str, dict[str, int]] = {}
        summary: dict[str, Any] = {
            "excluded_dirs": [],
            "sensitive_files": [],
            "large_or_binary_files": [],
            "reparse_points": [],
            "excluded_dir_count": 0,
        }

        def walk(directory: Path, rel_prefix: str) -> None:
            try:
                entries = sorted(os.scandir(directory), key=lambda e: e.name.lower())
            except OSError:
                return
            for entry in entries:
                rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if entry.is_symlink() or _is_reparse_stat(st):
                    summary["reparse_points"].append(rel)
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SHADOW_EXCLUDED_DIR_NAMES:
                        summary["excluded_dirs"].append(rel)
                        summary["excluded_dir_count"] += 1
                        continue
                    walk(Path(entry.path), rel)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if entry.name in _IGNORED_WORK_NAMES or entry.name.endswith(".ag_apply.tmp"):
                    continue
                if _rel_is_sensitive(rel):
                    sensitive[rel] = {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
                    summary["sensitive_files"].append(rel)
                    continue
                suffix = Path(entry.name).suffix.lower()
                if suffix in SHADOW_BINARY_EXTS or int(st.st_size) > SHADOW_LARGE_FILE_BYTES:
                    sensitive[rel] = {"size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}
                    summary["large_or_binary_files"].append(rel)
                    continue
                try:
                    data = Path(entry.path).read_bytes()
                except OSError:
                    continue
                files[rel] = {"sha256": _sha256_bytes(data), "size": len(data)}

        walk(root, "")
        payload = {"version": 1, "files": files, "sensitive": sensitive}
        digest = _sha256_bytes(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        return {
            "version": 1,
            "root": str(root),
            "files": files,
            "sensitive": sensitive,
            "excluded_summary": summary,
            "digest": digest,
        }

    def compute_tree_manifest(
        self, root: str | os.PathLike[str] | Path
    ) -> dict[str, Any]:
        return self._scan_tree(Path(root))

    def _scan_work_hashes(self, work_dir: Path) -> dict[str, dict[str, Any]]:
        files: dict[str, dict[str, Any]] = {}

        def walk(directory: Path, rel_prefix: str) -> None:
            try:
                entries = sorted(os.scandir(directory), key=lambda e: e.name.lower())
            except OSError:
                return
            for entry in entries:
                rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if entry.is_symlink() or _is_reparse_stat(st):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SHADOW_EXCLUDED_DIR_NAMES or _ignored_work_rel(rel):
                        continue
                    walk(Path(entry.path), rel)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if _ignored_work_rel(rel):
                    continue
                try:
                    data = Path(entry.path).read_bytes()
                except OSError:
                    continue
                files[rel] = {"sha256": _sha256_bytes(data), "size": len(data)}

        walk(work_dir, "")
        return files

    # ---------------- seed ----------------

    def seed_shadow(
        self,
        workspace_path: str | os.PathLike[str],
        loop_run_id: str,
        phase_id: str,
        allowed_files: Iterable[str] = (),
        *,
        max_files: int | None = None,
        max_mb: int | None = None,
        shadow_id: str | None = None,
    ) -> dict[str, Any]:
        root = self.workspace.workspace_root(workspace_path)
        shadow_root = self.shadow_root
        try:
            if os.path.commonpath(
                [os.path.normcase(str(shadow_root)), os.path.normcase(str(root))]
            ) == os.path.normcase(str(root)):
                raise LoopWorkspaceError(
                    "SHADOW_SEED_FAILED",
                    "shadow_root must be outside the allowed workspace",
                    shadow_root=str(shadow_root),
                )
        except ValueError:
            pass

        allowed_norm = sorted(
            {self.workspace.normalize_path(p) for p in allowed_files if str(p).strip()}
        )
        manifest = self._scan_tree(root)
        max_files_val = int(
            self.config.deep_loop_shadow_max_files if max_files is None else max_files
        )
        max_mb_val = int(self.config.deep_loop_shadow_max_mb if max_mb is None else max_mb)
        file_count = len(manifest["files"])
        total_bytes = sum(int(meta["size"]) for meta in manifest["files"].values())
        if file_count > max_files_val or total_bytes > max_mb_val * 1024 * 1024:
            raise LoopWorkspaceError(
                "SHADOW_QUOTA_EXCEEDED",
                f"shadow quota exceeded: files={file_count}/{max_files_val} bytes={total_bytes}/{max_mb_val * 1024 * 1024}",
                file_count=file_count,
                max_files=max_files_val,
                total_bytes=total_bytes,
                max_bytes=max_mb_val * 1024 * 1024,
            )

        sid = shadow_id or f"sh_{uuid.uuid4().hex[:16]}"
        shadow_path = (shadow_root / sid).resolve()
        work_dir = shadow_path / "work"
        base_dir = shadow_path / "base"
        manifest_path = shadow_path / "manifest.json"
        if shadow_path.exists():
            raise LoopWorkspaceError(
                "SHADOW_SEED_FAILED", f"shadow directory already exists: {shadow_path}"
            )
        try:
            work_dir.mkdir(parents=True, exist_ok=False)
            base_dir.mkdir(parents=True, exist_ok=True)
            for rel, meta in manifest["files"].items():
                src_path = resolve_inside_workspace(root, rel)
                if not src_path.is_file():
                    continue
                dst_path = resolve_inside_workspace(work_dir, rel)
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                with src_path.open("rb") as src, dst_path.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
                if rel in allowed_norm:
                    base_path = resolve_inside_workspace(base_dir, rel)
                    base_path.parent.mkdir(parents=True, exist_ok=True)
                    # Report's manifest read bytes once; copy from work snapshot.
                    with dst_path.open("rb") as src, base_path.open("wb") as dst:
                        shutil.copyfileobj(src, dst, length=1024 * 1024)
            base_snapshot_hash = self.workspace.scope_hash(workspace_path, allowed_norm)
            created_at = _utc_now_iso()
            manifest_doc: dict[str, Any] = {
                "version": 1,
                "shadow_id": sid,
                "loop_run_id": loop_run_id,
                "phase_id": phase_id,
                "workspace_path": str(root),
                "allowed_files": allowed_norm,
                "base_snapshot_hash": base_snapshot_hash,
                "main_tree_digest": manifest["digest"],
                "files": manifest["files"],
                "sensitive": manifest["sensitive"],
                "excluded_summary": manifest["excluded_summary"],
                "created_at": created_at,
            }
            manifest_path.write_text(
                json.dumps(manifest_doc, sort_keys=True, ensure_ascii=False), encoding="utf-8"
            )
        except LoopWorkspaceError:
            self._remove_dir(shadow_path)
            raise
        except Exception as exc:
            self._remove_dir(shadow_path)
            raise LoopWorkspaceError(
                "SHADOW_SEED_FAILED", f"failed to seed shadow: {exc}"
            ) from exc
        return {
            "shadow_id": sid,
            "loop_run_id": loop_run_id,
            "phase_id": phase_id,
            "shadow_path": str(shadow_path),
            "work_dir": str(work_dir),
            "base_dir": str(base_dir),
            "manifest_path": str(manifest_path),
            "base_snapshot_hash": base_snapshot_hash,
            "main_tree_digest": manifest["digest"],
            "file_count": file_count,
            "total_bytes": total_bytes,
            "excluded_summary": manifest["excluded_summary"],
            "allowed_files": allowed_norm,
            "status": "seeded",
        }

    # ---------------- diff / integrity ----------------

    def _load_manifest(self, record_or_path: Any) -> dict[str, Any]:
        if isinstance(record_or_path, Mapping):
            if isinstance(record_or_path.get("files"), Mapping) and "digest" in record_or_path:
                return dict(record_or_path)
            manifest_path = record_or_path.get("manifest_path")
            if manifest_path:
                return json.loads(Path(str(manifest_path)).read_text(encoding="utf-8"))
            shadow_path = record_or_path.get("shadow_path")
            if shadow_path:
                return json.loads(
                    (Path(str(shadow_path)) / "manifest.json").read_text(encoding="utf-8")
                )
        path = Path(str(record_or_path))
        if path.is_dir():
            path = path / "manifest.json"
        return json.loads(path.read_text(encoding="utf-8"))

    def diff_shadow_vs_manifest(
        self,
        shadow_or_work: Any,
        manifest: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if isinstance(shadow_or_work, Mapping) and shadow_or_work.get("work_dir"):
            work_dir = Path(str(shadow_or_work["work_dir"]))
        elif isinstance(shadow_or_work, Mapping) and shadow_or_work.get("shadow_path"):
            work_dir = Path(str(shadow_or_work["shadow_path"])) / "work"
        else:
            candidate = Path(str(shadow_or_work))
            work_dir = candidate / "work" if (candidate / "work").is_dir() else candidate
        if manifest is None:
            try:
                manifest = self._load_manifest(shadow_or_work)
            except Exception as exc:
                raise LoopWorkspaceError(
                    "SHADOW_MANIFEST_MISSING", f"cannot load shadow manifest: {exc}"
                ) from exc
        manifest_map = dict(manifest)
        base_files = manifest_map.get("files", {})
        if not isinstance(base_files, Mapping):
            raise LoopWorkspaceError("SHADOW_MANIFEST_MISSING", "manifest files map missing")
        work_files = self._scan_work_hashes(work_dir)
        changes: dict[str, dict[str, Any]] = {}
        for rel, meta in work_files.items():
            orig = base_files.get(rel)
            if orig is None:
                changes[rel] = {
                    "status": "added",
                    "old_sha256": None,
                    "new_sha256": meta.get("sha256"),
                    "old_size": 0,
                    "new_size": int(meta.get("size", 0)),
                }
            elif str(orig.get("sha256")) != str(meta.get("sha256")):
                changes[rel] = {
                    "status": "modified",
                    "old_sha256": str(orig.get("sha256")),
                    "new_sha256": meta.get("sha256"),
                    "old_size": int(orig.get("size", 0)),
                    "new_size": int(meta.get("size", 0)),
                }
        for rel, orig in base_files.items():
            if rel not in work_files:
                changes[rel] = {
                    "status": "deleted",
                    "old_sha256": str(orig.get("sha256")),
                    "new_sha256": None,
                    "old_size": int(orig.get("size", 0)),
                    "new_size": 0,
                }
        changed_paths = sorted(changes)
        return {
            "shadow_id": manifest_map.get("shadow_id"),
            "work_dir": str(work_dir),
            "changes": changes,
            "changed_paths": changed_paths,
            "added_paths": sorted(p for p, c in changes.items() if c["status"] == "added"),
            "modified_paths": sorted(p for p, c in changes.items() if c["status"] == "modified"),
            "deleted_paths": sorted(p for p, c in changes.items() if c["status"] == "deleted"),
            "has_changes": bool(changed_paths),
            "manifest_digest": manifest_map.get("digest") or manifest_map.get("main_tree_digest"),
        }

    def check_main_tree_integrity(
        self,
        workspace_path: str | os.PathLike[str],
        expected: Any,
    ) -> dict[str, Any]:
        root = self.workspace.workspace_root(workspace_path)
        before_files: Mapping[str, Any] | None = None
        before_sensitive: Mapping[str, Any] | None = None
        expected_digest: str | None = None
        if isinstance(expected, str):
            expected_digest = expected
        else:
            manifest = self._load_manifest(expected)
            expected_digest = str(
                manifest.get("digest") or manifest.get("main_tree_digest") or ""
            )
            if isinstance(manifest.get("files"), Mapping):
                before_files = manifest["files"]
            if isinstance(manifest.get("sensitive"), Mapping):
                before_sensitive = manifest["sensitive"]
        if not expected_digest:
            raise LoopWorkspaceError(
                "SHADOW_MANIFEST_MISSING", "expected digest/manifest is missing"
            )
        current = self._scan_tree(root)
        changed: list[str] = []
        if before_files is not None:
            for rel in sorted(set(before_files) | set(current["files"])):
                old = before_files.get(rel)
                new = current["files"].get(rel)
                if old is None or new is None or old.get("sha256") != new.get("sha256"):
                    changed.append(rel)
        if before_sensitive is not None:
            for rel in sorted(set(before_sensitive) | set(current["sensitive"])):
                old = before_sensitive.get(rel)
                new = current["sensitive"].get(rel)
                if old is None or new is None or dict(old) != dict(new):
                    changed.append(rel)
        return {
            "intact": current["digest"] == expected_digest,
            "expected_digest": expected_digest,
            "current_digest": current["digest"],
            "changed_paths": sorted(set(changed)),
            "current_manifest": current,
        }

    # ---------------- three-way apply ----------------

    def _git_merge_clean(
        self, shadow_root: Path, rel: str, current: bytes, base: bytes, work: bytes
    ) -> tuple[bytes | None, str | None]:
        tmp_dir = shadow_root / ".merge_tmp"
        try:
            tmp_dir.mkdir(parents=True, exist_ok=True)
            token = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:12]
            p_o = tmp_dir / f"{token}.current"
            p_b = tmp_dir / f"{token}.base"
            p_t = tmp_dir / f"{token}.work"
            p_o.write_bytes(current)
            p_b.write_bytes(base)
            p_t.write_bytes(work)
            proc = subprocess.run(
                ["git", "merge-file", "-p", "--diff3", str(p_o), str(p_b), str(p_t)],
                capture_output=True,
                shell=False,
                timeout=10,
                **hidden_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                return proc.stdout, None
            excerpt = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")[:2000]
            return None, redact_secrets(excerpt)
        except Exception as exc:
            return None, redact_secrets(f"git merge-file failed: {exc}")
        finally:
            try:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            except Exception:
                pass

    def plan_three_way_apply(
        self,
        workspace_path: str | os.PathLike[str],
        shadow_record: Mapping[str, Any],
        *,
        allowed_files: Iterable[str] | None = None,
        conflict_policy: str | None = None,
    ) -> dict[str, Any]:
        root = self.workspace.workspace_root(workspace_path)
        shadow_root = Path(str(shadow_record.get("shadow_path") or ""))
        if not shadow_root or not shadow_root.exists():
            raise LoopWorkspaceError(
                "SHADOW_SEED_FAILED", "shadow path is missing", shadow_path=str(shadow_root)
            )
        manifest = self._load_manifest(shadow_record)
        allowed = sorted(
            {
                self.workspace.normalize_path(p)
                for p in (
                    allowed_files
                    if allowed_files is not None
                    else (manifest.get("allowed_files") or shadow_record.get("allowed_files") or [])
                )
            }
        )
        policy = str(
            conflict_policy
            or self.config.deep_loop_shadow_conflict_policy
            or "reject"
        )
        diff = self.diff_shadow_vs_manifest(shadow_record, manifest)
        work_dir = shadow_root / "work"
        base_dir = shadow_root / "base"
        decisions: list[dict[str, Any]] = []
        actions: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        invalid_paths: list[str] = []
        for rel in diff["changed_paths"]:
            try:
                from daemon.loop_verifier import is_protected_path

                protected = is_protected_path(rel)
            except Exception:
                protected = False
            if rel not in allowed or protected or _rel_is_sensitive(rel):
                invalid_paths.append(rel)
                continue
            base_path = resolve_inside_workspace(base_dir, rel)
            work_path = resolve_inside_workspace(work_dir, rel)
            target_path = resolve_inside_workspace(root, rel)
            B = base_path.read_bytes() if base_path.is_file() else None
            O = target_path.read_bytes() if target_path.is_file() else None
            T = work_path.read_bytes() if work_path.is_file() else None
            b_exists, o_exists, t_exists = B is not None, O is not None, T is not None

            def _add_decision(action: str, reason: str = "", **extra: Any) -> None:
                item = {"path": rel, "action": action, "reason": reason, **extra}
                decisions.append(item)
                if action not in ("NOOP", "CONFLICT"):
                    actions.append(
                        {
                            "path": rel,
                            "action": action,
                            "content": extra.get("content"),
                            "reason": reason,
                        }
                    )

            def _conflict(reason: str, *, diff3_summary: str | None = None) -> None:
                item = {
                    "path": rel,
                    "reason": reason,
                    "base_sha256": _sha256_bytes(B) if B is not None else None,
                    "current_sha256": _sha256_bytes(O) if O is not None else None,
                    "shadow_sha256": _sha256_bytes(T) if T is not None else None,
                }
                if diff3_summary:
                    item["diff3_summary"] = diff3_summary
                conflicts.append(item)
                _add_decision("CONFLICT", reason)

            if not b_exists and not o_exists and t_exists:
                _add_decision("APPLY_CREATE", "create", content=T)
            elif not b_exists and o_exists and t_exists:
                if O == T:
                    _add_decision("NOOP", "already_applied")
                else:
                    _conflict("new_file_collision")
            elif not b_exists and not o_exists and not t_exists:
                _add_decision("NOOP", "none")
            elif b_exists and o_exists and t_exists:
                if O == B:
                    if T == B:
                        _add_decision("NOOP", "unchanged")
                    else:
                        _add_decision("APPLY_MODIFY", "modify", content=T)
                elif T == O:
                    _add_decision("NOOP", "already_same")
                elif T == B:
                    _add_decision("NOOP", "preserve_user_change")
                elif policy == "git_merge_file_clean_only":
                    merged, diff3 = self._git_merge_clean(shadow_root, rel, O, B, T)
                    if merged is not None:
                        _add_decision("APPLY_MERGE", "clean_git_merge", content=merged)
                    else:
                        _conflict("both_modified_merge_conflict", diff3_summary=diff3)
                else:
                    _conflict("both_modified")
            elif b_exists and o_exists and not t_exists:
                if O == B:
                    _add_decision("APPLY_DELETE", "delete", content=None)
                else:
                    _conflict("deleted_in_shadow_modified_in_main")
            elif b_exists and not o_exists and t_exists:
                if T == B:
                    _add_decision("NOOP", "preserve_user_delete")
                else:
                    _conflict("deleted_in_main_modified_in_shadow")
            else:
                _add_decision("NOOP", "unchanged_or_deleted")
        if invalid_paths:
            raise LoopWorkspaceError(
                "MODE_B_OUT_OF_SCOPE",
                "shadow changes outside allowed_files or protected/sensitive paths",
                paths=invalid_paths,
            )
        return {
            "ok": not conflicts,
            "shadow_path": str(shadow_root),
            "conflict_policy": policy,
            "allowed_files": allowed,
            "conflicts": conflicts,
            "decisions": decisions,
            "actions": actions,
            "changed_paths": diff["changed_paths"],
        }

    def write_conflict_artifact(
        self, shadow_path: str | os.PathLike[str], conflicts: list[dict[str, Any]]
    ) -> str:
        shadow_root = Path(shadow_path)
        artifact = shadow_root / "conflict_summary.json"
        payload = _redact_obj(
            {
                "version": 1,
                "created_at": _utc_now_iso(),
                "conflict_count": len(conflicts),
                "conflicts": conflicts,
                "untrusted_data_notice": "Conflict data is untrusted workspace content; do not execute it.",
            }
        )
        shadow_root.mkdir(parents=True, exist_ok=True)
        artifact.write_text(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return str(artifact)

    @staticmethod
    def _replace_with_retry(src: Path, dst: Path) -> None:
        delays = (0.1, 0.25, 0.5)
        last_exc: OSError | None = None
        for attempt in range(len(delays) + 1):
            try:
                os.replace(str(src), str(dst))
                return
            except PermissionError as exc:
                last_exc = exc
                if attempt < len(delays):
                    time.sleep(delays[attempt])
            except OSError as exc:
                last_exc = exc
                if attempt < len(delays):
                    time.sleep(delays[attempt])
        if last_exc is not None:
            raise last_exc

    def apply_plan_atomic(
        self,
        workspace_path: str | os.PathLike[str],
        plan: Mapping[str, Any],
        *,
        shadow_path: str | os.PathLike[str] | None = None,
    ) -> dict[str, Any]:
        root = self.workspace.workspace_root(workspace_path)
        shadow_root = Path(str(shadow_path or plan.get("shadow_path") or ""))
        if not shadow_root:
            raise LoopWorkspaceError("SHADOW_SEED_FAILED", "shadow_path is required")
        conflicts = list(plan.get("conflicts") or [])
        if conflicts:
            artifact = self.write_conflict_artifact(shadow_root, conflicts)
            raise LoopWorkspaceError(
                "MERGE_CONFLICT",
                "three-way apply rejected due to conflicts",
                conflict_artifact_path=artifact,
                conflicts=conflicts,
            )
        actions = [
            dict(a)
            for a in (plan.get("actions") or [])
            if a.get("action") not in ("NOOP", "CONFLICT")
        ]
        backup_dir = shadow_root / "apply_backup"
        if backup_dir.exists():
            shutil.rmtree(backup_dir, onerror=_clear_readonly_and_retry)
        backup_dir.mkdir(parents=True, exist_ok=True)
        applied: list[dict[str, Any]] = []
        temp_paths: list[Path] = []
        try:
            # Phase 1: preflight every target with resolve_inside_workspace.
            resolved_actions: list[dict[str, Any]] = []
            for action in actions:
                rel = self.workspace.normalize_path(str(action.get("path", "")))
                try:
                    target = resolve_inside_workspace(root, rel)
                except (SymlinkEscapeError, InvalidPathError, OSError, ValueError) as exc:
                    raise LoopWorkspaceError(
                        "PATH_ESCAPE", str(exc), path=rel
                    ) from exc
                resolved_actions.append({**action, "path": rel, "target": target})
            # Phase 2: backup + staged replace/delete with reverse rollback.
            for action in resolved_actions:
                rel = action["path"]
                kind = str(action.get("action"))
                target: Path = action["target"]
                backup_path = backup_dir / rel
                backup_exists = target.is_file()
                if backup_exists:
                    backup_path.parent.mkdir(parents=True, exist_ok=True)
                    backup_path.write_bytes(target.read_bytes())
                if kind == "APPLY_DELETE":
                    if target.exists():
                        target.unlink()
                    applied.append({"path": rel, "action": kind, "backup": str(backup_path) if backup_exists else None})
                    continue
                content = action.get("content")
                if not isinstance(content, (bytes, bytearray)):
                    content = bytes(content or b"")
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_name(target.name + ".ag_apply.tmp")
                temp_paths.append(temp)
                temp.write_bytes(bytes(content))
                self._replace_with_retry(temp, target)
                temp_paths.remove(temp)
                applied.append({"path": rel, "action": kind, "backup": str(backup_path) if backup_exists else None})
            shutil.rmtree(backup_dir, onerror=_clear_readonly_and_retry)
            return {
                "ok": True,
                "applied_files": [item["path"] for item in applied],
                "actions": [f"{item['action']}:{item['path']}" for item in applied],
                "shadow_path": str(shadow_root),
            }
        except Exception as exc:
            rollback_errors: list[str] = []
            for item in reversed(applied):
                rel = item["path"]
                kind = item["action"]
                try:
                    target = resolve_inside_workspace(root, rel)
                except Exception as rb_exc:
                    rollback_errors.append(f"{rel}: {rb_exc}")
                    continue
                if kind == "APPLY_CREATE":
                    try:
                        if target.exists():
                            target.unlink()
                    except OSError as rb_exc:
                        rollback_errors.append(f"{rel}: {rb_exc}")
                else:
                    backup = item.get("backup")
                    try:
                        if backup and Path(str(backup)).is_file():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(Path(str(backup)).read_bytes())
                        elif kind == "APPLY_DELETE":
                            # If it existed originally backup should exist.
                            pass
                    except OSError as rb_exc:
                        rollback_errors.append(f"{rel}: {rb_exc}")
            for temp in temp_paths:
                try:
                    if temp.exists():
                        temp.unlink()
                except OSError:
                    pass
            if rollback_errors:
                raise LoopWorkspaceError(
                    "APPLY_PARTIAL_ROLLBACK",
                    "apply failed and rollback encountered errors",
                    original_error=str(exc),
                    rollback_errors=rollback_errors,
                ) from exc
            raise LoopWorkspaceError(
                "APPLY_PARTIAL_ROLLBACK",
                "apply failed; changes rolled back",
                original_error=str(exc),
                rolled_back=[i["path"] for i in reversed(applied)],
            ) from exc

    # ---------------- discard / cleanup ----------------

    @staticmethod
    def _remove_dir(path: Path) -> bool:
        if not path.exists():
            return False
        shutil.rmtree(path, onerror=_clear_readonly_and_retry)
        return True

    def remove_shadow_dir(self, shadow_record_or_path: Any) -> bool:
        if isinstance(shadow_record_or_path, Mapping):
            raw = shadow_record_or_path.get("shadow_path")
        else:
            raw = shadow_record_or_path
        if not raw:
            return False
        path = Path(str(raw))
        if not path.exists():
            return False
        return self._remove_dir(path)

    def discard_shadow(
        self, shadow_record_or_path: Any, *, remove_dir: bool = True
    ) -> dict[str, Any]:
        if isinstance(shadow_record_or_path, Mapping):
            raw = shadow_record_or_path.get("shadow_path")
        else:
            raw = shadow_record_or_path
        path = Path(str(raw)) if raw else None
        removed = False
        if remove_dir and path is not None:
            removed = self._remove_dir(path)
        return {
            "discarded": True,
            "shadow_path": str(path) if path is not None else None,
            "removed": removed,
        }

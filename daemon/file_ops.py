"""R45 controlled workspace file operations for Gemini desktop lead."""

from __future__ import annotations

import difflib
import fnmatch
import hashlib
import json
import os
import re
import stat as stat_mod
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from daemon.redactor import redact_secrets, wrap_untrusted_data


class FileOpError(RuntimeError):
    def __init__(self, code: str, message: str, status_code: int = 400, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message, "details": self.details}


EXCLUDED_DIRS = {
    ".git", "node_modules", "dist", ".venv", "__pycache__", ".next",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", "build", "coverage",
}
SENSITIVE_DIRS = {".ssh", ".aws", ".gnupg", ".git"}
SENSITIVE_BASENAMES = {
    ".env", "runtime.json", "credentials.json", ".npmrc", ".pypirc",
    "id_rsa", "id_ed25519", "id_dsa",
}
SENSITIVE_GLOBS = (
    ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.p8", "*.db",
    "*.sqlite", "*.sqlite3", "*.asar", "*.exe", "*.dll", "*.so",
    "*.dylib", "*secret*", "*credential*", "id_rsa*", "id_ed25519*",
)
FORBIDDEN_WRITE_PREFIXES = (
    "daemon/redactor.py",
    "daemon/remote_auth.py",
    "daemon/verdict_validator.py",
    "daemon/migrations/",
    "hooks/",
    "config.json",
    "config.example.json",
)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_link_or_junction(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat_mod.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0) or 0
    return bool(attrs & getattr(stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))


def _is_sensitive_rel(normalized: str) -> bool:
    parts = [p.lower() for p in normalized.split("/") if p]
    if any(p in SENSITIVE_DIRS for p in parts):
        return True
    lower = normalized.lower()
    base = parts[-1] if parts else ""
    if base in SENSITIVE_BASENAMES:
        return True
    for pattern in SENSITIVE_GLOBS:
        if fnmatch.fnmatch(base, pattern) or fnmatch.fnmatch(lower, pattern):
            return True
    return False


def _is_forbidden_write(normalized: str) -> bool:
    lower = normalized.lower()
    for prefix in FORBIDDEN_WRITE_PREFIXES:
        if prefix.endswith("/"):
            if lower.startswith(prefix):
                return True
        elif lower == prefix or lower.startswith(prefix + "/"):
            return True
    return False


def default_savepoint_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "AgAdvisor" / "savepoints" / "direct_edits"
    return Path(os.path.expanduser("~")) / ".ag-advisor" / "savepoints" / "direct_edits"


def validate_safe_path(
    root: str | os.PathLike[str],
    rel_path: str,
    *,
    for_write: bool = False,
    must_be_dir: bool = False,
) -> tuple[Path, str]:
    raw = str(rel_path or "").replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        raise FileOpError("INVALID_PATH", "path is empty or contains NUL", 400)
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise FileOpError("PATH_ESCAPE", "absolute paths are not allowed", 403)
    parts = raw.split("/")
    if any(p in ("", ".", "..") for p in parts):
        if ".." in parts:
            raise FileOpError("PATH_ESCAPE", "path traversal is not allowed", 403)
        raise FileOpError("INVALID_PATH", "invalid path segments", 400)
    normalized = "/".join(parts)
    root_path = Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(root)))))
    if not root_path.is_dir():
        raise FileOpError("WORKSPACE_NOT_FOUND", "workspace root does not exist or is not a directory", 404)
    if _is_sensitive_rel(normalized):
        raise FileOpError("SENSITIVE_FILE", "sensitive files are blocked", 403)
    if for_write and _is_forbidden_write(normalized):
        raise FileOpError("WRITE_FORBIDDEN", "path is on the hard write-forbidden list", 403)
    current = root_path
    for part in parts:
        current = current / part
        if os.path.lexists(str(current)) and _is_link_or_junction(current):
            raise FileOpError("PATH_ESCAPE", "symlink or junction components are not allowed", 403)
    target = root_path / normalized
    real_target = Path(os.path.realpath(str(target)))
    try:
        common = os.path.commonpath([os.path.normcase(str(real_target)), os.path.normcase(str(root_path))])
    except ValueError as exc:
        raise FileOpError("PATH_ESCAPE", "path escapes workspace", 403) from exc
    if common != os.path.normcase(str(root_path)):
        raise FileOpError("PATH_ESCAPE", "path escapes workspace", 403)
    if must_be_dir and target.exists() and not target.is_dir():
        raise FileOpError("NOT_A_DIRECTORY", "path is not a directory", 400)
    return target, normalized


class WorkspaceFileOps:
    def __init__(
        self,
        workspace_root: str | os.PathLike[str],
        *,
        config: Any = None,
        savepoint_root: str | os.PathLike[str] | None = None,
        kill_switch: Any = None,
    ) -> None:
        self.root = Path(os.path.realpath(os.path.abspath(os.path.expanduser(str(workspace_root)))))
        self.config = config
        self.savepoint_root = Path(savepoint_root) if savepoint_root is not None else default_savepoint_root()
        self.kill_switch = kill_switch

    def _max_read_bytes(self) -> int:
        return int(getattr(self.config, "r45_max_read_bytes", 8192) or 8192)

    def _max_edit_bytes(self) -> int:
        return int(getattr(self.config, "r45_max_edit_bytes", 32768) or 32768)

    def _max_files(self) -> int:
        return int(getattr(self.config, "r45_t1_max_files", 3) or 3)

    def _max_lines(self) -> int:
        return int(getattr(self.config, "r45_t1_max_lines", 120) or 120)

    def _ensure_writable(self) -> None:
        paused = False
        try:
            if self.kill_switch is not None:
                paused = bool(self.kill_switch.is_paused())
        except Exception:
            paused = False
        if not paused and bool(getattr(self.config, "paused_writes", False)):
            paused = True
        if paused:
            raise FileOpError("WRITE_PAUSED", "kill switch is paused; file writes are blocked", 423)

    @staticmethod
    def _decode_text(data: bytes, *, rel: str) -> str:
        if b"\x00" in data:
            raise FileOpError("BINARY_FILE", f"binary file is not supported: {rel}", 415)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FileOpError("BINARY_FILE", f"file is not valid UTF-8: {rel}", 415) from exc

    def _read_file_bytes(self, rel_path: str, *, max_bytes: int | None = None) -> tuple[Path, str, bytes]:
        target, normalized = validate_safe_path(self.root, rel_path)
        if not target.exists():
            raise FileOpError("FILE_NOT_FOUND", f"file not found: {normalized}", 404)
        if target.is_dir():
            raise FileOpError("IS_DIRECTORY", f"path is a directory: {normalized}", 400)
        data = target.read_bytes()
        limit = max_bytes or max(1_048_576, self._max_read_bytes())
        if len(data) > limit:
            raise FileOpError("FILE_TOO_LARGE", f"file exceeds {limit} bytes: {normalized}", 413)
        return target, normalized, data

    def read_range(
        self,
        rel_path: str,
        *,
        start_line: int = 1,
        end_line: int | None = None,
        max_lines: int | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        _, normalized, data = self._read_file_bytes(rel_path)
        text = self._decode_text(data, rel=normalized)
        digest = _sha256(data)
        all_lines = text.splitlines()
        total = len(all_lines)
        start = max(1, int(start_line or 1))
        line_cap = max(1, min(int(max_lines or 200), 200))
        end = total if end_line is None else min(total, int(end_line))
        end = min(end, start + line_cap - 1)
        selected = all_lines[start - 1:end] if start <= total and end >= start else []
        byte_cap = int(max_bytes or self._max_read_bytes())
        out_lines: list[str] = []
        used = 0
        truncated = end < total or start > total
        for line in selected:
            short = line[:500]
            addition = len(short.encode("utf-8")) + 8
            if used + addition > byte_cap and out_lines:
                truncated = True
                break
            out_lines.append(short)
            used += addition
        body = "\n".join(out_lines)
        redacted = redact_secrets(body)
        wrapped = wrap_untrusted_data(redacted, source=f"workspace_file:{normalized}:{start}-{max(start, end)}")
        return {
            "ok": True,
            "rel_path": normalized,
            "sha256": digest,
            "total_lines": total,
            "start_line": start,
            "end_line": min(end, total) if changed_ok(end, total) else end,
            "truncated": truncated,
            "content": wrapped,
            "redacted": redacted != body,
        }

    def stat(self, rel_path: str) -> dict[str, Any]:
        target, normalized = validate_safe_path(self.root, rel_path)
        st = target.lstat()
        out: dict[str, Any] = {
            "ok": True,
            "rel_path": normalized,
            "type": "dir" if target.is_dir() else "file",
            "size": int(st.st_size),
        }
        if target.is_file():
            out["sha256"] = _sha256(target.read_bytes())
        return out

    def list_tree(self, rel_dir: str = "", *, max_items: int = 200) -> dict[str, Any]:
        if rel_dir.strip() in ("", "."):
            base, base_rel = self.root, ""
        else:
            base, base_rel = validate_safe_path(self.root, rel_dir, must_be_dir=True)
        if not base.exists() or not base.is_dir():
            raise FileOpError("DIRECTORY_NOT_FOUND", f"directory not found: {base_rel or '.'}", 404)
        entries: list[dict[str, Any]] = []
        truncated = False
        for name in sorted(os.listdir(base), key=lambda s: s.lower()):
            child = base / name
            rel = f"{base_rel}/{name}" if base_rel else name
            if _is_link_or_junction(child) or _is_sensitive_rel(rel):
                continue
            is_dir = child.is_dir()
            if is_dir and name.lower() in EXCLUDED_DIRS:
                continue
            if len(entries) >= max_items:
                truncated = True
                break
            entries.append({"rel_path": rel, "type": "dir" if is_dir else "file"})
        return {"ok": True, "rel_dir": base_rel, "entries": entries, "truncated": truncated}

    def search(
        self,
        query: str,
        *,
        path_prefix: str = "",
        glob: str = "",
        max_hits: int = 20,
        regex: bool = False,
        case_sensitive: bool = False,
    ) -> dict[str, Any]:
        needle = str(query or "")
        if not needle or len(needle) > 200:
            raise FileOpError("INVALID_QUERY", "query must be 1-200 chars", 400)
        try:
            pattern = re.compile(needle) if regex else None
        except re.error as exc:
            raise FileOpError("INVALID_REGEX", str(exc), 400) from exc
        start_dir, prefix = (self.root, "") if not path_prefix.strip() else validate_safe_path(self.root, path_prefix)
        if not start_dir.exists() or not start_dir.is_dir():
            raise FileOpError("DIRECTORY_NOT_FOUND", f"search path not found: {prefix}", 404)
        hit_cap = max(1, min(int(max_hits or 20), 20))
        hits: list[dict[str, Any]] = []
        truncated = False
        for dirpath, dirnames, filenames in os.walk(start_dir):
            dirnames[:] = [d for d in dirnames if d.lower() not in EXCLUDED_DIRS and not _is_link_or_junction(Path(dirpath) / d)]
            for filename in sorted(filenames):
                full = Path(dirpath) / filename
                try:
                    rel = full.relative_to(self.root).as_posix()
                except ValueError:
                    continue
                if _is_link_or_junction(full) or _is_sensitive_rel(rel):
                    continue
                if prefix and not (rel == prefix or rel.startswith(prefix.rstrip("/") + "/")):
                    continue
                if glob:
                    matched = fnmatch.fnmatch(rel, glob) or ("/" not in glob and fnmatch.fnmatch(filename, glob))
                    if not matched:
                        continue
                try:
                    if full.stat().st_size > 524288:
                        continue
                    raw = full.read_bytes()
                    if b"\x00" in raw[:4096]:
                        continue
                    text = raw.decode("utf-8", errors="ignore")
                except OSError:
                    continue
                for idx, line in enumerate(text.splitlines(), start=1):
                    matched = bool(pattern.search(line)) if pattern else (
                        needle in line if case_sensitive else needle.lower() in line.lower()
                    )
                    if not matched:
                        continue
                    if len(hits) >= hit_cap:
                        truncated = True
                        break
                    snippet = redact_secrets(line[:200])
                    hits.append({"rel_path": rel, "line": idx, "text": snippet})
                if truncated:
                    break
            if truncated:
                break
        body = "\n".join(f"{h['rel_path']}:{h['line']}: {h['text']}" for h in hits)
        return {
            "ok": True,
            "query": redact_secrets(needle),
            "hits": hits,
            "truncated": truncated,
            "content": wrap_untrusted_data(redact_secrets(body), source="workspace_search"),
        }

    def git_status(self) -> dict[str, Any]:
        try:
            kwargs: dict[str, Any] = {}
            if os.name == "nt":
                kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.run(
                ["git", "status", "--porcelain=v1", "-b"],
                cwd=str(self.root), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=6, **kwargs
            )
        except FileNotFoundError as exc:
            raise FileOpError("GIT_NOT_AVAILABLE", "git executable not found", 503) from exc
        except subprocess.TimeoutExpired as exc:
            raise FileOpError("GIT_TIMEOUT", "git status timed out", 504) from exc
        out = redact_secrets(((proc.stdout or "") + (proc.stderr or ""))[:8192])
        return {"ok": proc.returncode == 0, "exit_code": int(proc.returncode), "output": out}

    def _prepare_changes(
        self,
        changes: list[dict[str, Any]],
        *,
        max_files: int | None = None,
        max_lines: int | None = None,
        require_expected_sha: bool = False,
    ) -> list[dict[str, Any]]:
        if not isinstance(changes, list) or not changes:
            raise FileOpError("INVALID_CHANGES", "changes must be a non-empty list", 400)
        file_cap = max(1, min(int(max_files or self._max_files()), 5))
        line_cap = max(1, int(max_lines or self._max_lines()))
        if len(changes) > file_cap:
            raise FileOpError("PATCH_TOO_MANY_FILES", f"at most {file_cap} files per patch", 413)
        prepared: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in changes:
            if not isinstance(item, dict):
                raise FileOpError("INVALID_CHANGES", "each change must be an object", 400)
            rel_raw = str(item.get("rel_path") or item.get("path") or "")
            target, normalized = validate_safe_path(self.root, rel_raw, for_write=True)
            if normalized in seen:
                raise FileOpError("DUPLICATE_PATH", f"duplicate file in patch: {normalized}", 400)
            seen.add(normalized)
            operation = str(item.get("operation") or "replace").lower()
            if operation not in ("replace", "create"):
                raise FileOpError("INVALID_OPERATION", f"unsupported operation: {operation}", 400)
            expected_sha = str(item.get("expected_sha256") or "").strip().lower()
            created = False
            if operation == "create":
                if target.exists():
                    raise FileOpError("FILE_EXISTS", f"create target already exists: {normalized}", 409)
                content = item.get("content")
                if not isinstance(content, str):
                    raise FileOpError("INVALID_CONTENT", "create requires string content", 400)
                old_bytes = b""
                old_text = ""
                new_text = content
                created = True
            else:
                if not target.exists():
                    raise FileOpError("FILE_NOT_FOUND", f"replace target not found: {normalized}", 404)
                if target.is_dir():
                    raise FileOpError("IS_DIRECTORY", f"replace target is a directory: {normalized}", 400)
                old_bytes = target.read_bytes()
                old_text = self._decode_text(old_bytes, rel=normalized)
                before_sha = _sha256(old_bytes)
                if require_expected_sha and not expected_sha:
                    raise FileOpError("MISSING_EXPECTED_SHA", f"expected_sha256 is required to replace {normalized}", 400)
                if expected_sha and expected_sha != before_sha:
                    raise FileOpError("FILE_HASH_DRIFT", f"expected_sha256 mismatch for {normalized}", 409, {"actual_sha256": before_sha})
                replacements = item.get("replacements")
                if isinstance(replacements, list) and replacements:
                    new_text = old_text
                    for rep in replacements:
                        if not isinstance(rep, dict):
                            raise FileOpError("INVALID_CHANGES", "replacement must be an object", 400)
                        needle = rep.get("target")
                        replacement = rep.get("replacement")
                        if not isinstance(needle, str) or not needle or not isinstance(replacement, str):
                            raise FileOpError("INVALID_CHANGES", "replacement target/replacement must be strings", 400)
                        expected_occ = int(rep.get("expected_occurrences", 1) or 1)
                        count = new_text.count(needle)
                        if count != expected_occ:
                            raise FileOpError("PATCH_MISMATCH", f"target occurrence mismatch for {normalized}: found {count}, expected {expected_occ}", 409)
                        new_text = new_text.replace(needle, replacement, expected_occ)
                elif "line_start" in item and "line_end" in item and "replacement_text" in item:
                    lines = old_text.splitlines(True)
                    start = int(item.get("line_start"))
                    end = int(item.get("line_end"))
                    if start < 1 or end < start or end > len(lines):
                        raise FileOpError("INVALID_RANGE", "line range out of bounds", 400)
                    new_text = "".join(lines[: start - 1]) + str(item.get("replacement_text")) + "".join(lines[end:])
                else:
                    raise FileOpError("INVALID_CHANGES", "replace requires replacements or line anchors", 400)
                has_crlf = b"\r\n" in old_bytes and old_bytes.count(b"\r\n") >= max(1, old_bytes.count(b"\n") // 2)
                if has_crlf:
                    new_text = new_text.replace("\r\n", "\n").replace("\n", "\r\n")
            new_bytes = new_text.encode("utf-8")
            if len(new_bytes) > self._max_edit_bytes():
                raise FileOpError("FILE_TOO_LARGE", f"edited file exceeds max edit bytes: {normalized}", 413)
            diff_lines = list(
                difflib.unified_diff(
                    old_text.splitlines(True), new_text.splitlines(True),
                    fromfile=f"a/{normalized}", tofile=f"b/{normalized}", n=3,
                )
            )
            additions = sum(1 for l in diff_lines if l.startswith("+") and not l.startswith("+++"))
            deletions = sum(1 for l in diff_lines if l.startswith("-") and not l.startswith("---"))
            if additions + deletions > line_cap:
                raise FileOpError("PATCH_TOO_LARGE", f"patch for {normalized} exceeds {line_cap} changed lines", 413)
            prepared.append({
                "rel_path": normalized,
                "target": target,
                "operation": operation,
                "created": created,
                "old_bytes": old_bytes,
                "old_text": old_text,
                "new_bytes": new_bytes,
                "new_text": new_text,
                "before_sha256": _sha256(old_bytes),
                "after_sha256": _sha256(new_bytes),
                "additions": additions,
                "deletions": deletions,
                "diff_text": "".join(diff_lines),
            })
        return prepared

    def preview_patch(
        self,
        changes: list[dict[str, Any]],
        *,
        max_files: int | None = None,
        max_lines: int | None = None,
        require_expected_sha: bool = False,
    ) -> dict[str, Any]:
        prepared = self._prepare_changes(
            changes, max_files=max_files, max_lines=max_lines, require_expected_sha=require_expected_sha
        )
        files_out: list[dict[str, Any]] = []
        total_add = 0
        total_del = 0
        for item in prepared:
            total_add += item["additions"]
            total_del += item["deletions"]
            files_out.append({
                "rel_path": item["rel_path"],
                "operation": item["operation"],
                "created": item["created"],
                "before_sha256": item["before_sha256"],
                "after_sha256": item["after_sha256"],
                "additions": item["additions"],
                "deletions": item["deletions"],
                "diff": wrap_untrusted_data(
                    redact_secrets(item["diff_text"]), source=f"workspace_diff:{item['rel_path']}"
                ),
            })
        return {
            "ok": True,
            "files": files_out,
            "summary": {
                "files": len(files_out),
                "additions": total_add,
                "deletions": total_del,
                "diff_stat": f"{len(files_out)} files changed, +{total_add}/-{total_del}",
            },
        }

    @staticmethod
    def _atomic_write(target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".ag_edit_", suffix=".tmp", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            last_err: Exception | None = None
            backoffs = (0.05, 0.1, 0.15, 0.25)
            for attempt in range(5):
                try:
                    os.replace(tmp_name, str(target))
                    last_err = None
                    break
                except OSError as exc:
                    retryable = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in (5, 32, 33)
                    if not retryable:
                        raise
                    last_err = exc
                    if attempt < len(backoffs):
                        import time as _time
                        _time.sleep(backoffs[attempt])
            if last_err is not None:
                raise FileOpError(
                    "WINDOWS_FILE_LOCKED",
                    f"file is locked by another process: {target.name}",
                    423,
                ) from last_err
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def apply_patch(
        self,
        changes: list[dict[str, Any]],
        *,
        op_id: str | None = None,
        max_files: int | None = None,
        max_lines: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_writable()
        prepared = self._prepare_changes(
            changes, max_files=max_files, max_lines=max_lines, require_expected_sha=True
        )
        actual_op_id = str(op_id or f"op_{uuid.uuid4().hex[:16]}")
        savepoint_dir = self.savepoint_root / actual_op_id
        backup_dir = savepoint_dir / "backup"
        manifest = {
            "op_id": actual_op_id,
            "workspace_root": str(self.root),
            "status": "prepared",
            "files": [
                {
                    "rel_path": item["rel_path"],
                    "operation": item["operation"],
                    "existed": not item["created"],
                    "before_sha256": item["before_sha256"],
                    "after_sha256": item["after_sha256"],
                }
                for item in prepared
            ],
        }
        savepoint_dir.mkdir(parents=True, exist_ok=True)
        for item in prepared:
            if not item["created"]:
                dst = backup_dir / item["rel_path"]
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(item["old_bytes"])
        (savepoint_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        written: list[dict[str, Any]] = []
        try:
            for item in prepared:
                self._atomic_write(item["target"], item["new_bytes"])
                written.append(item)
        except Exception as exc:
            for done in reversed(written):
                try:
                    if done["created"]:
                        done["target"].unlink(missing_ok=True)
                    else:
                        self._atomic_write(done["target"], done["old_bytes"])
                except Exception:
                    pass
            manifest["status"] = "rolled_back"
            try:
                (savepoint_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            raise FileOpError("APPLY_ROLLBACK", f"apply failed and was rolled back: {exc}", 500) from exc
        manifest["status"] = "applied"
        (savepoint_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        total_add = sum(i["additions"] for i in prepared)
        total_del = sum(i["deletions"] for i in prepared)
        return {
            "ok": True,
            "op_id": actual_op_id,
            "savepoint_dir": str(savepoint_dir),
            "files": [
                {
                    "rel_path": i["rel_path"],
                    "operation": i["operation"],
                    "before_sha256": i["before_sha256"],
                    "after_sha256": i["after_sha256"],
                    "additions": i["additions"],
                    "deletions": i["deletions"],
                }
                for i in prepared
            ],
            "diff_stat": f"{len(prepared)} files changed, +{total_add}/-{total_del}",
        }

    def rollback_op(self, op_id: str) -> dict[str, Any]:
        self._ensure_writable()
        safe_op = re.sub(r"[^A-Za-z0-9_.-]", "", str(op_id or ""))
        if not safe_op:
            raise FileOpError("INVALID_OP_ID", "invalid op id", 400)
        savepoint_dir = self.savepoint_root / safe_op
        manifest_path = savepoint_dir / "manifest.json"
        if not manifest_path.is_file():
            raise FileOpError("SAVEPOINT_NOT_FOUND", f"savepoint not found: {safe_op}", 404)
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        restored: list[str] = []
        for entry in manifest.get("files") or []:
            rel = str(entry.get("rel_path") or "")
            target, normalized = validate_safe_path(self.root, rel, for_write=True)
            if entry.get("existed"):
                backup = savepoint_dir / "backup" / normalized
                if not backup.is_file():
                    raise FileOpError("SAVEPOINT_CORRUPT", f"backup missing for {normalized}", 500)
                self._atomic_write(target, backup.read_bytes())
            else:
                target.unlink(missing_ok=True)
            restored.append(normalized)
        manifest["status"] = "rolled_back"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "op_id": safe_op, "restored": restored}


def changed_ok(end: int, total: int) -> bool:
    return end <= total

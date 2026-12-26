"""Project fact-base helpers for the improvement spec (R39).

This module centralizes safe reading of the three persistent planning documents
(``docs/planning/00_PROJECT_BRIEF.md``, ``01_CURRENT_PHASE.md``,
``02_FILE_INDEX.md``), file-role manifest normalization, read-only workspace
search helpers and redline-preserving truncation.

All helpers are pure/read-only: they never write into the workspace and never
follow symlinks/junctions outside the workspace root.  Callers remain
responsible for wrapping untrusted text with fresh nonces before dispatch.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import posixpath
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence

from daemon.config import is_path_within
from daemon.path_policy import is_secret_path
from daemon.redactor import redact_secrets, redact_value, wrap_untrusted_data
from daemon.snapshot_manager import (
    BINARY_EXTENSIONS,
    MAX_WORKSPACE_FILE_BYTES,
    SnapshotError,
    _is_binary_file,
    _is_symlink_path,
    resolve_inside_workspace,
    validate_relative_path,
)

PROJECT_BRIEF_REL = "docs/planning/00_PROJECT_BRIEF.md"
CURRENT_PHASE_REL = "docs/planning/01_CURRENT_PHASE.md"
FILE_INDEX_REL = "docs/planning/02_FILE_INDEX.md"
MEMORY_INDEX_REL = ".agent/memory/00_INDEX.md"
MEMORY_INDEX_MAX_BYTES = 1536
PLANNING_DOC_RELS = (PROJECT_BRIEF_REL, CURRENT_PHASE_REL, FILE_INDEX_REL)

MAX_PLANNING_DOC_BYTES = 64 * 1024
DEFAULT_CONTEXT_MAX_CHARS = 24000
MIN_CONTEXT_MAX_CHARS = 1024
MAX_CONTEXT_MAX_CHARS = 24000
DEFAULT_SEARCH_MAX_RESULTS = 30
HARD_SEARCH_MAX_RESULTS = 40
SEARCH_QUERY_MAX_CHARS = 200
SEARCH_LINE_MAX_CHARS = 200
SEARCH_OUTPUT_MAX_BYTES = 8 * 1024
MAX_MANIFEST_ENTRIES = 500
MAX_ROLE_CHARS = 600
MAX_NAME_CHARS = 255
MAX_PATH_CHARS = 512
MAX_KEY_EXPORTS = 16
MAX_KEY_EXPORT_CHARS = 160
RECENT_UPLOADS_LIMIT = 20

# Directories that read-only search must never descend into.
IGNORED_SEARCH_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "dist",
        "build",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".next",
        ".nuxt",
        ".cache",
        "coverage",
        ".coverage",
        ".tox",
        ".idea",
        ".vscode",
        ".ruff_cache",
        ".eggs",
        "site-packages",
    }
)

SENSITIVE_BASENAMES = frozenset(
    {
        ".env",
        ".npmrc",
        ".pypirc",
        ".netrc",
        ".git-credentials",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials",
        "credentials.json",
        "credential.json",
        "token.json",
        "tokens.json",
        "secrets.json",
        "secret.json",
        "auth.json",
        "key.json",
        "config.json",
        "config.local.json",
        "remote_oauth_state.json",
        "runtime.json",
    }
)
SENSITIVE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".ppk",
    ".env",
    ".secret",
    ".secrets",
    ".token",
    ".credentials",
    ".kdbx",
)
SENSITIVE_DIR_NAMES = frozenset({".git", ".ssh", ".aws", ".gnupg", ".kube", "secrets", ".secrets"})

_REDLINE_HEADING_RE = re.compile(
    r"(红线|red[\s_-]*line|不变量|invariant|硬性边界|硬边界|硬约束|不可违反|红线约束|hard\s+boundar)",
    re.IGNORECASE,
)
_REDLINE_LINE_RE = re.compile(r"(红线|red[\s_-]*line|不可违反|严禁违反)", re.IGNORECASE)
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+\S")
_TABLE_SEPARATOR_RE = re.compile(r"^\s*:?-{2,}:?\s*$")
_EXPORT_SPLIT_RE = re.compile(r"\s*(?:,|，|;|；|<br\s*/?>)\s*", re.IGNORECASE)
_BULLET_INDEX_RE = re.compile(
    r"^\s*[-*]\s+`?([A-Za-z0-9_.\-/\\]+\.[A-Za-z0-9]+|[A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-/]+)`?"
    r"\s*(?:[-:：—]+|\|)\s*(.+)$"
)
_KEYWORDS_HINT = (
    "Call get_project_context for the full 00_PROJECT_BRIEF.md / 01_CURRENT_PHASE.md / "
    "02_FILE_INDEX.md, and search_workspace before proposing new files, IPC channels, "
    "interfaces or state machines."
)


class ProjectContextError(RuntimeError):
    """Structured error raised by project-context helpers."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso_from_timestamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _json_bytes(payload: Any, *, compact: bool = False) -> int:
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    else:
        # Conservative measurement: default json.dumps (including spaces and
        # ensure_ascii escaping) so clients measuring raw JSON never see > cap.
        text = json.dumps(payload, ensure_ascii=False)
    return len(text.encode("utf-8"))


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_link_path(path: str | os.PathLike[str]) -> bool:
    try:
        return _is_symlink_path(Path(path))
    except Exception:
        return False


def _normalize_rel_path(raw: Any, *, field: str = "path", allow_wildcards: bool = False) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ProjectContextError("INVALID_PATH", f"{field} must be a non-empty string")
    cleaned = raw.strip().replace("\\", "/")
    if ":" in cleaned:
        raise ProjectContextError("INVALID_PATH", f"{field} must not contain ':'")
    try:
        normalized = validate_relative_path(cleaned)
    except SnapshotError as exc:
        raise ProjectContextError("INVALID_PATH", f"{field} is invalid: {exc}") from exc
    if not allow_wildcards and any(ch in normalized for ch in ("*", "?", "[", "]")):
        raise ProjectContextError("INVALID_PATH", f"{field} must not contain wildcards")
    if len(normalized) > MAX_PATH_CHARS:
        raise ProjectContextError("INVALID_PATH", f"{field} exceeds {MAX_PATH_CHARS} characters")
    return normalized


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _strip_quotes_cell(value: str) -> str:
    cleaned = value.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("`", '"', "'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned.replace("`", "").strip()


def _split_exports(raw: Any) -> list[str]:
    items: list[str] = []
    if raw is None:
        return items
    if isinstance(raw, str):
        parts = _EXPORT_SPLIT_RE.split(raw)
    elif isinstance(raw, (list, tuple, set)):
        parts = [str(item) for item in raw]
    else:
        parts = [str(raw)]
    seen: set[str] = set()
    for part in parts:
        text = redact_secrets(str(part).strip())
        if not text:
            continue
        text = text[:MAX_KEY_EXPORT_CHARS]
        key = text.casefold()
        if key in seen:
            continue
        seen.add(key)
        items.append(text)
        if len(items) >= MAX_KEY_EXPORTS:
            break
    return items


def _split_table_row(line: str) -> list[str]:
    # Protect escaped pipes inside cells before splitting.
    sentinel = "\x01PIPE\x01"
    protected = line.strip().replace("\\|", sentinel)
    if protected.startswith("|"):
        protected = protected[1:]
    if protected.endswith("|"):
        protected = protected[:-1]
    cells = [cell.strip().replace(sentinel, "|") for cell in protected.split("|")]
    return cells


def _clean_path_cell(cell: str) -> str:
    text = _strip_quotes_cell(cell)
    while text.startswith("./"):
        text = text[2:]
    return text


def parse_file_index_markdown(text: str) -> dict[str, dict[str, Any]]:
    """Parse ``docs/planning/02_FILE_INDEX.md`` into a path -> metadata map.

    Supports the fixed column table documented in the spec:
    ``准确相对路径 | 基本作用（1句话） | 核心导出符号/路由 | 所属模块``
    plus tolerant English/alias column names and a conservative bullet fallback.
    Invalid/absolute/traversal paths are ignored.
    """

    entries: dict[str, dict[str, Any]] = {}
    if not isinstance(text, str) or not text:
        return entries

    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        if "|" not in line:
            idx += 1
            continue
        header_cells = _split_table_row(line)
        path_idx = role_idx = exports_idx = module_idx = None
        for pos, cell in enumerate(header_cells):
            normalized = re.sub(r"[\s*`_]+", "", cell).lower()
            if not normalized:
                continue
            if path_idx is None and (
                "路径" in cell or "path" in normalized or normalized in ("文件", "file")
            ):
                path_idx = pos
            elif role_idx is None and (
                "作用" in cell
                or "说明" in cell
                or "描述" in cell
                or "职责" in cell
                or "role" in normalized
                or "purpose" in normalized
                or "责任" in cell
            ):
                role_idx = pos
            elif exports_idx is None and (
                "导出" in cell
                or "符号" in cell
                or "路由" in cell
                or "接口" in cell
                or "export" in normalized
                or "route" in normalized
                or "symbol" in normalized
            ):
                exports_idx = pos
            elif module_idx is None and (
                "模块" in cell or "所属" in cell or "module" in normalized
            ):
                module_idx = pos
        if path_idx is None or all(
            col is None for col in (role_idx, exports_idx, module_idx)
        ):
            idx += 1
            continue
        idx += 1
        while idx < len(lines):
            row_line = lines[idx]
            if "|" not in row_line:
                break
            cells = _split_table_row(row_line)
            idx += 1
            if all(not c for c in cells):
                continue
            if all(_TABLE_SEPARATOR_RE.match(c) for c in cells if c):
                continue
            if path_idx >= len(cells):
                continue
            raw_path = _clean_path_cell(cells[path_idx])
            if not raw_path:
                continue
            try:
                rel = _normalize_rel_path(raw_path, field="file_index.path")
            except ProjectContextError:
                continue
            role_cell = cells[role_idx] if role_idx is not None and role_idx < len(cells) else ""
            exports_cell = (
                cells[exports_idx] if exports_idx is not None and exports_idx < len(cells) else ""
            )
            module_cell = (
                cells[module_idx] if module_idx is not None and module_idx < len(cells) else ""
            )
            role = redact_secrets(_strip_quotes_cell(role_cell))[:MAX_ROLE_CHARS]
            key_exports = _split_exports(exports_cell)
            module = redact_secrets(_strip_quotes_cell(module_cell))[:120]
            segments = rel.split("/")
            name = segments[-1]
            existing = entries.get(rel)
            parsed: dict[str, Any] = {
                "path": rel,
                "name": name,
                "role": role or "unannotated",
                "key_exports": key_exports,
                "module": module,
            }
            if existing is None:
                entries[rel] = parsed
            else:
                if (not existing.get("role") or existing.get("role") == "unannotated") and role:
                    existing["role"] = role
                if key_exports and not existing.get("key_exports"):
                    existing["key_exports"] = key_exports
                if module and not existing.get("module"):
                    existing["module"] = module

    for line in lines:
        match = _BULLET_INDEX_RE.match(line)
        if not match:
            continue
        raw_path = _clean_path_cell(match.group(1))
        try:
            rel = _normalize_rel_path(raw_path, field="file_index.path")
        except ProjectContextError:
            continue
        if rel in entries:
            continue
        rest = redact_secrets(match.group(2).strip())
        role = rest.split("|", 1)[0].strip()[:MAX_ROLE_CHARS] or "unannotated"
        entries[rel] = {
            "path": rel,
            "name": rel.split("/")[-1],
            "role": role,
            "key_exports": [],
            "module": "",
        }
    return entries


def _index_lookup(index_map: Mapping[str, Mapping[str, Any]], rel: str) -> Mapping[str, Any] | None:
    item = index_map.get(rel)
    if item is not None:
        return item
    lowered = rel.casefold()
    for key, value in index_map.items():
        if key.casefold() == lowered:
            return value
    return None


def load_file_index(workspace_root: Path | str) -> dict[str, dict[str, Any]]:
    """Safely load and parse 02_FILE_INDEX.md; missing/invalid returns {}."""

    try:
        doc = safe_read_planning_doc(workspace_root, FILE_INDEX_REL)
    except ProjectContextError:
        return {}
    if doc.get("missing") or not doc.get("content"):
        return {}
    return parse_file_index_markdown(str(doc.get("content") or ""))


def safe_read_planning_doc(
    workspace_root: Path | str,
    rel_path: str,
    *,
    max_bytes: int = MAX_PLANNING_DOC_BYTES,
) -> dict[str, Any]:
    """Read a fixed planning doc without following symlinks or escaping root."""

    canonical = _normalize_rel_path(rel_path, field="rel_path")
    if canonical not in PLANNING_DOC_RELS and not canonical.startswith("docs/planning/"):
        raise ProjectContextError("INVALID_PATH", "planning doc must be under docs/planning/")
    if not canonical.lower().endswith(".md"):
        raise ProjectContextError("INVALID_PATH", "planning doc must be a Markdown (.md) file")
    root_real = Path(os.path.realpath(str(workspace_root)))
    if not root_real.exists() or not root_real.is_dir():
        raise ProjectContextError("WORKSPACE_NOT_FOUND", "workspace root does not exist")
    current = root_real
    for part in canonical.split("/"):
        current = current / part
        if _is_link_path(current):
            raise ProjectContextError(
                "SYMLINK_REJECTED", f"symlink is not allowed in planning doc path: {canonical}"
            )
        if not current.exists():
            return {
                "rel_path": canonical,
                "missing": True,
                "exists": False,
                "sha256": None,
                "size_bytes": 0,
                "updated_at": None,
                "content": "",
                "truncated": False,
                "hint": (
                    f"{canonical} is not present yet; ask the local agent to create it under "
                    "docs/planning/ (missing is tolerated, not an error)."
                ),
            }
    resolved_real = Path(os.path.realpath(str(root_real / canonical)))
    if not is_path_within(resolved_real, root_real):
        raise ProjectContextError("PATH_ESCAPE", "planning doc resolves outside workspace")
    if not resolved_real.is_file():
        raise ProjectContextError("NOT_A_FILE", f"planning doc is not a regular file: {canonical}")
    try:
        st = resolved_real.stat()
        raw = resolved_real.read_bytes()
    except OSError as exc:
        raise ProjectContextError("IO_ERROR", f"failed to read {canonical}: {exc}") from exc
    truncated_doc = len(raw) > max_bytes
    if truncated_doc:
        raw = raw[:max_bytes]
    sha = _sha256_bytes(raw) if not truncated_doc else _sha256_bytes(resolved_real.read_bytes())
    text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return {
        "rel_path": canonical,
        "missing": False,
        "exists": True,
        "sha256": sha,
        "size_bytes": int(st.st_size),
        "updated_at": _iso_from_timestamp(st.st_mtime),
        "content": redact_secrets(text),
        "truncated": truncated_doc,
    }


def _load_memory_index_raw(workspace_root: Path | str) -> str:
    try:
        root = Path(os.path.realpath(str(workspace_root)))
        rel_parts = MEMORY_INDEX_REL.split("/")
        target = root.joinpath(*rel_parts)
        if not target.exists() or _is_link_path(target):
            return ""
        real = Path(os.path.realpath(str(target)))
        root_s = str(root)
        real_s = str(real)
        if real_s != root_s and not real_s.startswith(root_s + os.sep):
            return ""
        if not real.is_file():
            return ""
        # Read one byte past the cap so callers can detect truncation.
        with real.open("rb") as fh:
            raw = fh.read(MEMORY_INDEX_MAX_BYTES + 1)
        return raw.decode("utf-8", errors="replace")
    except Exception:
        return ""


def _clean_attachment_path(raw: Any, workspace_root: Path | str | None) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip().replace("\\", "/")
    if "\x00" in cleaned:
        return None
    if workspace_root is not None:
        root_real = Path(os.path.realpath(str(workspace_root)))
        candidate = Path(cleaned)
        try:
            if candidate.is_absolute():
                resolved = Path(os.path.realpath(str(candidate)))
                if not is_path_within(resolved, root_real):
                    # Never turn an outside absolute path into a plausible looking basename.
                    return None
                rel = os.path.relpath(str(resolved), str(root_real)).replace(os.sep, "/")
                return _normalize_rel_path(rel, field="attachment.path")
        except Exception:
            return None
    if cleaned.startswith("/") or re.match(r"^[A-Za-z]:", cleaned) or ":" in cleaned:
        return None
    try:
        return _normalize_rel_path(cleaned, field="attachment.path")
    except ProjectContextError:
        return None


def normalize_file_manifest(
    entries: Any,
    *,
    workspace_root: Path | str | None = None,
    file_index: Mapping[str, Mapping[str, Any]] | None = None,
    default_uploaded_at: str | None = None,
    max_entries: int = MAX_MANIFEST_ENTRIES,
) -> list[dict[str, Any]]:
    """Validate/normalize a caller supplied ``file_manifest`` list.

    Roles come from explicit input first, then ``docs/planning/02_FILE_INDEX.md``
    matching path, otherwise the literal ``"unannotated"`` marker.
    """

    if entries is None:
        return []
    if not isinstance(entries, (list, tuple)):
        raise ProjectContextError("INVALID_FILE_MANIFEST", "file_manifest must be a list of objects")
    if len(entries) > max_entries:
        raise ProjectContextError(
            "TOO_MANY_FILES", f"file_manifest exceeds {max_entries} entries"
        )
    index_map: Mapping[str, Mapping[str, Any]] = (
        file_index if file_index is not None else (load_file_index(workspace_root) if workspace_root else {})
    )
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for idx, item in enumerate(entries):
        if not isinstance(item, Mapping):
            raise ProjectContextError(
                "INVALID_FILE_MANIFEST", f"file_manifest[{idx}] must be an object"
            )
        raw_path = item.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raw_path = item.get("rel_path") or item.get("relative_path") or item.get("name")
        rel = _normalize_rel_path(raw_path, field=f"file_manifest[{idx}].path")
        name_raw = item.get("name")
        if isinstance(name_raw, str) and name_raw.strip():
            name = posixpath.basename(name_raw.strip().replace("\\", "/"))[:MAX_NAME_CHARS]
        else:
            name = posixpath.basename(rel)[:MAX_NAME_CHARS]
        if not name:
            name = posixpath.basename(rel)
        index_entry = _index_lookup(index_map, rel)
        explicit_role = item.get("role")
        role = ""
        if isinstance(explicit_role, str) and explicit_role.strip():
            role = redact_secrets(explicit_role.strip())[:MAX_ROLE_CHARS]
        if not role:
            if index_entry and isinstance(index_entry.get("role"), str) and index_entry["role"].strip():
                role = redact_secrets(index_entry["role"].strip())[:MAX_ROLE_CHARS]
            else:
                role = "unannotated"
        key_exports = _split_exports(item.get("key_exports"))
        if not key_exports and index_entry:
            key_exports = _split_exports(index_entry.get("key_exports"))
        entry: dict[str, Any] = {
            "path": rel,
            "name": redact_secrets(name),
            "role": role or "unannotated",
        }
        if key_exports:
            entry["key_exports"] = key_exports
        uploaded_at = item.get("uploaded_at")
        if isinstance(uploaded_at, str) and uploaded_at.strip():
            entry["uploaded_at"] = redact_secrets(uploaded_at.strip())[:80]
        elif default_uploaded_at:
            entry["uploaded_at"] = redact_secrets(str(default_uploaded_at))[:80]
        key = rel.casefold()
        if key not in merged:
            merged[key] = entry
            order.append(key)
        else:
            existing = merged[key]
            if (
                (not existing.get("role") or existing.get("role") == "unannotated")
                and entry.get("role")
                and entry["role"] != "unannotated"
            ):
                existing["role"] = entry["role"]
            if entry.get("key_exports") and not existing.get("key_exports"):
                existing["key_exports"] = list(entry["key_exports"])
            if entry.get("uploaded_at") and not existing.get("uploaded_at"):
                existing["uploaded_at"] = entry["uploaded_at"]
    return [merged[key] for key in order]


def collect_submitted_files(
    workspace_root: Path | str,
    *,
    file_manifest: Sequence[Mapping[str, Any]] | None = None,
    changed_files: Sequence[str] | None = None,
    snapshot_entries: Sequence[Any] | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    uploaded_at: str | None = None,
    file_index: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Merge explicit manifest, claimed changed files, snapshot entries and attachments.

    Every path gets a role from explicit manifest -> 02_FILE_INDEX.md -> ``unannotated``.
    """

    index_map: Mapping[str, Mapping[str, Any]] = (
        file_index if file_index is not None else load_file_index(workspace_root)
    )
    explicit = normalize_file_manifest(
        file_manifest or [],
        workspace_root=workspace_root,
        file_index=index_map,
        default_uploaded_at=uploaded_at,
    )
    merged: dict[str, dict[str, Any]] = {}
    order: list[str] = []

    def _add(entry: dict[str, Any]) -> None:
        key = str(entry["path"]).casefold()
        if key in merged:
            existing = merged[key]
            if (
                (not existing.get("role") or existing.get("role") == "unannotated")
                and entry.get("role")
                and entry["role"] != "unannotated"
            ):
                existing["role"] = entry["role"]
            if entry.get("key_exports") and not existing.get("key_exports"):
                existing["key_exports"] = list(entry["key_exports"])
            if entry.get("uploaded_at") and not existing.get("uploaded_at"):
                existing["uploaded_at"] = entry["uploaded_at"]
            return
        if len(merged) >= MAX_MANIFEST_ENTRIES:
            return
        merged[key] = entry
        order.append(key)

    for entry in explicit:
        _add(dict(entry))

    def _add_path(raw: Any, *, uploaded: str | None = None, fallback_name: Any = None, role: Any = None, key_exports: Any = None) -> None:
        rel = _clean_attachment_path(raw, workspace_root)
        if rel is None:
            if isinstance(fallback_name, str) and fallback_name.strip():
                rel = _clean_attachment_path(fallback_name, workspace_root)
            if rel is None:
                return
        index_entry = _index_lookup(index_map, rel)
        explicit_role = role
        role_text = ""
        if isinstance(explicit_role, str) and explicit_role.strip():
            role_text = redact_secrets(explicit_role.strip())[:MAX_ROLE_CHARS]
        if not role_text:
            if index_entry and isinstance(index_entry.get("role"), str) and index_entry["role"].strip():
                role_text = redact_secrets(index_entry["role"].strip())[:MAX_ROLE_CHARS]
            else:
                role_text = "unannotated"
        exports = _split_exports(key_exports)
        if not exports and index_entry:
            exports = _split_exports(index_entry.get("key_exports"))
        entry: dict[str, Any] = {
            "path": rel,
            "name": redact_secrets(posixpath.basename(rel)),
            "role": role_text or "unannotated",
        }
        if exports:
            entry["key_exports"] = exports
        if uploaded:
            entry["uploaded_at"] = redact_secrets(str(uploaded))[:80]
        _add(entry)

    for raw in changed_files or []:
        if isinstance(raw, str) and raw.strip():
            _add_path(raw, uploaded=uploaded_at)
    for item in snapshot_entries or []:
        if isinstance(item, Mapping):
            path_val = item.get("path")
        else:
            path_val = getattr(item, "path", None)
        if isinstance(path_val, str) and path_val.strip():
            _add_path(path_val, uploaded=uploaded_at)
    for item in attachments or []:
        if not isinstance(item, Mapping):
            continue
        rel_path = item.get("path") or item.get("rel_path") or item.get("relative_path")
        if not rel_path:
            rel_path = item.get("name")
        _add_path(
            rel_path,
            uploaded=(
                item.get("uploaded_at")
                if isinstance(item.get("uploaded_at"), str)
                else uploaded_at
            ),
            fallback_name=item.get("name"),
            role=item.get("role"),
            key_exports=item.get("key_exports"),
        )
    return [merged[key] for key in order]


def _compact_summary(text: str, *, max_chars: int = 220) -> str:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"^[-*+]\s+", "", line).strip()
        if line:
            return line[:max_chars]
    return ""


def project_context_summary(workspace_root: Path | str) -> dict[str, Any]:
    """Compact existence/hash/summary metadata used in review package headers."""

    summary: dict[str, Any] = {
        "hint": _KEYWORDS_HINT,
        "project_brief": {},
        "current_phase": {},
        "file_index": {},
    }
    for key, rel in (
        ("project_brief", PROJECT_BRIEF_REL),
        ("current_phase", CURRENT_PHASE_REL),
        ("file_index", FILE_INDEX_REL),
    ):
        try:
            doc = safe_read_planning_doc(workspace_root, rel)
        except ProjectContextError as exc:
            summary[key] = {
                "rel_path": rel,
                "exists": False,
                "missing": True,
                "sha256": None,
                "size_bytes": 0,
                "error": f"{exc.code}: {exc.message}",
            }
            continue
        if doc.get("missing"):
            summary[key] = {
                "rel_path": rel,
                "exists": False,
                "missing": True,
                "sha256": None,
                "size_bytes": 0,
                "summary": "",
            }
        else:
            content = str(doc.get("content") or "")
            summary[key] = {
                "rel_path": rel,
                "exists": True,
                "missing": False,
                "sha256": doc.get("sha256"),
                "size_bytes": int(doc.get("size_bytes") or 0),
                "summary": _compact_summary(content),
            }
    return summary


# ---------------------------------------------------------------------------
# Truncation helpers (redline-preserving)
# ---------------------------------------------------------------------------


def _split_markdown_sections(text: str) -> list[tuple[str, list[str]]]:
    """Split markdown into (heading, lines) sections preserving fenced code blocks."""

    sections: list[tuple[str, list[str]]] = []
    current_heading = ""
    current_lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            current_lines.append(line)
            continue
        if not in_fence and _HEADING_RE.match(line):
            if current_heading or current_lines:
                sections.append((current_heading, current_lines))
            current_heading = line.strip()
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_heading or current_lines:
        sections.append((current_heading, current_lines))
    return sections


def is_redline_heading(heading: str) -> bool:
    return bool(_REDLINE_HEADING_RE.search(heading or ""))


def trim_text_preserving_redlines(text: str, max_bytes: int) -> tuple[str, bool]:
    """Trim ``text`` to <= ``max_bytes`` while keeping redline sections verbatim.

    Returns ``(trimmed_text, redlines_present)``.  If redline content alone
    exceeds ``max_bytes`` it is kept intact (never truncated) even though the
    returned bytes may exceed the soft budget.
    """

    if not isinstance(text, str):
        return "", False
    raw = text.encode("utf-8")
    sections = _split_markdown_sections(text)
    redline_sections: list[str] = []
    nonred_sections: list[str] = []
    covered_redline_text = ""
    for heading, lines in sections:
        section_text = "\n".join(lines).strip("\n")
        if not section_text.strip():
            continue
        if is_redline_heading(heading):
            redline_sections.append(section_text)
            covered_redline_text += "\n" + section_text
        else:
            nonred_sections.append(section_text)
    # Also preserve explicit redline lines inside non-redline sections.
    extra_redline_lines: list[str] = []
    for section_text in nonred_sections:
        for line in section_text.splitlines():
            if _REDLINE_LINE_RE.search(line) and line.strip() not in covered_redline_text:
                extra_redline_lines.append(line.rstrip())
    redline_parts = list(redline_sections)
    if extra_redline_lines:
        # Deduplicate while preserving order.
        seen: set[str] = set()
        unique_lines: list[str] = []
        for line in extra_redline_lines:
            key = line.strip()
            if key in seen:
                continue
            seen.add(key)
            unique_lines.append(line)
        if unique_lines:
            redline_parts.append("## 强制保留红线摘录\n" + "\n".join(unique_lines))
    redline_block = "\n\n".join(part for part in redline_parts if part.strip())
    has_redlines = bool(redline_block.strip())
    if len(raw) <= max_bytes:
        return text, has_redlines
    if not has_redlines:
        marker = "\n...[TRUNCATED: content exceeded max_chars; call read_workspace_file for more]"
        marker_bytes = marker.encode("utf-8")
        keep = max(0, max_bytes - len(marker_bytes))
        trimmed = _truncate_utf8_bytes(text, keep).rstrip() + (marker if keep > 0 else "")
        return trimmed, False
    redline_bytes = redline_block.encode("utf-8")
    if len(redline_bytes) > max_bytes:
        # Never truncate redline paragraphs; report that redlines were preserved.
        return redline_block, True
    nonred_text = "\n\n".join(nonred_sections)
    sep = "\n\n"
    marker = "\n...[TRUNCATED: non-redline content omitted; redline sections preserved]"
    available = max_bytes - len(redline_bytes) - len(sep.encode("utf-8"))
    if nonred_text and available > 0:
        marker_bytes = marker.encode("utf-8")
        if len(nonred_text.encode("utf-8")) <= available:
            prefix = nonred_text
        else:
            keep = max(0, available - len(marker_bytes))
            prefix = _truncate_utf8_bytes(nonred_text, keep).rstrip() + (
                marker if keep > 0 else ""
            )
        if prefix:
            result = prefix + sep + redline_block
            if len(result.encode("utf-8")) <= max_bytes:
                return result, True
            # Fallback: only redlines (always fits here).
            return redline_block, True
        return redline_block, True
    return redline_block, True


def _safe_planning_freshness(workspace_root: Path | str) -> dict[str, Any]:
    try:
        from daemon.planning_indexer import planning_freshness

        return planning_freshness(workspace_root)
    except Exception:
        return {
            "stale": True,
            "missing_docs": [],
            "stale_docs": [],
            "index_fingerprint": None,
            "current_fingerprint": None,
        }


def build_context_doc_payload(
    workspace_root: Path | str,
    *,
    include_file_index: bool = True,
    max_chars: int = DEFAULT_CONTEXT_MAX_CHARS,
    recent_uploads: Sequence[Mapping[str, Any]] | None = None,
    active_memories: Sequence[Mapping[str, Any]] | None = None,
    memory_index_summary: str | None = None,
    nonce: str,
    nonce_bytes: int = 16,
    generated_at: str | None = None,
    workspace_id: str = "",
    prompt_header: str = "",
) -> dict[str, Any]:
    """Build the bounded ``get_project_context`` payload (pure core).

    Truncation priority: ``file_index`` first, then ``current_phase``,
    ``recent_uploads``, ``active_memories`` and finally only non-redline parts
    of ``project_brief``.  Redline sections of ``00_PROJECT_BRIEF.md`` are never
    truncated.
    """

    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise ProjectContextError("INVALID_REQUEST", "max_chars must be an integer")
    if max_chars < MIN_CONTEXT_MAX_CHARS:
        max_chars = MIN_CONTEXT_MAX_CHARS
    elif max_chars > MAX_CONTEXT_MAX_CHARS:
        max_chars = MAX_CONTEXT_MAX_CHARS
    budget = int(max_chars)

    def _load(rel: str, key: str) -> dict[str, Any]:
        try:
            doc = safe_read_planning_doc(workspace_root, rel)
        except ProjectContextError as exc:
            return {
                "rel_path": rel,
                "missing": False,
                "exists": False,
                "sha256": None,
                "size_bytes": 0,
                "updated_at": None,
                "content": "",
                "truncated": False,
                "error_code": exc.code,
                "error": exc.message,
                "_raw": "",
                "_wrap": False,
                "_source": f"planning_doc:{rel}",
            }
        raw = str(doc.get("content") or "") if not doc.get("missing") else ""
        meta: dict[str, Any] = {
            "rel_path": rel,
            "missing": bool(doc.get("missing")),
            "exists": bool(doc.get("exists")),
            "sha256": doc.get("sha256"),
            "size_bytes": int(doc.get("size_bytes") or 0),
            "updated_at": doc.get("updated_at"),
            "truncated": bool(doc.get("truncated")),
            "_raw": raw,
            "_wrap": not bool(doc.get("missing")),
            "_source": f"planning_doc:{rel}",
        }
        if doc.get("missing") and doc.get("hint"):
            meta["hint"] = doc["hint"]
        return meta

    brief = _load(PROJECT_BRIEF_REL, "project_brief")
    phase = _load(CURRENT_PHASE_REL, "current_phase")
    if include_file_index:
        file_index = _load(FILE_INDEX_REL, "file_index")
    else:
        file_index = {
            "rel_path": FILE_INDEX_REL,
            "skipped": True,
            "missing": False,
            "exists": True,
            "sha256": None,
            "size_bytes": 0,
            "updated_at": None,
            "truncated": False,
            "hint": "include_file_index=false; call get_project_context with include_file_index=true or read_workspace_file for docs/planning/02_FILE_INDEX.md.",
            "_raw": "",
            "_wrap": False,
            "_source": f"planning_doc:{FILE_INDEX_REL}",
        }

    def _render_doc(meta: dict[str, Any], *, truncated: bool | None = None) -> dict[str, Any]:
        doc_truncated = meta.get("truncated", False) if truncated is None else truncated
        raw_text = meta.get("_raw", "")
        out: dict[str, Any] = {
            "rel_path": meta.get("rel_path"),
            "exists": meta.get("exists", False),
            "missing": meta.get("missing", False),
            "sha256": meta.get("sha256"),
            "size_bytes": meta.get("size_bytes", 0),
            "updated_at": meta.get("updated_at"),
            "truncated": bool(doc_truncated),
            "content": "",
        }
        if meta.get("skipped"):
            out["skipped"] = True
        if meta.get("hint"):
            out["hint"] = meta["hint"]
        if meta.get("error_code"):
            out["error_code"] = meta["error_code"]
            out["error"] = meta.get("error", "")
        if meta.get("redlines_preserved"):
            out["redlines_preserved"] = True
        if meta.get("_wrap"):
            if raw_text:
                text_with_marker = raw_text
                if doc_truncated and meta.get("_truncate_marker"):
                    text_with_marker = raw_text + "\n...[TRUNCATED]"
                out["content"] = wrap_untrusted_data(
                    text_with_marker,
                    source=str(meta.get("_source") or "planning_doc"),
                    nonce=nonce,
                    n_bytes=nonce_bytes,
                )
        return out

    uploads = [dict(item) for item in (recent_uploads or []) if isinstance(item, Mapping)]
    memories = [dict(item) for item in (active_memories or []) if isinstance(item, Mapping)]
    uploads_total = len(uploads)
    memories_total = len(memories)

    if memory_index_summary is None:
        raw_mi_full = _load_memory_index_raw(workspace_root)
        mi_original_bytes = len(raw_mi_full.encode("utf-8"))
    else:
        raw_mi_full = str(memory_index_summary or "")
        mi_original_bytes = len(raw_mi_full.encode("utf-8"))
    raw_memory_index = _truncate_utf8_bytes(raw_mi_full, MEMORY_INDEX_MAX_BYTES)
    memory_index = {
        "rel_path": MEMORY_INDEX_REL,
        "present": bool(raw_memory_index),
        "size_bytes": len(raw_memory_index.encode("utf-8")),
        "max_bytes": MEMORY_INDEX_MAX_BYTES,
        "truncated": mi_original_bytes > MEMORY_INDEX_MAX_BYTES,
    }

    def _render_memory_index() -> dict[str, Any]:
        out = dict(memory_index)
        content = ""
        if raw_memory_index:
            text_with_marker = raw_memory_index
            if out.get("truncated"):
                text_with_marker = raw_memory_index + "\n...[TRUNCATED]"
            content = wrap_untrusted_data(
                text_with_marker,
                source="session_memory:00_INDEX.md",
                nonce=nonce,
                n_bytes=nonce_bytes,
            )
        out["content"] = content
        return out

    payload: dict[str, Any] = {
        "ok": True,
        "workspace_id": workspace_id or None,
        "workspace_path": str(Path(os.path.realpath(str(workspace_root)))),
        "generated_at": generated_at or _utc_now_iso(),
        "max_chars": budget,
        "truncated": False,
        "truncation_notes": [],
        "prompt_header": prompt_header or "",
        "nonce": nonce,
        "hint": _KEYWORDS_HINT,
        "project_brief": _render_doc(brief),
        "current_phase": _render_doc(phase),
        "file_index": _render_doc(file_index),
        "recent_uploads": uploads,
        "active_memories": memories,
        "planning_freshness": _safe_planning_freshness(workspace_root),
    }
    if raw_memory_index or memory_index_summary is not None:
        payload["memory_index_summary"] = _render_memory_index()
    # Initial size may already exceed the budget.
    truncated_any = False
    notes: list[str] = []

    def _size() -> int:
        return _json_bytes(payload)

    def _refresh_docs() -> None:
        payload["project_brief"] = _render_doc(brief)
        payload["current_phase"] = _render_doc(phase)
        payload["file_index"] = _render_doc(file_index)
        if "memory_index_summary" in payload:
            payload["memory_index_summary"] = _render_memory_index()

    _refresh_docs()
    # If missing docs carry a small hint, drop hint text before touching content.
    if _size() > budget and not include_file_index:
        pass

    # Stage 1: shrink file_index content (and then drop it) until fits.
    if _size() > budget and include_file_index and file_index.get("_raw"):
        over = _size() - budget
        raw = str(file_index.get("_raw") or "")
        new_len = max(0, len(raw.encode("utf-8")) - over - 512)
        file_index["_raw"] = _truncate_utf8_bytes(raw, new_len)
        file_index["truncated"] = True
        file_index["_truncate_marker"] = True
        truncated_any = True
        if not notes:
            notes.append(
                "file_index truncated first to stay within max_chars; call read_workspace_file "
                f"on {FILE_INDEX_REL} or get_project_context with smaller scopes for full text."
            )
        if not file_index["_raw"]:
            file_index["_truncate_marker"] = False
            file_index["hint"] = (
                "file_index content omitted to fit max_chars; call read_workspace_file on "
                f"{FILE_INDEX_REL} for the full table."
            )
        _refresh_docs()
        raw_len = len(str(file_index["_raw"]).encode("utf-8"))
        # Keep shrinking to zero if still over.
        while _size() > budget and raw_len > 0:
            over = _size() - budget
            raw_len = max(0, raw_len - max(over + 512, 1024))
            file_index["_raw"] = _truncate_utf8_bytes(str(file_index.get("_raw") or ""), raw_len)
            if raw_len == 0:
                file_index["_raw"] = ""
                file_index["_truncate_marker"] = False
                file_index["hint"] = (
                    "file_index content omitted to fit max_chars; call read_workspace_file on "
                    f"{FILE_INDEX_REL} for the full table."
                )
            _refresh_docs()
            if raw_len == 0:
                break

    # Stage 1.5: shrink memory_index_summary only after file_index has yielded.
    if _size() > budget and raw_memory_index and file_index.get("hint"):
        # A file_index hint is lower priority than the memory index itself.
        file_index.pop("hint", None)
        _refresh_docs()
    if _size() > budget and raw_memory_index:
        over = _size() - budget
        raw_memory_index = _truncate_utf8_bytes(
            raw_memory_index,
            max(0, len(raw_memory_index.encode("utf-8")) - over - 256),
        )
        memory_index["truncated"] = True
        memory_index["size_bytes"] = len(raw_memory_index.encode("utf-8"))
        truncated_any = True
        notes.append(
            "memory_index_summary truncated to stay within max_chars; call memory_read_op action=index for full text."
        )
        payload["memory_index_summary"] = _render_memory_index()
        while _size() > budget and raw_memory_index:
            over = _size() - budget
            new_len = max(0, len(raw_memory_index.encode("utf-8")) - max(over + 256, 512))
            raw_memory_index = _truncate_utf8_bytes(raw_memory_index, new_len)
            memory_index["size_bytes"] = len(raw_memory_index.encode("utf-8"))
            if not raw_memory_index:
                memory_index["present"] = False
            payload["memory_index_summary"] = _render_memory_index()

    # Stage 2: shrink current_phase content similarly.
    if _size() > budget and phase.get("_raw"):
        over = _size() - budget
        raw = str(phase.get("_raw") or "")
        new_len = max(0, len(raw.encode("utf-8")) - over - 512)
        phase["_raw"] = _truncate_utf8_bytes(raw, new_len)
        phase["truncated"] = True
        phase["_truncate_marker"] = True
        truncated_any = True
        notes.append(
            "current_phase truncated to fit max_chars; call read_workspace_file on "
            f"{CURRENT_PHASE_REL} for the complete plan."
        )
        if not phase["_raw"]:
            phase["_truncate_marker"] = False
            phase["hint"] = (
                "current_phase content omitted to fit max_chars; call read_workspace_file on "
                f"{CURRENT_PHASE_REL} for the complete plan."
            )
        _refresh_docs()
        raw_len = len(str(phase["_raw"]).encode("utf-8"))
        while _size() > budget and raw_len > 0:
            over = _size() - budget
            raw_len = max(0, raw_len - max(over + 512, 1024))
            phase["_raw"] = _truncate_utf8_bytes(str(phase.get("_raw") or ""), raw_len)
            if raw_len == 0:
                phase["_raw"] = ""
                phase["_truncate_marker"] = False
                phase["hint"] = (
                    "current_phase content omitted to fit max_chars; call read_workspace_file on "
                    f"{CURRENT_PHASE_REL} for the complete plan."
                )
            _refresh_docs()
            if raw_len == 0:
                break

    # Stage 3: drop recent_uploads from the tail (oldest last).
    if _size() > budget and uploads:
        while uploads and _size() > budget:
            uploads.pop()
            truncated_any = True
        if len(uploads) < uploads_total:
            notes.append(
                f"recent_uploads trimmed from {uploads_total} to {len(uploads)} to fit max_chars."
            )
        payload["recent_uploads"] = uploads

    # Stage 4: drop active_memories from the tail.
    if _size() > budget and memories:
        while memories and _size() > budget:
            memories.pop()
            truncated_any = True
        if len(memories) < memories_total:
            notes.append(
                f"active_memories trimmed from {memories_total} to {len(memories)} to fit max_chars."
            )
        payload["active_memories"] = memories

    # Stage 5: trim project_brief non-redline content while preserving redlines.
    if _size() > budget and brief.get("_raw"):
        raw_text = str(brief.get("_raw") or "")
        prev_bytes = len(raw_text.encode("utf-8"))
        cur_budget = prev_bytes
        while _size() > budget and cur_budget > 0:
            over = _size() - budget
            cur_budget = max(0, cur_budget - max(over + 512, 1024))
            trimmed, redlines_present = trim_text_preserving_redlines(raw_text, cur_budget)
            new_bytes = len(trimmed.encode("utf-8"))
            brief["_raw"] = trimmed
            brief["truncated"] = True
            brief["_truncate_marker"] = False
            if redlines_present:
                brief["redlines_preserved"] = True
            truncated_any = True
            _refresh_docs()
            # If trim did not shrink further (e.g. only redlines remain), stop.
            if new_bytes >= prev_bytes:
                break
            prev_bytes = new_bytes
        notes.append(
            "project_brief trimmed to fit max_chars; all redline sections were preserved verbatim."
        )

    _refresh_docs()
    payload["truncated"] = truncated_any
    payload["truncation_notes"] = notes
    payload["recent_uploads_truncated"] = False
    # If anything was dropped from lists reflect in top-level only.
    _refresh_docs()
    return payload


# ---------------------------------------------------------------------------
# Read-only workspace search helpers
# ---------------------------------------------------------------------------


def is_sensitive_workspace_path(rel_path: str) -> bool:
    """Return True for credential/key/secret-like relative paths."""

    rel = str(rel_path or "").replace("\\", "/").strip().lower()
    if not rel:
        return False
    parts = [part for part in rel.split("/") if part]
    if not parts:
        return False
    if is_secret_path(rel) or any(part in SENSITIVE_DIR_NAMES for part in parts):
        return True
    base = parts[-1]
    if base in SENSITIVE_BASENAMES or base.startswith(".env"):
        return True
    if base.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")):
        return True
    if any(base.endswith(suffix) for suffix in SENSITIVE_SUFFIXES):
        return True
    if base in ("config.json", "remote_oauth_state.json", "runtime.json"):
        return True
    return False


def _iter_safe_files(
    root_real: Path,
    *,
    subdir: str | None = None,
) -> Iterator[tuple[str, Path]]:
    """Yield ``(workspace-relative POSIX path, absolute path)`` in sorted order."""

    base_dir = root_real
    if isinstance(subdir, str) and subdir.strip():
        try:
            resolved_sub = resolve_inside_workspace(root_real, subdir.strip())
        except SnapshotError as exc:
            raise ProjectContextError(
                "SYMLINK_ESCAPE" if "symlink" in str(exc).lower() or "outside" in str(exc).lower() else "INVALID_PATH",
                str(exc),
            ) from exc
        if not is_path_within(resolved_sub, root_real):
            raise ProjectContextError("PATH_ESCAPE", "subdir resolves outside workspace")
        # Reject symlinked intermediate components explicitly.
        current = root_real
        for part in validate_relative_path(subdir.strip()).split("/"):
            current = current / part
            if _is_link_path(current):
                raise ProjectContextError("SYMLINK_REJECTED", "subdir must not contain symlinks")
        if not resolved_sub.exists():
            raise ProjectContextError("PATH_NOT_FOUND", f"subdir not found: {subdir}")
        if not resolved_sub.is_dir():
            raise ProjectContextError("NOT_A_DIRECTORY", f"subdir is not a directory: {subdir}")
        base_dir = resolved_sub

    for dirpath, dirnames, filenames in os.walk(str(base_dir), followlinks=False):
        # Deterministic order + prune ignored / symlink / escaping dirs.
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            full_dir = os.path.join(dirpath, name)
            if name.lower() in IGNORED_SEARCH_DIRS:
                continue
            if _is_link_path(full_dir):
                continue
            try:
                real_dir = Path(os.path.realpath(full_dir))
            except OSError:
                continue
            if not is_path_within(real_dir, root_real):
                continue
            kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if _is_link_path(full):
                continue
            try:
                if not os.path.isfile(full):
                    continue
                real_file = Path(os.path.realpath(full))
            except OSError:
                continue
            if not is_path_within(real_file, root_real):
                continue
            rel = os.path.relpath(full, str(root_real)).replace(os.sep, "/")
            if is_sensitive_workspace_path(rel):
                continue
            try:
                if os.path.getsize(full) > MAX_WORKSPACE_FILE_BYTES:
                    continue
            except OSError:
                continue
            if Path(full).suffix.lower() in BINARY_EXTENSIONS:
                continue
            try:
                if _is_binary_file(Path(full)):
                    continue
            except Exception:
                continue
            yield rel, Path(full)


def _snippet_line(line: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(line or "").strip())
    cleaned = redact_secrets(cleaned)
    if len(cleaned) > SEARCH_LINE_MAX_CHARS:
        cleaned = cleaned[: SEARCH_LINE_MAX_CHARS - 3] + "..."
    return cleaned


def search_workspace_impl(
    workspace_root: Path | str,
    *,
    workspace_id: str,
    mode: Any,
    query: Any,
    subdir: str | None = None,
    max_results: Any = DEFAULT_SEARCH_MAX_RESULTS,
    workspace_path_display: str | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Read-only parameterized workspace search (no shell, no regex)."""

    root_real = Path(os.path.realpath(str(workspace_root)))
    if not root_real.exists() or not root_real.is_dir():
        raise ProjectContextError("WORKSPACE_NOT_FOUND", "workspace root does not exist")
    if not isinstance(mode, str) or mode.strip().lower() not in ("files", "text"):
        raise ProjectContextError("INVALID_MODE", "mode must be 'files' or 'text'")
    mode_n = mode.strip().lower()
    if not isinstance(query, str) or not query.strip():
        raise ProjectContextError("INVALID_QUERY", "query must be a non-empty string")
    query_clean = query.strip()
    if "\x00" in query_clean:
        raise ProjectContextError("INVALID_QUERY", "query contains a NUL byte")
    if len(query_clean) > SEARCH_QUERY_MAX_CHARS:
        raise ProjectContextError(
            "INVALID_QUERY", f"query exceeds {SEARCH_QUERY_MAX_CHARS} characters"
        )
    if isinstance(max_results, bool) or not isinstance(max_results, int):
        raise ProjectContextError("INVALID_REQUEST", "max_results must be an integer")
    if max_results < 1:
        raise ProjectContextError("INVALID_REQUEST", "max_results must be >= 1")
    applied_limit = min(max_results, HARD_SEARCH_MAX_RESULTS)
    subdir_clean = subdir.strip() if isinstance(subdir, str) and subdir.strip() else None
    if subdir_clean is not None:
        try:
            subdir_clean = validate_relative_path(subdir_clean)
        except SnapshotError as exc:
            raise ProjectContextError("INVALID_PATH", str(exc)) from exc

    payload: dict[str, Any] = {
        "ok": True,
        "workspace_id": workspace_id,
        "workspace_path": workspace_path_display or str(root_real),
        "mode": mode_n,
        "query": redact_secrets(query_clean),
        "subdir": subdir_clean,
        "max_results": applied_limit,
        "max_results_requested": max_results,
        "count": 0,
        "truncated": False,
        "limit_reason": None,
        "results": [],
    }

    candidates: list[dict[str, Any]] = []
    truncated_by_results = False
    glob_chars = any(ch in query_clean for ch in ("*", "?", "["))
    query_lower = query_clean.casefold()

    for rel, full in _iter_safe_files(root_real, subdir=subdir_clean):
        if mode_n == "files":
            rel_lower = rel.casefold()
            base_lower = posixpath.basename(rel_lower)
            matched = False
            if glob_chars:
                pattern = query_clean.replace("\\", "/").casefold()
                matched = (
                    fnmatch.fnmatchcase(rel_lower, pattern)
                    or fnmatch.fnmatchcase(base_lower, pattern)
                )
            else:
                matched = query_lower in rel_lower or query_lower in base_lower
            if not matched:
                continue
            if len(candidates) >= applied_limit:
                truncated_by_results = True
                break
            candidates.append({"path": rel, "line": 0, "text": ""})
        else:
            try:
                raw = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if "\x00" in raw:
                continue
            # Normalize newlines; enumerate lines 1-based.
            for line_no, line in enumerate(raw.splitlines(), start=1):
                if query_lower in line.casefold():
                    if len(candidates) >= applied_limit:
                        truncated_by_results = True
                        break
                    candidates.append(
                        {"path": rel, "line": line_no, "text": _snippet_line(line)}
                    )
            if truncated_by_results:
                break

    # Enforce total output hard cap <= 8KB (conservative default json.dumps).
    results: list[dict[str, Any]] = []
    truncated_by_bytes = False
    for candidate in candidates:
        payload["results"] = results + [candidate]
        payload["count"] = len(results) + 1
        if _json_bytes(payload) > SEARCH_OUTPUT_MAX_BYTES:
            truncated_by_bytes = True
            break
        results.append(candidate)
    payload["results"] = results
    payload["count"] = len(results)
    payload["truncated"] = bool(truncated_by_results or truncated_by_bytes)
    if truncated_by_bytes:
        payload["limit_reason"] = "output_bytes"
    elif truncated_by_results:
        payload["limit_reason"] = "max_results"
    payload["generated_at"] = generated_at or _utc_now_iso()
    # Final guard: if metadata itself somehow exceeds the byte cap, keep it bounded.
    if _json_bytes(payload) > SEARCH_OUTPUT_MAX_BYTES and results:
        payload["results"] = []
        payload["count"] = 0
        payload["truncated"] = True
        payload["limit_reason"] = "output_bytes"
    return payload


# ---------------------------------------------------------------------------
# Recent uploads aggregation (DB-backed, called by RemoteToolService)
# ---------------------------------------------------------------------------


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except Exception:
            return {}
    return {}


def _normalize_recent_entry(
    entry: Any,
    *,
    workspace_root: Path | str,
    index_map: Mapping[str, Mapping[str, Any]],
    uploaded_at: str | None,
) -> dict[str, Any] | None:
    if not isinstance(entry, Mapping):
        return None
    raw_path = entry.get("path") or entry.get("rel_path") or entry.get("relative_path") or entry.get("name")
    rel = _clean_attachment_path(raw_path, workspace_root)
    if rel is None:
        return None
    index_entry = _index_lookup(index_map, rel)
    role_raw = entry.get("role")
    role = ""
    if isinstance(role_raw, str) and role_raw.strip():
        role = redact_secrets(role_raw.strip())[:MAX_ROLE_CHARS]
    if not role:
        if index_entry and isinstance(index_entry.get("role"), str) and index_entry["role"].strip():
            role = redact_secrets(index_entry["role"].strip())[:MAX_ROLE_CHARS]
        else:
            role = "unannotated"
    exports = _split_exports(entry.get("key_exports"))
    if not exports and index_entry:
        exports = _split_exports(index_entry.get("key_exports"))
    name_raw = entry.get("name")
    if isinstance(name_raw, str) and name_raw.strip():
        name = posixpath.basename(name_raw.strip().replace("\\", "/"))[:MAX_NAME_CHARS]
    else:
        name = posixpath.basename(rel)
    out: dict[str, Any] = {
        "name": redact_secrets(name),
        "path": rel,
        "role": role or "unannotated",
    }
    if exports:
        out["key_exports"] = exports
    up = uploaded_at or entry.get("uploaded_at")
    if isinstance(up, str) and up.strip():
        out["uploaded_at"] = redact_secrets(up.strip())[:80]
    else:
        out["uploaded_at"] = ""
    return out


def recent_uploads_from_db(
    db: Any,
    *,
    workspace_root: Path | str,
    workspace_id: str,
    advisor_session_id: str | None = None,
    limit: int = RECENT_UPLOADS_LIMIT,
) -> list[dict[str, Any]]:
    """Collect recent submitted/uploaded local files from tasks and logs."""

    index_map = load_file_index(workspace_root)
    collected: list[tuple[str, dict[str, Any]]] = []
    seq = 0

    def _add(entry: dict[str, Any] | None, uploaded_at: str) -> None:
        nonlocal seq
        if entry is None:
            return
        seq += 1
        collected.append((uploaded_at or "", entry))

    # 1) Task manifests (submitted_files / file_manifest).
    try:
        if advisor_session_id:
            tasks = db.list_tasks(
                workspace_id=workspace_id, advisor_session_id=advisor_session_id, limit=100
            )
        else:
            tasks = db.list_tasks(workspace_id=workspace_id, limit=100)
    except Exception:
        tasks = []
    for task in tasks:
        manifest = _parse_json_obj(task.get("input_manifest_json"))
        created = str(task.get("created_at") or "")
        for key in ("submitted_files", "file_manifest"):
            entries = manifest.get(key)
            if not isinstance(entries, list):
                continue
            for raw_entry in entries:
                norm = _normalize_recent_entry(
                    raw_entry, workspace_root=workspace_root, index_map=index_map, uploaded_at=created
                )
                _add(norm, created)

    # 2) Upload audit logs (agent control upload_attachment / overlay proxy upload).
    try:
        if advisor_session_id:
            logs = db.list_logs(
                workspace_id=workspace_id, advisor_session_id=advisor_session_id, limit=200
            )
        else:
            logs = db.list_logs(workspace_id=workspace_id, limit=200)
    except Exception:
        logs = []
    for row in logs:
        title = str(row.get("title") or "")
        detail = _parse_json_obj(row.get("detail_json"))
        action = str(detail.get("action") or "")
        is_upload = (
            "upload_attachment" in title
            or action in ("upload_attachment", "proxy_upload_attachment")
            or detail.get("uploaded_file") is True
        )
        if not is_upload:
            continue
        created = str(row.get("created_at") or "")
        uploaded_at = str(detail.get("uploaded_at") or created)
        manifest_entries = detail.get("file_manifest")
        entries_list: list[Any] = []
        if isinstance(manifest_entries, list):
            entries_list.extend(manifest_entries)
        elif isinstance(manifest_entries, Mapping):
            entries_list.append(manifest_entries)
        # Fallback: single-file fields in detail.
        if detail.get("relative_path") or detail.get("path") or detail.get("name"):
            entries_list.append(
                {
                    "path": detail.get("relative_path") or detail.get("path") or detail.get("name"),
                    "name": detail.get("name"),
                    "role": detail.get("role"),
                    "key_exports": detail.get("key_exports"),
                    "uploaded_at": uploaded_at,
                }
            )
        for raw_entry in entries_list:
            norm = _normalize_recent_entry(
                raw_entry, workspace_root=workspace_root, index_map=index_map, uploaded_at=uploaded_at
            )
            _add(norm, uploaded_at)

    # Sort newest first; for identical timestamps preserve encounter order (tasks then logs).
    # Attach sequence to make sort deterministic.
    ordered = sorted(
        enumerate(collected),
        key=lambda pair: (pair[1][0] or "", -pair[0]),
        reverse=True,
    )
    recent: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _idx, (_ts, entry) in ordered:
        key = str(entry.get("path") or entry.get("name") or "").casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        recent.append(entry)
        if len(recent) >= max(1, int(limit)):
            break
    return recent


def extract_submitted_files_from_manifest(manifest: Any) -> list[dict[str, Any]]:
    """Read stored submitted file entries from a task input manifest."""

    obj = _parse_json_obj(manifest)
    for key in ("submitted_files", "file_manifest"):
        entries = obj.get(key)
        if isinstance(entries, list):
            normalized: list[dict[str, Any]] = []
            for item in entries:
                if not isinstance(item, Mapping):
                    continue
                path = item.get("path")
                if not isinstance(path, str) or not path.strip():
                    continue
                try:
                    rel = _normalize_rel_path(path, field="manifest.path")
                except ProjectContextError:
                    continue
                entry: dict[str, Any] = {
                    "path": rel,
                    "name": redact_secrets(str(item.get("name") or posixpath.basename(rel)))[:MAX_NAME_CHARS],
                    "role": redact_secrets(str(item.get("role") or "unannotated"))[:MAX_ROLE_CHARS]
                    or "unannotated",
                }
                exports = _split_exports(item.get("key_exports"))
                if exports:
                    entry["key_exports"] = exports
                if isinstance(item.get("uploaded_at"), str) and item["uploaded_at"].strip():
                    entry["uploaded_at"] = redact_secrets(item["uploaded_at"].strip())[:80]
                normalized.append(entry)
            if normalized:
                return normalized
    return []

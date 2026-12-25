"""R43: session-scoped, numbered on-disk memory with SQLite indexing.

Documents are stored as Markdown with YAML-like frontmatter under
``<memory_root_rel>/sessions/<session_code>_<sid8>/``.  All writes are
redacted, path-confined, atomic, and guarded by an expected-SHA256 optimistic
lock.  A compact index (``00_INDEX.md`` / ``00_index.json``) is rebuilt after
every mutating operation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable

from .config import is_path_within
from .db import Database, RecordNotFoundError, utc_now_iso
from .redactor import redact_secrets, wrap_untrusted_data
from .snapshot_manager import (
    InvalidPathError,
    PathEscapeError,
    resolve_inside_workspace,
    validate_relative_path,
)

KINDS = ("req", "files", "idea", "plan", "exec", "decision")
STATUSES = ("draft", "active", "superseded", "archived")
MANIFEST_SCHEMA = "ag.session_memory_manifest.v1"
INDEX_SCHEMA = "ag.session_memory_index.v1"
DEFAULT_MEMORY_ROOT_REL = ".agent/memory"
MAX_LINES_PER_READ = 200

_FRONTMATTER_KEYS = (
    "doc_id",
    "session_code",
    "advisor_session_id",
    "kind",
    "title",
    "status",
    "summary",
    "refs",
    "superseded_by",
    "updated_at",
)
_REQUIRED_FRONTMATTER_KEYS = tuple(k for k in _FRONTMATTER_KEYS if k != "refs")


class SessionMemoryError(RuntimeError):
    code: str = "R43_SESSION_MEMORY_ERROR"
    status_code: int = 500

    def __init__(
        self,
        message: str = "",
        *,
        details: dict[str, Any] | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, Any] = dict(details or {})
        self.details.update(extra)


class MemoryDisabledError(SessionMemoryError):
    code = "R43_MEMORY_DISABLED"
    status_code = 403


class MemoryPausedError(SessionMemoryError):
    code = "PAUSED_WRITES"
    status_code = 409


class MemoryValidationError(SessionMemoryError):
    code = "R43_VALIDATION_ERROR"
    status_code = 400


class MemoryPathError(SessionMemoryError):
    code = "R43_PATH_FORBIDDEN"
    status_code = 400


class MemoryNotFoundError(SessionMemoryError):
    code = "R43_NOT_FOUND"
    status_code = 404


class MemoryConflictError(SessionMemoryError):
    code = "CONFLICT"
    status_code = 409

    def __init__(
        self,
        message: str = "document changed since expected sha256",
        *,
        current_sha256: str = "",
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        merged.setdefault("current_sha256", current_sha256)
        super().__init__(message, details=merged)
        self.current_sha256 = current_sha256


class MemoryTooLargeError(SessionMemoryError):
    code = "R43_DOC_TOO_LARGE"
    status_code = 413


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def slugify(text: str, default: str = "doc") -> str:
    raw = "" if not isinstance(text, str) else text
    slug = re.sub(r"[^a-z0-9]+", "_", raw.lower()).strip("_")[:32].strip("_")
    if not slug:
        fallback = re.sub(r"[^a-z0-9]+", "_", str(default).lower()).strip("_")[:32].strip("_")
        slug = fallback or "doc"
    return slug


def sid8(advisor_session_id: str) -> str:
    raw = "" if not isinstance(advisor_session_id, str) else advisor_session_id
    return re.sub(r"[^A-Za-z0-9]", "", raw)[:8].lower() or "legacy"


def render_doc_markdown(meta: dict[str, Any], body: str) -> str:
    if not isinstance(body, str):
        raise MemoryValidationError("body must be a string")
    lines = ["---"]
    for key in _FRONTMATTER_KEYS:
        if key == "refs":
            refs = meta.get("refs", [])
            if not isinstance(refs, (list, tuple)):
                refs = [refs]
            value = json.dumps([str(item) for item in refs], ensure_ascii=False)
        else:
            value = json.dumps(str(meta.get(key, "") or ""), ensure_ascii=False)
        lines.append(f"{key}: {value}")
    lines.append("---")
    text = "\n".join(lines) + "\n\n" + body.replace("\r\n", "\n").replace("\r", "\n")
    if not text.endswith("\n"):
        text += "\n"
    return text.replace("\r\n", "\n")


def parse_doc_markdown(text: str) -> tuple[dict[str, Any], str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if not text.startswith("---\n"):
        raise MemoryValidationError("missing frontmatter opening delimiter")
    rest = text[4:]
    marker = "\n---\n"
    idx = rest.find(marker)
    if idx != -1:
        header = rest[:idx]
        body = rest[idx + len(marker) :]
    else:
        stripped = rest.rstrip("\n")
        if stripped.endswith("\n---"):
            header = stripped[:-4]
            body = ""
        else:
            raise MemoryValidationError("missing frontmatter closing delimiter")
    if body.startswith("\n"):
        body = body[1:]
    meta: dict[str, Any] = {}
    for line in header.splitlines():
        if not line.strip() or ":" not in line:
            continue
        key, raw_value = line.split(":", 1)
        key = key.strip()
        raw_value = raw_value.strip()
        if raw_value.startswith(('"', "[", "{")):
            try:
                meta[key] = json.loads(raw_value)
            except (ValueError, TypeError):
                meta[key] = raw_value
        else:
            meta[key] = raw_value
    missing = [key for key in _REQUIRED_FRONTMATTER_KEYS if key not in meta]
    if missing:
        raise MemoryValidationError(f"missing required frontmatter keys: {', '.join(missing)}")
    refs = meta.get("refs")
    if not isinstance(refs, list):
        refs = [] if refs is None else [str(refs)]
    meta["refs"] = [str(item) for item in refs]
    return meta, body


def _normalize_refs(refs: Any) -> list[str]:
    if refs is None:
        return []
    if isinstance(refs, (str, bytes)):
        return [str(refs)]
    if not isinstance(refs, (list, tuple)):
        raise MemoryValidationError("refs must be a list of strings")
    return [str(item) for item in refs]


class SessionMemoryService:
    """Manage R43 session memory documents, manifests, and compact indexes."""

    def __init__(
        self,
        db: Database,
        workspace_root: str | os.PathLike[str],
        *,
        workspace_id: str,
        config: Any = None,
        enabled: bool | None = None,
        memory_root_rel: str = DEFAULT_MEMORY_ROOT_REL,
        max_doc_bytes: int = 32768,
        max_read_bytes: int = 8192,
        max_index_bytes: int = 4096,
        active_sessions_in_index: int = 5,
        auto_archive_doc_threshold: int = 20,
        archive_summary_max_bytes: int = 1536,
        paused_check: Callable[[], Any] | None = None,
        fallback_redact: Callable[[str], str] | None = None,
    ) -> None:
        self.db = db
        self.workspace_id = workspace_id
        try:
            root = Path(os.path.realpath(os.path.abspath(str(workspace_root))))
            if not root.exists() or not root.is_dir():
                raise MemoryPathError(f"workspace root does not exist: {workspace_root}")
        except (OSError, ValueError) as exc:
            raise MemoryPathError(f"invalid workspace root: {workspace_root}") from exc
        self.workspace_root = root

        cfg = config
        if cfg is not None:
            if enabled is None:
                enabled = bool(getattr(cfg, "r43_session_memory_enabled", False))
            if memory_root_rel == DEFAULT_MEMORY_ROOT_REL:
                memory_root_rel = getattr(cfg, "r43_memory_root_rel", memory_root_rel)
            if max_doc_bytes == 32768:
                max_doc_bytes = int(getattr(cfg, "r43_max_doc_bytes", max_doc_bytes))
            if max_read_bytes == 8192:
                max_read_bytes = int(getattr(cfg, "r43_max_read_bytes", max_read_bytes))
            if max_index_bytes == 4096:
                max_index_bytes = int(getattr(cfg, "r43_max_index_bytes", max_index_bytes))
            if active_sessions_in_index == 5:
                active_sessions_in_index = int(
                    getattr(cfg, "r43_active_sessions_in_index", active_sessions_in_index)
                )
            if auto_archive_doc_threshold == 20:
                auto_archive_doc_threshold = int(
                    getattr(cfg, "r43_auto_archive_doc_threshold", auto_archive_doc_threshold)
                )
        self.enabled = True if enabled is None else bool(enabled)
        try:
            self.memory_root_rel = validate_relative_path(memory_root_rel)
            resolved_root = resolve_inside_workspace(self.workspace_root, self.memory_root_rel)
            if not is_path_within(resolved_root, self.workspace_root):
                raise MemoryPathError(f"memory root escapes workspace: {memory_root_rel!r}")
        except (InvalidPathError, PathEscapeError, OSError, ValueError) as exc:
            if isinstance(exc, MemoryPathError):
                raise
            raise MemoryPathError(f"invalid memory root: {memory_root_rel!r}") from exc
        self.memory_root = resolved_root
        self.max_doc_bytes = int(max_doc_bytes)
        self.max_read_bytes = int(max_read_bytes)
        self.max_index_bytes = int(max_index_bytes)
        self.active_sessions_in_index = int(active_sessions_in_index)
        self.auto_archive_doc_threshold = int(auto_archive_doc_threshold)
        self.archive_summary_max_bytes = int(archive_summary_max_bytes)
        self.paused_check = paused_check
        self.fallback_redact = fallback_redact
        self._lock = threading.RLock()

        self.sessions_rel = f"{self.memory_root_rel}/sessions"
        self.archive_rel = f"{self.memory_root_rel}/archive"
        self.index_rel = f"{self.memory_root_rel}/00_INDEX.md"
        self.index_json_rel = f"{self.memory_root_rel}/00_index.json"

    # ------------------------------------------------------------------
    # Guards and safe I/O
    # ------------------------------------------------------------------

    def _require_enabled(self) -> None:
        if not self.enabled:
            raise MemoryDisabledError("session memory is disabled")

    def _require_not_paused(self) -> None:
        if self.paused_check is not None and self.paused_check():
            raise MemoryPausedError("writes are paused")

    def _redact(self, text: str) -> str:
        result = redact_secrets(text or "")
        if self.fallback_redact is not None:
            result = self.fallback_redact(result)
        return result

    def _safe_memory_path(self, rel_under_memory: str) -> tuple[Path, str]:
        try:
            rel = validate_relative_path(rel_under_memory)
            combined = f"{self.memory_root_rel}/{rel}"
            abs_path = resolve_inside_workspace(self.workspace_root, combined)
            real_root = Path(os.path.realpath(str(self.memory_root)))
            if not is_path_within(abs_path, real_root) or abs_path == real_root:
                raise MemoryPathError(f"path escapes memory root: {rel_under_memory!r}")
        except MemoryPathError:
            raise
        except (InvalidPathError, PathEscapeError, OSError, ValueError) as exc:
            raise MemoryPathError(f"forbidden memory path: {rel_under_memory!r}") from exc
        return abs_path, combined

    def _rel_path_to_memory_rel(self, rel_path: str) -> str:
        prefix = self.memory_root_rel + "/"
        if not isinstance(rel_path, str) or not rel_path.startswith(prefix):
            raise MemoryPathError(f"rel_path is outside memory root: {rel_path!r}")
        rel_under = rel_path[len(prefix) :]
        if not rel_under:
            raise MemoryPathError(f"empty memory rel_path: {rel_path!r}")
        self._safe_memory_path(rel_under)
        return rel_under

    @staticmethod
    def _atomic_write_text(abs_path: Path, text: str) -> None:
        data = text.encode("utf-8")
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(abs_path.parent), prefix=f".{abs_path.name}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, abs_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _session_dir_rel(self, session_code: str, advisor_session_id: str) -> str:
        suffix = "S000_legacy" if session_code == "S000" else f"{session_code}_{sid8(advisor_session_id)}"
        return f"sessions/{suffix}"

    # ------------------------------------------------------------------
    # Sessions and manifests
    # ------------------------------------------------------------------

    def ensure_session(self, advisor_session_id: str, *, topic: str = "") -> dict[str, Any]:
        self._require_enabled()
        self._require_not_paused()
        with self._lock:
            session = self.db.allocate_memory_session(
                workspace_id=self.workspace_id,
                advisor_session_id=advisor_session_id or "",
                topic=self._redact(topic),
            )
            self._write_manifest_for(session)
            self.rebuild_index()
            return self.db.get_memory_session(session["session_code"]) or session

    def get_session(self, session_code: str) -> dict[str, Any]:
        try:
            session = self.db.get_memory_session(session_code)
        except RecordNotFoundError as exc:
            raise MemoryNotFoundError(str(exc)) from exc
        if session is None:
            raise MemoryNotFoundError(f"memory session not found: {session_code}")
        return session

    def list_sessions(
        self, *, status: str | None = None, limit: int | None = None
    ) -> list[dict[str, Any]]:
        return self.db.list_memory_sessions(self.workspace_id, status=status, limit=limit)

    def _build_manifest(self, session: dict[str, Any]) -> dict[str, Any]:
        code = session["session_code"]
        docs = self.db.list_memory_docs(session_code=code)
        return {
            "schema": MANIFEST_SCHEMA,
            "session_code": code,
            "advisor_session_id": session.get("advisor_session_id", ""),
            "workspace_id": session.get("workspace_id", self.workspace_id),
            "status": session.get("status", "active"),
            "topic": session.get("topic", ""),
            "created_at": session.get("created_at", ""),
            "updated_at": session.get("updated_at", ""),
            "generated_at": utc_now_iso(),
            **(
                {
                    "archived_at": session.get("archived_at") or "",
                    "summary_rel_path": session.get("summary_rel_path") or "",
                }
                if session.get("status") == "archived" or session.get("archived_at")
                else {}
            ),
            "docs": [
                {
                    "doc_id": doc["doc_id"],
                    "kind": doc["kind"],
                    "title": doc["title"],
                    "status": doc["status"],
                    "summary": doc["summary"],
                    "rel_path": doc["rel_path"],
                    "sha256": doc["sha256"],
                    "updated_at": doc["updated_at"],
                }
                for doc in docs
            ],
        }

    def _write_manifest_for(self, session: dict[str, Any]) -> dict[str, Any]:
        manifest = self._build_manifest(session)
        rel_under = f"{self._session_dir_rel(session['session_code'], session.get('advisor_session_id', ''))}/00_manifest.json"
        abs_path, combined = self._safe_memory_path(rel_under)
        self._atomic_write_text(abs_path, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
        if session.get("manifest_rel_path") != combined:
            self.db.update_memory_session(session["session_code"], manifest_rel_path=combined)
        return manifest

    def update_manifest(self, session_code: str) -> dict[str, Any]:
        self._require_enabled()
        self._require_not_paused()
        with self._lock:
            return self._write_manifest_for(self.get_session(session_code))

    def get_manifest(self, session_code: str) -> dict[str, Any]:
        with self._lock:
            session = self.get_session(session_code)
            rel_under = f"{self._session_dir_rel(session['session_code'], session.get('advisor_session_id', ''))}/00_manifest.json"
            abs_path, _ = self._safe_memory_path(rel_under)
            if abs_path.is_file():
                try:
                    loaded = json.loads(abs_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        return loaded
                except (OSError, ValueError):
                    pass
            if self.enabled and not (self.paused_check and self.paused_check()):
                return self._write_manifest_for(session)
            return self._build_manifest(session)

    def read_manifest(self, session_code: str) -> dict[str, Any]:
        with self._lock:
            session = self.get_session(session_code)
            rel_under = f"{self._session_dir_rel(session['session_code'], session.get('advisor_session_id', ''))}/00_manifest.json"
            abs_path, combined = self._safe_memory_path(rel_under)
            if abs_path.is_file():
                try:
                    raw = abs_path.read_bytes()
                    manifest = json.loads(raw.decode("utf-8"))
                    if isinstance(manifest, dict):
                        manifest["rel_path"] = combined
                        manifest["sha256"] = sha256_bytes(raw)
                        manifest["size_bytes"] = len(raw)
                        return manifest
                except (OSError, ValueError):
                    pass
            manifest = self.get_manifest(session_code)
            raw = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
            manifest["rel_path"] = combined
            manifest["sha256"] = sha256_bytes(raw)
            manifest["size_bytes"] = len(raw)
            return manifest

    # ------------------------------------------------------------------
    # Documents
    # ------------------------------------------------------------------

    def _validate_doc_fields(
        self, *, kind: str, status: str, title: str, summary: str, body: str
    ) -> None:
        if kind not in KINDS:
            raise MemoryValidationError(f"invalid kind: {kind!r}")
        if status not in STATUSES:
            raise MemoryValidationError(f"invalid status: {status!r}")
        if not isinstance(title, str) or not title.strip():
            raise MemoryValidationError("title must be a non-empty string")
        if len(title) > 60:
            raise MemoryValidationError("title exceeds 60 characters")
        if not isinstance(summary, str):
            raise MemoryValidationError("summary must be a string")
        if len(summary) > 120:
            raise MemoryValidationError("summary exceeds 120 characters")
        if not isinstance(body, str):
            raise MemoryValidationError("body must be a string")

    def create_doc(
        self,
        *,
        session_code: str,
        kind: str,
        title: str,
        summary: str,
        body: str,
        advisor_session_id: str | None = None,
        slug: str | None = None,
        refs: list[str] | None = None,
        status: str = "active",
        updated_by: str = "local",
    ) -> dict[str, Any]:
        self._require_enabled()
        self._require_not_paused()
        with self._lock:
            session = self.get_session(session_code)
            adv_id = session.get("advisor_session_id", "")
            if advisor_session_id and advisor_session_id != adv_id:
                raise MemoryValidationError("advisor_session_id does not match session")
            title = self._redact(title)
            summary = self._redact(summary)
            body = self._redact(body)
            refs_norm = [_redact_ref for _redact_ref in (self._redact(r) for r in _normalize_refs(refs))]
            self._validate_doc_fields(
                kind=kind, status=status, title=title, summary=summary, body=body
            )

            seq = self.db.next_memory_doc_seq(session_code)
            doc_id = f"{session_code}-{seq:03d}"
            filename = f"{seq:03d}_{kind}_{slugify(slug or title)}.md"
            rel_under = f"{self._session_dir_rel(session_code, adv_id)}/{filename}"
            abs_path, combined_rel = self._safe_memory_path(rel_under)
            meta = {
                "doc_id": doc_id,
                "session_code": session_code,
                "advisor_session_id": adv_id,
                "kind": kind,
                "title": title,
                "status": status,
                "summary": summary,
                "refs": refs_norm,
                "superseded_by": "",
                "updated_at": utc_now_iso(),
            }
            text = render_doc_markdown(meta, body)
            raw = text.encode("utf-8")
            if len(raw) > self.max_doc_bytes:
                raise MemoryTooLargeError(
                    f"document exceeds max_doc_bytes ({len(raw)} > {self.max_doc_bytes})",
                    details={"doc_id": doc_id, "byte_size": len(raw), "max_doc_bytes": self.max_doc_bytes},
                )
            self._atomic_write_text(abs_path, text)
            row = self.db.upsert_memory_doc(
                doc_id=doc_id,
                session_code=session_code,
                workspace_id=self.workspace_id,
                kind=kind,
                rel_path=combined_rel,
                title=title,
                status=status,
                summary=summary,
                sha256=sha256_bytes(raw),
                byte_size=len(raw),
                line_count=len(text.splitlines()),
                est_tokens=estimate_tokens(text),
                refs=refs_norm,
                superseded_by="",
                updated_by=updated_by,
            )
            self._write_manifest_for(session)
            self.rebuild_index()
            if (
                session_code != "S000"
                and self.auto_archive_doc_threshold > 0
                and session.get("status") == "active"
            ):
                current_docs = self.db.list_memory_docs(session_code=session_code)
                if len(current_docs) > self.auto_archive_doc_threshold:
                    self.archive_session(session_code)
                    row = self.db.get_memory_doc(doc_id) or row
            return row

    def write_doc(
        self,
        doc_id: str,
        *,
        body: str | None = None,
        title: str | None = None,
        summary: str | None = None,
        status: str | None = None,
        refs: list[str] | None = None,
        superseded_by: str | None = None,
        expected_sha256: str | None = None,
        updated_by: str = "local",
    ) -> dict[str, Any]:
        self._require_enabled()
        self._require_not_paused()
        with self._lock:
            try:
                existing = self.db.get_memory_doc(doc_id)
            except RecordNotFoundError as exc:
                raise MemoryNotFoundError(str(exc)) from exc
            if existing is None:
                raise MemoryNotFoundError(f"memory doc not found: {doc_id}")
            rel_under = self._rel_path_to_memory_rel(existing["rel_path"])
            abs_path, combined_rel = self._safe_memory_path(rel_under)
            try:
                raw = abs_path.read_bytes()
            except FileNotFoundError as exc:
                raise MemoryNotFoundError(f"memory doc file missing: {doc_id}") from exc
            actual_sha = sha256_bytes(raw)
            if not expected_sha256 or expected_sha256 != actual_sha:
                raise MemoryConflictError(
                    details={
                        "doc_id": doc_id,
                        "expected_sha256": expected_sha256 or "",
                        "current_sha256": actual_sha,
                    },
                    current_sha256=actual_sha,
                )

            meta, old_body = parse_doc_markdown(raw.decode("utf-8", errors="replace"))
            new_body = self._redact(body) if body is not None else old_body
            new_title = self._redact(title) if title is not None else str(meta.get("title", existing["title"]))
            new_summary = (
                self._redact(summary)
                if summary is not None
                else str(meta.get("summary", existing["summary"]))
            )
            new_status = status if status is not None else str(meta.get("status", existing["status"]))
            new_refs = (
                [self._redact(ref) for ref in _normalize_refs(refs)]
                if refs is not None
                else list(meta.get("refs", []))
            )
            new_superseded_by = (
                self._redact(superseded_by)
                if superseded_by is not None
                else str(meta.get("superseded_by", existing.get("superseded_by", "")))
            )
            kind = str(meta.get("kind", existing["kind"]))
            self._validate_doc_fields(
                kind=kind,
                status=new_status,
                title=new_title,
                summary=new_summary,
                body=new_body,
            )
            meta.update(
                {
                    "doc_id": doc_id,
                    "session_code": existing["session_code"],
                    "advisor_session_id": str(meta.get("advisor_session_id", "")),
                    "kind": kind,
                    "title": new_title,
                    "status": new_status,
                    "summary": new_summary,
                    "refs": new_refs,
                    "superseded_by": new_superseded_by,
                    "updated_at": utc_now_iso(),
                }
            )
            text = render_doc_markdown(meta, new_body)
            new_raw = text.encode("utf-8")
            if len(new_raw) > self.max_doc_bytes:
                raise MemoryTooLargeError(
                    f"document exceeds max_doc_bytes ({len(new_raw)} > {self.max_doc_bytes})",
                    details={"doc_id": doc_id, "byte_size": len(new_raw), "max_doc_bytes": self.max_doc_bytes},
                )
            self._atomic_write_text(abs_path, text)
            row = self.db.upsert_memory_doc(
                doc_id=doc_id,
                session_code=existing["session_code"],
                workspace_id=existing["workspace_id"],
                kind=kind,
                rel_path=combined_rel,
                title=new_title,
                status=new_status,
                summary=new_summary,
                sha256=sha256_bytes(new_raw),
                byte_size=len(new_raw),
                line_count=len(text.splitlines()),
                est_tokens=estimate_tokens(text),
                refs=new_refs,
                superseded_by=new_superseded_by,
                updated_by=updated_by,
            )
            session = self.get_session(existing["session_code"])
            self._write_manifest_for(session)
            self.rebuild_index()
            return row

    def read_doc(
        self,
        doc_id: str,
        *,
        start_line: int = 1,
        end_line: int | None = None,
        max_bytes: int | None = None,
        wrap_untrusted: bool = True,
    ) -> dict[str, Any]:
        self._require_enabled()
        with self._lock:
            try:
                row = self.db.get_memory_doc(doc_id)
            except RecordNotFoundError as exc:
                raise MemoryNotFoundError(str(exc)) from exc
            if row is None:
                raise MemoryNotFoundError(f"memory doc not found: {doc_id}")
            rel_under = self._rel_path_to_memory_rel(row["rel_path"])
            abs_path, _ = self._safe_memory_path(rel_under)
            try:
                raw = abs_path.read_bytes()
            except FileNotFoundError as exc:
                raise MemoryNotFoundError(f"memory doc file missing: {doc_id}") from exc
            actual_sha = sha256_bytes(raw)
            text = raw.decode("utf-8", errors="replace")
            try:
                _, doc_body = parse_doc_markdown(text)
            except MemoryValidationError:
                doc_body = text
            lines = doc_body.splitlines()
            total_lines = len(lines)
            if not isinstance(start_line, int) or start_line < 1:
                raise MemoryValidationError("start_line must be >= 1")
            if end_line is not None and (not isinstance(end_line, int) or end_line < start_line):
                raise MemoryValidationError("end_line must be >= start_line")
            effective_end = min(
                end_line if end_line is not None else total_lines,
                start_line + MAX_LINES_PER_READ - 1,
                total_lines,
            )
            selected = lines[start_line - 1 : effective_end] if total_lines else []
            selected_text = "\n".join(selected)
            limit = self.max_read_bytes if max_bytes is None else int(max_bytes)
            if limit < 1:
                raise MemoryValidationError("max_bytes must be >= 1")
            selected_raw = selected_text.encode("utf-8")
            if len(selected_raw) > limit:
                content_raw = selected_raw[:limit].decode("utf-8", "ignore")
                truncated = True
            else:
                content_raw = selected_text
                truncated = effective_end < total_lines
            content = (
                wrap_untrusted_data(content_raw, source=f"session_memory:{doc_id}")
                if wrap_untrusted
                else content_raw
            )
            return {
                "ok": True,
                "doc_id": doc_id,
                "sha256": actual_sha,
                "total_lines": total_lines,
                "start_line": start_line,
                "end_line": effective_end,
                "truncated": truncated,
                "est_tokens": estimate_tokens(content_raw),
                "content": content,
            }

    def search(
        self,
        keyword: str = "",
        *,
        session_code: str | None = None,
        kind: str | None = None,
        limit: int = 15,
    ) -> dict[str, Any]:
        self._require_enabled()
        clamped = max(1, min(15, int(limit)))
        rows = self.db.search_memory_docs(
            workspace_id=self.workspace_id,
            keyword=keyword,
            session_code=session_code,
            kind=kind,
            limit=clamped,
        )
        results = [
            {
                "doc_id": row["doc_id"],
                "session_code": row["session_code"],
                "kind": row["kind"],
                "title": row["title"],
                "status": row["status"],
                "summary": row["summary"][:160],
                "updated_at": row["updated_at"],
                "rel_path": row["rel_path"],
                "sha256": row["sha256"],
            }
            for row in rows
        ]
        return {"ok": True, "results": results, "count": len(results)}

    # ------------------------------------------------------------------
    # Compact index
    # ------------------------------------------------------------------

    def _compose_index(
        self,
        sessions: list[dict[str, Any]],
        archived: list[dict[str, Any]],
        *,
        title_limit: int,
        summary_limit: int,
        docs_per_session: int,
        topic_limit: int,
        max_sessions: int,
    ) -> tuple[bytes, bytes, int]:
        now = utc_now_iso()
        active_sessions: list[dict[str, Any]] = []
        md_lines = ["# Session Memory Index", "", f"Generated: {now}", "", "## Active Sessions", ""]
        for session in sessions[:max_sessions]:
            code = session["session_code"]
            topic = str(session.get("topic", ""))[:topic_limit]
            docs = self.db.list_memory_docs(session_code=code, limit=8)
            compact_docs = [
                {
                    "doc_id": doc["doc_id"],
                    "kind": doc["kind"],
                    "title": doc["title"][:title_limit],
                    "status": doc["status"],
                    "summary": doc["summary"][:summary_limit],
                    "updated_at": doc["updated_at"],
                }
                for doc in docs[:docs_per_session]
            ]
            active_sessions.append(
                {
                    "session_code": code,
                    "status": session.get("status", "active"),
                    "topic": topic,
                    "updated_at": session.get("updated_at", ""),
                    "docs": compact_docs,
                }
            )
            md_lines.append(f"- {code} [{session.get('status', 'active')}] {topic}".rstrip())
            for doc in compact_docs:
                md_lines.append(
                    f"  - {doc['doc_id']} [{doc['kind']}/{doc['status']}] "
                    f"{doc['title']} — {doc['summary']}".rstrip()
                )
        archived_compact = [
            {
                "session_code": item["session_code"],
                "topic": item["topic"][:topic_limit],
                "updated_at": item["updated_at"],
            }
            for item in archived
        ]
        payload = {
            "schema": INDEX_SCHEMA,
            "workspace_id": self.workspace_id,
            "generated_at": now,
            "active_sessions": active_sessions,
            "archived_sessions": archived_compact,
        }
        json_bytes = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        if archived_compact:
            md_lines.extend(["", "## Archived Sessions", ""])
            for item in archived_compact:
                md_lines.append(f"- {item['session_code']} {item['topic']}".rstrip())
        md_bytes = ("\n".join(md_lines) + "\n").encode("utf-8")
        return json_bytes, md_bytes, len(active_sessions) + len(archived_compact)

    def archive_session(self, session_code: str) -> dict[str, Any]:
        self._require_enabled()
        self._require_not_paused()
        with self._lock:
            session = self.get_session(session_code)
            docs = self.db.list_memory_docs(session_code=session_code)
            active_docs = [d for d in docs if d.get("status") == "active"]
            if not active_docs:
                active_docs = [d for d in docs if d.get("status") != "archived"]
            sid = sid8(str(session.get("advisor_session_id") or ""))
            summary_rel_under = f"archive/{session_code}_{sid}.summary.md"
            summary_abs, summary_combined = self._safe_memory_path(summary_rel_under)
            reference = str(session.get("updated_at") or "")
            lines = [
                f"# Archived Session {session_code}\n\n",
                f"Archived: {reference}\n",
                f"Topic: {session.get('topic', '')}\n\n",
            ]
            for doc in active_docs:
                title = str(doc.get("title") or "")[:60]
                summary = str(doc.get("summary") or "")[:80]
                lines.append(f"- {doc['doc_id']} [{doc['kind']}] {title} — {summary}\n")
            text = "".join(lines)
            max_bytes = int(self.archive_summary_max_bytes)
            marker = "\n...[TRUNCATED]"
            if len(text.encode("utf-8")) > max_bytes:
                budget = max(0, max_bytes - len(marker.encode("utf-8")))
                text = text.encode("utf-8")[:budget].decode("utf-8", "ignore") + marker
            if summary_abs.exists():
                try:
                    os.chmod(summary_abs, 0o666)
                except OSError:
                    pass
            self._atomic_write_text(summary_abs, text)
            for doc in docs:
                rel_under = self._rel_path_to_memory_rel(doc["rel_path"])
                abs_path, _ = self._safe_memory_path(rel_under)
                if abs_path.is_file():
                    try:
                        os.chmod(abs_path, 0o444)
                    except OSError:
                        pass
                if doc.get("status") != "archived":
                    self.db.update_memory_doc_status(doc["doc_id"], "archived")
            updated = self.db.update_memory_session(
                session_code,
                status="archived",
                archived_at=utc_now_iso(),
                summary_rel_path=summary_combined,
            )
            manifest_rel_under = (
                f"{self._session_dir_rel(session_code, str(session.get('advisor_session_id') or ''))}"
                "/00_manifest.json"
            )
            manifest_abs, _ = self._safe_memory_path(manifest_rel_under)
            if manifest_abs.exists():
                try:
                    os.chmod(manifest_abs, 0o666)
                except OSError:
                    pass
            manifest = self._write_manifest_for(updated)
            try:
                os.chmod(manifest_abs, 0o444)
            except OSError:
                pass
            try:
                os.chmod(summary_abs, 0o444)
            except OSError:
                pass
            self.rebuild_index()
            return {
                "ok": True,
                "session_code": session_code,
                "status": "archived",
                "summary_rel_path": summary_combined,
                "summary_bytes": len(text.encode("utf-8")),
                "docs_archived": len(docs),
                "active_docs": len(active_docs),
                "manifest": manifest,
            }

    def import_legacy_plans(self) -> dict[str, Any]:
        self._require_enabled()
        self._require_not_paused()
        with self._lock:
            legacy = self.db.ensure_legacy_memory_session(
                workspace_id=self.workspace_id, topic="Legacy plans import"
            )
            self._write_manifest_for(legacy)
            existing_docs = self.db.list_memory_docs(session_code="S000")
            existing_refs: set[str] = set()
            for doc in existing_docs:
                raw_refs = doc.get("refs_json")
                parsed_refs: Any = raw_refs
                if isinstance(raw_refs, str):
                    try:
                        parsed_refs = json.loads(raw_refs)
                    except ValueError:
                        parsed_refs = []
                if isinstance(parsed_refs, list):
                    existing_refs.update(str(item) for item in parsed_refs)
            plans_dir = self.workspace_root / ".agent" / "plans"
            imported: list[str] = []
            skipped = 0
            if plans_dir.is_dir():
                for plan_path in sorted(plans_dir.glob("*.md")):
                    try:
                        if plan_path.is_symlink() or not plan_path.is_file():
                            skipped += 1
                            continue
                        rel_plan = plan_path.relative_to(self.workspace_root).as_posix()
                        if rel_plan in existing_refs:
                            skipped += 1
                            continue
                        source_bytes = plan_path.read_bytes()
                        source_sha = sha256_bytes(source_bytes)
                        title = f"Legacy plan: {plan_path.name}"[:60]
                        summary = f"Read-only pointer to {rel_plan}"[:120]
                        body = (
                            "Legacy plan pointer (read-only)\n\n"
                            f"- Source: `{rel_plan}`\n"
                            f"- SHA256: `{source_sha}`\n"
                            f"- Bytes: {len(source_bytes)}\n\n"
                            "This pointer indexes the original plan; read the source file directly. "
                            "The original file is never modified or deleted.\n"
                        )
                        doc = self.create_doc(
                            session_code="S000",
                            kind="plan",
                            title=title,
                            summary=summary,
                            body=body,
                            advisor_session_id="",
                            slug=f"legacy_{slugify(plan_path.stem)}",
                            refs=[rel_plan],
                            status="active",
                            updated_by="memory_import",
                        )
                        rel_under = self._rel_path_to_memory_rel(doc["rel_path"])
                        abs_doc, _ = self._safe_memory_path(rel_under)
                        if abs_doc.is_file():
                            try:
                                os.chmod(abs_doc, 0o444)
                            except OSError:
                                pass
                        imported.append(doc["doc_id"])
                        existing_refs.add(rel_plan)
                    except MemoryValidationError:
                        skipped += 1
            self.rebuild_index()
            return {
                "ok": True,
                "session_code": "S000",
                "imported": len(imported),
                "skipped": skipped,
                "doc_ids": imported,
            }

    def rebuild_index(self) -> dict[str, Any]:
        with self._lock:
            sessions = self.db.list_memory_sessions(self.workspace_id, limit=100)
            active = [s for s in sessions if s.get("status") == "active"][
                : self.active_sessions_in_index
            ]
            archived = [
                {
                    "session_code": s["session_code"],
                    "topic": s.get("topic", ""),
                    "updated_at": s.get("updated_at", ""),
                    "summary_rel_path": s.get("summary_rel_path", ""),
                }
                for s in sessions
                if s.get("status") != "active"
            ][:10]

            plans = [
                (80, 80, 8, 80, len(active)),
                (60, 60, 5, 50, len(active)),
                (40, 40, 3, 40, len(active)),
                (40, 40, 2, 30, max(1, len(active) // 2)),
                (30, 30, 1, 20, 1),
                (20, 20, 0, 0, 1),
            ]
            json_bytes = b""
            md_bytes = b""
            count = 0
            for title_limit, summary_limit, docs_per_session, topic_limit, max_sessions in plans:
                json_bytes, md_bytes, count = self._compose_index(
                    sessions,
                    archived,
                    title_limit=title_limit,
                    summary_limit=summary_limit,
                    docs_per_session=docs_per_session,
                    topic_limit=topic_limit,
                    max_sessions=max_sessions,
                )
                if len(json_bytes) <= self.max_index_bytes and len(md_bytes) <= self.max_index_bytes:
                    break
            else:
                now = utc_now_iso()
                minimal = {
                    "schema": INDEX_SCHEMA,
                    "workspace_id": self.workspace_id,
                    "generated_at": now,
                    "active_sessions": [],
                    "archived_sessions": [],
                }
                json_bytes = (json.dumps(minimal, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
                md_bytes = (f"# Session Memory Index\n\nGenerated: {now}\n").encode("utf-8")
                count = 0

            md_path, _ = self._safe_memory_path("00_INDEX.md")
            json_path, _ = self._safe_memory_path("00_index.json")
            self._atomic_write_text(md_path, md_bytes.decode("utf-8"))
            self._atomic_write_text(json_path, json_bytes.decode("utf-8"))
            return {
                "ok": True,
                "index_bytes": len(md_bytes),
                "index_json_bytes": len(json_bytes),
                "sessions": count,
            }

    def read_index(self, *, limit_bytes: int | None = None) -> dict[str, Any]:
        self._require_enabled()
        with self._lock:
            abs_path, _ = self._safe_memory_path("00_INDEX.md")
            if not abs_path.is_file():
                self.rebuild_index()
            raw = abs_path.read_bytes()
            limit = self.max_index_bytes if limit_bytes is None else min(
                int(limit_bytes), self.max_index_bytes
            )
            if limit < 1:
                raise MemoryValidationError("limit_bytes must be >= 1")
            if len(raw) > limit:
                text = raw[:limit].decode("utf-8", "ignore")
                raw = text.encode("utf-8")
            else:
                text = raw.decode("utf-8", errors="replace")
            return {
                "ok": True,
                "rel_path": self.index_rel,
                "content": text,
                "size_bytes": len(raw),
                "sha256": sha256_bytes(raw),
                "max_bytes": self.max_index_bytes,
            }

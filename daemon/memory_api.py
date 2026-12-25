"""Local HTTP API handlers for R43 session memory (POST /api/memory/docs)."""

from __future__ import annotations

import threading
from typing import Any

from daemon.config import (
    WorkspaceNotAllowedError,
    compute_hub_workspace_id,
    compute_workspace_id,
)
from daemon.db import RecordNotFoundError
from daemon.session_memory import SessionMemoryError, SessionMemoryService

_CACHE_LOCK = threading.Lock()


class MemoryApiError(RuntimeError):
    def __init__(self, status_code: int, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = message or str(code)
        self.details = dict(details)

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": self.code,
            "error_code": self.code,
            "message": self.message,
            "status_code": self.status_code,
        }
        payload.update(self.details)
        return payload


def _resolve_workspace(daemon: Any, body: dict[str, Any]) -> tuple[str, str]:
    workspace_path = body.get("workspace_path")
    try:
        if isinstance(workspace_path, str) and workspace_path.strip():
            resolved = daemon.config.ensure_allowed_workspace(workspace_path.strip())
            return resolved, compute_workspace_id(resolved)
        workspace_id = body.get("workspace_id")
        if isinstance(workspace_id, str) and workspace_id.strip():
            target = workspace_id.strip()
            for path in getattr(daemon.config, "allowed_workspaces", []) or []:
                try:
                    if compute_workspace_id(path) == target or compute_hub_workspace_id(path) == target:
                        resolved = daemon.config.ensure_allowed_workspace(path)
                        return resolved, compute_workspace_id(resolved)
                except Exception:
                    continue
            raise MemoryApiError(403, "WORKSPACE_NOT_ALLOWED", f"workspace_id is not allowed: {target}")
    except WorkspaceNotAllowedError as exc:
        raise MemoryApiError(403, "WORKSPACE_NOT_ALLOWED", str(exc)) from exc
    raise MemoryApiError(400, "INVALID_ARGUMENT", "workspace_path or workspace_id is required")


def get_session_memory_service(daemon: Any, body: dict[str, Any]) -> tuple[SessionMemoryService, str]:
    resolved, workspace_id = _resolve_workspace(daemon, body)
    cache = getattr(daemon, "_session_memory_services", None)
    with _CACHE_LOCK:
        if not isinstance(cache, dict):
            cache = {}
            try:
                setattr(daemon, "_session_memory_services", cache)
            except Exception:
                pass
        svc = cache.get(workspace_id)
        if svc is None:
            svc = SessionMemoryService(
                daemon.db,
                resolved,
                workspace_id=workspace_id,
                config=getattr(daemon, "config", None),
                paused_check=lambda: bool(daemon.kill_switch.is_paused()),
            )
            cache[workspace_id] = svc
        return svc, workspace_id


def _int_opt(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise MemoryApiError(400, "INVALID_ARGUMENT", f"{name} must be an integer")
    return int(value)


def _opt_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def handle_memory_docs_request(daemon: Any, body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise MemoryApiError(400, "INVALID_ARGUMENT", "request body must be a JSON object")
    action = str(body.get("action") or "").strip().lower()
    allowed = {"index", "list", "session_list", "read", "read_doc", "write", "create", "update", "archive", "switch"}
    if action not in allowed:
        raise MemoryApiError(400, "INVALID_ACTION", "action must be index|list|read|write|archive|switch")
    svc, ws_id = get_session_memory_service(daemon, body)
    session_code = _opt_str(body.get("session_code"))
    doc_id = _opt_str(body.get("doc_id"))
    advisor_session_id = _opt_str(body.get("advisor_session_id"))
    status = _opt_str(body.get("status"))
    try:
        if action == "index":
            if advisor_session_id:
                svc.ensure_session(advisor_session_id, topic=str(body.get("topic") or ""))
            limit_bytes = _int_opt(body.get("max_bytes") or body.get("limit_bytes"), "max_bytes")
            result = svc.read_index(limit_bytes=min(limit_bytes, 8192) if limit_bytes else None)
            return {"ok": True, "action": "index", "workspace_id": ws_id, **result}

        if action in ("list", "session_list"):
            limit = _int_opt(body.get("limit"), "limit")
            sessions = svc.list_sessions(status=status, limit=limit)
            manifest = None
            if session_code:
                manifest = svc.read_manifest(session_code)
            docs = svc.db.list_memory_docs(
                workspace_id=ws_id, session_code=session_code, status=status, limit=limit
            )
            return {
                "ok": True,
                "action": action,
                "workspace_id": ws_id,
                "sessions": sessions,
                "docs": docs,
                "manifest": manifest,
                "count": len(docs),
            }

        if action in ("read", "read_doc"):
            if doc_id:
                start_line = _int_opt(body.get("start_line"), "start_line")
                end_line = _int_opt(body.get("end_line"), "end_line")
                max_bytes = _int_opt(body.get("max_bytes"), "max_bytes")
                limit = min(max_bytes if max_bytes else 8192, 8192)
                wrap_untrusted = body.get("wrap_untrusted", True) is not False
                result = svc.read_doc(
                    doc_id,
                    start_line=start_line if start_line is not None else 1,
                    end_line=end_line,
                    max_bytes=limit,
                    wrap_untrusted=wrap_untrusted,
                )
                return {"ok": True, "action": "read", "workspace_id": ws_id, **result}
            if session_code:
                manifest = svc.read_manifest(session_code)
                return {
                    "ok": True,
                    "action": "read",
                    "workspace_id": ws_id,
                    "session_code": session_code,
                    "manifest": manifest,
                }
            if advisor_session_id:
                active = svc.db.get_active_memory_session(ws_id, advisor_session_id)
                if active is None:
                    raise MemoryApiError(404, "R43_NOT_FOUND", "no active memory session for advisor_session_id")
                manifest = svc.read_manifest(str(active["session_code"]))
                return {
                    "ok": True,
                    "action": "read",
                    "workspace_id": ws_id,
                    "session_code": active["session_code"],
                    "manifest": manifest,
                }
            raise MemoryApiError(400, "INVALID_ARGUMENT", "doc_id or session_code is required for read")

        if action in ("write", "create", "update"):
            if doc_id or action == "update":
                if not doc_id:
                    raise MemoryApiError(400, "INVALID_ARGUMENT", "doc_id is required for update")
                row = svc.write_doc(
                    doc_id,
                    body=body.get("body") if "body" in body else None,
                    title=body.get("title") if "title" in body else None,
                    summary=body.get("summary") if "summary" in body else None,
                    status=status,
                    refs=body.get("refs") if isinstance(body.get("refs"), list) else None,
                    superseded_by=body.get("superseded_by") if isinstance(body.get("superseded_by"), str) else None,
                    expected_sha256=body.get("expected_sha256") if isinstance(body.get("expected_sha256"), str) else None,
                    updated_by=str(body.get("updated_by") or "local"),
                )
                return {"ok": True, "action": "write", "workspace_id": ws_id, "doc": row}
            if not session_code:
                if not advisor_session_id:
                    raise MemoryApiError(400, "INVALID_ARGUMENT", "session_code or advisor_session_id is required")
                sess = svc.ensure_session(advisor_session_id, topic=str(body.get("topic") or ""))
                session_code = str(sess["session_code"])
            kind = _opt_str(body.get("kind"))
            title = body.get("title")
            summary = body.get("summary")
            doc_body = body.get("body")
            if not kind or not isinstance(title, str) or not isinstance(summary, str) or not isinstance(doc_body, str):
                raise MemoryApiError(400, "INVALID_ARGUMENT", "kind, title, summary and body are required")
            row = svc.create_doc(
                session_code=session_code,
                kind=kind,
                title=title,
                summary=summary,
                body=doc_body,
                advisor_session_id=advisor_session_id,
                slug=_opt_str(body.get("slug")),
                refs=body.get("refs") if isinstance(body.get("refs"), list) else None,
                status=status or "active",
                updated_by=str(body.get("updated_by") or "local"),
            )
            return {"ok": True, "action": "write", "workspace_id": ws_id, "doc": row}

        if action == "archive":
            if not session_code:
                raise MemoryApiError(400, "INVALID_ARGUMENT", "session_code is required for archive")
            archive_fn = getattr(svc, "archive_session", None)
            if not callable(archive_fn):
                raise MemoryApiError(501, "R43_NOT_IMPLEMENTED", "archive_session is not implemented")
            result = archive_fn(session_code)
            return {"ok": True, "action": "archive", "workspace_id": ws_id, **dict(result or {})}

        # switch
        if not advisor_session_id:
            raise MemoryApiError(400, "INVALID_ARGUMENT", "advisor_session_id is required for switch")
        session = svc.ensure_session(advisor_session_id, topic=str(body.get("topic") or ""))
        return {"ok": True, "action": "switch", "workspace_id": ws_id, "session": session}
    except MemoryApiError:
        raise
    except RecordNotFoundError as exc:
        raise MemoryApiError(404, "R43_NOT_FOUND", str(exc)) from exc
    except SessionMemoryError as exc:
        extra: dict[str, Any] = {}
        if hasattr(exc, "current_sha256"):
            extra["current_sha256"] = getattr(exc, "current_sha256", "")
        raise MemoryApiError(getattr(exc, "status_code", 400), exc.code, str(exc), **extra) from exc
    except (ValueError, TypeError) as exc:
        raise MemoryApiError(400, "R43_VALIDATION_ERROR", str(exc)) from exc

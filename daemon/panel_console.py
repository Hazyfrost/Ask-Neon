"""R38 local plugin-panel admin + per-session detail helpers.

These helpers are only reachable through the loopback-only daemon API
(``/api/sessions/...`` and ``/api/mcp/panel_action``) and the app-only
``advisor_app_action`` bridge tool. They never expose raw PINs/tokens,
never read business source files, and reuse the existing SQLite schema.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from daemon.redactor import redact_secrets, redact_value

PLANNING_DOCS_REL_DIR = "docs/planning"
MAX_PLANNING_DOC_BYTES = 64 * 1024
_CONFIRM_TTL_SECONDS = 120.0
_CONFIRM_MAX_ENTRIES = 64

PANEL_READ_ACTIONS = frozenset(
    {
        "console_summary",
        "session_detail",
        "planning_doc",
        "planning_docs",
        "prepare_action",
    }
)

PANEL_WRITE_CANONICAL = frozenset(
    {
        "workspace_add",
        "workspace_remove",
        "set_paused_writes",
        "bridge_refresh",
    }
)

PANEL_WRITE_ALIASES: dict[str, str] = {
    "workspace_add": "workspace_add",
    "workspaces_add": "workspace_add",
    "add_workspace": "workspace_add",
    "workspace_remove": "workspace_remove",
    "workspaces_remove": "workspace_remove",
    "remove_workspace": "workspace_remove",
    "set_paused_writes": "set_paused_writes",
    "paused_writes": "set_paused_writes",
    "kill_switch": "set_paused_writes",
    "toggle_paused_writes": "set_paused_writes",
    "toggle_kill_switch": "set_paused_writes",
    "bridge_refresh": "bridge_refresh",
    "refresh_bridge": "bridge_refresh",
}

PANEL_WRITE_ACTIONS = frozenset(PANEL_WRITE_ALIASES)
PANEL_ALLOWED_ACTIONS = frozenset(PANEL_READ_ACTIONS | PANEL_WRITE_ACTIONS)

FORBIDDEN_PANEL_KEYS = frozenset(
    {
        "user_confirmed",
        "auto_approved",
        "conversation_authorized",
        "valve",
        "consent",
        "force",
    }
)

_SECRET_EXACT_KEYS = frozenset(
    {
        "pin",
        "local_token",
        "access_token",
        "refresh_token",
        "token",
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "authorization",
        "auth_token",
        "private_key",
        "client_secret",
    }
)

_STATE_LOCK = threading.Lock()


class PanelActionError(Exception):
    """Structured error convertible to the local daemon ApiError envelope."""

    def __init__(self, status_code: int, code: str, message: str = "", **extra: Any) -> None:
        super().__init__(message or code)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message or code)
        self.extra = dict(extra)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": self.code,
            "message": self.message,
        }
        payload.update(self.extra)
        return payload


def contains_forbidden_panel_key(value: Any) -> bool:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key) in FORBIDDEN_PANEL_KEYS or contains_forbidden_panel_key(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(contains_forbidden_panel_key(item) for item in value)
    return False


def strip_panel_secrets(value: Any) -> Any:
    """Recursively strip secret fields and redact embedded secret strings."""

    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            key_s = str(key)
            if key_s.lower() in _SECRET_EXACT_KEYS:
                continue
            out[key_s] = strip_panel_secrets(item)
        return out
    if isinstance(value, (list, tuple)):
        return [strip_panel_secrets(item) for item in value]
    if isinstance(value, str):
        return redact_secrets(value)
    return value


def _iso_from_timestamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_detail(raw: Any) -> Any:
    if not isinstance(raw, str) or not raw:
        return {} if raw is None else raw
    try:
        return json.loads(raw)
    except Exception:
        return raw


def _clip(value: Any, limit: int = 200) -> str:
    text = redact_secrets(str(value or ""))
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


# ---------------------------------------------------------------------------
# Planning-doc read-only path safety (R37/R38 reuse)
# ---------------------------------------------------------------------------
def _is_link_path(path: str) -> bool:
    try:
        if os.path.islink(path):
            return True
    except OSError:
        pass
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            if is_junction(path):
                return True
        except OSError:
            pass
    return False


def _validate_planning_rel_path(rel_path: Any) -> str:
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise PanelActionError(403, "INVALID_PATH", "rel_path must be a non-empty string")
    raw = rel_path.strip()
    if "\x00" in raw:
        raise PanelActionError(403, "INVALID_PATH", "rel_path contains a NUL byte")
    normalized = raw.replace("\\", "/")
    if (
        normalized.startswith("/")
        or re.match(r"^[A-Za-z]:", normalized)
        or ":" in normalized
    ):
        raise PanelActionError(403, "INVALID_PATH", "absolute paths are not allowed")
    parts = normalized.split("/")
    if ".." in parts or any(part in ("", ".") for part in parts):
        raise PanelActionError(403, "INVALID_PATH", "path traversal is not allowed")
    if len(parts) < 3 or parts[0] != "docs" or parts[1] != "planning":
        raise PanelActionError(403, "INVALID_PATH", "rel_path must be under docs/planning/")
    filename = parts[-1]
    if len(filename) <= 3 or filename.lower()[-3:] != ".md":
        raise PanelActionError(403, "INVALID_PATH", "planning docs must be Markdown (.md) files")
    return "/".join(parts)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _session_workspace_state(daemon: Any, session: Mapping[str, Any]) -> tuple[Path | None, dict[str, Any], str]:
    sid = str(session.get("advisor_session_id") or "")
    try:
        info = daemon.resolve_session_workspace_info(sid)
    except Exception:
        info = {}
    if not isinstance(info, dict):
        info = {}
    info = strip_panel_secrets(info)
    raw_path = session.get("workspace_path")
    status = str(info.get("status") or "")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, info, "workspace_unbound"
    try:
        allowed = daemon.config.ensure_allowed_workspace(raw_path)
    except Exception:
        info["allowed"] = False
        return None, info, "workspace_not_allowed"
    root = Path(os.path.realpath(str(allowed)))
    if not root.is_dir():
        return None, info, "workspace_missing"
    info["allowed"] = True
    info["exists"] = True
    if not status:
        info["status"] = "allowed"
    return root, info, "ok"


def _planning_root(root: Path) -> tuple[Path | None, str]:
    current = root
    for part in ("docs", "planning"):
        current = current / part
        if _is_link_path(str(current)):
            raise PanelActionError(403, "SYMLINK_REJECTED", "planning docs directory must not be a symlink")
        if not os.path.exists(str(current)):
            return None, "directory_missing"
    if not current.is_dir():
        return None, "directory_missing"
    return Path(os.path.realpath(str(current))), "ok"


def list_planning_docs_for_workspace(
    root: Path | None,
    workspace_id: str | None = None,
    status: str = "ok",
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ok": True,
        "workspace_id": workspace_id or "",
        "dir": PLANNING_DOCS_REL_DIR,
        "count": 0,
        "files": [],
        "status": status,
    }
    if root is None or status != "ok":
        return base
    planning_root, dir_status = _planning_root(root)
    base["status"] = dir_status
    if planning_root is None:
        return base
    root_real = Path(os.path.realpath(str(root)))
    planning_real = Path(os.path.realpath(str(planning_root)))
    files: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(str(planning_root), followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames if not _is_link_path(os.path.join(dirpath, d))
        )
        for name in sorted(filenames):
            if len(name) <= 3 or name.lower()[-3:] != ".md":
                continue
            full = os.path.join(dirpath, name)
            if _is_link_path(full) or not os.path.isfile(full):
                continue
            resolved = Path(os.path.realpath(full))
            try:
                resolved.relative_to(planning_real)
            except Exception:
                continue
            try:
                st = os.stat(full)
                rel = os.path.relpath(full, str(root_real)).replace(os.sep, "/")
                if not rel.startswith(PLANNING_DOCS_REL_DIR + "/"):
                    continue
                files.append(
                    {
                        "rel_path": rel,
                        "size_bytes": int(st.st_size),
                        "updated_at": _iso_from_timestamp(st.st_mtime),
                        "sha256": _sha256_file(Path(full)),
                    }
                )
            except OSError:
                continue
    files.sort(key=lambda item: item["rel_path"])
    base["files"] = files
    base["count"] = len(files)
    return base


def list_planning_docs_for_session(daemon: Any, session: Mapping[str, Any]) -> dict[str, Any]:
    root, _info, status = _session_workspace_state(daemon, session)
    wid = session.get("workspace_id")
    return list_planning_docs_for_workspace(root, str(wid) if wid else None, status)


def read_session_planning_doc(
    daemon: Any,
    advisor_session_id: str | None,
    rel_path: Any,
) -> dict[str, Any]:
    canonical = _validate_planning_rel_path(rel_path)
    sid = str(advisor_session_id or "").strip()
    if not sid:
        sid = str(getattr(daemon, "get_active_session_id", lambda: None)() or "")
    if not sid:
        raise PanelActionError(400, "INVALID_REQUEST", "advisor_session_id is required")
    session = daemon.db.get_session(sid)
    if not isinstance(session, dict):
        raise PanelActionError(404, "SESSION_NOT_FOUND", f"advisor session not found: {sid}")
    root, _info, ws_status = _session_workspace_state(daemon, session)
    if root is None:
        if ws_status == "workspace_unbound":
            raise PanelActionError(409, "WORKSPACE_UNBOUND", "当前会话尚未绑定工作区目录")
        raise PanelActionError(403, "WORKSPACE_NOT_ALLOWED", "session workspace is not in allowed_workspaces")
    root_real = Path(os.path.realpath(str(root)))
    parts = canonical.split("/")
    current = root_real
    for part in parts:
        current = current / part
        if _is_link_path(str(current)):
            raise PanelActionError(403, "SYMLINK_REJECTED", f"symlink is not allowed in planning doc path: {canonical}")
        if not os.path.exists(str(current)):
            raise PanelActionError(404, "FILE_NOT_FOUND", f"planning doc not found: {canonical}")
    planning_real, dir_status = _planning_root(root_real)
    if planning_real is None:
        raise PanelActionError(404, "FILE_NOT_FOUND", "docs/planning directory does not exist")
    target = root_real.joinpath(*parts)
    resolved = Path(os.path.realpath(str(target)))
    try:
        resolved.relative_to(planning_real)
    except Exception as exc:
        raise PanelActionError(403, "PATH_ESCAPE", "planning doc must stay inside docs/planning/") from exc
    if resolved == planning_real or not target.is_file():
        raise PanelActionError(404, "FILE_NOT_FOUND", f"planning doc not found: {canonical}")
    try:
        st = os.stat(str(target))
    except OSError as exc:
        raise PanelActionError(404, "FILE_NOT_FOUND", f"planning doc not found: {canonical}") from exc
    if int(st.st_size) > MAX_PLANNING_DOC_BYTES:
        raise PanelActionError(
            413,
            "PLANNING_DOC_TOO_LARGE",
            f"planning doc exceeds {MAX_PLANNING_DOC_BYTES} bytes",
            bytes=int(st.st_size),
            max_bytes=MAX_PLANNING_DOC_BYTES,
        )
    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        raise PanelActionError(404, "FILE_NOT_FOUND", f"planning doc not found: {canonical}") from exc
    if len(raw_bytes) > MAX_PLANNING_DOC_BYTES:
        raise PanelActionError(
            413,
            "PLANNING_DOC_TOO_LARGE",
            f"planning doc exceeds {MAX_PLANNING_DOC_BYTES} bytes",
            bytes=len(raw_bytes),
            max_bytes=MAX_PLANNING_DOC_BYTES,
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PanelActionError(400, "INVALID_CONTENT_ENCODING", "planning doc must be valid UTF-8") from exc
    if "\x00" in text:
        raise PanelActionError(400, "INVALID_CONTENT", "planning doc contains a NUL byte")
    return {
        "ok": True,
        "advisor_session_id": sid,
        "workspace_id": session.get("workspace_id"),
        "workspace_path": str(root_real),
        "rel_path": canonical,
        "directory": canonical.rsplit("/", 1)[0],
        "content": redact_secrets(text),
        "size_bytes": len(raw_bytes),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "updated_at": _iso_from_timestamp(st.st_mtime),
    }


# ---------------------------------------------------------------------------
# Console summary + per-session detail
# ---------------------------------------------------------------------------
def console_summary(daemon: Any) -> dict[str, Any]:
    try:
        status = daemon.get_status()
    except Exception as exc:
        raise PanelActionError(500, "STATUS_FAILED", str(exc)) from exc
    if not isinstance(status, dict):
        status = {}
    sanitized = strip_panel_secrets(status)
    pin_value = ""
    try:
        pin_value = str(daemon.remote_auth.get_pin() or "")
    except Exception:
        pin_value = ""
    auth_meta = {
        "pin_configured": bool(pin_value),
        "pin_length": len(pin_value) if pin_value else 0,
        "active_tokens": sanitized.get("active_tokens"),
        "registered_clients": sanitized.get("registered_clients"),
        "ws_auth_timeout_seconds": sanitized.get("ws_auth_timeout_seconds"),
    }
    sessions_list: list[dict[str, Any]] = []
    try:
        sessions_payload = daemon.list_sessions_payload()
        for item in sessions_payload.get("sessions", []) or []:
            if not isinstance(item, dict):
                continue
            sessions_list.append(
                strip_panel_secrets(
                    {
                        "advisor_session_id": item.get("advisor_session_id"),
                        "ag_session_id": item.get("ag_session_id"),
                        "workspace_id": item.get("workspace_id"),
                        "workspace_path": item.get("workspace_path"),
                        "title": item.get("title"),
                        "gemini_chat_url": item.get("gemini_chat_url"),
                        "collab_mode": item.get("collab_mode"),
                        "active_loop_id": item.get("active_loop_id"),
                        "auto_submit_mode": item.get("auto_submit_mode"),
                        "pending_count": item.get("pending_count"),
                        "updated_at": item.get("updated_at"),
                    }
                )
            )
    except Exception:
        sessions_list = []
    inbox_payload: dict[str, Any] = {}
    try:
        inbox_payload = strip_panel_secrets(daemon.list_inbox_payload())
    except Exception:
        inbox_payload = {}
    bridge_health = strip_panel_secrets(getattr(daemon, "_bridge_pwa_health", {}) or {})
    out = dict(sanitized)
    out.update(
        {
            "ok": True,
            "action": "console_summary",
            "auth_meta": auth_meta,
            "pin_meta": {"configured": bool(pin_value)},
            "sessions": sessions_list,
            "sessions_count": len(sessions_list) if sessions_list else sanitized.get("sessions_count"),
            "inbox": inbox_payload,
            "bridge": {
                "connected": bool(daemon.ws_hub.has_role("pwa_bridge")),
                "epoch": int(getattr(daemon, "_bridge_epoch", 0) or 0),
                "health": bridge_health,
            },
            "allowed_panel_writes": sorted(PANEL_WRITE_CANONICAL),
            "generated_at": _utc_now_iso(),
        }
    )
    # Never return raw PIN/tokens under any nested key.
    return strip_panel_secrets(out)


def _session_queue_payload(daemon: Any, sid: str) -> dict[str, Any]:
    try:
        ensure = getattr(daemon, "_ensure_turn_state", None)
        if callable(ensure):
            ensure()
        lock = getattr(daemon, "_turn_lock", None)
        if lock is not None:
            with lock:
                active = daemon._active_turn_snapshot_locked()
                raw_queue = list(getattr(daemon, "_turn_queue", []) or [])[:200]
        else:
            active = {}
            raw_queue = list(getattr(daemon, "_turn_queue", []) or [])[:200]
        if isinstance(active, Mapping) and active.get("advisor_session_id") not in (None, sid):
            active_view: Any = None
        else:
            active_view = strip_panel_secrets(dict(active)) if isinstance(active, Mapping) else active
        queue: list[dict[str, Any]] = []
        for entry in raw_queue:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("advisor_session_id") or "") != sid:
                continue
            queue.append(
                strip_panel_secrets(
                    {
                        "turn_id": entry.get("turn_id"),
                        "advisor_session_id": entry.get("advisor_session_id"),
                        "ag_session_id": entry.get("ag_session_id"),
                        "state": entry.get("state"),
                        "mode": entry.get("mode"),
                        "request_id": entry.get("request_id"),
                        "priority": entry.get("priority", 1),
                        "created_at": entry.get("created_at"),
                    }
                )
            )
        return {
            "ok": True,
            "active_turn": active_view,
            "queue": queue[:50],
            "queue_length": len(queue),
            "bridge_connected": bool(daemon.ws_hub.has_role("pwa_bridge")),
        }
    except Exception:
        return {
            "ok": True,
            "active_turn": None,
            "queue": [],
            "queue_length": 0,
            "bridge_connected": bool(daemon.ws_hub.has_role("pwa_bridge")),
        }


def _session_loop_id(daemon: Any, session: Mapping[str, Any], sid: str) -> str | None:
    active_loop_id = session.get("active_loop_id")
    if isinstance(active_loop_id, str) and active_loop_id.strip():
        row = None
        try:
            row = daemon.loop_orchestrator.store.get_loop_run(active_loop_id.strip())
        except Exception:
            row = None
        if row is None:
            return active_loop_id.strip()
        owner = row.get("advisor_session_id")
        if not owner or str(owner) == sid:
            return str(row.get("loop_run_id") or active_loop_id.strip())
    try:
        rows = daemon.loop_orchestrator.store.list_loop_runs(limit=200)
    except Exception:
        rows = []
    for row in rows:
        if str(row.get("advisor_session_id") or "") == sid:
            return str(row.get("loop_run_id") or "") or None
    return None


def _task_brief(row: Mapping[str, Any]) -> dict[str, Any]:
    return strip_panel_secrets(
        {
            "task_id": row.get("task_id"),
            "generation": row.get("generation"),
            "step_seq": row.get("step_seq"),
            "stage": row.get("stage"),
            "snapshot_hash": row.get("snapshot_hash"),
            "review_state": row.get("review_state"),
            "verdict": row.get("verdict"),
            "user_confirmed": bool(row.get("user_confirmed")) if row.get("user_confirmed") is not None else None,
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "error_msg": _clip(row.get("error_msg") or "", 200) if row.get("error_msg") else None,
            "intent_summary": _clip(row.get("intent") or "", 160),
            "question_summary": _clip(row.get("question") or "", 160),
        }
    )


def _handoff_brief(row: Mapping[str, Any]) -> dict[str, Any]:
    parsed = _parse_detail(row.get("payload_json"))
    payload = parsed if isinstance(parsed, Mapping) else {}
    return strip_panel_secrets(
        {
            "handoff_id": row.get("handoff_id"),
            "advisor_session_id": row.get("advisor_session_id"),
            "ag_session_id": row.get("ag_session_id"),
            "status": row.get("status"),
            "snapshot_hash": row.get("snapshot_hash"),
            "one_line": _clip(payload.get("summary_one_line") or row.get("summary_one_line") or "", 200),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
        }
    )


def build_session_detail(
    daemon: Any,
    advisor_session_id: str | None = None,
) -> dict[str, Any]:
    sid = str(advisor_session_id or "").strip()
    if not sid:
        sid = str(getattr(daemon, "get_active_session_id", lambda: None)() or "")
    if not sid:
        raise PanelActionError(400, "INVALID_REQUEST", "advisor_session_id is required")
    session = daemon.db.get_session(sid)
    if not isinstance(session, dict):
        raise PanelActionError(404, "SESSION_NOT_FOUND", f"advisor session not found: {sid}")
    ws_root, workspace_info, _ws_status = _session_workspace_state(daemon, session)
    active_id = str(getattr(daemon, "get_active_session_id", lambda: None)() or "")

    binding = strip_panel_secrets(
        {
            "advisor_session_id": sid,
            "ag_session_id": session.get("ag_session_id"),
            "workspace_id": session.get("workspace_id"),
            "workspace_path": session.get("workspace_path"),
            "parent_ag_session_id": session.get("parent_ag_session_id"),
            "fork_snapshot_id": session.get("fork_snapshot_id"),
            "gemini_chat_url": session.get("gemini_chat_url"),
            "auto_submit_mode": session.get("auto_submit_mode"),
            "collab_mode": session.get("collab_mode") or "daily",
            "active_loop_id": session.get("active_loop_id"),
            "observed_exec_state": session.get("observed_exec_state"),
            "current_generation": session.get("current_generation"),
            "version": session.get("version"),
            "created_at": session.get("created_at"),
            "updated_at": session.get("updated_at"),
        }
    )
    session_meta = dict(binding)
    session_meta.update(
        {
            "title": _clip(session.get("title") or "", 200),
            "is_active_session": bool(active_id and active_id == sid),
        }
    )

    pending_actions: list[dict[str, Any]] = []
    try:
        pending_actions = strip_panel_secrets(daemon.overlay_hub.store.get_actions(sid, limit=50) or [])
    except Exception:
        pending_actions = []

    tasks_raw: list[dict[str, Any]] = []
    try:
        tasks_raw = daemon.db.list_tasks(advisor_session_id=sid, limit=40)
    except Exception:
        tasks_raw = []
    task_history = [_task_brief(row) for row in tasks_raw if isinstance(row, Mapping)]
    pending_reviews = [
        item
        for item in task_history
        if str(item.get("review_state") or "") in ("PENDING_TRIGGER", "GEMINI_READING")
    ]

    handoff_history: list[dict[str, Any]] = []
    try:
        for row in daemon.db.list_handoffs(advisor_session_id=sid, limit=20):
            if isinstance(row, Mapping):
                handoff_history.append(_handoff_brief(row))
    except Exception:
        handoff_history = []

    audit_logs: list[dict[str, Any]] = []
    try:
        for row in daemon.db.list_logs(advisor_session_id=sid, limit=80):
            if not isinstance(row, Mapping):
                continue
            item = dict(row)
            item["detail"] = _parse_detail(row.get("detail_json"))
            item.pop("detail_json", None)
            audit_logs.append(strip_panel_secrets(item))
    except Exception:
        audit_logs = []

    loop_id = _session_loop_id(daemon, session, sid)
    loop_state: dict[str, Any] | None = None
    roadmap_projection: dict[str, Any] | None = None
    decisions: dict[str, Any] = {
        "ok": True,
        "loop_run_id": loop_id,
        "decisions": [],
        "count": 0,
        "pending_count": 0,
    }
    plan_reviews_status: Any = None
    plan_reviews: list[dict[str, Any]] = []
    plan_graph: dict[str, Any] = {
        "ok": False,
        "disabled": True,
        "error": "LOOP_NOT_FOUND",
        "loop_run_id": loop_id,
        "view": None,
        "summary": None,
        "degraded": False,
    }
    if loop_id:
        orch = daemon.loop_orchestrator
        try:
            loop_state = orch.get_loop_state(
                loop_id,
                session_id=sid,
                workspace_path=session.get("workspace_path"),
                max_bytes=64000,
            )
            if isinstance(loop_state, dict):
                loop_state = strip_panel_secrets(loop_state)
        except Exception:
            loop_state = None
        try:
            projection = orch.build_roadmap_projection(loop_id)
            if isinstance(projection, dict):
                roadmap_projection = strip_panel_secrets(projection)
        except Exception:
            roadmap_projection = None
        try:
            dec = orch.list_decision_points(loop_id, include_history=True)
            if isinstance(dec, dict):
                decisions = strip_panel_secrets(dec)
        except Exception:
            pass
        try:
            plan_reviews_status = strip_panel_secrets(orch.get_plan_review_status(loop_id))
        except Exception:
            plan_reviews_status = None
        try:
            reviews = orch.list_plan_reviews(loop_id, limit=20)
            if isinstance(reviews, list):
                plan_reviews = strip_panel_secrets(reviews)
        except Exception:
            plan_reviews = []
        try:
            raw_graph = orch.get_plan_graph(loop_id)
            if isinstance(raw_graph, dict):
                plan_graph = strip_panel_secrets(
                    {
                        "ok": bool(raw_graph.get("ok")),
                        "disabled": bool(raw_graph.get("disabled")),
                        "degraded": bool(raw_graph.get("degraded")),
                        "loop_run_id": raw_graph.get("loop_run_id") or loop_id,
                        "view": raw_graph.get("view"),
                        "summary": raw_graph.get("summary"),
                        "struct_hash": raw_graph.get("struct_hash"),
                        "style_hash": raw_graph.get("style_hash"),
                        "render_mode": raw_graph.get("render_mode"),
                        "error": raw_graph.get("error") or raw_graph.get("last_error"),
                    }
                )
        except Exception:
            pass

    phases_brief = (
        list(loop_state.get("phases") or [])
        if isinstance(loop_state, dict) and isinstance(loop_state.get("phases"), list)
        else []
    )
    roadmap_nodes: list[Any] = []
    if isinstance(roadmap_projection, dict) and isinstance(roadmap_projection.get("phases"), list):
        roadmap_nodes = list(roadmap_projection.get("phases") or [])
    elif isinstance(roadmap_projection, dict) and isinstance(roadmap_projection.get("nodes"), list):
        roadmap_nodes = list(roadmap_projection.get("nodes") or [])
    else:
        roadmap_nodes = phases_brief
    latest_orders: list[Any] = []
    latest_reports: list[Any] = []
    for phase in phases_brief:
        if not isinstance(phase, Mapping):
            continue
        if phase.get("latest_order"):
            latest_orders.append(phase.get("latest_order"))
        if phase.get("latest_report") or phase.get("report"):
            latest_reports.append(phase.get("latest_report") or phase.get("report"))
    if isinstance(loop_state, dict):
        if not latest_orders and isinstance(loop_state.get("orders"), list):
            latest_orders = list(loop_state.get("orders") or [])[-10:]
        if not latest_reports and isinstance(loop_state.get("reports"), list):
            latest_reports = list(loop_state.get("reports") or [])[-10:]
    latest_orders = strip_panel_secrets(latest_orders)
    latest_reports = strip_panel_secrets(latest_reports)
    recent_events: list[Any] = []
    if isinstance(loop_state, dict) and isinstance(loop_state.get("events"), list):
        recent_events = strip_panel_secrets(loop_state.get("events")[:30])
    deep_collab = strip_panel_secrets(
        {
            "collab_mode": loop_state.get("collab_mode") if isinstance(loop_state, dict) else binding.get("collab_mode"),
            "active_loop_id": loop_state.get("active_loop_id") if isinstance(loop_state, dict) else loop_id,
            "deep_loop_enabled": loop_state.get("deep_loop_enabled") if isinstance(loop_state, dict) else False,
            "writes_paused": loop_state.get("writes_paused") if isinstance(loop_state, dict) else daemon.kill_switch.is_paused(),
            "executor_busy": loop_state.get("executor_busy") if isinstance(loop_state, dict) else False,
            "autonomy": loop_state.get("autonomy") if isinstance(loop_state, dict) else None,
            "plan_review": loop_state.get("plan_review") if isinstance(loop_state, dict) else None,
            "progress": loop_state.get("progress") if isinstance(loop_state, dict) else None,
            "blocking": loop_state.get("blocking") if isinstance(loop_state, dict) else None,
            "phase_authorization": loop_state.get("phase_authorization") if isinstance(loop_state, dict) else None,
        }
    )
    planning_docs = list_planning_docs_for_session(daemon, session)
    return strip_panel_secrets(
        {
            "ok": True,
            "action": "session_detail",
            "advisor_session_id": sid,
            "session_meta": session_meta,
            "session": session_meta,
            "binding": binding,
            "workspace_info": workspace_info,
            "queue_state": _session_queue_payload(daemon, sid),
            "pending_actions": pending_actions,
            "pending_reviews": pending_reviews,
            "task_history": task_history,
            "handoff_history": handoff_history,
            "audit_logs": audit_logs,
            "active_loop": loop_state.get("loop") if isinstance(loop_state, dict) else None,
            "loop_state": loop_state,
            "roadmap_projection": roadmap_projection,
            "roadmap_nodes": roadmap_nodes,
            "latest_orders": latest_orders,
            "latest_reports": latest_reports,
            "decisions": decisions,
            "plan_reviews": {"status": plan_reviews_status, "reviews": plan_reviews},
            "plan_graph": plan_graph,
            "plan_graph_meta": {
                "ok": plan_graph.get("ok"),
                "disabled": plan_graph.get("disabled"),
                "degraded": plan_graph.get("degraded"),
                "summary": plan_graph.get("summary"),
                "struct_hash": plan_graph.get("struct_hash"),
            },
            "planning_docs": planning_docs,
            "recent_events": recent_events,
            "deep_collab": deep_collab,
            "generated_at": _utc_now_iso(),
        }
    )


# ---------------------------------------------------------------------------
# Panel write actions: prepare -> explicit user confirm -> single-use execute
# ---------------------------------------------------------------------------
def _confirmation_state(daemon: Any) -> dict[str, dict[str, Any]]:
    state = getattr(daemon, "_panel_confirmations", None)
    if not isinstance(state, dict):
        state = {}
        setattr(daemon, "_panel_confirmations", state)
    return state


def _prune_confirmations(daemon: Any, now: float) -> None:
    state = _confirmation_state(daemon)
    expired = [key for key, item in state.items() if float(item.get("expires_at") or 0) <= now]
    for key in expired:
        state.pop(key, None)
    while len(state) > _CONFIRM_MAX_ENTRIES:
        oldest = min(state.items(), key=lambda kv: float(kv[1].get("created_at") or 0))
        state.pop(oldest[0], None)


def _canonical_write_action(raw_action: Any) -> str | None:
    action = str(raw_action or "").strip().lower()
    return PANEL_WRITE_ALIASES.get(action)


def _normalize_write_params(action: str, params: Mapping[str, Any]) -> dict[str, Any]:
    if action == "workspace_add" or action == "workspace_remove":
        raw_path = params.get("path")
        if raw_path is None:
            raw_path = params.get("workspace_path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise PanelActionError(400, "INVALID_REQUEST", "path is required")
        return {"path": raw_path.strip()}
    if action == "set_paused_writes":
        raw = params.get("paused")
        if raw is None:
            raw = params.get("paused_writes")
        if isinstance(raw, bool):
            return {"paused": raw}
        if params.get("toggle") is True:
            return {"toggle": True}
        raise PanelActionError(400, "INVALID_REQUEST", "paused must be a bool")
    if action == "bridge_refresh":
        return {}
    raise PanelActionError(403, "APP_ACTION_NOT_ALLOWED", f"panel write action not allowed: {action}")


def _params_digest(action: str, normalized: Mapping[str, Any]) -> str:
    raw = json.dumps(
        {"action": action, "params": dict(normalized)},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _audit_panel_action(
    daemon: Any,
    action: str,
    *,
    detail: Mapping[str, Any] | None = None,
    advisor_session_id: str | None = None,
) -> None:
    try:
        daemon.log(
            daemon._audit_workspace_id(),
            "auth_event",
            f"panel admin: {action}",
            redact_value(
                {
                    "surface": "mcp_app_panel",
                    "action": action,
                    "confirmation": "single_use",
                    **dict(detail or {}),
                }
            ),
            advisor_session_id=advisor_session_id,
        )
    except Exception:
        pass


def panel_prepare_confirmation(daemon: Any, raw_action: Any, params: Any) -> dict[str, Any]:
    if not isinstance(params, Mapping):
        raise PanelActionError(400, "INVALID_REQUEST", "params must be a JSON object")
    if contains_forbidden_panel_key(params):
        raise PanelActionError(403, "APP_ACTION_FORBIDDEN_KEY", "valve/consent/force keys are rejected")
    canonical = _canonical_write_action(raw_action)
    if canonical is None:
        raise PanelActionError(
            403,
            "APP_ACTION_NOT_ALLOWED",
            f"write action '{raw_action}' is not in the panel allowlist",
            allowed_actions=sorted(PANEL_WRITE_ACTIONS),
        )
    normalized = _normalize_write_params(canonical, params)
    digest = _params_digest(canonical, normalized)
    nonce = secrets.token_urlsafe(24)
    now = time.monotonic()
    state = _confirmation_state(daemon)
    state_lock = getattr(daemon, "_panel_confirmations_lock", None)
    if state_lock is None:
        with _STATE_LOCK:
            _prune_confirmations(daemon, now)
            state[nonce] = {
                "action": canonical,
                "digest": digest,
                "created_at": now,
                "expires_at": now + _CONFIRM_TTL_SECONDS,
                "params_preview": normalized,
            }
    else:
        with state_lock:
            _prune_confirmations(daemon, now)
            state[nonce] = {
                "action": canonical,
                "digest": digest,
                "created_at": now,
                "expires_at": now + _CONFIRM_TTL_SECONDS,
                "params_preview": normalized,
            }
    return {
        "ok": True,
        "action": canonical,
        "requested_action": str(raw_action),
        "confirmation_nonce": nonce,
        "expires_in_seconds": int(_CONFIRM_TTL_SECONDS),
        "params_preview": strip_panel_secrets(normalized),
        "requires_second_confirmation": True,
    }


def _panel_bridge_refresh(daemon: Any) -> dict[str, Any]:
    try:
        cache = getattr(daemon, "_agent_bridge_cache", None)
        if isinstance(cache, dict):
            cache.clear()
    except Exception:
        pass
    connected = bool(daemon.ws_hub.has_role("pwa_bridge"))
    pushed = False
    epoch = int(getattr(daemon, "_bridge_epoch", 0) or 0)
    if connected:
        try:
            msg = daemon.build_bridge_ready_message()
            if isinstance(msg, dict):
                epoch = int(msg.get("bridge_epoch") or epoch)
            daemon.ws_hub.publish_to_role("pwa_bridge", msg)
            pushed = True
        except Exception:
            pushed = False
    _audit_panel_action(
        daemon,
        "bridge_refresh",
        detail={"bridge_connected": connected, "pushed": pushed, "bridge_epoch": epoch},
    )
    return {
        "ok": True,
        "action": "bridge_refresh",
        "bridge_connected": connected,
        "bridge_epoch": epoch,
        "pushed": pushed,
        "refreshed_at": _utc_now_iso(),
    }


def panel_execute_confirmation(daemon: Any, raw_action: Any, params: Any) -> dict[str, Any]:
    if not isinstance(params, Mapping):
        raise PanelActionError(400, "INVALID_REQUEST", "params must be a JSON object")
    if contains_forbidden_panel_key(params):
        raise PanelActionError(403, "APP_ACTION_FORBIDDEN_KEY", "valve/consent/force keys are rejected")
    canonical = _canonical_write_action(raw_action)
    if canonical is None:
        raise PanelActionError(
            403,
            "APP_ACTION_NOT_ALLOWED",
            f"write action '{raw_action}' is not in the panel allowlist",
            allowed_actions=sorted(PANEL_WRITE_ACTIONS),
        )
    if params.get("panel_confirmed") is not True:
        raise PanelActionError(
            403,
            "PANEL_CONFIRMATION_REQUIRED",
            "explicit second confirmation in the panel UI is required (panel_confirmed=true)",
        )
    nonce = params.get("confirmation_nonce")
    if not isinstance(nonce, str) or not nonce.strip():
        raise PanelActionError(
            403,
            "PANEL_CONFIRMATION_REQUIRED",
            "confirmation_nonce from prepare_action is required",
        )
    normalized = _normalize_write_params(canonical, params)
    digest = _params_digest(canonical, normalized)
    now = time.monotonic()
    state = _confirmation_state(daemon)
    state_lock = getattr(daemon, "_panel_confirmations_lock", None)
    if state_lock is None:
        with _STATE_LOCK:
            _prune_confirmations(daemon, now)
            entry = state.pop(nonce.strip(), None)
    else:
        with state_lock:
            _prune_confirmations(daemon, now)
            entry = state.pop(nonce.strip(), None)
    if not isinstance(entry, dict):
        raise PanelActionError(
            403,
            "PANEL_CONFIRMATION_INVALID",
            "confirmation nonce is missing, expired, or already used",
        )
    if float(entry.get("expires_at") or 0) <= now:
        raise PanelActionError(403, "PANEL_CONFIRMATION_EXPIRED", "confirmation nonce expired")
    if str(entry.get("action") or "") != canonical or str(entry.get("digest") or "") != digest:
        raise PanelActionError(
            403,
            "PANEL_CONFIRMATION_MISMATCH",
            "confirmation nonce does not match the requested action or parameters",
        )
    try:
        if canonical == "workspace_add":
            path = str(normalized.get("path") or "")
            workspaces = daemon.add_workspace(path, audit_source="mcp_app_panel")
            _audit_panel_action(daemon, canonical, detail={"path": path, "result": "ok"})
            return {
                "ok": True,
                "action": canonical,
                "workspaces": strip_panel_secrets(workspaces),
                "workspace_path": path,
            }
        if canonical == "workspace_remove":
            path = str(normalized.get("path") or "")
            workspaces = daemon.remove_workspace(path)
            _audit_panel_action(daemon, canonical, detail={"path": path, "result": "ok"})
            return {"ok": True, "action": canonical, "workspaces": strip_panel_secrets(workspaces)}
        if canonical == "set_paused_writes":
            if normalized.get("toggle") is True:
                target = not bool(daemon.kill_switch.is_paused())
            else:
                target = bool(normalized.get("paused"))
            result = daemon.set_paused_writes(target)
            paused_out = bool(result) if isinstance(result, bool) else bool(daemon.kill_switch.is_paused())
            _audit_panel_action(daemon, canonical, detail={"paused_writes": paused_out})
            return {
                "ok": True,
                "action": canonical,
                "paused_writes": paused_out,
                "kill_switch": paused_out,
            }
        if canonical == "bridge_refresh":
            return _panel_bridge_refresh(daemon)
    except PanelActionError:
        raise
    except Exception as exc:
        code = str(getattr(exc, "code", "") or "PANEL_ACTION_FAILED")
        msg = str(getattr(exc, "message", "") or exc)
        status = int(getattr(exc, "status_code", 400) or 400)
        _audit_panel_action(daemon, canonical, detail={"result": "error", "error": code})
        raise PanelActionError(status, code, msg) from exc
    raise PanelActionError(403, "APP_ACTION_NOT_ALLOWED", f"panel write action not allowed: {canonical}")


def handle_panel_action(
    daemon: Any,
    action: Any,
    params: Any = None,
) -> dict[str, Any]:
    action_name = str(action or "").strip().lower()
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        raise PanelActionError(400, "INVALID_REQUEST", "params must be a JSON object")
    clean = dict(params)
    if contains_forbidden_panel_key(clean):
        raise PanelActionError(
            403,
            "APP_ACTION_FORBIDDEN_KEY",
            "valve/consent/force keys are not accepted from the MCP App panel",
        )
    if action_name in ("prepare_action", "prepare_panel_action"):
        nested = clean.get("params")
        if nested is None:
            nested = {}
        return panel_prepare_confirmation(daemon, clean.get("action"), nested)
    if action_name in PANEL_WRITE_ACTIONS:
        return panel_execute_confirmation(daemon, action_name, clean)
    if action_name in ("console_summary", "panel_summary", "admin_summary"):
        return console_summary(daemon)
    if action_name in ("session_detail", "get_session_detail"):
        return build_session_detail(daemon, clean.get("advisor_session_id"))
    if action_name in ("planning_doc", "read_planning_doc"):
        return read_session_planning_doc(
            daemon,
            clean.get("advisor_session_id"),
            clean.get("rel_path"),
        )
    if action_name in ("planning_docs", "list_planning_docs"):
        sid = str(clean.get("advisor_session_id") or "").strip()
        if not sid:
            sid = str(getattr(daemon, "get_active_session_id", lambda: None)() or "")
        if not sid:
            raise PanelActionError(400, "INVALID_REQUEST", "advisor_session_id is required")
        session = daemon.db.get_session(sid)
        if not isinstance(session, dict):
            raise PanelActionError(404, "SESSION_NOT_FOUND", f"advisor session not found: {sid}")
        out = list_planning_docs_for_session(daemon, session)
        out["advisor_session_id"] = sid
        return out
    raise PanelActionError(
        403,
        "APP_ACTION_NOT_ALLOWED",
        f"action '{action_name}' is not allowed from the MCP App panel",
    )


def direct_local_guard(params: Any, *, extra_forbidden: Mapping[str, Any] | None = None) -> None:
    """Extra defense-in-depth for direct local panel route bodies."""

    if contains_forbidden_panel_key(params):
        raise PanelActionError(403, "APP_ACTION_FORBIDDEN_KEY", "forbidden bypass key in params")
    if extra_forbidden:
        bad = [k for k in extra_forbidden if k in FORBIDDEN_PANEL_KEYS]
        if bad:
            raise PanelActionError(
                403,
                "APP_ACTION_FORBIDDEN_KEY",
                f"forbidden bypass keys: {', '.join(sorted(bad))}",
            )

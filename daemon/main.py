"""Local daemon: dual-port host, local admin API/console, and bridge backend.

Architecture (SPEC v3.1):
- ``127.0.0.1:<local_port>`` (default 28799): FastAPI admin console + local
  MCP bridge API. Strict ``Host`` validation and Bearer token on ``/api/*``.
  This port is NEVER tunneled.
- ``127.0.0.1:<remote_port>`` (default 28800): built by ``daemon.remote_mcp``
  as an isolated Streamable HTTP MCP app with OAuth 2.1 + PIN.
- Only this process opens SQLite. ``mcp_bridge/server.py`` and the UI talk
  HTTP to the local port.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _PROJECT_ROOT = str(Path(__file__).resolve().parent.parent)
    if _PROJECT_ROOT not in sys.path:
        sys.path.insert(0, _PROJECT_ROOT)

from fastapi import FastAPI, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from daemon.auth import (
    LocalAuthManager,
    WS_AUTH_TIMEOUT_SECONDS,
    default_advisor_home,
    utc_now_iso,
)
from daemon.config import (
    AdvisorConfig,
    ConfigError,
    WorkspaceNotAllowedError,
    compute_workspace_id,
    normalize_workspace_path,
)
from daemon.contracts import (
    PROTOCOL_VERSION,
    OrbState,
    ReviewState,
    VerdictType,
)
from daemon.db import (
    Database,
    DatabaseError,
    DuplicateRecordError,
    OptimisticLockError,
    RecordNotFoundError,
)
from daemon.fork_engine import (
    ForkEngine,
    ForkError,
    InvalidForkPayloadError,
    InvalidGeminiUrlError,
)
from daemon.git_context import GitContextBuilder
from daemon.hook_filter import HookFilter, HookFilterError
from daemon.memory_store import MemoryNotFoundError, MemoryStore, MemoryValidationError
from daemon.redactor import redact_secrets, redact_value
from daemon.remote_auth import (
    OAuthError,
    RemoteAuthManager,
    WritePausedError,
    write_paused_payload,
)
from daemon.snapshot_manager import (
    InvalidPathError,
    PathEscapeError,
    SnapshotError,
    SnapshotManager,
    SymlinkEscapeError,
    entries_from_manifest,
)
from daemon.tunnel_manager import TunnelError, TunnelManager, TunnelNotInstalledError
from daemon.verdict_validator import VerdictValidator


DEFAULT_TTL_CLEANUP_INTERVAL_SECONDS = 3600.0
DEFAULT_TUNNEL_IDLE_CHECK_INTERVAL_SECONDS = 60.0
DAEMON_RESTART_INTERRUPTED_ERROR = "INTERRUPTED_BY_DAEMON_RESTART"


class _WsHub:
    """Thread-safe in-memory fan-out of WS messages from sync daemon workers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_id = 1
        self._subscribers: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = {}

    def subscribe(self, loop: asyncio.AbstractEventLoop) -> tuple[int, asyncio.Queue[dict[str, Any]]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
        with self._lock:
            sub_id = self._next_id
            self._next_id += 1
            self._subscribers[sub_id] = (loop, queue)
        return sub_id, queue

    def unsubscribe(self, sub_id: int) -> None:
        with self._lock:
            self._subscribers.pop(sub_id, None)

    def publish(self, message: dict[str, Any]) -> None:
        with self._lock:
            subscribers = list(self._subscribers.values())
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(_ws_queue_put, queue, message)
            except Exception:
                continue

    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


def _ws_queue_put(queue: "asyncio.Queue[dict[str, Any]]", message: dict[str, Any]) -> None:
    try:
        queue.put_nowait(message)
    except asyncio.QueueFull:
        try:
            queue.get_nowait()
            queue.put_nowait(message)
        except Exception:
            pass


class ApiError(Exception):
    """Explicit JSON API error; never downgraded silently."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str = "",
        **extra: Any,
    ) -> None:
        super().__init__(message or code)
        self.status_code = int(status_code)
        self.code = code
        self.message = message or code
        self.extra = extra

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error": self.code,
            "message": self.message,
        }
        payload.update(self.extra)
        return payload


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PushBody(StrictModel):
    workspace_path: str
    ag_session_id: str
    execution_id: str
    event_id: str
    stage: str
    intent: str = ""
    question: str = ""
    changed_files: list[str] = Field(default_factory=list)


class PullBody(StrictModel):
    workspace_path: str
    ag_session_id: str
    execution_id: str
    task_id: str | None = None


class ReportErrorBody(StrictModel):
    workspace_path: str
    ag_session_id: str
    execution_id: str
    event_id: str
    error_type: str
    error_summary: str
    logs_excerpt: str = ""


class ForkSessionBody(StrictModel):
    workspace_path: str
    source_ag_session_id: str
    target_ag_session_id: str
    handoff_goal: str = ""


class MemoryBody(StrictModel):
    workspace_path: str
    action: str
    category: str | None = None
    title: str | None = None
    content: str | None = None
    mem_id: str | None = None


class StatusBody(StrictModel):
    workspace_path: str
    ag_session_id: str


class PausedBody(StrictModel):
    paused: bool | None = None
    paused_writes: bool | None = None


class WorkspaceAddBody(StrictModel):
    path: str


class WorkspaceRemoveBody(StrictModel):
    path: str | None = None


class BindGeminiBody(StrictModel):
    gemini_chat_url: str


class SealCloudChatBody(StrictModel):
    force: bool = False


class ResetPinBody(StrictModel):
    revoke_tokens: bool = False


class RevokeBody(StrictModel):
    rotate_pin: bool = False


def _require_text(value: Any, field_name: str, *, max_len: int | None = None) -> str:
    if not isinstance(value, str):
        raise ApiError(400, "INVALID_REQUEST", f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ApiError(400, "INVALID_REQUEST", f"{field_name} must be a non-empty string")
    if "\x00" in cleaned:
        raise ApiError(400, "INVALID_REQUEST", f"{field_name} contains a NUL byte")
    if max_len is not None and len(cleaned) > max_len:
        raise ApiError(400, "INVALID_REQUEST", f"{field_name} exceeds {max_len} characters")
    return cleaned


def _parse_json_text(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            return default
    return raw


class AdvisorDaemon:
    """Stateful daemon core shared by the local and remote ASGI apps."""

    def __init__(
        self,
        config: AdvisorConfig,
        *,
        config_path: str | os.PathLike[str] | None = None,
        home_dir: str | os.PathLike[str] | None = None,
        tunnel_manager: TunnelManager | None = None,
        remote_auth: RemoteAuthManager | None = None,
        boot_id: str | None = None,
    ) -> None:
        if not isinstance(config, AdvisorConfig):
            raise TypeError("config must be an AdvisorConfig")
        self.config = config
        self.config_path = Path(config_path).expanduser() if config_path else None
        self.home_dir = Path(home_dir).expanduser() if home_dir is not None else default_advisor_home()
        self.boot_id = boot_id or uuid.uuid4().hex
        self.started_at = utc_now_iso()

        self.db = Database(config.db_path)
        self.snapshot_manager = SnapshotManager(config)
        self.git_context = GitContextBuilder(config, self.snapshot_manager)
        self.memory_store = MemoryStore(self.db, config)
        self.fork_engine = ForkEngine(self.db, self.snapshot_manager, config)
        self.verdict_validator = VerdictValidator(self.db, self.snapshot_manager)
        self.op_lock = threading.RLock()

        self.local_auth = LocalAuthManager(
            home_dir=self.home_dir,
            local_port=config.local_port,
        )
        # Align runtime/auth state with the daemon's WS journal boot id so
        # runtime.json, auth snapshots, WS auth_ok and persisted events agree.
        self.local_auth.boot_id = self.boot_id
        self.local_auth.started_at = self.started_at
        self.remote_auth = remote_auth or RemoteAuthManager(
            initial_paused=config.paused_writes,
            audit_callback=self._audit_auth,
            public_url_provider=self._public_url,
            state_path=self.home_dir / "remote_oauth_state.json",
        )
        self.kill_switch = self.remote_auth.kill_switch
        self.tunnel_manager = tunnel_manager or TunnelManager(
            local_port=config.local_port,
            remote_port=config.remote_port,
            preferred=config.tunnel_provider,
            state_callback=self._on_tunnel_auto_state,
            idle_timeout_minutes=config.tunnel_idle_timeout_minutes,
        )

        self._state_lock = threading.RLock()
        self._started = False
        self._runtime: dict[str, Any] | None = None
        self.hook_filter = HookFilter(self)
        self.ws_hub = _WsHub()
        self._orb_lock = threading.RLock()
        self._last_orb_state: dict[str, str] = {}
        self._active_session_id: str | None = None
        self.ttl_cleanup_interval_seconds = DEFAULT_TTL_CLEANUP_INTERVAL_SECONDS
        self._ttl_stop_event = threading.Event()
        self._ttl_thread: threading.Thread | None = None
        self._last_ttl_cleanup: dict[str, Any] | None = None
        self.tunnel_idle_check_interval_seconds = DEFAULT_TUNNEL_IDLE_CHECK_INTERVAL_SECONDS
        self._tunnel_idle_stop_event = threading.Event()
        self._tunnel_idle_thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def started(self) -> bool:
        return self._started

    @property
    def runtime(self) -> dict[str, Any] | None:
        return self._runtime

    # ------------------------------------------------------------------
    # WebSocket event projection / local UI state helpers
    # ------------------------------------------------------------------
    def get_active_session_id(self) -> str | None:
        with self.op_lock:
            sessions = self.db.list_sessions(include_archived=False)
            if not sessions:
                return None
            if self._active_session_id:
                for session in sessions:
                    if session["advisor_session_id"] == self._active_session_id:
                        return self._active_session_id
            self._active_session_id = sessions[0]["advisor_session_id"]
            return self._active_session_id

    def _latest_journal_seq(self) -> int:
        rows = self.db.list_events(boot_id=self.boot_id, after_seq=0, limit=10000)
        return int(rows[-1]["seq"]) if rows else 0

    def build_auth_ok_message(self) -> dict[str, Any]:
        with self.op_lock:
            sessions = self.list_sessions_payload()["sessions"]
            active_id = self.get_active_session_id()
            active = next(
                (s for s in sessions if s.get("advisor_session_id") == active_id), None
            )
            pending_total = sum(int(s.get("pending_count") or 0) for s in sessions)
            active_pending = int((active or {}).get("pending_count") or 0)
            tunnel = self.tunnel_manager.status()
            return {
                "type": "auth_ok",
                "seq": 0,
                "gemini_session_id": active_id or "",
                "advisor_session_id": active_id,
                "boot_id": self.boot_id,
                "protocol_version": PROTOCOL_VERSION,
                "active_session_id": active_id,
                "active_session": active,
                "sessions_summary": sessions,
                "pending_count": pending_total,
                "background_pending_count": max(0, pending_total - active_pending),
                "tunnel_status": tunnel,
                "default_gem_url": self.config.default_gem_url,
                "ephemeral_chat_mode": self.config.ephemeral_chat_mode,
                "tunnel_idle_timeout_minutes": self.config.tunnel_idle_timeout_minutes,
                "paused_writes": self.kill_switch.is_paused(),
            }

    def build_full_resync_message(self) -> dict[str, Any]:
        with self.op_lock:
            sessions = self.list_sessions_payload()["sessions"]
            pending_tasks = self.list_inbox_payload()["tasks"]
            recent_logs = self.list_audit_logs(limit=100)["logs"]
            active_id = self.get_active_session_id()
            active = next(
                (s for s in sessions if s.get("advisor_session_id") == active_id), None
            )
            pending_total = len(pending_tasks)
            active_pending = int((active or {}).get("pending_count") or 0)
            latest_task = (active or {}).get("latest_task")
            tunnel = self.tunnel_manager.status()
            return {
                "type": "full_resync",
                "seq": self._latest_journal_seq(),
                "gemini_session_id": active_id or "",
                "advisor_session_id": active_id,
                "boot_id": self.boot_id,
                "protocol_version": PROTOCOL_VERSION,
                "active_session_id": active_id,
                "active_session": active,
                "sessions": sessions,
                "sessions_summary": sessions,
                "pending_tasks": pending_tasks,
                "pending": pending_tasks,
                "pending_count": pending_total,
                "background_pending_count": max(0, pending_total - active_pending),
                "tunnel_status": tunnel,
                "recent_logs": recent_logs,
                "latest_verdict": latest_task,
                "default_gem_url": self.config.default_gem_url,
                "ephemeral_chat_mode": self.config.ephemeral_chat_mode,
                "tunnel_idle_timeout_minutes": self.config.tunnel_idle_timeout_minutes,
                "paused_writes": self.kill_switch.is_paused(),
            }

    def _enrich_task_payload(
        self, task_id: str, payload: dict[str, Any], ws_type: str
    ) -> dict[str, Any]:
        try:
            task = self.db.get_task(task_id)
        except Exception:
            return payload
        if task is None:
            return payload
        enriched = dict(payload)
        for key in (
            "task_id",
            "workspace_id",
            "ag_session_id",
            "advisor_session_id",
            "execution_id",
            "event_id",
            "generation",
            "trigger_type",
            "stage",
            "review_state",
            "verdict",
            "snapshot_hash",
            "error_msg",
            "intent",
            "question",
            "user_confirmed",
            "created_at",
            "updated_at",
        ):
            if task.get(key) is not None:
                enriched.setdefault(key, task.get(key))
        if ws_type == "verdict_ready":
            doc = _parse_json_text(task.get("verdict_json"), {})
            if isinstance(doc, dict):
                for key in (
                    "verdict",
                    "summary_one_line",
                    "advice_for_ag",
                    "issues",
                    "user_confirmed",
                    "verdict_source",
                    "validated_at",
                    "cached",
                    "protocol_version",
                ):
                    if key in doc and key not in enriched:
                        enriched[key] = doc[key]
            enriched.setdefault("user_confirmed", bool(task.get("user_confirmed")))
            enriched.setdefault("verdict", task.get("verdict"))
            enriched.setdefault("summary_one_line", "")
            enriched.setdefault("advice_for_ag", "")
            enriched.setdefault("issues", [])
        return enriched

    def _translate_journal_row(self, row: dict[str, Any]) -> dict[str, Any] | None:
        etype = str(row.get("event_type") or "")
        payload_raw = _parse_json_text(row.get("payload_json"), {})
        payload: dict[str, Any] = dict(payload_raw) if isinstance(payload_raw, dict) else {}
        if etype == "hook_ignored":
            return None
        mapping = {
            "task_pushed": "task_created",
            "error_reported": "task_created",
            "task_reading": "task_state_changed",
            "task_stale": "task_state_changed",
            "task_error": "task_state_changed",
            "verdict_submitted": "verdict_ready",
            "fork_snapshot_saved": "fork_snapshot_updated",
            "session_forked": "fork_snapshot_updated",
            "daemon_started": "daemon_started",
        }
        canonical_types = {
            "task_created",
            "task_state_changed",
            "verdict_ready",
            "process_log_appended",
            "orb_state_changed",
            "tunnel_state_changed",
            "session_switched",
            "session_mode_changed",
            "fork_confirmation_needed",
            "fork_snapshot_updated",
        }
        ws_type = mapping.get(etype, etype if etype in canonical_types else None)
        if ws_type is None:
            return None
        if etype == "verdict_submitted":
            if payload.get("accepted") is False:
                ws_type = "task_state_changed"
            else:
                payload.setdefault("verdict_source", "gemini_remote")
                payload.setdefault("accepted", True)
        if etype == "task_stale":
            payload.setdefault("review_state", ReviewState.STALE.value)
            payload.setdefault("verdict", VerdictType.STALE.value)
        if etype == "task_error":
            payload.setdefault("review_state", ReviewState.ERROR.value)
        if etype == "error_reported":
            payload.setdefault("trigger_type", "mcp")
        if ws_type in ("task_created", "task_state_changed", "verdict_ready"):
            task_id = payload.get("task_id")
            if isinstance(task_id, str) and task_id:
                payload = self._enrich_task_payload(task_id, payload, ws_type)
        advisor_sid = (
            row.get("advisor_session_id")
            or payload.get("advisor_session_id")
            or payload.get("gemini_session_id")
        )
        message: dict[str, Any] = {
            "type": ws_type,
            "seq": int(row.get("seq") or 0),
            "gemini_session_id": advisor_sid or "",
            "advisor_session_id": advisor_sid,
            "boot_id": self.boot_id,
            "workspace_id": row.get("workspace_id") or payload.get("workspace_id"),
            "timestamp": row.get("created_at"),
        }
        for key, value in payload.items():
            if key not in message:
                message[key] = value
        message["payload"] = payload
        return message

    def _publish_journal_row(self, row: dict[str, Any], *, allow_orb: bool = True) -> None:
        try:
            message = self._translate_journal_row(row)
            if message is not None:
                self.ws_hub.publish(message)
        except Exception:
            pass
        if not allow_orb:
            return
        if row.get("event_type") in (
            "orb_state_changed",
            "process_log_appended",
            "tunnel_state_changed",
            "daemon_started",
            "hook_ignored",
            "session_mode_changed",
        ):
            return
        try:
            self._maybe_publish_orb_state(row.get("advisor_session_id"))
        except Exception:
            pass

    def _maybe_publish_orb_state(self, session_ref: str | None = None) -> None:
        with self._orb_lock:
            active_id = self.get_active_session_id()
            session_id = session_ref if isinstance(session_ref, str) and session_ref else active_id
            if not session_id:
                return
            session = self.db.get_session(session_id)
            if session is None:
                if active_id is None:
                    return
                session_id = active_id
                session = self.db.get_session(session_id)
            if session is None:
                return
            tasks = self.db.list_tasks(advisor_session_id=session_id, limit=200)
            current_gen = int(session.get("current_generation") or 1)
            relevant = [t for t in tasks if int(t.get("generation") or 0) == current_gen]
            blocked = any(
                (
                    t.get("verdict") == VerdictType.BLOCK.value
                    and t.get("review_state") in (ReviewState.READY.value, ReviewState.STALE.value)
                )
                or t.get("review_state") in (ReviewState.STALE.value, ReviewState.ERROR.value)
                for t in relevant
            )
            if blocked:
                state = OrbState.BLOCKED
            elif any(t.get("review_state") == ReviewState.GEMINI_READING.value for t in relevant):
                state = OrbState.GEMINI_READING
            elif any(t.get("review_state") == ReviewState.PENDING_TRIGGER.value for t in relevant):
                state = OrbState.PENDING_REVIEW
            else:
                state = OrbState.IDLE
            previous = self._last_orb_state.get(session_id)
            if previous == state.value:
                return
            self._last_orb_state[session_id] = state.value
            all_tasks = self.db.list_tasks(limit=1000)
            pending_states = (ReviewState.PENDING_TRIGGER.value, ReviewState.GEMINI_READING.value)
            pending_total = sum(1 for t in all_tasks if t.get("review_state") in pending_states)
            session_pending = sum(1 for t in tasks if t.get("review_state") in pending_states)
            payload = {
                "state": state.value,
                "orb_state": state.value,
                "advisor_session_id": session_id,
                "ag_session_id": session.get("ag_session_id"),
                "active_session_id": active_id,
                "workspace_id": session.get("workspace_id"),
                "pending_count": pending_total,
                "session_pending_count": session_pending,
                "background_pending_count": max(0, pending_total - session_pending),
            }
            event_row = self.db.append_event(
                boot_id=self.boot_id,
                event_type="orb_state_changed",
                payload=redact_value(payload),
                workspace_id=session.get("workspace_id"),
                advisor_session_id=session_id,
            )
            message = self._translate_journal_row(event_row)
            if message is not None:
                self.ws_hub.publish(message)

    def _publish_process_log(self, row: dict[str, Any]) -> None:
        detail = _parse_json_text(row.get("detail_json"), {})
        payload = {
            "log_id": row.get("log_id"),
            "workspace_id": row.get("workspace_id"),
            "advisor_session_id": row.get("advisor_session_id"),
            "task_id": row.get("task_id"),
            "log_type": row.get("log_type"),
            "title": row.get("title"),
            "detail": detail,
            "duration_ms": row.get("duration_ms", 0),
            "created_at": row.get("created_at"),
        }
        journal = self.db.append_event(
            boot_id=self.boot_id,
            event_type="process_log_appended",
            payload=redact_value(payload),
            workspace_id=row.get("workspace_id"),
            advisor_session_id=row.get("advisor_session_id"),
        )
        self._publish_journal_row(journal, allow_orb=False)

    def replay_ws_messages(self, last_seq: int) -> list[dict[str, Any]] | None:
        rows = self.db.list_events(boot_id=self.boot_id, after_seq=last_seq, limit=1001)
        if len(rows) > 1000:
            return None
        messages: list[dict[str, Any]] = []
        for row in rows:
            message = self._translate_journal_row(row)
            if message is not None:
                messages.append(message)
        return messages

    def handle_ws_command(self, payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return {
                "type": "error",
                "seq": 0,
                "gemini_session_id": "",
                "error": "INVALID_COMMAND",
            }
        ctype = payload.get("type")
        if ctype == "switch_session":
            ref = payload.get("advisor_session_id") or payload.get("ag_session_id") or payload.get("gemini_session_id")
            if not isinstance(ref, str) or not ref.strip():
                return {
                    "type": "error",
                    "seq": 0,
                    "gemini_session_id": "",
                    "error": "INVALID_REQUEST",
                }
            with self.op_lock:
                session = self.db.get_session(ref.strip()) or self.db.get_session_by_ag(ref.strip())
                if session is None:
                    return {
                        "type": "error",
                        "seq": 0,
                        "gemini_session_id": "",
                        "error": "SESSION_NOT_FOUND",
                    }
                self._active_session_id = session["advisor_session_id"]
                self.emit_event(
                    "session_switched",
                    {
                        "advisor_session_id": session["advisor_session_id"],
                        "ag_session_id": session["ag_session_id"],
                        "gemini_chat_url": session.get("gemini_chat_url"),
                        "active_session_id": session["advisor_session_id"],
                    },
                    workspace_id=session.get("workspace_id"),
                    advisor_session_id=session["advisor_session_id"],
                )
            return None
        if ctype == "set_auto_submit_mode":
            ref = payload.get("advisor_session_id") or payload.get("ag_session_id") or payload.get("gemini_session_id")
            mode = payload.get("mode") or payload.get("auto_submit_mode")
            if not isinstance(ref, str) or not isinstance(mode, str):
                return {
                    "type": "error",
                    "seq": 0,
                    "gemini_session_id": "",
                    "error": "INVALID_REQUEST",
                }
            try:
                self.hook_filter.set_auto_submit_mode(ref, mode)
            except HookFilterError as exc:
                return {
                    "type": "error",
                    "seq": 0,
                    "gemini_session_id": "",
                    "error": exc.code,
                    "message": exc.message,
                }
            return None
        if ctype == "request_full_resync":
            return self.build_full_resync_message()
        return {
            "type": "error",
            "seq": 0,
            "gemini_session_id": "",
            "error": "UNKNOWN_COMMAND",
        }

    # ------------------------------------------------------------------
    # Startup recovery / TTL maintenance
    # ------------------------------------------------------------------
    def recover_hanging_tasks(self) -> dict[str, Any]:
        """Mark interrupted in-flight reads as ERROR while preserving pending tasks."""
        with self.op_lock:
            reading_tasks = self.db.list_tasks(
                review_state=ReviewState.GEMINI_READING, limit=10000
            )
            recovered_ids: list[str] = []
            for task in reading_tasks:
                task_id = task["task_id"]
                workspace_id = task.get("workspace_id") or self._audit_workspace_id()
                advisor_session_id = task.get("advisor_session_id")
                self.db.update_task(
                    task_id,
                    review_state=ReviewState.ERROR,
                    verdict=VerdictType.ERROR,
                    verdict_json=None,
                    user_confirmed=0,
                    error_msg=DAEMON_RESTART_INTERRUPTED_ERROR,
                )
                self.emit_event(
                    "task_error",
                    {
                        "task_id": task_id,
                        "review_state": ReviewState.ERROR.value,
                        "verdict": VerdictType.ERROR.value,
                        "error_msg": DAEMON_RESTART_INTERRUPTED_ERROR,
                        "reason": "daemon_restart_interrupted_reading",
                    },
                    workspace_id=workspace_id,
                    advisor_session_id=advisor_session_id,
                )
                self.log(
                    workspace_id,
                    "stale_check",
                    "task marked ERROR after daemon restart",
                    {
                        "task_id": task_id,
                        "error_msg": DAEMON_RESTART_INTERRUPTED_ERROR,
                        "reason": "daemon_restart_interrupted_reading",
                    },
                    advisor_session_id=advisor_session_id,
                    task_id=task_id,
                )
                recovered_ids.append(task_id)
            pending_count = len(
                self.db.list_tasks(
                    review_state=ReviewState.PENDING_TRIGGER, limit=10000
                )
            )
            if recovered_ids:
                self.log(
                    self._audit_workspace_id(),
                    "stale_check",
                    "startup recovered hanging tasks",
                    {
                        "recovered_count": len(recovered_ids),
                        "recovered_task_ids": recovered_ids,
                        "preserved_pending_count": pending_count,
                        "error_msg": DAEMON_RESTART_INTERRUPTED_ERROR,
                    },
                )
            return {
                "ok": True,
                "recovered_count": len(recovered_ids),
                "recovered_task_ids": recovered_ids,
                "preserved_pending_count": pending_count,
                "error_msg": DAEMON_RESTART_INTERRUPTED_ERROR,
            }

    def _purge_old_event_journal(self, cutoff_iso: str) -> int:
        """Delete expired event_journal raw payload rows using the daemon DB lock."""
        lock = getattr(self.db, "_lock", None)
        conn = getattr(self.db, "_conn", None)
        if lock is None or conn is None:
            return 0
        with lock:
            if bool(getattr(self.db, "_closed", False)):
                return 0
            with conn:
                cur = conn.execute(
                    "DELETE FROM event_journal WHERE created_at < ?",
                    (cutoff_iso,),
                )
                return max(0, int(cur.rowcount or 0))

    def cleanup_logs(self, *, write_audit_log: bool = True) -> dict[str, Any]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=self.config.log_ttl_days)).isoformat()
        with self.op_lock:
            deleted = self.db.delete_logs_older_than(cutoff)
            deleted_events = self._purge_old_event_journal(cutoff)
            if write_audit_log:
                self.log(
                    self._audit_workspace_id(),
                    "auth_event",
                    "expired logs cleaned",
                    {
                        "cutoff": cutoff,
                        "deleted_count": deleted,
                        "deleted_events_count": deleted_events,
                        "log_ttl_days": self.config.log_ttl_days,
                    },
                )
            result = {
                "ok": True,
                "deleted_count": deleted,
                "deleted_events_count": deleted_events,
                "cutoff": cutoff,
                "log_ttl_days": self.config.log_ttl_days,
            }
            self._last_ttl_cleanup = dict(result)
            return result

    def _run_scheduled_ttl_cleanup(self) -> dict[str, Any]:
        result = self.cleanup_logs(write_audit_log=False)
        if int(result.get("deleted_count") or 0) > 0 or int(
            result.get("deleted_events_count") or 0
        ) > 0:
            try:
                self.log(
                    self._audit_workspace_id(),
                    "auth_event",
                    "expired logs cleaned",
                    {
                        "cutoff": result.get("cutoff"),
                        "deleted_count": result.get("deleted_count"),
                        "deleted_events_count": result.get("deleted_events_count"),
                        "log_ttl_days": self.config.log_ttl_days,
                    },
                )
            except Exception:
                pass
        return result

    def _start_ttl_cleanup_thread(self) -> None:
        if self._ttl_thread is not None and self._ttl_thread.is_alive():
            return
        self._ttl_stop_event.clear()
        self._ttl_thread = threading.Thread(
            target=self._ttl_cleanup_loop,
            name="advisor-ttl-cleanup",
            daemon=True,
        )
        self._ttl_thread.start()

    def _stop_ttl_cleanup_thread(self) -> None:
        self._ttl_stop_event.set()
        thread = self._ttl_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._ttl_thread = None

    def _ttl_cleanup_loop(self) -> None:
        while not self._ttl_stop_event.is_set():
            raw_interval = self.ttl_cleanup_interval_seconds
            if isinstance(raw_interval, bool):
                raw_interval = DEFAULT_TTL_CLEANUP_INTERVAL_SECONDS
            try:
                interval = max(0.05, float(raw_interval))
            except (TypeError, ValueError):
                interval = DEFAULT_TTL_CLEANUP_INTERVAL_SECONDS
            if self._ttl_stop_event.wait(interval):
                break
            try:
                self._run_scheduled_ttl_cleanup()
            except Exception as exc:
                try:
                    self._audit_auth(
                        "ttl_cleanup_failed", {"error": type(exc).__name__}
                    )
                except Exception:
                    pass

    def _start_tunnel_idle_watcher(self) -> None:
        timeout_minutes = int(getattr(self.config, "tunnel_idle_timeout_minutes", 0) or 0)
        if timeout_minutes <= 0:
            return
        if self._tunnel_idle_thread is not None and self._tunnel_idle_thread.is_alive():
            return
        self._tunnel_idle_stop_event.clear()
        self._tunnel_idle_thread = threading.Thread(
            target=self._tunnel_idle_loop,
            name="advisor-tunnel-idle-watch",
            daemon=True,
        )
        self._tunnel_idle_thread.start()

    def _stop_tunnel_idle_watcher(self) -> None:
        self._tunnel_idle_stop_event.set()
        thread = self._tunnel_idle_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._tunnel_idle_thread = None

    def _tunnel_idle_loop(self) -> None:
        while not self._tunnel_idle_stop_event.is_set():
            raw_interval = self.tunnel_idle_check_interval_seconds
            if isinstance(raw_interval, bool):
                raw_interval = DEFAULT_TUNNEL_IDLE_CHECK_INTERVAL_SECONDS
            try:
                interval = max(0.01, float(raw_interval))
            except (TypeError, ValueError):
                interval = DEFAULT_TUNNEL_IDLE_CHECK_INTERVAL_SECONDS
            if self._tunnel_idle_stop_event.wait(interval):
                break
            try:
                self.run_tunnel_idle_check()
            except Exception:
                pass

    def record_remote_activity(self) -> None:
        """Refresh remote MCP idle activity after a valid authenticated request."""

        marker = getattr(self.tunnel_manager, "mark_remote_activity", None)
        if not callable(marker):
            return
        try:
            marker()
        except Exception:
            pass

    def _tunnel_idle_expired(self, *, now: float | None = None) -> bool:
        timeout_minutes = int(getattr(self.config, "tunnel_idle_timeout_minutes", 0) or 0)
        if timeout_minutes <= 0:
            return False
        checker = getattr(self.tunnel_manager, "idle_timed_out", None)
        if callable(checker):
            try:
                if now is None:
                    return bool(checker())
                return bool(checker(now=now))
            except TypeError:
                return bool(checker())
        try:
            status = self.tunnel_manager.status()
        except Exception:
            return False
        if not status.get("running"):
            return False
        remaining = status.get("idle_remaining_seconds")
        if remaining is not None:
            try:
                return float(remaining) <= 0.0
            except (TypeError, ValueError):
                return False
        last_at = status.get("last_remote_activity_at")
        if not isinstance(last_at, str) or not last_at:
            return False
        try:
            parsed = datetime.fromisoformat(last_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            now_epoch = time.time() if now is None else float(now)
            return (now_epoch - parsed.timestamp()) >= timeout_minutes * 60.0
        except Exception:
            return False

    def run_tunnel_idle_check(self, *, now: float | None = None) -> bool:
        with self.op_lock:
            timeout_minutes = int(getattr(self.config, "tunnel_idle_timeout_minutes", 0) or 0)
            if timeout_minutes <= 0:
                return False
            try:
                before = self.tunnel_manager.status()
            except Exception:
                return False
            if not before.get("running"):
                return False
            if not self._tunnel_idle_expired(now=now):
                return False
            try:
                stopped = self.tunnel_manager.stop()
            except Exception as exc:
                try:
                    self.log(
                        self._audit_workspace_id(),
                        "remote_call",
                        "tunnel_idle_auto_close_failed",
                        {
                            "error": str(exc)[:300],
                            "idle_timeout_minutes": timeout_minutes,
                            "remote_port": self.config.remote_port,
                        },
                    )
                except Exception:
                    pass
                return False
            stopped_dict = stopped if isinstance(stopped, dict) else {}
            last_activity = before.get("last_remote_activity_at")
            try:
                self.log(
                    self._audit_workspace_id(),
                    "remote_call",
                    "tunnel_idle_auto_closed",
                    {
                        "provider": before.get("provider"),
                        "public_url": before.get("public_url"),
                        "remote_port": self.config.remote_port,
                        "idle_timeout_minutes": timeout_minutes,
                        "last_remote_activity_at": last_activity,
                        "tunneled_local_port": False,
                    },
                )
            except Exception:
                pass
            self.emit_event(
                "tunnel_state_changed",
                {
                    "status": "stopped",
                    "running": False,
                    "provider": stopped_dict.get("provider"),
                    "public_url": None,
                    "remote_port": self.config.remote_port,
                    "remote_mcp_url": None,
                    "auto_closed": True,
                    "reason": "idle_timeout",
                    "idle_timeout_minutes": timeout_minutes,
                    "last_remote_activity_at": last_activity,
                },
            )
            return True

    def startup(self) -> dict[str, Any]:
        with self._state_lock:
            if self._started:
                return self._runtime or {}
            try:
                self.local_auth.acquire_lock()
                self._runtime = self.local_auth.write_runtime(
                    remote_port=self.config.remote_port
                )
                self.db.append_event(
                    boot_id=self.boot_id,
                    event_type="daemon_started",
                    payload={
                        "pid": os.getpid(),
                        "local_port": self.config.local_port,
                        "remote_port": self.config.remote_port,
                    },
                )
                self.recover_hanging_tasks()
                try:
                    self._run_scheduled_ttl_cleanup()
                except Exception:
                    pass
                self._start_ttl_cleanup_thread()
                self._start_tunnel_idle_watcher()
                self._started = True
                return self._runtime
            except Exception:
                self._stop_tunnel_idle_watcher()
                self._stop_ttl_cleanup_thread()
                try:
                    self.local_auth.cleanup()
                finally:
                    try:
                        self.db.close()
                    except Exception:
                        pass
                raise

    def shutdown(self) -> None:
        with self._state_lock:
            self._stop_tunnel_idle_watcher()
            self._stop_ttl_cleanup_thread()
            if not self._started and not self.local_auth.lock_acquired:
                return
            tunnel_error: Exception | None = None
            try:
                status = self.tunnel_manager.status()
                if status.get("running"):
                    try:
                        self.tunnel_manager.stop()
                    except Exception as exc:
                        tunnel_error = exc
            finally:
                try:
                    self.local_auth.cleanup()
                finally:
                    try:
                        self.db.close()
                    except Exception:
                        pass
                    self._started = False
                    self._runtime = None
            if tunnel_error is not None:
                raise tunnel_error

    # ------------------------------------------------------------------
    # Audit / event helpers
    # ------------------------------------------------------------------
    def _audit_workspace_id(self) -> str:
        if self.config.allowed_workspaces:
            try:
                return compute_workspace_id(self.config.allowed_workspaces[0])
            except Exception:
                pass
        return "workspace_unknown"

    def _audit_auth(self, event: str, detail: dict[str, Any]) -> None:
        try:
            self.log(
                self._audit_workspace_id(),
                "auth_event",
                f"auth: {event}",
                detail,
            )
        except Exception:
            pass

    def _public_url(self) -> str | None:
        try:
            status = self.tunnel_manager.status()
        except Exception:
            return None
        if status.get("running") and status.get("public_url"):
            return str(status["public_url"])
        return None

    def log(
        self,
        workspace_id: str,
        log_type: str,
        title: str,
        detail: Any = None,
        *,
        advisor_session_id: str | None = None,
        task_id: str | None = None,
        duration_ms: int = 0,
    ) -> dict[str, Any]:
        safe_detail = redact_value(detail if detail is not None else {})
        row = self.db.add_log(
            workspace_id=workspace_id,
            advisor_session_id=advisor_session_id,
            task_id=task_id,
            log_type=log_type,
            title=redact_secrets(str(title))[:500],
            detail=safe_detail,
            duration_ms=max(0, int(duration_ms)),
        )
        try:
            self._publish_process_log(row)
        except Exception:
            pass
        return row

    def emit_event(
        self,
        event_type: str,
        payload: Any = None,
        *,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
    ) -> None:
        row = self.db.append_event(
            boot_id=self.boot_id,
            event_type=event_type,
            payload=redact_value(payload if payload is not None else {}),
            workspace_id=workspace_id,
            advisor_session_id=advisor_session_id,
        )
        self._publish_journal_row(row)

    # ------------------------------------------------------------------
    # Config updates (in-memory identity preserved + optional persistence)
    # ------------------------------------------------------------------
    def _persist_validated_config(self, validated: AdvisorConfig) -> None:
        if self.config_path is None:
            return
        data = validated.model_dump()
        encoded = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        tmp_path = self.config_path.with_name(self.config_path.name + ".tmp")
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(encoded, encoding="utf-8")
            os.replace(tmp_path, self.config_path)
        except OSError as exc:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise ApiError(500, "CONFIG_WRITE_FAILED", f"failed to update config: {exc}") from exc

    def _apply_config_changes(self, **changes: Any) -> AdvisorConfig:
        data = self.config.model_dump()
        data.update(changes)
        try:
            validated = AdvisorConfig.model_validate(data)
        except ValidationError as exc:
            raise ApiError(400, "CONFIG_INVALID", str(exc)) from exc
        self._persist_validated_config(validated)
        for key in changes:
            setattr(self.config, key, getattr(validated, key))
        return validated

    def set_paused_writes(self, paused: bool) -> bool:
        if not isinstance(paused, bool):
            raise ApiError(400, "INVALID_REQUEST", "paused must be a bool")
        with self.op_lock:
            self._apply_config_changes(paused_writes=paused)
            self.kill_switch.set_paused(paused)
            self.log(
                self._audit_workspace_id(),
                "auth_event",
                "kill switch updated",
                {"paused_writes": paused},
            )
            return paused

    def workspaces_payload(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for path in self.config.allowed_workspaces:
            item: dict[str, Any] = {
                "path": path,
                "exists": os.path.isdir(path),
            }
            try:
                item["workspace_id"] = compute_workspace_id(path)
            except Exception:
                item["workspace_id"] = None
            result.append(item)
        return result

    def add_workspace(self, raw_path: str) -> list[dict[str, Any]]:
        raw = _require_text(raw_path, "path", max_len=2048)
        expanded = os.path.expanduser(raw)
        if not os.path.isabs(expanded):
            raise ApiError(400, "WORKSPACE_PATH_NOT_ABSOLUTE", "workspace path must be absolute")
        normalized = normalize_workspace_path(expanded)
        if not os.path.isdir(normalized):
            raise ApiError(400, "WORKSPACE_NOT_FOUND", f"workspace is not an existing directory: {normalized}")
        with self.op_lock:
            existing_keys = {os.path.normcase(p) for p in self.config.allowed_workspaces}
            if os.path.normcase(normalized) in existing_keys:
                raise ApiError(409, "WORKSPACE_EXISTS", "workspace is already in allowed_workspaces")
            new_list = list(self.config.allowed_workspaces) + [normalized]
            validated = self._apply_config_changes(allowed_workspaces=new_list)
            self.config.allowed_workspaces = list(validated.allowed_workspaces)
            self.log(
                self._audit_workspace_id(),
                "auth_event",
                "workspace added to whitelist",
                {"workspace_path": normalized},
            )
            return self.workspaces_payload()

    def remove_workspace(self, raw_path: str | None) -> list[dict[str, Any]]:
        raw = _require_text(raw_path, "path", max_len=2048)
        expanded = os.path.expanduser(raw)
        try:
            candidate = normalize_workspace_path(expanded)
        except Exception:
            candidate = os.path.abspath(expanded)
        candidate_key = os.path.normcase(candidate)
        with self.op_lock:
            current = list(self.config.allowed_workspaces)
            matched = [p for p in current if os.path.normcase(p) == candidate_key]
            if not matched:
                raise ApiError(404, "WORKSPACE_NOT_FOUND", "workspace is not in allowed_workspaces")
            if len(current) <= 1:
                raise ApiError(400, "CANNOT_REMOVE_LAST_WORKSPACE", "at least one allowed workspace is required")
            removed = matched[0]
            new_list = [p for p in current if os.path.normcase(p) != candidate_key]
            validated = self._apply_config_changes(allowed_workspaces=new_list)
            self.config.allowed_workspaces = list(validated.allowed_workspaces)
            self.log(
                self._audit_workspace_id(),
                "auth_event",
                "workspace removed from whitelist",
                {"workspace_path": removed},
            )
            return self.workspaces_payload()

    # ------------------------------------------------------------------
    # Status / console payloads
    # ------------------------------------------------------------------
    def get_status(self) -> dict[str, Any]:
        with self.op_lock:
            tunnel_status = self.tunnel_manager.status()
            pending = len(self.db.list_tasks(review_state=ReviewState.PENDING_TRIGGER, limit=1000))
            reading = len(self.db.list_tasks(review_state=ReviewState.GEMINI_READING, limit=1000))
            sessions_count = len(self.db.list_sessions(include_archived=False))
            public_url = tunnel_status.get("public_url") if tunnel_status.get("running") else None
            return {
                "ok": True,
                "daemon": {
                    "running": bool(self._started),
                    "boot_id": self.boot_id,
                    "pid": os.getpid(),
                    "started_at": self.started_at,
                    "local_port": self.config.local_port,
                    "remote_port": self.config.remote_port,
                    "local_base_url": f"http://127.0.0.1:{self.config.local_port}",
                },
                "tunnel": tunnel_status,
                "remote_mcp_url": f"{public_url}/mcp" if public_url else None,
                "remote_local_mcp_url": f"http://127.0.0.1:{self.config.remote_port}/mcp",
                "default_gem_url": self.config.default_gem_url,
                "ephemeral_chat_mode": self.config.ephemeral_chat_mode,
                "tunnel_idle_timeout_minutes": self.config.tunnel_idle_timeout_minutes,
                "paused_writes": self.kill_switch.is_paused(),
                "pin": self.remote_auth.get_pin(),
                "workspaces": self.workspaces_payload(),
                "pending_count": pending + reading,
                "pending_trigger_count": pending,
                "gemini_reading_count": reading,
                "sessions_count": sessions_count,
                "active_tokens": self.remote_auth.active_token_count(),
                "registered_clients": self.remote_auth.registered_client_count(),
                "ws_auth_timeout_seconds": WS_AUTH_TIMEOUT_SECONDS,
            }

    def _enrich_fork_snapshot(self, row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        payload = _parse_json_text(row.get("inherited_payload_json"), {})
        if not isinstance(payload, dict):
            payload = {}
        payload = redact_value(payload)
        return {
            "snapshot_id": row.get("snapshot_id"),
            "workspace_id": row.get("workspace_id"),
            "source_ag_session_id": row.get("source_ag_session_id"),
            "target_ag_session_id": row.get("target_ag_session_id"),
            "source_type": row.get("source_type"),
            "created_at": row.get("created_at"),
            "payload": payload,
        }

    def list_sessions_payload(self) -> dict[str, Any]:
        with self.op_lock:
            sessions = self.db.list_sessions(include_archived=False)
            output: list[dict[str, Any]] = []
            for session in sessions:
                advisor_sid = session["advisor_session_id"]
                tasks = self.db.list_tasks(advisor_session_id=advisor_sid, limit=200)
                latest_task = tasks[0] if tasks else None
                pending_count = sum(
                    1
                    for t in tasks
                    if t["review_state"] in (ReviewState.PENDING_TRIGGER.value, ReviewState.GEMINI_READING.value)
                )
                latest_hash = latest_task["snapshot_hash"] if latest_task else None
                current_gen = int(session["current_generation"])
                valid_pass_task = None
                if latest_hash:
                    for t in tasks:
                        if (
                            t["review_state"] == ReviewState.READY.value
                            and t["verdict"] == VerdictType.PASS.value
                            and int(t["generation"]) == current_gen
                            and t["snapshot_hash"] == latest_hash
                            and int(t["user_confirmed"]) == 1
                        ):
                            valid_pass_task = t
                            break
                fork_row = None
                if session.get("fork_snapshot_id"):
                    fork_row = self.db.get_fork_snapshot(session["fork_snapshot_id"])
                summary_task = None
                if latest_task:
                    summary_task = {
                        "task_id": latest_task["task_id"],
                        "generation": int(latest_task["generation"]),
                        "stage": latest_task["stage"],
                        "snapshot_hash": latest_task["snapshot_hash"],
                        "review_state": latest_task["review_state"],
                        "verdict": latest_task["verdict"],
                        "user_confirmed": bool(latest_task["user_confirmed"]),
                        "created_at": latest_task["created_at"],
                        "updated_at": latest_task["updated_at"],
                        "error_msg": latest_task["error_msg"],
                        "intent": redact_secrets(latest_task["intent"] or "")[:400],
                        "question": redact_secrets(latest_task["question"] or "")[:400],
                    }
                output.append(
                    {
                        "advisor_session_id": advisor_sid,
                        "ag_session_id": session["ag_session_id"],
                        "workspace_id": session["workspace_id"],
                        "workspace_path": session["workspace_path"],
                        "title": session["title"],
                        "gemini_chat_url": session.get("gemini_chat_url"),
                        "parent_ag_session_id": session.get("parent_ag_session_id"),
                        "fork_snapshot_id": session.get("fork_snapshot_id"),
                        "current_generation": current_gen,
                        "auto_submit_mode": session.get("auto_submit_mode"),
                        "observed_exec_state": session.get("observed_exec_state"),
                        "version": session.get("version"),
                        "created_at": session.get("created_at"),
                        "updated_at": session.get("updated_at"),
                        "pending_count": pending_count,
                        "latest_task": summary_task,
                        "latest_snapshot_hash": latest_hash,
                        "has_valid_pass": bool(valid_pass_task),
                        "valid_pass_task_id": valid_pass_task["task_id"] if valid_pass_task else None,
                        "fork_snapshot": self._enrich_fork_snapshot(fork_row),
                    }
                )
            return {"ok": True, "sessions": output, "count": len(output)}

    def list_inbox_payload(self) -> dict[str, Any]:
        with self.op_lock:
            all_tasks = self.db.list_tasks(limit=500)
            sessions = {}
            items: list[dict[str, Any]] = []
            for task in all_tasks:
                if task["review_state"] not in (
                    ReviewState.PENDING_TRIGGER.value,
                    ReviewState.GEMINI_READING.value,
                ):
                    continue
                advisor_sid = task["advisor_session_id"]
                if advisor_sid not in sessions:
                    sessions[advisor_sid] = self.db.get_session(advisor_sid)
                session = sessions[advisor_sid]
                items.append(
                    {
                        "task_id": task["task_id"],
                        "advisor_session_id": advisor_sid,
                        "workspace_id": task["workspace_id"],
                        "workspace_path": session["workspace_path"] if session else None,
                        "ag_session_id": task["ag_session_id"],
                        "gemini_chat_url": session.get("gemini_chat_url") if session else None,
                        "execution_id": task["execution_id"],
                        "event_id": task["event_id"],
                        "generation": int(task["generation"]),
                        "stage": task["stage"],
                        "trigger_type": task["trigger_type"],
                        "review_state": task["review_state"],
                        "snapshot_hash": task["snapshot_hash"],
                        "intent": redact_secrets(task["intent"] or "")[:800],
                        "question": redact_secrets(task["question"] or "")[:800],
                        "created_at": task["created_at"],
                        "updated_at": task["updated_at"],
                    }
                )
            return {"ok": True, "tasks": items, "count": len(items)}

    def bind_gemini_url(self, advisor_session_id: str, gemini_chat_url: str) -> dict[str, Any]:
        session = self.db.get_session(advisor_session_id)
        if session is None:
            raise ApiError(404, "SESSION_NOT_FOUND", f"session not found: {advisor_session_id}")
        with self.op_lock:
            try:
                updated = self.fork_engine.bind_gemini_chat_url(
                    session["ag_session_id"],
                    gemini_chat_url,
                    expected_version=int(session["version"]),
                )
            except InvalidGeminiUrlError as exc:
                raise ApiError(400, "INVALID_GEMINI_URL", str(exc)) from exc
            except OptimisticLockError as exc:
                raise ApiError(409, "SESSION_VERSION_CONFLICT", str(exc)) from exc
            except RecordNotFoundError as exc:
                raise ApiError(404, "SESSION_NOT_FOUND", str(exc)) from exc
            self.log(
                session["workspace_id"],
                "auth_event",
                "gemini_chat_url bound",
                {"advisor_session_id": advisor_session_id, "gemini_chat_url": updated.get("gemini_chat_url")},
                advisor_session_id=advisor_session_id,
            )
            return {"ok": True, "session": updated}

    def seal_cloud_chat(self, advisor_session_id: str, *, force: bool = False) -> dict[str, Any]:
        """Verify a persisted snapshot exists, then clear the cloud chat binding."""

        with self.op_lock:
            session = self.db.get_session(advisor_session_id)
            if session is None:
                raise ApiError(404, "SESSION_NOT_FOUND", f"session not found: {advisor_session_id}")
            latest_snapshot = None
            try:
                latest_snapshot = self.fork_engine.get_latest_curated_snapshot_for_workspace(
                    session["workspace_id"]
                )
            except Exception:
                latest_snapshot = None
            if latest_snapshot is None and not bool(force):
                raise ApiError(
                    409,
                    "SNAPSHOT_NOT_SAVED",
                    "请先让 Gemini 执行「封存」保存六要素快照，再重置云端对话绑定",
                    error_code="SNAPSHOT_NOT_SAVED",
                )
            try:
                updated = self.db.update_session_fields(
                    advisor_session_id,
                    expected_version=int(session["version"]),
                    gemini_chat_url=None,
                    current_generation=int(session["current_generation"]) + 1,
                )
            except OptimisticLockError as exc:
                raise ApiError(409, "SESSION_VERSION_CONFLICT", str(exc)) from exc
            except RecordNotFoundError as exc:
                raise ApiError(404, "SESSION_NOT_FOUND", str(exc)) from exc
            self.log(
                session["workspace_id"],
                "auth_event",
                "cloud chat sealed and reset",
                {
                    "advisor_session_id": advisor_session_id,
                    "snapshot_id": latest_snapshot.get("snapshot_id") if latest_snapshot else None,
                    "forced": bool(force),
                    "previous_generation": int(session["current_generation"]),
                    "current_generation": int(updated["current_generation"]),
                },
                advisor_session_id=advisor_session_id,
            )
            return {"ok": True, "safe_to_delete_cloud_chat": True}

    # ------------------------------------------------------------------
    # Tunnel / audit admin actions
    # ------------------------------------------------------------------
    def _on_tunnel_auto_state(self, status: dict[str, Any]) -> None:
        try:
            running = bool(status.get("running"))
            public_url = status.get("public_url") if running else None
            remote_port = status.get("remote_port") or self.config.remote_port
            provider = status.get("provider") if running else None
            proxy = status.get("proxy")
            error = status.get("last_error") if not running else None
            payload = {
                "status": "running" if running else "stopped",
                "running": running,
                "provider": provider,
                "public_url": public_url,
                "remote_port": remote_port,
                "remote_mcp_url": f"{public_url}/mcp" if public_url else None,
                "proxy": proxy,
                "auto_restarted": True,
                "error": error,
            }
            try:
                self.log(
                    self._audit_workspace_id(),
                    "remote_call",
                    "tunnel auto-restarted after proxy change"
                    if running
                    else "tunnel proxy auto-follow failed",
                    {
                        "provider": provider,
                        "public_url": public_url,
                        "remote_port": remote_port,
                        "proxy": proxy,
                        "error": error,
                        "tunneled_local_port": False,
                    },
                )
            except Exception:
                pass
            self.emit_event("tunnel_state_changed", payload)
        except Exception:
            pass

    def start_tunnel(self) -> dict[str, Any]:
        with self.op_lock:
            try:
                status = self.tunnel_manager.start()
            except TunnelNotInstalledError as exc:
                raise ApiError(503, exc.code, str(exc)) from exc
            except TunnelError as exc:
                raise ApiError(502, exc.code, str(exc)) from exc
            self.log(
                self._audit_workspace_id(),
                "remote_call",
                "tunnel started",
                {
                    "provider": status.get("provider"),
                    "public_url": status.get("public_url"),
                    "remote_port": status.get("remote_port"),
                    "tunneled_local_port": False,
                },
            )
            self.emit_event(
                "tunnel_state_changed",
                {
                    "status": "running" if status.get("running") else "stopped",
                    "running": bool(status.get("running")),
                    "provider": status.get("provider"),
                    "public_url": status.get("public_url"),
                    "remote_port": status.get("remote_port"),
                    "remote_mcp_url": f"{status['public_url']}/mcp" if status.get("public_url") else None,
                },
            )
            return {
                "ok": True,
                "tunnel": status,
                "remote_mcp_url": f"{status['public_url']}/mcp" if status.get("public_url") else None,
            }

    def stop_tunnel(self) -> dict[str, Any]:
        with self.op_lock:
            try:
                status = self.tunnel_manager.stop()
            except TunnelError as exc:
                raise ApiError(502, exc.code, str(exc)) from exc
            self.log(
                self._audit_workspace_id(),
                "remote_call",
                "tunnel stopped",
                {"remote_port": self.config.remote_port},
            )
            self.emit_event(
                "tunnel_state_changed",
                {
                    "status": "stopped",
                    "running": False,
                    "provider": status.get("provider") if isinstance(status, dict) else None,
                    "public_url": None,
                    "remote_port": self.config.remote_port,
                    "remote_mcp_url": None,
                },
            )
            return {"ok": True, "tunnel": status, "remote_mcp_url": None}

    def list_audit_logs(
        self,
        *,
        limit: int = 200,
        log_type: str | None = None,
        workspace_id: str | None = None,
        task_id: str | None = None,
        advisor_session_id: str | None = None,
    ) -> dict[str, Any]:
        clamped = max(1, min(1000, int(limit)))
        try:
            rows = self.db.list_logs(
                workspace_id=workspace_id,
                task_id=task_id,
                advisor_session_id=advisor_session_id,
                log_type=log_type,
                limit=clamped,
            )
        except ValueError as exc:
            raise ApiError(400, "INVALID_REQUEST", str(exc)) from exc
        logs: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["detail"] = _parse_json_text(row.get("detail_json"), row.get("detail_json"))
            logs.append(item)
        return {"ok": True, "logs": logs, "count": len(logs)}

    def render_console_html(self) -> str:
        template_path = Path(__file__).resolve().parent / "static" / "console.html"
        try:
            template = template_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ApiError(500, "CONSOLE_NOT_FOUND", f"failed to load console template: {exc}") from exc
        bootstrap = {
            "localToken": self.local_auth.local_token,
            "localHost": "127.0.0.1",
            "localPort": self.config.local_port,
            "remotePort": self.config.remote_port,
            "protocolVersion": PROTOCOL_VERSION,
        }
        encoded = json.dumps(bootstrap, ensure_ascii=False).replace("</", "<\\/")
        marker = "/*__ADVISOR_BOOTSTRAP__*/ null"
        if marker not in template:
            raise ApiError(500, "CONSOLE_TEMPLATE_INVALID", "console template is missing bootstrap marker")
        return template.replace(marker, encoded)

    # ------------------------------------------------------------------
    # Local MCP bridge backend (/api/mcp/*)
    # ------------------------------------------------------------------
    def _resolve_workspace(self, workspace_path: str) -> tuple[Path, str]:
        try:
            resolved = self.config.ensure_allowed_workspace(workspace_path)
        except WorkspaceNotAllowedError as exc:
            raise ApiError(403, "WORKSPACE_NOT_ALLOWED", str(exc)) from exc
        return resolved, compute_workspace_id(resolved)

    def _push_task_response(
        self,
        task: dict[str, Any],
        *,
        cached_verdict: dict[str, Any] | None = None,
        idempotent: bool = False,
    ) -> dict[str, Any]:
        response: dict[str, Any] = {
            "ok": True,
            "task_id": task["task_id"],
            "snapshot_hash": task["snapshot_hash"],
            "generation": int(task["generation"]),
            "workspace_id": task["workspace_id"],
            "advisor_session_id": task["advisor_session_id"],
            "stage": task["stage"],
            "review_state": task["review_state"],
        }
        if cached_verdict is not None:
            response["cached_verdict"] = cached_verdict
        if idempotent:
            response["idempotent"] = True
        return response

    def _build_cached_verdict_doc(
        self,
        cached_task: dict[str, Any],
        new_task: dict[str, Any],
    ) -> dict[str, Any]:
        doc = _parse_json_text(cached_task.get("verdict_json"), {})
        if not isinstance(doc, dict):
            doc = {}
        updated = dict(doc)
        updated.update(
            {
                "protocol_version": PROTOCOL_VERSION,
                "task_id": new_task["task_id"],
                "snapshot_hash": new_task["snapshot_hash"],
                "verdict": cached_task["verdict"],
                "user_confirmed": True,
                "cached": True,
                "cached_from_task_id": cached_task["task_id"],
                "validated_at": cached_task.get("updated_at") or utc_now_iso(),
            }
        )
        updated.setdefault("summary_one_line", f"缓存裁决 {cached_task['verdict']}")
        updated.setdefault("advice_for_ag", "")
        updated.setdefault("issues", [])
        return updated

    def _advance_generation_locked(
        self,
        session: dict[str, Any],
        existing_tasks: list[dict[str, Any]],
    ) -> tuple[dict[str, Any], int]:
        current_gen = int(session["current_generation"])
        if existing_tasks:
            new_gen = max([current_gen] + [int(t["generation"]) for t in existing_tasks]) + 1
        else:
            new_gen = current_gen
        updated_session = session
        if new_gen != current_gen:
            try:
                updated_session = self.db.update_session_fields(
                    session["advisor_session_id"],
                    expected_version=int(session["version"]),
                    current_generation=new_gen,
                )
            except OptimisticLockError as exc:
                raise ApiError(409, "SESSION_VERSION_CONFLICT", str(exc)) from exc
        for old in existing_tasks:
            if (
                int(old["generation"]) < new_gen
                and old["review_state"]
                in (ReviewState.PENDING_TRIGGER.value, ReviewState.GEMINI_READING.value)
            ):
                self.db.update_task(
                    old["task_id"],
                    review_state=ReviewState.STALE,
                    verdict=VerdictType.STALE,
                    verdict_json=None,
                    user_confirmed=0,
                    error_msg="SUPERSEDED_BY_NEW_GENERATION",
                )
                self.log(
                    session["workspace_id"],
                    "stale_check",
                    "Task superseded by newer generation",
                    {
                        "task_id": old["task_id"],
                        "old_generation": int(old["generation"]),
                        "new_generation": new_gen,
                    },
                    advisor_session_id=session["advisor_session_id"],
                    task_id=old["task_id"],
                )
        return updated_session, new_gen

    def mcp_advisor_push(self, body: PushBody) -> dict[str, Any]:
        started = time.perf_counter()
        resolved, workspace_id = self._resolve_workspace(_require_text(body.workspace_path, "workspace_path", max_len=2048))
        ag_session_id = _require_text(body.ag_session_id, "ag_session_id", max_len=256)
        execution_id = _require_text(body.execution_id, "execution_id", max_len=256)
        event_id = _require_text(body.event_id, "event_id", max_len=256)
        stage = _require_text(body.stage, "stage", max_len=200)
        intent = redact_secrets(body.intent or "")[:4000]
        question = redact_secrets(body.question or "")[:8000]
        changed_files = []
        for idx, entry in enumerate(body.changed_files or []):
            if not isinstance(entry, str):
                raise ApiError(400, "INVALID_REQUEST", f"changed_files[{idx}] must be a string")
            text = entry.strip()
            if text:
                changed_files.append(text[:512])
        if len(changed_files) > 500:
            raise ApiError(400, "INVALID_REQUEST", "too many changed_files")

        with self.op_lock:
            try:
                session = self.fork_engine.ensure_session(resolved, ag_session_id)
            except ForkError as exc:
                raise ApiError(409, "SESSION_CONFLICT", str(exc)) from exc
            except WorkspaceNotAllowedError as exc:
                raise ApiError(403, "WORKSPACE_NOT_ALLOWED", str(exc)) from exc

            existing = self.db.get_task_by_unique(
                workspace_id=workspace_id,
                ag_session_id=ag_session_id,
                execution_id=execution_id,
                event_id=event_id,
            )
            if existing is not None:
                cached_doc = None
                if existing.get("review_state") == ReviewState.READY.value and existing.get("verdict") in (
                    VerdictType.PASS.value,
                    VerdictType.WARN.value,
                    VerdictType.BLOCK.value,
                ):
                    parsed = _parse_json_text(existing.get("verdict_json"), None)
                    cached_doc = parsed if isinstance(parsed, dict) else None
                elapsed = int((time.perf_counter() - started) * 1000)
                self.log(
                    workspace_id,
                    "ag_input",
                    "advisor_push idempotent replay",
                    {
                        "task_id": existing["task_id"],
                        "snapshot_hash": existing["snapshot_hash"],
                        "generation": int(existing["generation"]),
                        "stage": stage,
                    },
                    advisor_session_id=existing["advisor_session_id"],
                    task_id=existing["task_id"],
                    duration_ms=elapsed,
                )
                return self._push_task_response(existing, cached_verdict=cached_doc, idempotent=True)

            session = self.db.get_session(session["advisor_session_id"]) or session
            existing_tasks = self.db.list_tasks(advisor_session_id=session["advisor_session_id"], limit=1000)

            try:
                snapshot = self.snapshot_manager.capture_snapshot(resolved)
            except Exception as exc:
                raise ApiError(422, "SNAPSHOT_FAILED", str(exc)) from exc
            try:
                memories = self.memory_store.list(workspace_id, active_only=True)
                package = self.git_context.build(
                    resolved,
                    snapshot=snapshot,
                    stage=stage,
                    intent=intent,
                    question=question,
                    ag_session_id=ag_session_id,
                    execution_id=execution_id,
                    event_id=event_id,
                    changed_files=changed_files,
                    memories=memories,
                )
            except Exception as exc:
                raise ApiError(422, "CONTEXT_BUILD_FAILED", str(exc)) from exc

            session, new_gen = self._advance_generation_locked(session, existing_tasks)
            cached_task = self.db.find_cached_verdict(
                workspace_id=workspace_id,
                snapshot_hash=snapshot.snapshot_hash,
                stage=stage,
            )
            try:
                task, _created = self.db.create_task(
                    advisor_session_id=session["advisor_session_id"],
                    workspace_id=workspace_id,
                    ag_session_id=ag_session_id,
                    execution_id=execution_id,
                    event_id=event_id,
                    generation=new_gen,
                    trigger_type="mcp",
                    stage=stage,
                    snapshot_hash=snapshot.snapshot_hash,
                    review_state=ReviewState.PENDING_TRIGGER,
                    intent=intent,
                    question=question,
                    step_seq=0,
                    input_manifest_json=package.manifest,
                )
            except DuplicateRecordError:
                existing = self.db.get_task_by_unique(
                    workspace_id=workspace_id,
                    ag_session_id=ag_session_id,
                    execution_id=execution_id,
                    event_id=event_id,
                )
                if existing is None:
                    raise ApiError(500, "TASK_CREATE_RACE", "duplicate task could not be reloaded")
                return self._push_task_response(existing, idempotent=True)

            cached_doc: dict[str, Any] | None = None
            if cached_task is not None and cached_task.get("verdict") in (
                VerdictType.PASS.value,
                VerdictType.WARN.value,
                VerdictType.BLOCK.value,
            ):
                cached_doc = self._build_cached_verdict_doc(cached_task, task)
                task = self.db.update_task(
                    task["task_id"],
                    review_state=ReviewState.READY,
                    verdict=cached_task["verdict"],
                    verdict_json=cached_doc,
                    user_confirmed=1,
                    error_msg=None,
                )

            elapsed = int((time.perf_counter() - started) * 1000)
            self.log(
                workspace_id,
                "ag_input",
                "advisor_push queued",
                {
                    "task_id": task["task_id"],
                    "snapshot_hash": task["snapshot_hash"],
                    "generation": int(task["generation"]),
                    "stage": stage,
                    "intent": intent[:300],
                    "changed_files_count": len(changed_files),
                    "cached": cached_doc is not None,
                    "ag_session_id": ag_session_id,
                    "execution_id": execution_id,
                    "event_id": event_id,
                },
                advisor_session_id=session["advisor_session_id"],
                task_id=task["task_id"],
                duration_ms=elapsed,
            )
            self.emit_event(
                "task_pushed",
                {
                    "task_id": task["task_id"],
                    "workspace_id": workspace_id,
                    "snapshot_hash": task["snapshot_hash"],
                    "generation": int(task["generation"]),
                    "review_state": task["review_state"],
                    "cached": cached_doc is not None,
                },
                workspace_id=workspace_id,
                advisor_session_id=session["advisor_session_id"],
            )
            return self._push_task_response(task, cached_verdict=cached_doc)

    def mcp_advisor_pull(self, body: PullBody) -> dict[str, Any]:
        started = time.perf_counter()
        resolved, workspace_id = self._resolve_workspace(_require_text(body.workspace_path, "workspace_path", max_len=2048))
        ag_session_id = _require_text(body.ag_session_id, "ag_session_id", max_len=256)
        execution_id = _require_text(body.execution_id, "execution_id", max_len=256)
        requested_task_id = body.task_id.strip() if isinstance(body.task_id, str) and body.task_id.strip() else None

        with self.op_lock:
            session = self.db.get_session_by_ag(ag_session_id)
            if session is None:
                raise ApiError(404, "SESSION_NOT_FOUND", f"session not found for ag_session_id={ag_session_id}")
            if session["workspace_id"] != workspace_id:
                raise ApiError(403, "WORKSPACE_MISMATCH", "ag_session_id belongs to another workspace")
            current_gen = int(session["current_generation"])

            if requested_task_id is not None:
                task = self.db.get_task(requested_task_id)
                if task is None:
                    raise ApiError(404, "TASK_NOT_FOUND", f"task not found: {requested_task_id}")
                if task["workspace_id"] != workspace_id or task["ag_session_id"] != ag_session_id:
                    raise ApiError(403, "TASK_ACCESS_DENIED", "task belongs to another workspace or session")
            else:
                tasks = self.db.list_tasks(advisor_session_id=session["advisor_session_id"], limit=500)
                matching = [
                    t
                    for t in tasks
                    if int(t["generation"]) == current_gen and t["execution_id"] == execution_id
                ]
                if not matching:
                    return {
                        "ok": True,
                        "task_id": None,
                        "workspace_id": workspace_id,
                        "advisor_session_id": session["advisor_session_id"],
                        "workspace_path": str(resolved),
                        "has_verdict": False,
                        "pending": False,
                        "is_stale": False,
                        "review_state": None,
                        "verdict": None,
                        "message": "NO_MATCHING_TASK",
                    }
                task = matching[0]

            base = {
                "ok": True,
                "task_id": task["task_id"],
                "workspace_id": workspace_id,
                "advisor_session_id": session["advisor_session_id"],
                "workspace_path": str(resolved),
                "snapshot_hash": task["snapshot_hash"],
                "generation": int(task["generation"]),
                "current_generation": current_gen,
            }

            if int(task["generation"]) != current_gen:
                if task["review_state"] in (
                    ReviewState.PENDING_TRIGGER.value,
                    ReviewState.GEMINI_READING.value,
                ):
                    task = self.db.update_task(
                        task["task_id"],
                        review_state=ReviewState.STALE,
                        verdict=VerdictType.STALE,
                        verdict_json=None,
                        user_confirmed=0,
                        error_msg="GENERATION_STALE",
                    )
                self.log(
                    workspace_id,
                    "stale_check",
                    "advisor_pull rejected stale generation",
                    {
                        "task_id": task["task_id"],
                        "task_generation": int(task["generation"]),
                        "current_generation": current_gen,
                        "execution_id": execution_id,
                    },
                    advisor_session_id=session["advisor_session_id"],
                    task_id=task["task_id"],
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
                return {
                    **base,
                    "has_verdict": False,
                    "pending": False,
                    "is_stale": True,
                    "review_state": ReviewState.STALE.value,
                    "verdict": VerdictType.STALE.value,
                    "drifted_files": [],
                    "error": "GENERATION_STALE",
                    "error_code": "GENERATION_STALE",
                }

            if task["execution_id"] != execution_id:
                return {
                    **base,
                    "has_verdict": False,
                    "pending": False,
                    "is_stale": True,
                    "review_state": task["review_state"],
                    "verdict": VerdictType.STALE.value,
                    "drifted_files": [],
                    "error": "EXECUTION_ID_MISMATCH",
                    "error_code": "EXECUTION_ID_MISMATCH",
                }

            state = task["review_state"]
            if state in (ReviewState.PENDING_TRIGGER.value, ReviewState.GEMINI_READING.value):
                return {
                    **base,
                    "has_verdict": False,
                    "pending": True,
                    "is_stale": False,
                    "review_state": state,
                    "verdict": None,
                    "drifted_files": [],
                }
            if state in (
                ReviewState.STALE.value,
                ReviewState.ERROR.value,
                ReviewState.CANCELLED.value,
            ):
                raw_error = task.get("error_msg") or ""
                error_code = raw_error.split(":", 1)[0].strip() if ":" in raw_error else state
                return {
                    **base,
                    "has_verdict": False,
                    "pending": False,
                    "is_stale": state == ReviewState.STALE.value,
                    "review_state": state,
                    "verdict": task.get("verdict") or state,
                    "drifted_files": [],
                    "error": raw_error or state,
                    "error_code": error_code,
                }
            if state != ReviewState.READY.value:
                return {
                    **base,
                    "has_verdict": False,
                    "pending": False,
                    "is_stale": False,
                    "review_state": state,
                    "verdict": VerdictType.ERROR.value,
                    "error": f"UNKNOWN_TASK_STATE: {state}",
                    "error_code": "UNKNOWN_TASK_STATE",
                    "drifted_files": [],
                }

            # READY: always re-check the live workspace snapshot before returning.
            baseline = entries_from_manifest(task.get("input_manifest_json"))
            recheck_started = time.perf_counter()
            try:
                stale = self.snapshot_manager.check_stale(
                    resolved,
                    task["snapshot_hash"],
                    baseline_entries=baseline or None,
                )
            except (OSError, SnapshotError, ValueError) as exc:
                message = f"SNAPSHOT_RECHECK_FAILED: {exc}"
                self.db.update_task(
                    task["task_id"],
                    review_state=ReviewState.ERROR,
                    verdict=VerdictType.ERROR,
                    verdict_json=None,
                    user_confirmed=0,
                    error_msg=message[:2000],
                )
                self.log(
                    workspace_id,
                    "stale_check",
                    "advisor_pull snapshot recheck failed",
                    {"task_id": task["task_id"], "error": str(exc)[:400]},
                    advisor_session_id=session["advisor_session_id"],
                    task_id=task["task_id"],
                    duration_ms=int((time.perf_counter() - recheck_started) * 1000),
                )
                return {
                    **base,
                    "has_verdict": False,
                    "pending": False,
                    "is_stale": False,
                    "review_state": ReviewState.ERROR.value,
                    "verdict": VerdictType.ERROR.value,
                    "error": message,
                    "error_code": "SNAPSHOT_RECHECK_FAILED",
                    "drifted_files": [],
                }
            recheck_ms = int((time.perf_counter() - recheck_started) * 1000)
            if stale.is_stale:
                message = f"SNAPSHOT_STALE: workspace changed: {stale.drifted_files}"
                self.db.update_task(
                    task["task_id"],
                    review_state=ReviewState.STALE,
                    verdict=VerdictType.STALE,
                    verdict_json=None,
                    user_confirmed=0,
                    error_msg=message[:2000],
                )
                self.log(
                    workspace_id,
                    "stale_check",
                    "advisor_pull forced verdict STALE",
                    {
                        "task_id": task["task_id"],
                        "expected_snapshot_hash": task["snapshot_hash"],
                        "current_snapshot_hash": stale.current_hash,
                        "is_stale": True,
                        "drifted_files": stale.drifted_files,
                    },
                    advisor_session_id=session["advisor_session_id"],
                    task_id=task["task_id"],
                    duration_ms=recheck_ms,
                )
                return {
                    **base,
                    "current_snapshot_hash": stale.current_hash,
                    "has_verdict": False,
                    "pending": False,
                    "is_stale": True,
                    "review_state": ReviewState.STALE.value,
                    "verdict": VerdictType.STALE.value,
                    "drifted_files": list(stale.drifted_files),
                    "error": "SNAPSHOT_STALE",
                    "error_code": "SNAPSHOT_STALE",
                }

            if task.get("verdict") not in (
                VerdictType.PASS.value,
                VerdictType.WARN.value,
                VerdictType.BLOCK.value,
            ) or int(task.get("user_confirmed") or 0) != 1:
                message = "INVALID_STORED_VERDICT"
                return {
                    **base,
                    "has_verdict": False,
                    "pending": False,
                    "is_stale": False,
                    "review_state": ReviewState.ERROR.value,
                    "verdict": VerdictType.ERROR.value,
                    "error": message,
                    "error_code": message,
                    "drifted_files": [],
                }

            doc = _parse_json_text(task.get("verdict_json"), {})
            if not isinstance(doc, dict):
                doc = {}
            self.log(
                workspace_id,
                "stale_check",
                "advisor_pull snapshot recheck passed",
                {
                    "task_id": task["task_id"],
                    "expected_snapshot_hash": task["snapshot_hash"],
                    "current_snapshot_hash": stale.current_hash,
                    "is_stale": False,
                    "drifted_files": [],
                },
                advisor_session_id=session["advisor_session_id"],
                task_id=task["task_id"],
                duration_ms=recheck_ms,
            )
            return {
                **base,
                "current_snapshot_hash": stale.current_hash,
                "has_verdict": True,
                "pending": False,
                "is_stale": False,
                "review_state": ReviewState.READY.value,
                "verdict": task["verdict"],
                "summary_one_line": doc.get("summary_one_line"),
                "advice_for_ag": doc.get("advice_for_ag"),
                "issues": doc.get("issues", []),
                "user_confirmed": bool(task["user_confirmed"]),
                "verdict_doc": doc,
                "verdict_json": doc,
                "drifted_files": [],
            }

    def mcp_advisor_report_error(self, body: ReportErrorBody) -> dict[str, Any]:
        started = time.perf_counter()
        resolved, workspace_id = self._resolve_workspace(_require_text(body.workspace_path, "workspace_path", max_len=2048))
        ag_session_id = _require_text(body.ag_session_id, "ag_session_id", max_len=256)
        execution_id = _require_text(body.execution_id, "execution_id", max_len=256)
        event_id = _require_text(body.event_id, "event_id", max_len=256)
        error_type = _require_text(body.error_type, "error_type", max_len=120)
        error_summary = _require_text(body.error_summary, "error_summary", max_len=20000)
        logs_excerpt = body.logs_excerpt if isinstance(body.logs_excerpt, str) else ""
        safe_summary = redact_secrets(error_summary)[:2000]
        safe_logs = redact_secrets(logs_excerpt)[:8000]
        stage = f"error:{error_type}"[:200]

        with self.op_lock:
            try:
                session = self.fork_engine.ensure_session(resolved, ag_session_id)
            except ForkError as exc:
                raise ApiError(409, "SESSION_CONFLICT", str(exc)) from exc
            existing = self.db.get_task_by_unique(
                workspace_id=workspace_id,
                ag_session_id=ag_session_id,
                execution_id=execution_id,
                event_id=event_id,
            )
            if existing is not None:
                elapsed = int((time.perf_counter() - started) * 1000)
                self.log(
                    workspace_id,
                    "ag_input",
                    "advisor_report_error idempotent replay",
                    {"task_id": existing["task_id"], "error_type": error_type},
                    advisor_session_id=existing["advisor_session_id"],
                    task_id=existing["task_id"],
                    duration_ms=elapsed,
                )
                return self._push_task_response(existing, idempotent=True)

            session = self.db.get_session(session["advisor_session_id"]) or session
            existing_tasks = self.db.list_tasks(advisor_session_id=session["advisor_session_id"], limit=1000)
            intent = f"[{error_type}] {safe_summary}"[:4000]
            try:
                snapshot = self.snapshot_manager.capture_snapshot(resolved)
                memories = self.memory_store.list(workspace_id, active_only=True)
                package = self.git_context.build(
                    resolved,
                    snapshot=snapshot,
                    stage=stage,
                    intent=intent,
                    question=safe_logs,
                    ag_session_id=ag_session_id,
                    execution_id=execution_id,
                    event_id=event_id,
                    memories=memories,
                )
            except Exception as exc:
                raise ApiError(422, "CONTEXT_BUILD_FAILED", str(exc)) from exc

            session, new_gen = self._advance_generation_locked(session, existing_tasks)
            task, _created = self.db.create_task(
                advisor_session_id=session["advisor_session_id"],
                workspace_id=workspace_id,
                ag_session_id=ag_session_id,
                execution_id=execution_id,
                event_id=event_id,
                generation=new_gen,
                trigger_type="mcp",
                stage=stage,
                snapshot_hash=snapshot.snapshot_hash,
                review_state=ReviewState.PENDING_TRIGGER,
                intent=intent,
                question=safe_logs,
                step_seq=0,
                input_manifest_json=package.manifest,
            )
            elapsed = int((time.perf_counter() - started) * 1000)
            self.log(
                workspace_id,
                "ag_input",
                "advisor_report_error queued",
                {
                    "task_id": task["task_id"],
                    "snapshot_hash": task["snapshot_hash"],
                    "generation": int(task["generation"]),
                    "error_type": error_type,
                    "ag_session_id": ag_session_id,
                    "execution_id": execution_id,
                    "event_id": event_id,
                },
                advisor_session_id=session["advisor_session_id"],
                task_id=task["task_id"],
                duration_ms=elapsed,
            )
            self.emit_event(
                "error_reported",
                {
                    "task_id": task["task_id"],
                    "workspace_id": workspace_id,
                    "error_type": error_type,
                    "generation": int(task["generation"]),
                    "snapshot_hash": task["snapshot_hash"],
                },
                workspace_id=workspace_id,
                advisor_session_id=session["advisor_session_id"],
            )
            response = self._push_task_response(task)
            response["error_type"] = error_type
            return response

    def mcp_advisor_fork_session(self, body: ForkSessionBody) -> dict[str, Any]:
        started = time.perf_counter()
        resolved, workspace_id = self._resolve_workspace(_require_text(body.workspace_path, "workspace_path", max_len=2048))
        source = _require_text(body.source_ag_session_id, "source_ag_session_id", max_len=256)
        target = _require_text(body.target_ag_session_id, "target_ag_session_id", max_len=256)
        handoff_goal = body.handoff_goal if isinstance(body.handoff_goal, str) else ""
        with self.op_lock:
            try:
                result = self.fork_engine.fork_session(
                    resolved,
                    source,
                    target,
                    handoff_goal=handoff_goal,
                )
            except InvalidForkPayloadError as exc:
                raise ApiError(400, getattr(exc, "code", "INVALID_FORK_PAYLOAD"), str(exc)) from exc
            except ForkError as exc:
                raise ApiError(409, "FORK_FAILED", str(exc)) from exc
            except RecordNotFoundError as exc:
                raise ApiError(404, "SESSION_NOT_FOUND", str(exc)) from exc
            except (WorkspaceNotAllowedError, ValueError) as exc:
                raise ApiError(400, "INVALID_FORK_REQUEST", str(exc)) from exc
            self.log(
                workspace_id,
                "ag_input",
                "advisor_fork_session linked",
                {
                    "source_ag_session_id": source,
                    "target_ag_session_id": target,
                    "fork_snapshot_id": result.get("fork_snapshot_id"),
                },
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            self.emit_event(
                "session_forked",
                {
                    "source_ag_session_id": source,
                    "target_ag_session_id": target,
                    "fork_snapshot_id": result.get("fork_snapshot_id"),
                },
                workspace_id=workspace_id,
            )
            return {"ok": True, **result}

    def mcp_advisor_memory(self, body: MemoryBody) -> dict[str, Any]:
        started = time.perf_counter()
        resolved, workspace_id = self._resolve_workspace(_require_text(body.workspace_path, "workspace_path", max_len=2048))
        action = _require_text(body.action, "action", max_len=32).lower()
        if action not in ("list", "upsert"):
            raise ApiError(400, "INVALID_ACTION", "action must be list or upsert")
        with self.op_lock:
            if action == "list":
                category = body.category
                try:
                    rows = self.memory_store.list(
                        workspace_id,
                        active_only=True,
                        category=category if isinstance(category, str) and category.strip() else None,
                    )
                except MemoryValidationError as exc:
                    raise ApiError(400, exc.code, str(exc)) from exc
                self.log(
                    workspace_id,
                    "ag_input",
                    "advisor_memory list",
                    {"count": len(rows), "category": category},
                    duration_ms=int((time.perf_counter() - started) * 1000),
                )
                return {"ok": True, "action": "list", "workspace_id": workspace_id, "memories": rows, "count": len(rows)}

            category = body.category if isinstance(body.category, str) else ""
            title = body.title if isinstance(body.title, str) else ""
            content = body.content if isinstance(body.content, str) else ""
            try:
                row = self.memory_store.upsert(
                    workspace_id=workspace_id,
                    category=category,
                    title=title,
                    content=content,
                    source="ag",
                    mem_id=body.mem_id if isinstance(body.mem_id, str) and body.mem_id.strip() else None,
                )
            except MemoryValidationError as exc:
                raise ApiError(400, exc.code, str(exc)) from exc
            except (ValueError, KeyError) as exc:
                raise ApiError(400, "INVALID_MEMORY", str(exc)) from exc
            self.log(
                workspace_id,
                "ag_input",
                "advisor_memory upsert",
                {"mem_id": row.get("mem_id"), "category": category, "title": title[:120]},
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
            return {"ok": True, "action": "upsert", "workspace_id": workspace_id, "memory": row}

    def mcp_advisor_status(self, body: StatusBody) -> dict[str, Any]:
        resolved, workspace_id = self._resolve_workspace(_require_text(body.workspace_path, "workspace_path", max_len=2048))
        ag_session_id = _require_text(body.ag_session_id, "ag_session_id", max_len=256)
        with self.op_lock:
            try:
                snapshot = self.snapshot_manager.capture_snapshot(resolved)
            except Exception as exc:
                raise ApiError(422, "SNAPSHOT_FAILED", str(exc)) from exc
            session = self.db.get_session_by_ag(ag_session_id)
            if session is not None and session["workspace_id"] != workspace_id:
                raise ApiError(403, "SESSION_WORKSPACE_MISMATCH", "ag_session_id belongs to another workspace")
            current_gen = int(session["current_generation"]) if session else None
            pending_count = self.db.count_pending_tasks(workspace_id=workspace_id, ag_session_id=ag_session_id)
            valid_pass_task_id = None
            if session is not None:
                pass_tasks = self.db.list_tasks(
                    advisor_session_id=session["advisor_session_id"],
                    review_state=ReviewState.READY,
                    verdict=VerdictType.PASS,
                    limit=500,
                )
                for task in pass_tasks:
                    if (
                        int(task["generation"]) == current_gen
                        and task["snapshot_hash"] == snapshot.snapshot_hash
                        and int(task["user_confirmed"]) == 1
                    ):
                        valid_pass_task_id = task["task_id"]
                        break
            return {
                "ok": True,
                "workspace_id": workspace_id,
                "workspace_path": str(resolved),
                "ag_session_id": ag_session_id,
                "advisor_session_id": session["advisor_session_id"] if session else None,
                "snapshot_hash": snapshot.snapshot_hash,
                "current_generation": current_gen,
                "has_valid_pass": valid_pass_task_id is not None,
                "valid_pass_task_id": valid_pass_task_id,
                "pending_count": pending_count,
            }


# ----------------------------------------------------------------------
# Local FastAPI app
# ----------------------------------------------------------------------
def create_local_app(daemon: AdvisorDaemon) -> FastAPI:
    app = FastAPI(
        title="Antigravity Advisor Local Console",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        debug=False,
    )

    @app.exception_handler(ApiError)
    async def _handle_api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = []
        for err in exc.errors()[:8]:
            loc = ".".join(str(part) for part in err.get("loc", []))
            details.append(
                {
                    "loc": loc,
                    "msg": str(err.get("msg", "")),
                    "type": str(err.get("type", "")),
                }
            )
        return JSONResponse(
            status_code=400,
            content={
                "ok": False,
                "error": "INVALID_REQUEST",
                "message": "request validation failed",
                "details": details,
            },
        )

    @app.middleware("http")
    async def local_security_middleware(request: Request, call_next):
        host_header = request.headers.get("host")
        if not daemon.local_auth.validate_host_header(host_header):
            return JSONResponse(
                status_code=403,
                content={
                    "ok": False,
                    "error": "INVALID_HOST",
                    "message": f"Host must be 127.0.0.1:{daemon.config.local_port}",
                },
            )
        path = request.url.path
        if path == "/api" or path.startswith("/api/"):
            if not daemon.local_auth.verify_bearer_header(request.headers.get("authorization")):
                return JSONResponse(
                    status_code=401,
                    content={
                        "ok": False,
                        "error": "UNAUTHORIZED",
                        "message": "missing or invalid local Bearer token",
                    },
                    headers={"WWW-Authenticate": "Bearer"},
                )
        return await call_next(request)

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True, "protocol_version": PROTOCOL_VERSION}

    @app.get("/")
    def root_redirect() -> RedirectResponse:
        return RedirectResponse(url="/console", status_code=302)

    @app.get("/console")
    def console_page() -> HTMLResponse:
        html_text = daemon.render_console_html()
        return HTMLResponse(
            html_text,
            status_code=200,
            headers={
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "X-Frame-Options": "DENY",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                    "img-src 'self' data:; base-uri 'none'; form-action 'none'"
                ),
            },
        )

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        return daemon.get_status()

    @app.get("/api/remote/pin")
    def api_get_pin() -> dict[str, Any]:
        return {"ok": True, "pin": daemon.remote_auth.get_pin()}

    @app.post("/api/remote/pin/reset")
    def api_reset_pin(body: ResetPinBody | None = None) -> dict[str, Any]:
        revoke_tokens = bool(body.revoke_tokens) if body is not None else False
        result = daemon.remote_auth.reset_pin(revoke_tokens=revoke_tokens)
        return {"ok": True, **result}

    @app.post("/api/remote/revoke")
    def api_revoke_tokens(body: RevokeBody | None = None) -> dict[str, Any]:
        rotate_pin = bool(body.rotate_pin) if body is not None else False
        result = daemon.remote_auth.revoke_all_tokens(rotate_pin=rotate_pin)
        return {"ok": True, **result}

    @app.get("/api/paused-writes")
    def api_get_paused() -> dict[str, Any]:
        return {"ok": True, "paused_writes": daemon.kill_switch.is_paused()}

    @app.post("/api/paused-writes")
    def api_set_paused(body: PausedBody) -> dict[str, Any]:
        value = body.paused if body.paused is not None else body.paused_writes
        if value is None:
            raise ApiError(400, "INVALID_REQUEST", "paused or paused_writes is required")
        paused = daemon.set_paused_writes(bool(value))
        return {"ok": True, "paused_writes": paused}

    @app.get("/api/workspaces")
    def api_get_workspaces() -> dict[str, Any]:
        return {"ok": True, "workspaces": daemon.workspaces_payload()}

    @app.post("/api/workspaces")
    def api_add_workspace(body: WorkspaceAddBody) -> dict[str, Any]:
        workspaces = daemon.add_workspace(body.path)
        return {"ok": True, "workspaces": workspaces}

    @app.delete("/api/workspaces")
    def api_remove_workspace(
        body: WorkspaceRemoveBody | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        raw_path = body.path if body is not None and body.path else path
        workspaces = daemon.remove_workspace(raw_path)
        return {"ok": True, "workspaces": workspaces}

    @app.get("/api/tunnel/status")
    def api_tunnel_status() -> dict[str, Any]:
        status = daemon.tunnel_manager.status()
        public_url = status.get("public_url") if status.get("running") else None
        return {
            "ok": True,
            "tunnel": status,
            "remote_mcp_url": f"{public_url}/mcp" if public_url else None,
        }

    @app.post("/api/tunnel/start")
    def api_tunnel_start() -> dict[str, Any]:
        return daemon.start_tunnel()

    @app.post("/api/tunnel/stop")
    def api_tunnel_stop() -> dict[str, Any]:
        return daemon.stop_tunnel()

    @app.get("/api/audit/logs")
    def api_audit_logs(
        limit: int = Query(default=200, ge=1, le=1000),
        log_type: str | None = None,
        workspace_id: str | None = None,
        task_id: str | None = None,
        advisor_session_id: str | None = None,
    ) -> dict[str, Any]:
        return daemon.list_audit_logs(
            limit=limit,
            log_type=log_type or None,
            workspace_id=workspace_id or None,
            task_id=task_id or None,
            advisor_session_id=advisor_session_id or None,
        )

    @app.post("/api/audit/logs/cleanup")
    def api_audit_logs_cleanup() -> dict[str, Any]:
        return daemon.cleanup_logs()

    @app.get("/api/sessions")
    def api_sessions() -> dict[str, Any]:
        return daemon.list_sessions_payload()

    @app.get("/api/inbox")
    def api_inbox() -> dict[str, Any]:
        return daemon.list_inbox_payload()

    @app.post("/api/sessions/{advisor_session_id}/bind-gemini")
    def api_bind_gemini(advisor_session_id: str, body: BindGeminiBody) -> dict[str, Any]:
        return daemon.bind_gemini_url(advisor_session_id, body.gemini_chat_url)

    @app.post("/api/sessions/{advisor_session_id}/seal_cloud_chat")
    def api_seal_cloud_chat(
        advisor_session_id: str, body: SealCloudChatBody | None = None
    ) -> dict[str, Any]:
        return daemon.seal_cloud_chat(
            advisor_session_id, force=bool(body.force) if body is not None else False
        )

    @app.post("/api/mcp/advisor_push")
    def api_mcp_advisor_push(body: PushBody) -> dict[str, Any]:
        return daemon.mcp_advisor_push(body)

    @app.post("/api/mcp/advisor_pull")
    def api_mcp_advisor_pull(body: PullBody) -> dict[str, Any]:
        return daemon.mcp_advisor_pull(body)

    @app.post("/api/mcp/advisor_report_error")
    def api_mcp_advisor_report_error(body: ReportErrorBody) -> dict[str, Any]:
        return daemon.mcp_advisor_report_error(body)

    @app.post("/api/mcp/advisor_fork_session")
    def api_mcp_advisor_fork_session(body: ForkSessionBody) -> dict[str, Any]:
        return daemon.mcp_advisor_fork_session(body)

    @app.post("/api/mcp/advisor_memory")
    def api_mcp_advisor_memory(body: MemoryBody) -> dict[str, Any]:
        return daemon.mcp_advisor_memory(body)

    @app.post("/api/mcp/advisor_status")
    def api_mcp_advisor_status(body: StatusBody) -> dict[str, Any]:
        return daemon.mcp_advisor_status(body)

    # ------------------------------------------------------------------
    # Phase 3: Hooks ingress and realtime WebSocket channel
    # ------------------------------------------------------------------
    @app.post("/api/hooks/event")
    async def api_hooks_event(request: Request) -> dict[str, Any]:
        try:
            payload = await request.json()
        except Exception as exc:
            raise ApiError(400, "INVALID_HOOK_PAYLOAD", f"invalid JSON payload: {exc}") from exc
        try:
            return daemon.hook_filter.handle_event(payload)
        except HookFilterError as exc:
            raise ApiError(exc.status_code, exc.code, exc.message) from exc

    @app.websocket("/ws")
    async def api_ws(websocket: WebSocket) -> None:
        host_header = websocket.headers.get("host")
        if not daemon.local_auth.validate_host_header(host_header):
            try:
                await websocket.accept()
                await websocket.close(code=4001)
            except Exception:
                pass
            return
        await websocket.accept()
        try:
            first_frame = await asyncio.wait_for(
                websocket.receive_json(), timeout=WS_AUTH_TIMEOUT_SECONDS
            )
        except Exception:
            try:
                await websocket.close(code=4001)
            except Exception:
                pass
            return
        if not isinstance(first_frame, dict) or first_frame.get("type") != "auth":
            try:
                await websocket.close(code=4001)
            except Exception:
                pass
            return
        if first_frame.get("protocol_version") not in (None, PROTOCOL_VERSION):
            try:
                await websocket.close(code=4001)
            except Exception:
                pass
            return
        if not daemon.local_auth.validate_ws_auth_frame(first_frame):
            daemon._audit_auth("ws_auth_failed", {"reason": "invalid_token"})
            try:
                await websocket.close(code=4001)
            except Exception:
                pass
            return
        last_boot_id = first_frame.get("last_boot_id")
        raw_last_seq = first_frame.get("last_seq", 0)
        if isinstance(raw_last_seq, int) and not isinstance(raw_last_seq, bool) and raw_last_seq >= 0:
            last_seq = raw_last_seq
        else:
            last_seq = 0
        loop = asyncio.get_running_loop()
        sub_id, queue = daemon.ws_hub.subscribe(loop)
        send_lock = asyncio.Lock()

        async def _send(message: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(message)

        sender_task: asyncio.Task[None] | None = None

        async def _sender_loop() -> None:
            try:
                while True:
                    message = await queue.get()
                    await _send(message)
            except asyncio.CancelledError:
                raise
            except Exception:
                return

        try:
            daemon._audit_auth("ws_auth_ok", {"boot_id": daemon.boot_id})
            await _send(daemon.build_auth_ok_message())
            if isinstance(last_boot_id, str) and last_boot_id and last_boot_id == daemon.boot_id:
                latest_seq = daemon._latest_journal_seq()
                replay_messages = (
                    None if last_seq > latest_seq else daemon.replay_ws_messages(last_seq)
                )
                if replay_messages is None:
                    await _send(daemon.build_full_resync_message())
                else:
                    for message in replay_messages:
                        await _send(message)
            else:
                await _send(daemon.build_full_resync_message())
            sender_task = asyncio.create_task(_sender_loop())
            while True:
                raw_text = await websocket.receive_text()
                try:
                    incoming = json.loads(raw_text)
                except Exception:
                    await _send(
                        {
                            "type": "error",
                            "seq": 0,
                            "gemini_session_id": "",
                            "error": "INVALID_JSON",
                        }
                    )
                    continue
                response = daemon.handle_ws_command(incoming)
                if response is not None:
                    await _send(response)
        except WebSocketDisconnect:
            pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            if sender_task is not None:
                sender_task.cancel()
                try:
                    await sender_task
                except (asyncio.CancelledError, Exception):
                    pass
            daemon.ws_hub.unsubscribe(sub_id)
            try:
                await websocket.close()
            except Exception:
                pass

    return app


# ----------------------------------------------------------------------
# Remote Streamable HTTP app (delegated to daemon.remote_mcp)
# ----------------------------------------------------------------------
def create_remote_app(daemon: AdvisorDaemon) -> Any:
    from daemon.remote_mcp import build_remote_app

    return build_remote_app(daemon)


# ----------------------------------------------------------------------
# Process entrypoint
# ----------------------------------------------------------------------
def _start_uvicorn_thread(app: Any, port: int) -> tuple[Any, threading.Thread]:
    import uvicorn

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="auto",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(
        target=server.run,
        name=f"advisor-uvicorn-{port}",
        daemon=True,
    )
    thread.start()
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if getattr(server, "started", False):
            return server, thread
        if not thread.is_alive():
            raise RuntimeError(f"uvicorn on port {port} exited during startup")
        time.sleep(0.05)
    server.should_exit = True
    raise RuntimeError(f"uvicorn on port {port} did not start within 10s")


def run_daemon(config_path: str | os.PathLike[str]) -> None:
    import signal

    config = load_config(config_path)
    daemon = AdvisorDaemon(config, config_path=config_path)
    stop_event = threading.Event()

    def _request_stop(signum: int, frame: Any) -> None:
        stop_event.set()

    if threading.current_thread() is threading.main_thread():
        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, _request_stop)
            except (ValueError, OSError):
                pass

    servers: list[Any] = []
    threads: list[threading.Thread] = []
    try:
        daemon.startup()
        local_app = create_local_app(daemon)
        remote_app = create_remote_app(daemon)
        local_server, local_thread = _start_uvicorn_thread(local_app, config.local_port)
        servers.append(local_server)
        threads.append(local_thread)
        remote_server, remote_thread = _start_uvicorn_thread(remote_app, config.remote_port)
        servers.append(remote_server)
        threads.append(remote_thread)
        print(f"Advisor console: http://127.0.0.1:{config.local_port}/console", flush=True)
        print(f"Remote MCP (localhost only): http://127.0.0.1:{config.remote_port}/mcp", flush=True)
        try:
            while all(thread.is_alive() for thread in threads) and not stop_event.is_set():
                stop_event.wait(0.25)
        except KeyboardInterrupt:
            pass
    finally:
        for server in servers:
            server.should_exit = True
        for thread in threads:
            thread.join(timeout=8.0)
        for server, thread in zip(servers, threads):
            if thread.is_alive():
                server.force_exit = True
                thread.join(timeout=2.0)
        try:
            daemon.shutdown()
        except Exception as exc:
            print(f"ADVISOR_SHUTDOWN_WARNING: {exc}", file=sys.stderr, flush=True)


def load_config(path: str | os.PathLike[str]) -> AdvisorConfig:
    # Imported lazily above as well; kept here so tests can monkeypatch if needed.
    from daemon.config import load_config as _load_config

    return _load_config(path)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="daemon.main",
        description="Antigravity Advisor dual-port MCP daemon (local 28799 + remote 28800)",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("AG_ADVISOR_CONFIG", str(Path.home() / ".ag-advisor" / "config.json")),
        help="Path to config.json",
    )
    args = parser.parse_args(argv)
    try:
        run_daemon(args.config)
        return 0
    except ConfigError as exc:
        print(f"CONFIG_ERROR: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        print(f"ADVISOR_DAEMON_FATAL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

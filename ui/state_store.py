"""Thread-safe, Qt-free state store for the Advisor mini orb.

The store consumes the daemon WebSocket protocol (``auth_ok``, ``full_resync``
and canonical event messages), enforces strict ``seq`` de-duplication per
``boot_id``, and keeps multi-session views isolated: events belonging to a
non-active session update only that session's record and background pending
counts; they never leak into the active session's hover text, Gemini URL or
trigger prompt.
"""

from __future__ import annotations

import copy
import threading
from typing import Any, Callable, Iterable, Mapping

ORB_IDLE = "IDLE"
ORB_PENDING_REVIEW = "PENDING_REVIEW"
ORB_GEMINI_READING = "GEMINI_READING"
ORB_BLOCKED = "BLOCKED"
ORB_OFFLINE = "OFFLINE"

ORB_STATES: tuple[str, ...] = (
    ORB_IDLE,
    ORB_PENDING_REVIEW,
    ORB_GEMINI_READING,
    ORB_BLOCKED,
    ORB_OFFLINE,
)

PENDING_REVIEW_STATES = frozenset({"PENDING_TRIGGER", "GEMINI_READING"})
TERMINAL_REVIEW_STATES = frozenset({"READY", "STALE", "CANCELLED", "ERROR"})

_ORB_ALIASES = {
    "IDLE": ORB_IDLE,
    "PENDING_REVIEW": ORB_PENDING_REVIEW,
    "PENDING": ORB_PENDING_REVIEW,
    "GEMINI_READING": ORB_GEMINI_READING,
    "READING": ORB_GEMINI_READING,
    "BLOCKED": ORB_BLOCKED,
    "VERDICT_BLOCK": ORB_BLOCKED,
    "VERDICT_BLOCKED": ORB_BLOCKED,
    "BLOCK": ORB_BLOCKED,
    "OFFLINE": ORB_OFFLINE,
    "DISCONNECTED": ORB_OFFLINE,
}


def normalize_orb_state(value: Any) -> str | None:
    if value is None:
        return None
    token = str(value).strip().upper().replace("-", "_").replace(" ", "_")
    return _ORB_ALIASES.get(token)


def _as_bool(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes", "y", "on"}:
            return True
        if low in {"false", "0", "no", "n", "off", ""}:
            return False
    return default


def _as_int(value: Any, *, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _first_session_id(message: Mapping[str, Any], payload: Mapping[str, Any]) -> str | None:
    for key in ("advisor_session_id", "gemini_session_id", "active_session_id"):
        for source in (message, payload):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


class AdvisorStateStore:
    """In-memory projection of daemon state for the orb and PWA trigger flow."""

    def __init__(self, *, max_logs: int = 300, max_tasks: int = 2000) -> None:
        self._lock = threading.RLock()
        self._listeners: list[Callable[[], None]] = []
        self._max_logs = max(10, int(max_logs))
        self._max_tasks = max(100, int(max_tasks))

        self._connection_status = "disconnected"
        self._last_error: str | None = None
        self._boot_id: str | None = None
        self._last_seq = 0

        self._active_session_id: str | None = None
        self._sessions: dict[str, dict[str, Any]] = {}
        self._tasks: dict[str, dict[str, Any]] = {}
        self._task_order: list[str] = []

        self._pending_ids: dict[str, set[str]] = {}
        self._pending_extra: dict[str, int] = {}
        self._server_orb: dict[str, str] = {}
        self._orb_fallback_counts: dict[str, dict[str, int]] = {}

        self._logs: list[dict[str, Any]] = []
        self._log_ids: set[Any] = set()
        self._tunnel_status: dict[str, Any] = {}
        self._paused_writes = False
        self._fork_confirmation: dict[str, Any] | None = None
        self._latest_verdict: dict[str, Any] | None = None
        self._verdicts_by_session: dict[str, dict[str, Any]] = {}
        self._fork_confirmations_by_session: dict[str, dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Listeners
    # ------------------------------------------------------------------
    def add_listener(self, callback: Callable[[], None]) -> None:
        if not callable(callback):
            return
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[], None]) -> None:
        with self._lock:
            try:
                self._listeners.remove(callback)
            except ValueError:
                pass

    subscribe = add_listener
    unsubscribe = remove_listener

    def _notify(self) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                continue

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------
    @property
    def connection_status(self) -> str:
        with self._lock:
            return self._connection_status

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connection_status == "connected"

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def set_connection_status(self, status: Any, error: str | None = None) -> None:
        if isinstance(status, bool):
            normalized = "connected" if status else "disconnected"
        else:
            raw = str(status or "disconnected").strip().lower()
            if raw in {"online", "ok", "open", "authenticated"}:
                normalized = "connected"
            elif raw in {"offline", "closed", "close", "error", "failed"}:
                normalized = "disconnected"
            else:
                normalized = raw
        with self._lock:
            self._connection_status = normalized
            if error is not None:
                self._last_error = str(error)[:500]
            elif normalized == "connected":
                self._last_error = None
        self._notify()

    def set_connected(self, connected: bool, error: str | None = None) -> None:
        self.set_connection_status(bool(connected), error=error)

    def mark_disconnected(self, reason: str | None = None) -> None:
        self.set_connection_status("disconnected", error=reason)

    # ------------------------------------------------------------------
    # Message ingestion
    # ------------------------------------------------------------------
    def apply_message(self, message: Mapping[str, Any]) -> bool:
        """Apply one downstream WS message. Returns True if state changed."""

        if not isinstance(message, Mapping):
            return False
        changed = False
        with self._lock:
            changed = self._apply_locked(message)
        if changed:
            self._notify()
        return changed

    def _reset_for_new_boot_locked(self, boot_id: str) -> None:
        self._boot_id = boot_id
        self._last_seq = 0
        self._active_session_id = None
        self._sessions = {}
        self._tasks = {}
        self._task_order = []
        self._pending_ids = {}
        self._pending_extra = {}
        self._server_orb = {}
        self._orb_fallback_counts = {}
        self._logs = []
        self._log_ids = set()
        self._tunnel_status = {}
        self._fork_confirmation = None
        self._latest_verdict = None
        self._verdicts_by_session = {}
        self._fork_confirmations_by_session = {}

    def _handle_boot_locked(self, message: Mapping[str, Any], mtype: str) -> bool:
        """Update boot_id; returns False if the message is from an old boot."""

        boot_id = message.get("boot_id")
        if not isinstance(boot_id, str) or not boot_id:
            return True
        if self._boot_id is None:
            self._boot_id = boot_id
            return True
        if self._boot_id != boot_id:
            if mtype in {"auth_ok", "full_resync", "daemon_started"}:
                self._reset_for_new_boot_locked(boot_id)
                return True
            # A delayed event from an older boot must never contaminate state.
            return False
        return True

    def _accept_seq_locked(self, message: Mapping[str, Any]) -> bool:
        seq = message.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            return True
        if seq <= self._last_seq:
            return False
        self._last_seq = seq
        return True

    def _apply_locked(self, message: Mapping[str, Any]) -> bool:
        mtype = str(message.get("type") or "")
        if not mtype:
            return False
        if mtype == "error":
            self._last_error = str(
                message.get("message") or message.get("error") or "unknown error"
            )[:500]
            return True
        if not self._handle_boot_locked(message, mtype):
            return False

        if mtype == "auth_ok":
            self._connection_status = "connected"
            self._last_error = None
            self._apply_auth_ok_locked(message)
            return True
        if mtype == "full_resync":
            self._connection_status = "connected"
            self._last_error = None
            self._apply_full_resync_locked(message)
            return True
        if mtype == "daemon_started":
            self._connection_status = "connected"
            return True

        if not self._accept_seq_locked(message):
            return False
        self._connection_status = "connected"
        return self._apply_event_locked(mtype, message)

    # ------------------------------------------------------------------
    # Snapshot-like messages
    # ------------------------------------------------------------------
    def _apply_auth_ok_locked(self, message: Mapping[str, Any]) -> None:
        session_summaries = message.get("sessions_summary")
        if isinstance(session_summaries, list):
            for summary in session_summaries:
                if isinstance(summary, Mapping):
                    self._upsert_session_locked(summary)
        active_summary = message.get("active_session")
        if isinstance(active_summary, Mapping):
            self._upsert_session_locked(active_summary)
        active_id = _first_session_id(message, {})
        if active_id:
            self._active_session_id = active_id
        # Pending counts from auth_ok are a fallback until task events refine them.
        if isinstance(session_summaries, list):
            for summary in session_summaries:
                if not isinstance(summary, Mapping):
                    continue
                sid = summary.get("advisor_session_id")
                if isinstance(sid, str) and sid:
                    count = _as_int(summary.get("pending_count"), default=0)
                    if sid not in self._pending_ids:
                        self._pending_extra[sid] = max(0, count)
        if "tunnel_status" in message:
            self._set_tunnel_locked(message.get("tunnel_status"))
        if "paused_writes" in message:
            self._paused_writes = _as_bool(message.get("paused_writes"))

    def _apply_full_resync_locked(self, message: Mapping[str, Any]) -> None:
        sessions = message.get("sessions")
        if not isinstance(sessions, list):
            sessions = message.get("sessions_summary")
        self._sessions = {}
        self._tasks = {}
        self._task_order = []
        self._pending_ids = {}
        self._pending_extra = {}
        self._server_orb = {}
        self._orb_fallback_counts = {}
        self._verdicts_by_session = {}
        self._fork_confirmations_by_session = {}
        self._fork_confirmation = None
        self._latest_verdict = None
        if isinstance(sessions, list):
            for summary in sessions:
                if isinstance(summary, Mapping):
                    self._upsert_session_locked(summary)
        active_summary = message.get("active_session")
        if isinstance(active_summary, Mapping):
            self._upsert_session_locked(active_summary)
        active_id = _first_session_id(message, {})
        if not active_id and self._sessions:
            active_id = next(iter(self._sessions))
        self._active_session_id = active_id

        pending_tasks = message.get("pending_tasks")
        if not isinstance(pending_tasks, list):
            pending_tasks = message.get("pending")
        if isinstance(pending_tasks, list):
            for task_payload in pending_tasks:
                if not isinstance(task_payload, Mapping):
                    continue
                task = self._store_task_locked(dict(task_payload), message)
                if task.get("review_state") in PENDING_REVIEW_STATES:
                    sid = task.get("advisor_session_id")
                    if isinstance(sid, str) and sid:
                        self._pending_ids.setdefault(sid, set()).add(task["task_id"])
                        self._pending_extra.pop(sid, None)

        # Seed the latest task summary for every session so orb logic has data.
        for sid, session in list(self._sessions.items()):
            latest = session.get("latest_task")
            if isinstance(latest, Mapping):
                seeded = dict(latest)
                seeded["advisor_session_id"] = sid
                seeded.setdefault("task_id", latest.get("task_id"))
                if seeded.get("task_id"):
                    self._store_task_locked(seeded, message, create_session=False)
            summary_pending = _as_int(session.get("pending_count"), default=0)
            tracked = len(self._pending_ids.get(sid, set()))
            if summary_pending > tracked:
                self._pending_extra[sid] = summary_pending - tracked
            else:
                self._pending_extra.pop(sid, None)

        if "tunnel_status" in message:
            self._set_tunnel_locked(message.get("tunnel_status"))
        if "paused_writes" in message:
            self._paused_writes = _as_bool(message.get("paused_writes"))
        if isinstance(message.get("latest_verdict"), Mapping):
            lv = copy.deepcopy(
                {str(k): v for k, v in message["latest_verdict"].items()}
            )
            self._latest_verdict = lv
            if active_id:
                self._verdicts_by_session[active_id] = copy.deepcopy(lv)

        recent_logs = message.get("recent_logs")
        if isinstance(recent_logs, list):
            self._logs = []
            self._log_ids = set()
            for entry in recent_logs:
                if isinstance(entry, Mapping):
                    self._append_log_locked(dict(entry))

        seq = message.get("seq")
        if isinstance(seq, int) and not isinstance(seq, bool) and seq > self._last_seq:
            self._last_seq = seq

    def _upsert_session_locked(self, raw: Mapping[str, Any]) -> None:
        sid = raw.get("advisor_session_id")
        if not isinstance(sid, str) or not sid:
            return
        merged = copy.deepcopy(self._sessions.get(sid, {}))
        for key, value in raw.items():
            if value is not None:
                merged[key] = copy.deepcopy(value)
        merged["advisor_session_id"] = sid
        if "pending_count" not in merged:
            merged["pending_count"] = 0
        if "has_valid_pass" not in merged:
            merged["has_valid_pass"] = _as_bool(merged.get("has_valid_pass"), default=False)
        self._sessions[sid] = merged

    def _set_tunnel_locked(self, raw: Any) -> None:
        if isinstance(raw, Mapping):
            self._tunnel_status = copy.deepcopy({str(k): v for k, v in raw.items()})
        elif isinstance(raw, str):
            status = raw.strip().lower()
            self._tunnel_status = {
                "running": status == "running",
                "status": status,
                "provider": None,
                "public_url": None,
                "remote_mcp_url": None,
            }
        else:
            self._tunnel_status = {}

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------
    @staticmethod
    def _merged_fields(message: Mapping[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        nested = message.get("payload")
        if isinstance(nested, Mapping):
            fields.update(nested)
        for key, value in message.items():
            if key == "payload":
                continue
            if value is not None:
                fields[key] = value
        return fields

    def _resolve_session_id_locked(
        self, fields: Mapping[str, Any], message: Mapping[str, Any]
    ) -> str | None:
        # Task payload fields always win over envelope projections. This is
        # essential during full_resync where the envelope carries the active
        # session id while pending_tasks include other sessions.
        for key in ("advisor_session_id", "gemini_session_id"):
            for source in (fields, message):
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        ag_id = fields.get("ag_session_id") or message.get("ag_session_id")
        if isinstance(ag_id, str) and ag_id:
            for existing_sid, session in self._sessions.items():
                if session.get("ag_session_id") == ag_id:
                    return existing_sid
        return None

    def _ensure_session_locked(
        self,
        sid: str | None,
        fields: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        if not sid:
            return None
        session = self._sessions.get(sid)
        if session is None:
            session = {
                "advisor_session_id": sid,
                "ag_session_id": fields.get("ag_session_id"),
                "workspace_id": fields.get("workspace_id"),
                "workspace_path": fields.get("workspace_path"),
                "title": None,
                "gemini_chat_url": None,
                "current_generation": _as_int(fields.get("generation"), default=1) or 1,
                "auto_submit_mode": "key_only",
                "pending_count": 0,
                "latest_task": None,
                "latest_snapshot_hash": None,
                "has_valid_pass": False,
                "valid_pass_task_id": None,
            }
            self._sessions[sid] = session
        # Fresh daemon + first hook: the server auto-selects the first session.
        # Adopt it locally so orb/hover/prompt are never stuck on "no active session".
        if self._active_session_id is None:
            self._active_session_id = sid
        return session

    def _store_task_locked(
        self,
        raw: Mapping[str, Any],
        message: Mapping[str, Any],
        *,
        create_session: bool = True,
    ) -> dict[str, Any]:
        task_id = raw.get("task_id")
        if not isinstance(task_id, str) or not task_id:
            task_id = f"_unknown_{len(self._tasks) + 1}"
        fields = self._merged_fields(message)
        fields.update(raw)
        sid = self._resolve_session_id_locked(fields, message)
        if sid is None:
            existing = self._tasks.get(task_id)
            if existing:
                sid = existing.get("advisor_session_id")
        task = copy.deepcopy(self._tasks.get(task_id, {}))
        for key, value in raw.items():
            task[key] = copy.deepcopy(value)
        task["task_id"] = task_id
        if sid and not task.get("advisor_session_id"):
            task["advisor_session_id"] = sid
        elif sid:
            task["advisor_session_id"] = sid
        if "generation" in task:
            task["generation"] = _as_int(task.get("generation"), default=1)
        if "review_state" in task and task["review_state"] is not None:
            task["review_state"] = str(task["review_state"])
        if "verdict" in task and task["verdict"] is not None:
            task["verdict"] = str(task["verdict"])
        if "user_confirmed" in task:
            task["user_confirmed"] = _as_bool(task.get("user_confirmed"), default=False)
        task["_seen_order"] = len(self._task_order) + 1
        self._tasks[task_id] = task
        self._task_order.append(task_id)
        if len(self._task_order) > self._max_tasks:
            drop = self._task_order.pop(0)
            if drop != task_id:
                self._tasks.pop(drop, None)
        if create_session:
            self._ensure_session_locked(task.get("advisor_session_id"), task)
        return task

    @staticmethod
    def _task_is_valid_pass(task: Mapping[str, Any], session: Mapping[str, Any] | None) -> bool:
        if str(task.get("review_state") or "") != "READY":
            return False
        if str(task.get("verdict") or "") != "PASS":
            return False
        confirmed = task.get("user_confirmed", True)
        if not _as_bool(confirmed, default=True):
            return False
        if session is not None:
            current_gen = session.get("current_generation")
            gen = task.get("generation")
            if current_gen is not None and gen is not None:
                if _as_int(gen) != _as_int(current_gen):
                    return False
            task_hash = task.get("snapshot_hash")
            latest_hash = session.get("latest_snapshot_hash")
            if task_hash and latest_hash and task_hash != latest_hash:
                return False
        return True

    @staticmethod
    def _latest_task_summary(sid: str, task: Mapping[str, Any]) -> dict[str, Any]:
        keys = (
            "task_id",
            "generation",
            "stage",
            "snapshot_hash",
            "review_state",
            "verdict",
            "user_confirmed",
            "created_at",
            "updated_at",
            "error_msg",
            "intent",
            "question",
            "trigger_type",
        )
        summary = {key: task.get(key) for key in keys if task.get(key) is not None}
        summary["task_id"] = task.get("task_id")
        summary["advisor_session_id"] = sid
        return summary

    def _update_session_from_task_locked(
        self,
        sid: str | None,
        task: Mapping[str, Any],
        *,
        new_task: bool,
    ) -> None:
        session = self._ensure_session_locked(sid, task)
        if session is None:
            return
        task_id = task.get("task_id")
        if new_task:
            gen = _as_int(task.get("generation"), default=0)
            current_gen = _as_int(session.get("current_generation"), default=1) or 1
            if gen > current_gen:
                session["current_generation"] = gen
            if task.get("snapshot_hash"):
                session["latest_snapshot_hash"] = task.get("snapshot_hash")
            session["latest_task"] = self._latest_task_summary(str(sid), task)
            is_valid = self._task_is_valid_pass(task, session)
            session["has_valid_pass"] = is_valid
            session["valid_pass_task_id"] = task_id if is_valid else None
            return

        latest = session.get("latest_task") if isinstance(session.get("latest_task"), Mapping) else None
        if latest is None or latest.get("task_id") == task_id:
            if task.get("review_state") is not None:
                prev = session.get("latest_task")
                merged = dict(prev) if isinstance(prev, Mapping) else {}
                merged.update(self._latest_task_summary(str(sid), task))
                session["latest_task"] = merged
                if task.get("snapshot_hash"):
                    session["latest_snapshot_hash"] = task.get("snapshot_hash")
            if task.get("snapshot_hash"):
                session["latest_snapshot_hash"] = task.get("snapshot_hash")
            is_valid = self._task_is_valid_pass(task, session)
            session["has_valid_pass"] = is_valid
            session["valid_pass_task_id"] = task_id if is_valid else None
        elif task_id == session.get("valid_pass_task_id"):
            if not self._task_is_valid_pass(task, session):
                session["has_valid_pass"] = False
                session["valid_pass_task_id"] = None

    def _touch_pending_session_locked(self, sid: str | None) -> None:
        if not sid:
            return
        self._pending_extra[sid] = 0
        self._pending_ids.setdefault(sid, set())
        self._orb_fallback_counts.pop(sid, None)

    def _retire_older_generation_pending_locked(
        self, sid: str | None, new_generation: int
    ) -> None:
        if not sid or new_generation <= 0:
            return
        pending = self._pending_ids.get(sid)
        if not pending:
            return
        for task_id in list(pending):
            existing = self._tasks.get(task_id)
            if existing is None:
                pending.discard(task_id)
                continue
            old_generation = _as_int(existing.get("generation"), default=0)
            if old_generation > 0 and old_generation < new_generation:
                existing["review_state"] = "STALE"
                existing["verdict"] = "STALE"
                existing["user_confirmed"] = False
                existing["error_msg"] = "SUPERSEDED_BY_NEW_GENERATION"
                pending.discard(task_id)

    def _apply_task_created_locked(self, fields: Mapping[str, Any], message: Mapping[str, Any]) -> bool:
        task = self._store_task_locked(fields, message)
        sid = task.get("advisor_session_id")
        self._touch_pending_session_locked(sid)
        self._server_orb.pop(sid, None) if sid else None
        self._orb_fallback_counts.pop(sid, None) if sid else None
        self._update_session_from_task_locked(sid, task, new_task=True)
        if sid and task.get("review_state") in PENDING_REVIEW_STATES:
            self._retire_older_generation_pending_locked(sid, _as_int(task.get("generation"), default=0))
        if task.get("review_state") in PENDING_REVIEW_STATES:
            if sid:
                self._pending_ids.setdefault(sid, set()).add(task["task_id"])
        elif task.get("review_state") in TERMINAL_REVIEW_STATES:
            if sid:
                self._pending_ids.setdefault(sid, set()).discard(task["task_id"])
        response = fields.get("response") if isinstance(fields.get("response"), Mapping) else {}
        cached = fields.get("cached_verdict") or response.get("cached_verdict")
        if isinstance(cached, Mapping) and cached.get("verdict") and not task.get("verdict"):
            task["verdict"] = str(cached.get("verdict"))
            task["user_confirmed"] = _as_bool(cached.get("user_confirmed"), default=True)
            self._update_session_from_task_locked(sid, task, new_task=False)
        if task.get("review_state") == "READY" and task.get("verdict"):
            self._record_verdict_locked(sid, task)
        return True

    def _apply_task_state_changed_locked(
        self, fields: Mapping[str, Any], message: Mapping[str, Any]
    ) -> bool:
        task = self._store_task_locked(fields, message)
        sid = task.get("advisor_session_id")
        self._touch_pending_session_locked(sid)
        if sid:
            self._server_orb.pop(sid, None)
            self._orb_fallback_counts.pop(sid, None)
        state = task.get("review_state")
        if sid:
            pending = self._pending_ids.setdefault(sid, set())
            if state in PENDING_REVIEW_STATES:
                pending.add(task["task_id"])
            elif state in TERMINAL_REVIEW_STATES:
                pending.discard(task["task_id"])
        self._update_session_from_task_locked(sid, task, new_task=False)
        return True

    def _apply_verdict_ready_locked(
        self, fields: Mapping[str, Any], message: Mapping[str, Any]
    ) -> bool:
        task = self._store_task_locked(fields, message)
        sid = task.get("advisor_session_id")
        self._touch_pending_session_locked(sid)
        if sid:
            self._server_orb.pop(sid, None)
            self._orb_fallback_counts.pop(sid, None)
            self._pending_ids.setdefault(sid, set()).discard(task["task_id"])
        task["review_state"] = str(task.get("review_state") or "READY")
        if task.get("verdict") is None and fields.get("verdict") is not None:
            task["verdict"] = str(fields.get("verdict"))
        if "user_confirmed" not in task:
            task["user_confirmed"] = True
        else:
            task["user_confirmed"] = _as_bool(task.get("user_confirmed"), default=True)
        for key in ("summary_one_line", "advice_for_ag", "issues", "verdict_source", "validated_at"):
            if fields.get(key) is not None:
                task[key] = copy.deepcopy(fields[key])
        # Ensure verdict_ready data is reflected in the stored record.
        self._tasks[task["task_id"]] = task
        self._update_session_from_task_locked(sid, task, new_task=False)
        self._record_verdict_locked(sid, task)
        return True

    def _record_verdict_locked(self, sid: str | None, task: Mapping[str, Any]) -> None:
        snapshot = copy.deepcopy(dict(task))
        if sid:
            self._verdicts_by_session[sid] = snapshot
        if not sid or sid == self._active_session_id:
            self._latest_verdict = copy.deepcopy(snapshot)

    def _apply_orb_state_changed_locked(
        self, fields: Mapping[str, Any], message: Mapping[str, Any]
    ) -> bool:
        state = normalize_orb_state(fields.get("state") or fields.get("orb_state"))
        if state is None:
            return False
        sid = self._resolve_session_id_locked(fields, message)
        if self._active_session_id is None:
            active_hint = fields.get("active_session_id") or sid
            if isinstance(active_hint, str) and active_hint:
                self._active_session_id = active_hint
        if sid:
            self._server_orb[sid] = state
            counts = self._orb_fallback_counts.setdefault(sid, {})
            if "pending_count" in fields:
                counts["pending_count"] = _as_int(fields.get("pending_count"), default=0)
            if "session_pending_count" in fields:
                counts["session_pending_count"] = _as_int(
                    fields.get("session_pending_count"), default=0
                )
            if "background_pending_count" in fields:
                counts["background_pending_count"] = _as_int(
                    fields.get("background_pending_count"), default=0
                )
        return True

    def _apply_session_switched_locked(self, fields: Mapping[str, Any]) -> bool:
        sid = _first_session_id(fields, {})
        if not sid:
            return False
        self._active_session_id = sid
        session = self._ensure_session_locked(sid, fields)
        if session is not None:
            for key in (
                "ag_session_id",
                "title",
                "gemini_chat_url",
                "workspace_id",
                "workspace_path",
                "current_generation",
                "auto_submit_mode",
            ):
                if fields.get(key) is not None:
                    session[key] = copy.deepcopy(fields[key])
            if fields.get("gemini_chat_url") is not None:
                session["gemini_chat_url"] = fields.get("gemini_chat_url")
            elif "gemini_chat_url" in fields and fields.get("gemini_chat_url") is None:
                session["gemini_chat_url"] = None
        return True

    def _apply_session_mode_changed_locked(self, fields: Mapping[str, Any]) -> bool:
        sid = _first_session_id(fields, {})
        mode = fields.get("auto_submit_mode") or fields.get("mode")
        if sid and isinstance(mode, str):
            session = self._ensure_session_locked(sid, fields)
            if session is not None:
                session["auto_submit_mode"] = mode
                return True
        return False

    def _apply_fork_snapshot_updated_locked(
        self, fields: Mapping[str, Any], message: Mapping[str, Any]
    ) -> bool:
        sid = self._resolve_session_id_locked(fields, message)
        session = self._ensure_session_locked(sid, fields)
        if session is not None:
            if fields.get("fork_snapshot_id"):
                session["fork_snapshot_id"] = fields.get("fork_snapshot_id")
            if fields.get("snapshot_id"):
                session["fork_snapshot_id"] = fields.get("snapshot_id")
            if isinstance(fields.get("fork_snapshot"), Mapping):
                session["fork_snapshot"] = copy.deepcopy(fields.get("fork_snapshot"))
            elif fields.get("snapshot_id") and fields.get("source_type"):
                session["fork_snapshot"] = copy.deepcopy(dict(fields))
            return True
        return bool(fields)

    def _apply_event_locked(self, mtype: str, message: Mapping[str, Any]) -> bool:
        fields = self._merged_fields(message)
        if mtype == "task_created":
            return self._apply_task_created_locked(fields, message)
        if mtype == "task_state_changed":
            return self._apply_task_state_changed_locked(fields, message)
        if mtype == "verdict_ready":
            return self._apply_verdict_ready_locked(fields, message)
        if mtype == "orb_state_changed":
            return self._apply_orb_state_changed_locked(fields, message)
        if mtype == "process_log_appended":
            return self._append_log_locked(fields)
        if mtype == "tunnel_state_changed":
            self._set_tunnel_locked(fields)
            return True
        if mtype == "session_switched":
            return self._apply_session_switched_locked(fields)
        if mtype == "session_mode_changed":
            return self._apply_session_mode_changed_locked(fields)
        if mtype == "fork_snapshot_updated":
            return self._apply_fork_snapshot_updated_locked(fields, message)
        if mtype == "fork_confirmation_needed":
            copy_fields = copy.deepcopy(dict(fields))
            sid = self._resolve_session_id_locked(fields, message)
            if sid:
                self._fork_confirmations_by_session[sid] = copy_fields
            if not sid or sid == self._active_session_id:
                self._fork_confirmation = copy_fields
            return True
        if mtype == "daemon_started":
            return True
        # Unknown event types still consume their sequence number.
        return bool(mtype)

    def _append_log_locked(self, entry: dict[str, Any]) -> bool:
        log_id = entry.get("log_id")
        if log_id is not None and log_id in self._log_ids:
            return False
        normalized = copy.deepcopy(entry)
        if log_id is not None:
            self._log_ids.add(log_id)
        self._logs.insert(0, normalized)
        if len(self._logs) > self._max_logs:
            removed = self._logs.pop()
            removed_id = removed.get("log_id")
            if removed_id is not None:
                self._log_ids.discard(removed_id)
        return True

    # ------------------------------------------------------------------
    # HTTP refresh helpers (used by the orb app after local API actions)
    # ------------------------------------------------------------------
    def apply_sessions_payload(self, payload: Any) -> bool:
        sessions: Iterable[Any]
        if isinstance(payload, Mapping):
            maybe = payload.get("sessions")
            sessions = maybe if isinstance(maybe, list) else []
        elif isinstance(payload, list):
            sessions = payload
        else:
            return False
        changed = False
        with self._lock:
            for raw in sessions:
                if not isinstance(raw, Mapping):
                    continue
                sid = raw.get("advisor_session_id")
                if not isinstance(sid, str) or not sid:
                    continue
                self._upsert_session_locked(raw)
                changed = True
                latest = raw.get("latest_task")
                if isinstance(latest, Mapping) and latest.get("task_id"):
                    seeded = dict(latest)
                    seeded["advisor_session_id"] = sid
                    if seeded.get("snapshot_hash") is None and raw.get("latest_snapshot_hash"):
                        seeded["snapshot_hash"] = raw.get("latest_snapshot_hash")
                    self._store_task_locked(seeded, {}, create_session=False)
            active = payload.get("active_session_id") if isinstance(payload, Mapping) else None
            if isinstance(active, str) and active:
                self._active_session_id = active
            elif self._active_session_id is None and self._sessions:
                self._active_session_id = next(iter(self._sessions))
        if changed:
            self._notify()
        return changed

    def apply_session_update(self, session: Mapping[str, Any]) -> bool:
        if not isinstance(session, Mapping):
            return False
        return self.apply_sessions_payload({"sessions": [session]})

    def apply_tunnel_payload(self, tunnel: Any) -> bool:
        with self._lock:
            self._set_tunnel_locked(tunnel)
        self._notify()
        return True

    # ------------------------------------------------------------------
    # Derived state
    # ------------------------------------------------------------------
    @property
    def boot_id(self) -> str | None:
        with self._lock:
            return self._boot_id

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._last_seq

    @property
    def active_session_id(self) -> str | None:
        with self._lock:
            return self._active_session_id

    @property
    def active_session(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._active_session_id:
                return None
            session = self._sessions.get(self._active_session_id)
            return copy.deepcopy(session) if session is not None else None

    @property
    def sessions(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._sessions)

    @property
    def tasks(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._tasks)

    @property
    def gemini_chat_url(self) -> str | None:
        with self._lock:
            session = self._sessions.get(self._active_session_id or "")
            if not session:
                return None
            url = session.get("gemini_chat_url")
            return url if isinstance(url, str) and url else None

    @property
    def has_valid_pass(self) -> bool:
        with self._lock:
            session = self._sessions.get(self._active_session_id or "")
            if not session:
                return False
            return _as_bool(session.get("has_valid_pass"), default=False)

    @property
    def auto_submit_mode(self) -> str:
        with self._lock:
            session = self._sessions.get(self._active_session_id or "")
            if not session:
                return "key_only"
            return str(session.get("auto_submit_mode") or "key_only")

    @property
    def tunnel_status(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._tunnel_status)

    @property
    def tunnel_running(self) -> bool:
        with self._lock:
            if _as_bool(self._tunnel_status.get("running"), default=False):
                return True
            return str(self._tunnel_status.get("status") or "").lower() == "running"

    @property
    def paused_writes(self) -> bool:
        with self._lock:
            return self._paused_writes

    @property
    def latest_verdict(self) -> dict[str, Any] | None:
        with self._lock:
            sid = self._active_session_id
            if sid:
                value = self._verdicts_by_session.get(sid)
                return copy.deepcopy(value) if value is not None else None
            return copy.deepcopy(self._latest_verdict)

    @property
    def fork_confirmation(self) -> dict[str, Any] | None:
        with self._lock:
            sid = self._active_session_id
            if sid:
                value = self._fork_confirmations_by_session.get(sid)
                return copy.deepcopy(value) if value is not None else None
            return copy.deepcopy(self._fork_confirmation)

    @property
    def recent_logs(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._logs)

    def logs_for_session(
        self,
        advisor_session_id: str | None = None,
        *,
        log_type: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sid = advisor_session_id if advisor_session_id is not None else self.active_session_id
        with self._lock:
            out: list[dict[str, Any]] = []
            for entry in self._logs:
                if sid and entry.get("advisor_session_id") not in (None, sid):
                    continue
                if log_type and entry.get("log_type") != log_type:
                    continue
                out.append(copy.deepcopy(entry))
                if len(out) >= limit:
                    break
            return out

    def _pending_for_session_locked(self, sid: str) -> int:
        ids = self._pending_ids.get(sid)
        extra = int(self._pending_extra.get(sid, 0) or 0)
        tracked = len(ids) if ids is not None else 0
        return tracked + max(0, extra)

    def _all_pending_sessions_locked(self) -> set[str]:
        return (
            set(self._pending_ids.keys())
            | set(self._pending_extra.keys())
            | set(self._sessions.keys())
        )

    @property
    def active_pending_count(self) -> int:
        with self._lock:
            sid = self._active_session_id
            if not sid:
                return 0
            return self._pending_for_session_locked(sid)

    @property
    def pending_count(self) -> int:
        with self._lock:
            total = 0
            for sid in self._all_pending_sessions_locked():
                total += self._pending_for_session_locked(sid)
            if total == 0:
                fallback = self._active_fallback_counts_locked()
                if fallback is not None:
                    return max(0, fallback.get("pending_count", 0))
            return total

    @property
    def background_pending_count(self) -> int:
        with self._lock:
            active = self._active_session_id
            total_bg = 0
            for sid in self._all_pending_sessions_locked():
                if sid == active:
                    continue
                total_bg += self._pending_for_session_locked(sid)
            if total_bg == 0:
                fallback = self._active_fallback_counts_locked()
                if fallback is not None:
                    return max(0, fallback.get("background_pending_count", 0))
            return total_bg

    def _active_fallback_counts_locked(self) -> dict[str, int] | None:
        sid = self._active_session_id
        if not sid:
            return None
        counts = self._orb_fallback_counts.get(sid)
        if counts and "pending_count" in counts and self._pending_for_session_locked(sid) == 0:
            return counts
        return None

    def _active_tasks_locked(self) -> list[dict[str, Any]]:
        sid = self._active_session_id
        if not sid:
            return []
        session = self._sessions.get(sid) or {}
        current_gen = _as_int(session.get("current_generation"), default=0)
        tasks = [
            t
            for t in self._tasks.values()
            if t.get("advisor_session_id") == sid
        ]
        if current_gen > 0:
            current = [t for t in tasks if _as_int(t.get("generation"), default=0) == current_gen]
            if current:
                return current
            # If we only know the latest summary task without generation, keep it.
            if any("generation" not in t for t in tasks):
                return tasks
        return tasks

    def _compute_orb_state_locked(self) -> str:
        if self._connection_status != "connected":
            return ORB_OFFLINE
        sid = self._active_session_id
        if sid and sid in self._server_orb:
            hint = self._server_orb[sid]
            if hint:
                return hint
        tasks = self._active_tasks_locked()
        for task in tasks:
            state = str(task.get("review_state") or "")
            verdict = str(task.get("verdict") or "")
            if state in {"STALE", "ERROR"} or verdict in {"STALE", "ERROR"}:
                return ORB_BLOCKED
            if verdict == "BLOCK" and state in {"READY", "STALE"}:
                return ORB_BLOCKED
        if any(str(t.get("review_state") or "") == "GEMINI_READING" for t in tasks):
            return ORB_GEMINI_READING
        if any(str(t.get("review_state") or "") == "PENDING_TRIGGER" for t in tasks):
            return ORB_PENDING_REVIEW
        session = self._sessions.get(sid or "")
        if session:
            latest = session.get("latest_task")
            if isinstance(latest, Mapping):
                state = str(latest.get("review_state") or "")
                verdict = str(latest.get("verdict") or "")
                if state in {"STALE", "ERROR"} or verdict in {"STALE", "ERROR"}:
                    return ORB_BLOCKED
                if verdict == "BLOCK" and state in {"READY", "STALE"}:
                    return ORB_BLOCKED
            if session.get("has_valid_pass") and self._pending_for_session_locked(sid or "") == 0:
                return ORB_IDLE
        return ORB_IDLE

    @property
    def orb_state(self) -> str:
        with self._lock:
            return self._compute_orb_state_locked()

    # ------------------------------------------------------------------
    # Hover capsule, trigger prompts and multi-session isolation
    # ------------------------------------------------------------------
    def hover_lines(self) -> list[str]:
        with self._lock:
            sid = self._active_session_id
            session = self._sessions.get(sid or "")
            if not session:
                line1 = "会话: 无活跃会话 · Gemini: 未绑定"
            else:
                ag_id = str(session.get("ag_session_id") or "").strip() or "未知"
                title = str(session.get("title") or "").strip()
                bound = "已绑定" if session.get("gemini_chat_url") else "未绑定"
                if title and title != ag_id:
                    line1 = f"会话: {title} ({ag_id}) · Gemini: {bound}"
                else:
                    line1 = f"会话: {ag_id} · Gemini: {bound}"
            active_pending = self._pending_for_session_locked(sid) if sid else 0
            bg = 0
            for other_sid in self._all_pending_sessions_locked():
                if other_sid == sid:
                    continue
                bg += self._pending_for_session_locked(other_sid)
            if active_pending == 0 and bg == 0:
                fallback = self._active_fallback_counts_locked()
                if fallback is not None:
                    active_pending = fallback.get("session_pending_count", active_pending)
                    bg = fallback.get("background_pending_count", bg)
            line2 = f"待审: {active_pending} (后台其他会话待审: {bg})"
            latest_hash = session.get("latest_snapshot_hash") if session else None
            short_hash = str(latest_hash)[:12] if latest_hash else ""
            has_pass = _as_bool(session.get("has_valid_pass"), default=False) if session else False
            if has_pass:
                line3 = (
                    f"终审: 已有有效 PASS ({short_hash})"
                    if short_hash
                    else "终审: 已有有效 PASS"
                )
            else:
                line3 = (
                    f"终审: 无有效 PASS ({short_hash})"
                    if short_hash
                    else "终审: 无有效 PASS"
                )
            return [line1, line2, line3]

    def _active_pending_task_locked(self) -> dict[str, Any] | None:
        sid = self._active_session_id
        if not sid:
            return None
        pending_ids = self._pending_ids.get(sid) or set()
        candidates: list[dict[str, Any]] = []
        for task_id in pending_ids:
            task = self._tasks.get(task_id)
            if not task:
                continue
            if task.get("advisor_session_id") != sid:
                continue
            if str(task.get("review_state") or "") not in PENDING_REVIEW_STATES:
                continue
            candidates.append(task)
        if not candidates:
            session = self._sessions.get(sid) or {}
            latest = session.get("latest_task")
            if isinstance(latest, Mapping) and str(latest.get("review_state") or "") in PENDING_REVIEW_STATES:
                candidates.append(dict(latest))
        if not candidates:
            return None
        # Newest created_at/order wins; prefer an explicitly PENDING_TRIGGER task.
        def sort_key(task: Mapping[str, Any]) -> tuple[str, int, int]:
            return (
                str(task.get("created_at") or task.get("updated_at") or ""),
                _as_int(task.get("_seen_order"), default=0),
                1 if task.get("review_state") == "PENDING_TRIGGER" else 0,
            )

        return max(candidates, key=sort_key)

    def current_trigger_prompt(self) -> str:
        with self._lock:
            task = self._active_pending_task_locked()
            if task and task.get("task_id"):
                return f"@顾问 审阅 {task['task_id']}"
            return "@顾问 审阅"

    def fork_handoff_prompt(self) -> str:
        with self._lock:
            session = self._sessions.get(self._active_session_id or "")
            if session and session.get("ag_session_id"):
                return f"@顾问 保存交接快照 {session['ag_session_id']}"
            return "@顾问 保存交接快照"

    def snapshot_state(self) -> dict[str, Any]:
        """Return a JSON-friendly snapshot (useful for diagnostics/tests)."""

        with self._lock:
            return {
                "connection_status": self._connection_status,
                "connected": self._connection_status == "connected",
                "boot_id": self._boot_id,
                "last_seq": self._last_seq,
                "active_session_id": self._active_session_id,
                "active_session": copy.deepcopy(self._sessions.get(self._active_session_id or "")),
                "sessions": copy.deepcopy(self._sessions),
                "pending_count": self.pending_count,
                "active_pending_count": self.active_pending_count,
                "background_pending_count": self.background_pending_count,
                "orb_state": self._compute_orb_state_locked(),
                "has_valid_pass": _as_bool(
                    (self._sessions.get(self._active_session_id or "") or {}).get("has_valid_pass"),
                    default=False,
                ),
                "gemini_chat_url": (
                    self._sessions.get(self._active_session_id or "") or {}
                ).get("gemini_chat_url"),
                "trigger_prompt": self.current_trigger_prompt(),
                "fork_handoff_prompt": self.fork_handoff_prompt(),
                "hover_lines": self.hover_lines(),
                "tunnel_status": copy.deepcopy(self._tunnel_status),
                "paused_writes": self._paused_writes,
                "recent_logs": copy.deepcopy(self._logs),
                "last_error": self._last_error,
            }

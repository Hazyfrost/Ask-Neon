"""R6 auto-handoff orchestrator.

Provides:
- SHA-256 idempotency keys (workspace + trigger + snapshot_hash)
- Debounce aggregator that supersedes stale unsubmitted handoffs
- SQLite-backed state machine (``handoff_tasks``)
- Background review-package prewarm cache
- ``safe_auto`` guard rails (Kill Switch, cooldown, diff cap, auto rounds)
- Bridge dispatch acknowledgement / retry handling and restart recovery
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from daemon.contracts import (
    AUTO_SUBMIT_AUTO_MODES,
    HandoffState,
    ReviewPackage,
    normalize_auto_submit_mode,
)
from daemon.db import RecordNotFoundError, utc_now_iso
from daemon.project_context import extract_submitted_files_from_manifest

ACTIVE_UNSUBMITTED_STATES: tuple[str, ...] = (
    HandoffState.PENDING_DEBOUNCE.value,
    HandoffState.PACKAGING.value,
    HandoffState.QUEUED.value,
    HandoffState.RETRY_WAIT.value,
)
RECOVERABLE_STATES: tuple[str, ...] = (
    HandoffState.PENDING_DEBOUNCE.value,
    HandoffState.PACKAGING.value,
    HandoffState.QUEUED.value,
    HandoffState.RETRY_WAIT.value,
    HandoffState.DISPATCHED.value,
)
IN_FLIGHT_STATES: tuple[str, ...] = (
    HandoffState.DISPATCHED.value,
    HandoffState.SUBMITTED.value,
    HandoffState.GEMINI_READING.value,
)
TERMINAL_STATES: tuple[str, ...] = (
    HandoffState.SUPERSEDED.value,
    HandoffState.NEEDS_MANUAL.value,
    HandoffState.BLOCKED_BY_KILL_SWITCH.value,
    HandoffState.DELIVERED_TO_AG.value,
)

SUBMIT_UNCONFIRMED_REASON = "submit_unconfirmed"


def handoff_summary(row: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return a JSON-safe handoff view without the large package cache body."""

    if not isinstance(row, Mapping):
        return {}
    data = dict(row)
    cache_json = data.pop("package_cache_json", None)
    data["has_cached_package"] = bool(cache_json)
    ack_raw = data.get("dispatch_ack_json")
    if isinstance(ack_raw, str) and ack_raw:
        try:
            data["dispatch_ack"] = json.loads(ack_raw)
        except Exception:
            data["dispatch_ack"] = ack_raw
    elif ack_raw is None:
        data["dispatch_ack"] = None
    return data


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


class AutoHandoffManager:
    """Coordinates debounce, prewarm caching, guards and dispatch acknowledgements."""

    def __init__(
        self,
        daemon: Any,
        *,
        clock: Callable[[], float] | None = None,
        dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.daemon = daemon
        self._clock = clock or time.time
        self._dispatch_fn = dispatch_fn
        self._lock = threading.RLock()
        self._timers: dict[str, threading.Timer] = {}
        self._prewarm_timers: dict[str, threading.Timer] = {}
        self._build_locks: dict[str, threading.RLock] = {}
        self._pending_sessions: dict[str, str] = {}
        self._cache: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._task_cache_keys: OrderedDict[tuple[str, str], str] = OrderedDict()
        self._cache_limit = 128
        self._rounds: dict[str, int] = {}
        self._last_dispatch_ts: dict[str, float] = {}
        self._started_perf: dict[str, float] = {}
        self._closed = False
        self._bridge_connected_events = 0
        self._bridge_disconnected_events = 0
        self._metrics: dict[str, Any] = {
            "dispatches": 0,
            "submits": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "superseded": 0,
            "blocked": 0,
            "retries": 0,
            "failures": 0,
            "recovered": 0,
            "duplicate_triggers": 0,
            "prewarms": 0,
        }
        self._last_latency_ms: float | None = None
        self._last_submit_latency_ms: float | None = None

    # ------------------------------------------------------------------
    # Configuration / environment helpers
    # ------------------------------------------------------------------

    @property
    def _config(self) -> Any:
        return getattr(self.daemon, "config", None)

    def _cfg_int(self, name: str, default: int) -> int:
        value = getattr(self._config, name, default)
        try:
            if isinstance(value, bool):
                return default
            return int(value)
        except Exception:
            return default

    def _cfg_float(self, name: str, default: float) -> float:
        value = getattr(self._config, name, default)
        try:
            if isinstance(value, bool):
                return default
            return float(value)
        except Exception:
            return default

    def default_mode(self) -> str:
        return normalize_auto_submit_mode(
            getattr(self._config, "auto_submit_mode", "safe_auto"),
            default="safe_auto",
        )

    def _kill_switch_paused(self) -> bool:
        killer = getattr(self.daemon, "kill_switch", None)
        fn = getattr(killer, "is_paused", None)
        if callable(fn):
            try:
                return bool(fn())
            except Exception:
                return False
        return False

    def _bridge_connected(self) -> bool:
        hub = getattr(self.daemon, "ws_hub", None)
        fn = getattr(hub, "has_role", None)
        if callable(fn):
            try:
                return bool(fn("pwa_bridge"))
            except Exception:
                return False
        return False

    @staticmethod
    def build_idempotency_key(workspace_id: str, trigger: str, snapshot_hash: str) -> str:
        raw = f"{workspace_id}|{trigger}|{snapshot_hash}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    # ------------------------------------------------------------------
    # Public observability
    # ------------------------------------------------------------------

    def status(self, advisor_session_id: str | None = None) -> dict[str, Any]:
        default_mode = self.default_mode()
        mode = default_mode
        session_mode: str | None = None
        mode_source = "config_default"
        latest: dict[str, Any] | None = None
        try:
            if advisor_session_id:
                session = self.daemon.db.get_session(advisor_session_id)
                if session:
                    raw_mode = session.get("auto_submit_mode")
                    if raw_mode:
                        session_mode = normalize_auto_submit_mode(raw_mode, default=mode)
                        mode = session_mode
                        mode_source = "session"
                rows = self.daemon.db.list_handoffs(
                    advisor_session_id=advisor_session_id, limit=1
                )
            else:
                rows = self.daemon.db.list_handoffs(limit=1)
            latest = rows[0] if rows else None
        except Exception:
            latest = None
        with self._lock:
            pending_count = sum(1 for timer in self._timers.values() if timer.is_alive())
            rounds = int(self._rounds.get(advisor_session_id or "", 0))
            metrics = dict(self._metrics)
            last_latency = self._last_latency_ms
            last_submit_latency = self._last_submit_latency_ms
            bridge_events = {
                "connected": self._bridge_connected_events,
                "disconnected": self._bridge_disconnected_events,
            }
        kill_switch = self._kill_switch_paused()
        return {
            "type": "handoff_status",
            "auto_submit_mode": mode,
            "default_auto_submit_mode": default_mode,
            "session_auto_submit_mode": session_mode,
            "auto_submit_mode_source": mode_source,
            "auto_submit_enabled": mode in AUTO_SUBMIT_AUTO_MODES,
            "legacy_key_only": mode == "key_only",
            "legacy_key_only_note": (
                "key_only is preserved for compatibility; use an overlay mode switch or "
                "config auto_submit_mode=safe_auto for automatic handoff"
                if mode == "key_only"
                else None
            ),
            "kill_switch": kill_switch,
            "paused_writes": kill_switch,
            "bridge_connected": self._bridge_connected(),
            "pending_count": pending_count,
            "auto_round_count": rounds,
            "max_auto_rounds": self._cfg_int("auto_handoff_max_auto_rounds", 2),
            "max_diff_lines": self._cfg_int("auto_handoff_max_diff_lines", 600),
            "debounce_ms": self._cfg_int("auto_handoff_debounce_ms", 1500),
            "cooldown_seconds": self._cfg_float("auto_handoff_cooldown_seconds", 5.0),
            "max_retries": self._cfg_int("auto_handoff_max_retries", 3),
            "last_handoff": handoff_summary(latest),
            "metrics": metrics,
            "last_latency_ms": last_latency,
            "last_submit_latency_ms": last_submit_latency,
            "bridge_events": bridge_events,
        }

    def get_status(self, advisor_session_id: str | None = None) -> dict[str, Any]:
        return self.status(advisor_session_id)

    def _emit(self, row: Mapping[str, Any]) -> None:
        public = handoff_summary(row)
        sid = public.get("advisor_session_id")
        workspace_id = public.get("workspace_id")
        emit_event = getattr(self.daemon, "emit_event", None)
        if callable(emit_event):
            try:
                emit_event(
                    "handoff_state_changed",
                    public,
                    workspace_id=workspace_id,
                    advisor_session_id=sid,
                )
            except Exception:
                pass
        publish = getattr(self.daemon, "_overlay_publish", None)
        if callable(publish):
            try:
                publish(
                    {
                        "type": "handoff_state_changed",
                        "handoff": public,
                        **{
                            key: public.get(key)
                            for key in (
                                "handoff_id",
                                "task_id",
                                "advisor_session_id",
                                "ag_session_id",
                                "state",
                                "reason",
                                "idempotency_key",
                                "snapshot_hash",
                                "generation",
                                "auto_round_count",
                                "dispatch_attempts",
                                "last_error",
                            )
                        },
                    }
                )
            except Exception:
                pass

    def _log(self, row: Mapping[str, Any], title: str, *, duration_ms: int = 0) -> None:
        logger = getattr(self.daemon, "log", None)
        if not callable(logger):
            return
        try:
            logger(
                str(row.get("workspace_id") or ""),
                "timing",
                title,
                {
                    "handoff_id": row.get("handoff_id"),
                    "task_id": row.get("task_id"),
                    "state": row.get("state"),
                    "reason": row.get("reason"),
                    "auto_round_count": row.get("auto_round_count"),
                    "dispatch_attempts": row.get("dispatch_attempts"),
                },
                advisor_session_id=row.get("advisor_session_id"),
                task_id=row.get("task_id"),
                duration_ms=max(0, int(duration_ms)),
            )
        except Exception:
            pass

    def _transition(self, handoff_id: str, state: HandoffState | str, **fields: Any) -> dict[str, Any]:
        row = self.daemon.db.update_handoff(handoff_id, state=state, **fields)
        self._emit(row)
        return row

    # ------------------------------------------------------------------
    # Timer management
    # ------------------------------------------------------------------

    def _schedule(self, handoff_id: str, delay_seconds: float, callback: Callable[[str], None]) -> None:
        with self._lock:
            if self._closed:
                return
            previous = self._timers.pop(handoff_id, None)
            if previous is not None:
                try:
                    previous.cancel()
                except Exception:
                    pass
            timer = threading.Timer(max(0.0, float(delay_seconds)), callback, args=(handoff_id,))
            timer.daemon = True
            self._timers[handoff_id] = timer
            timer.start()

    def _schedule_prewarm(self, handoff_id: str, delay_seconds: float) -> None:
        with self._lock:
            if self._closed:
                return
            previous = self._prewarm_timers.pop(handoff_id, None)
            if previous is not None:
                try:
                    previous.cancel()
                except Exception:
                    pass
            timer = threading.Timer(
                max(0.0, float(delay_seconds)), self._on_prewarm_timer, args=(handoff_id,)
            )
            timer.daemon = True
            self._prewarm_timers[handoff_id] = timer
            timer.start()

    def _on_prewarm_timer(self, handoff_id: str) -> None:
        with self._lock:
            self._prewarm_timers.pop(handoff_id, None)
        self._prewarm_handoff(handoff_id)

    def _get_build_lock(self, handoff_id: str) -> threading.RLock:
        with self._lock:
            lock = self._build_locks.get(handoff_id)
            if lock is None:
                lock = threading.RLock()
                self._build_locks[handoff_id] = lock
            return lock

    def _prewarm_handoff(self, handoff_id: str) -> None:
        """Build and cache the redacted review package during the debounce window."""

        if self._closed or self._kill_switch_paused():
            return
        db = self.daemon.db
        row = db.get_handoff(handoff_id)
        if row is None or str(row.get("state") or "") != HandoffState.PENDING_DEBOUNCE.value:
            return
        session = db.get_session(str(row.get("advisor_session_id") or ""))
        task = db.get_task(str(row.get("task_id") or ""))
        if session is None or task is None:
            return
        if str(task.get("review_state") or "") != "PENDING_TRIGGER":
            return
        mode = normalize_auto_submit_mode(
            session.get("auto_submit_mode"), default=self.default_mode()
        )
        if mode not in AUTO_SUBMIT_AUTO_MODES:
            return
        build_lock = self._get_build_lock(handoff_id)
        with build_lock:
            if self._closed:
                return
            fresh = db.get_handoff(handoff_id)
            if fresh is None or str(fresh.get("state") or "") != HandoffState.PENDING_DEBOUNCE.value:
                return
            if self._kill_switch_paused():
                return
            if self._cached_package_for_handoff(fresh) is not None:
                return
            try:
                package = self._build_package(session, task)
            except Exception:
                return
            if str(package.snapshot_hash) != str(fresh.get("snapshot_hash") or ""):
                return
            latest = db.get_handoff(handoff_id)
            if latest is None or str(latest.get("state") or "") not in (
                HandoffState.PENDING_DEBOUNCE.value,
                HandoffState.PACKAGING.value,
            ):
                return
            self._store_package_cache(
                handoff_id,
                str(fresh["task_id"]),
                str(fresh["snapshot_hash"]),
                package,
                idempotency_key=str(fresh.get("idempotency_key") or ""),
            )
            with self._lock:
                self._metrics["prewarms"] = int(self._metrics.get("prewarms", 0)) + 1

    def _on_debounce_timer(self, handoff_id: str) -> None:
        with self._lock:
            self._timers.pop(handoff_id, None)
            prewarm_timer = self._prewarm_timers.pop(handoff_id, None)
        if prewarm_timer is not None:
            try:
                prewarm_timer.cancel()
            except Exception:
                pass
        self._attempt_dispatch(handoff_id, initial=True)

    def _on_retry_timer(self, handoff_id: str) -> None:
        with self._lock:
            self._timers.pop(handoff_id, None)
            prewarm_timer = self._prewarm_timers.pop(handoff_id, None)
        if prewarm_timer is not None:
            try:
                prewarm_timer.cancel()
            except Exception:
                pass
        self._attempt_dispatch(handoff_id, initial=False)

    def _cancel_timer(self, handoff_id: str) -> None:
        with self._lock:
            timer = self._timers.pop(handoff_id, None)
            prewarm_timer = self._prewarm_timers.pop(handoff_id, None)
        for item in (timer, prewarm_timer):
            if item is not None:
                try:
                    item.cancel()
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Intake / debounce aggregation
    # ------------------------------------------------------------------

    def handle_task_queued(
        self,
        session: Mapping[str, Any],
        task: Mapping[str, Any],
        *,
        source: str = "mcp",
        auto_dispatch: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(session, Mapping) or not isinstance(task, Mapping):
            return {"ok": False, "error": "INVALID_ARGUMENT"}
        sid = str(session.get("advisor_session_id") or task.get("advisor_session_id") or "")
        if not sid:
            return {"ok": False, "error": "SESSION_NOT_FOUND"}
        db = self.daemon.db
        fresh_session = db.get_session(sid) or dict(session)
        fresh_task = db.get_task(str(task.get("task_id") or "")) or dict(task)
        mode = normalize_auto_submit_mode(
            fresh_session.get("auto_submit_mode"), default=self.default_mode()
        )
        workspace_id = str(
            fresh_task.get("workspace_id") or fresh_session.get("workspace_id") or ""
        )
        trigger = str(fresh_task.get("trigger_type") or source or "hook").strip().lower()
        snapshot_hash = str(fresh_task.get("snapshot_hash") or "")
        stage = str(fresh_task.get("stage") or "review")
        task_id = str(fresh_task.get("task_id") or "")
        if not workspace_id or not snapshot_hash or not task_id:
            return {"ok": False, "error": "INVALID_TASK"}
        idem = self.build_idempotency_key(workspace_id, trigger, snapshot_hash)

        # Manual triggers reset the safe-auto loop counter.
        if trigger == "manual" or source == "manual":
            self.reset_auto_rounds(sid)

        existing = db.get_handoff_by_idempotency(idem)
        if existing is not None:
            state = str(existing.get("state") or "")
            if state not in TERMINAL_STATES or state == HandoffState.BLOCKED_BY_KILL_SWITCH.value:
                # Already queued/submitted/delivered for this exact snapshot.
                with self._lock:
                    self._metrics["duplicate_triggers"] += 1
                if (
                    state
                    in (
                        HandoffState.SUPERSEDED.value,
                        HandoffState.NEEDS_MANUAL.value,
                        HandoffState.BLOCKED_BY_KILL_SWITCH.value,
                    )
                    and auto_dispatch
                    and mode in AUTO_SUBMIT_AUTO_MODES
                    and not self._kill_switch_paused()
                ):
                    # Allow a retrigger after a previous block/supersede by reusing
                    # the row (idempotency_key is unique).
                    existing = db.update_handoff(
                        existing["handoff_id"],
                        task_id=task_id,
                        trigger_type=trigger,
                        stage=stage,
                        state=HandoffState.PENDING_DEBOUNCE,
                        reason=None,
                        last_error=None,
                        dispatch_attempts=0,
                        completed_at=None,
                    )
                    initial_state = HandoffState.PENDING_DEBOUNCE
                else:
                    return {"ok": True, "duplicate": True, "handoff": handoff_summary(existing)}
            else:
                with self._lock:
                    self._metrics["duplicate_triggers"] += 1
                return {"ok": True, "duplicate": True, "handoff": handoff_summary(existing)}

        kill_switch = self._kill_switch_paused()
        max_attempts = max(1, self._cfg_int("auto_handoff_max_retries", 3))
        last_gen = None
        try:
            previous_rows = db.list_handoffs(advisor_session_id=sid, limit=1)
            if previous_rows:
                last_gen = int(previous_rows[0].get("generation") or 0)
        except Exception:
            last_gen = None
        task_gen = int(fresh_task.get("generation") or 1)
        generation = task_gen if not last_gen else max(task_gen, last_gen + 1)

        if existing is None:
            initial_state: HandoffState
            reason: str | None = None
            if kill_switch:
                initial_state = HandoffState.BLOCKED_BY_KILL_SWITCH
                reason = "kill_switch_active"
            elif not auto_dispatch:
                initial_state = HandoffState.NEEDS_MANUAL
                reason = "auto_dispatch_disabled"
            elif mode not in AUTO_SUBMIT_AUTO_MODES:
                initial_state = HandoffState.NEEDS_MANUAL
                reason = f"auto_submit_mode_{mode}"
            else:
                initial_state = HandoffState.PENDING_DEBOUNCE
            row, created = db.create_handoff(
                task_id=task_id,
                advisor_session_id=sid,
                workspace_id=workspace_id,
                ag_session_id=str(
                    fresh_task.get("ag_session_id") or fresh_session.get("ag_session_id") or ""
                ),
                trigger_type=trigger,
                stage=stage,
                snapshot_hash=snapshot_hash,
                idempotency_key=idem,
                generation=generation,
                state=initial_state,
                max_attempts=max_attempts,
                reason=reason,
                last_error=None,
            )
            if not created:
                return {"ok": True, "duplicate": True, "handoff": handoff_summary(row)}
        else:
            row = existing

        if initial_state != HandoffState.PENDING_DEBOUNCE.value:
            if initial_state == HandoffState.BLOCKED_BY_KILL_SWITCH:
                with self._lock:
                    self._metrics["blocked"] += 1
            self._emit(row)
            self._log(row, "handoff blocked before debounce")
            return {"ok": True, "handoff": handoff_summary(row)}

        # New debounce trigger: supersede older unsubmitted handoffs in this session.
        self._supersede_unsubmitted(sid, keep_handoff_id=row["handoff_id"])
        with self._lock:
            self._pending_sessions[sid] = row["handoff_id"]
        self._emit(row)
        self._log(row, "handoff queued for debounce")
        debounce_ms = self._cfg_int("auto_handoff_debounce_ms", 1500)
        if mode == "auto":
            # Preserve historical immediate dispatch semantics for legacy "auto".
            debounce_ms = 0
        self._schedule(row["handoff_id"], debounce_ms / 1000.0, self._on_debounce_timer)
        if debounce_ms > 0:
            prewarm_delay_ms = max(1, min(200, int(debounce_ms * 0.2)))
            self._schedule_prewarm(row["handoff_id"], prewarm_delay_ms / 1000.0)
        return {
            "ok": True,
            "handoff": handoff_summary(row),
            "debounced": True,
            "debounce_ms": debounce_ms,
        }

    def on_task_queued(
        self,
        session: Mapping[str, Any],
        task: Mapping[str, Any],
        *,
        source: str = "mcp",
        auto_dispatch: bool = True,
    ) -> dict[str, Any]:
        return self.handle_task_queued(
            session, task, source=source, auto_dispatch=auto_dispatch
        )

    def on_task_updated(self, session: Mapping[str, Any], task: Mapping[str, Any]) -> dict[str, Any]:
        return self.handle_task_queued(session, task, source="hook", auto_dispatch=True)

    def _supersede_unsubmitted(self, advisor_session_id: str, *, keep_handoff_id: str) -> None:
        db = self.daemon.db
        try:
            active_rows = db.list_handoffs(
                advisor_session_id=advisor_session_id,
                states=list(ACTIVE_UNSUBMITTED_STATES),
                limit=200,
            )
        except Exception:
            active_rows = []
        superseded_rows: list[dict[str, Any]] = []
        for old in active_rows:
            hid = old["handoff_id"]
            if hid == keep_handoff_id:
                continue
            self._cancel_timer(hid)
            try:
                updated = db.update_handoff(
                    hid,
                    state=HandoffState.SUPERSEDED,
                    reason="superseded_by_newer_trigger",
                    completed_at=utc_now_iso(),
                )
            except Exception:
                continue
            with self._lock:
                self._metrics["superseded"] += 1
            superseded_rows.append(updated)
        for updated in superseded_rows:
            self._emit(updated)
            self._log(updated, "handoff superseded during debounce")

    # ------------------------------------------------------------------
    # Packaging / prewarm cache
    # ------------------------------------------------------------------

    def _build_package(self, session: Mapping[str, Any], task: Mapping[str, Any]) -> ReviewPackage:
        config = self._config
        resolved = config.ensure_allowed_workspace(str(session["workspace_path"]))
        workspace_id = str(session.get("workspace_id") or "")
        memories: list[Mapping[str, Any]] = []
        store = getattr(self.daemon, "memory_store", None)
        if store is not None and hasattr(store, "list"):
            try:
                memories = store.list(workspace_id, active_only=True)
            except Exception:
                memories = []
        return self.daemon.git_context.build(
            resolved,
            stage=str(task["stage"]),
            intent=str(task.get("intent") or ""),
            question=str(task.get("question") or ""),
            ag_session_id=str(task["ag_session_id"]),
            execution_id=str(task["execution_id"]),
            event_id=str(task["event_id"]),
            memories=memories,
            file_manifest=extract_submitted_files_from_manifest(task.get("input_manifest_json")),
        )

    def prewarm_package(
        self, session: Mapping[str, Any], task: Mapping[str, Any]
    ) -> dict[str, Any]:
        package = self._build_package(session, task)
        payload = package.model_dump()
        row = self.daemon.db.get_latest_handoff_by_task(str(task["task_id"]))
        hid = str((row or {}).get("handoff_id") or "")
        if hid:
            self._store_package_cache(
                hid,
                str(task["task_id"]),
                str(task.get("snapshot_hash") or package.snapshot_hash),
                package,
                idempotency_key=str((row or {}).get("idempotency_key") or ""),
            )
        return payload

    def _store_package_cache(
        self,
        handoff_id: str,
        task_id: str,
        snapshot_hash: str,
        package: ReviewPackage,
        idempotency_key: str | None = None,
    ) -> None:
        package_dict = package.model_dump()
        row = self.daemon.db.get_handoff(handoff_id)
        key = str(idempotency_key or (row or {}).get("idempotency_key") or handoff_id)
        try:
            self.daemon.db.update_handoff(
                handoff_id,
                package_cache_json=package_dict,
                package_cached_at=utc_now_iso(),
            )
        except Exception:
            pass
        now = time.time()
        with self._lock:
            self._cache[key] = {
                "package": package_dict,
                "cached_at": now,
                "snapshot_hash": snapshot_hash,
                "task_id": task_id,
            }
            self._cache.move_to_end(key)
            tkey = (task_id, snapshot_hash)
            self._task_cache_keys[tkey] = key
            self._task_cache_keys.move_to_end(tkey)
            while len(self._cache) > self._cache_limit:
                _, evicted = self._cache.popitem(last=False)
                if isinstance(evicted, dict):
                    ev = evicted.get("package") or {}
                    _ = ev
            while len(self._task_cache_keys) > self._cache_limit:
                self._task_cache_keys.popitem(last=False)

    def get_cached_package(
        self,
        task_id: str,
        snapshot_hash: str | None = None,
        *,
        record_metric: bool = True,
    ) -> ReviewPackage | None:
        ttl = max(1, self._cfg_int("auto_handoff_cache_ttl_seconds", 120))
        now = time.time()
        # 1) In-memory hot path keyed by task/snapshot.
        with self._lock:
            if snapshot_hash:
                key = self._task_cache_keys.get((task_id, snapshot_hash))
                entry = self._cache.get(key) if key else None
                if entry is not None and (now - float(entry.get("cached_at") or 0)) <= ttl:
                    try:
                        pkg = ReviewPackage.model_validate(entry["package"])
                        self._cache.move_to_end(key)
                        if record_metric:
                            self._metrics["cache_hits"] += 1
                        return pkg
                    except Exception:
                        pass
        # 2) SQLite durable cache path.
        try:
            row = self.daemon.db.get_latest_handoff_by_task(task_id)
        except Exception:
            row = None
        if row is None:
            if record_metric:
                with self._lock:
                    self._metrics["cache_misses"] += 1
            return None
        cached_at = _parse_iso_epoch(row.get("package_cached_at"))
        raw = row.get("package_cache_json")
        if (
            not isinstance(raw, str)
            or not raw
            or cached_at is None
            or (now - cached_at) > ttl
        ):
            if record_metric:
                with self._lock:
                    self._metrics["cache_misses"] += 1
            return None
        try:
            package = ReviewPackage.model_validate_json(raw)
        except Exception:
            if record_metric:
                with self._lock:
                    self._metrics["cache_misses"] += 1
            return None
        if snapshot_hash and package.snapshot_hash != snapshot_hash:
            if record_metric:
                with self._lock:
                    self._metrics["cache_misses"] += 1
            return None
        if record_metric:
            with self._lock:
                self._metrics["cache_hits"] += 1
        return package

    def get_cached_package_for_task(
        self, task_id: str, snapshot_hash: str | None = None
    ) -> ReviewPackage | None:
        return self.get_cached_package(task_id, snapshot_hash)

    def _cached_package_for_handoff(self, row: Mapping[str, Any]) -> ReviewPackage | None:
        ttl = max(1, self._cfg_int("auto_handoff_cache_ttl_seconds", 120))
        raw = row.get("package_cache_json")
        cached_at = _parse_iso_epoch(row.get("package_cached_at"))
        if raw and cached_at is not None and (time.time() - cached_at) <= ttl:
            try:
                pkg = ReviewPackage.model_validate_json(str(raw))
                if pkg.snapshot_hash == row.get("snapshot_hash"):
                    return pkg
            except Exception:
                pass
        key = str(row.get("idempotency_key") or "")
        with self._lock:
            entry = self._cache.get(key)
            if entry is not None and (time.time() - float(entry.get("cached_at") or 0)) <= ttl:
                try:
                    pkg = ReviewPackage.model_validate(entry["package"])
                    if pkg.snapshot_hash == row.get("snapshot_hash"):
                        return pkg
                except Exception:
                    return None
        return None

    @staticmethod
    def _package_diff_lines(package: ReviewPackage) -> int:
        manifest = package.manifest if isinstance(package.manifest, dict) else {}
        for key in ("total_diff_lines_available", "total_diff_lines_included"):
            value = manifest.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return value
        return len(package.diff_text.splitlines()) if package.diff_text else 0

    # ------------------------------------------------------------------
    # Core packaging → guards → dispatch pipeline
    # ------------------------------------------------------------------

    def _attempt_dispatch(self, handoff_id: str, *, initial: bool) -> None:
        if self._closed:
            return
        db = self.daemon.db
        row = db.get_handoff(handoff_id)
        if row is None:
            return
        state = str(row.get("state") or "")
        if initial:
            if state != HandoffState.PENDING_DEBOUNCE.value:
                return
        else:
            if state not in (
                HandoffState.RETRY_WAIT.value,
                HandoffState.QUEUED.value,
                HandoffState.PACKAGING.value,
                HandoffState.DISPATCHED.value,
            ):
                return
        prior_state = state
        self._started_perf.setdefault(handoff_id, time.perf_counter())

        if self._kill_switch_paused():
            with self._lock:
                self._metrics["blocked"] += 1
            updated = self._transition(
                handoff_id,
                HandoffState.BLOCKED_BY_KILL_SWITCH,
                reason="kill_switch_active",
                completed_at=utc_now_iso(),
            )
            self._log(updated, "handoff blocked by kill switch")
            return

        session = db.get_session(str(row["advisor_session_id"]))
        task = db.get_task(str(row["task_id"]))
        if session is None or task is None:
            updated = self._transition(
                handoff_id,
                HandoffState.NEEDS_MANUAL,
                reason="task_or_session_missing",
                last_error="task or session not found",
                completed_at=utc_now_iso(),
            )
            self._emit(updated)
            return
        if str(task.get("review_state") or "") != "PENDING_TRIGGER":
            updated = self._transition(
                handoff_id,
                HandoffState.SUPERSEDED,
                reason=f"task_state_{str(task.get('review_state') or '').lower()}",
                completed_at=utc_now_iso(),
            )
            self._log(updated, "handoff superseded before dispatch")
            return

        mode = normalize_auto_submit_mode(
            session.get("auto_submit_mode"), default=self.default_mode()
        )
        if mode not in AUTO_SUBMIT_AUTO_MODES:
            updated = self._transition(
                handoff_id,
                HandoffState.NEEDS_MANUAL,
                reason=f"auto_submit_mode_{mode}",
                completed_at=utc_now_iso(),
            )
            self._log(updated, "handoff requires manual dispatch")
            return

        if prior_state != HandoffState.PACKAGING.value:
            row = self._transition(handoff_id, HandoffState.PACKAGING, reason=None)
        else:
            row = db.get_handoff(handoff_id) or row

        # Prefer the prewarm/durable cache; build only on cache miss.
        package: ReviewPackage | None = None
        build_lock = self._get_build_lock(handoff_id)
        with build_lock:
            package = self._cached_package_for_handoff(row)
            if package is None:
                try:
                    package = self._build_package(session, task)
                except Exception as exc:
                    updated = self._handle_dispatch_failure(
                        handoff_id,
                        f"package_build_failed: {type(exc).__name__}: {exc}",
                        code="CONTEXT_BUILD_FAILED",
                    )
                    _ = updated
                    return
                if str(package.snapshot_hash) != str(row.get("snapshot_hash") or ""):
                    updated = self._transition(
                        handoff_id,
                        HandoffState.NEEDS_MANUAL,
                        reason="snapshot_drifted",
                        last_error="workspace changed after task snapshot",
                        completed_at=utc_now_iso(),
                    )
                    self._log(updated, "handoff blocked: snapshot drifted")
                    return
                self._store_package_cache(
                    handoff_id,
                    str(row["task_id"]),
                    str(row["snapshot_hash"]),
                    package,
                    idempotency_key=str(row.get("idempotency_key") or ""),
                )
                package_ms = 0.0
                started = self._started_perf.get(handoff_id)
                if started is not None:
                    package_ms = (time.perf_counter() - started) * 1000.0
                with self._lock:
                    self._last_latency_ms = package_ms

        # Re-read: a newer trigger or Kill Switch may have changed things while
        # packaging ran in the background.
        latest = db.get_handoff(handoff_id)
        if latest is None or str(latest.get("state") or "") != HandoffState.PACKAGING.value:
            return
        row = latest
        if self._kill_switch_paused():
            with self._lock:
                self._metrics["blocked"] += 1
            updated = self._transition(
                handoff_id,
                HandoffState.BLOCKED_BY_KILL_SWITCH,
                reason="kill_switch_active",
                completed_at=utc_now_iso(),
            )
            self._log(updated, "handoff blocked by kill switch")
            return
        session = db.get_session(str(row["advisor_session_id"])) or session
        mode = normalize_auto_submit_mode(
            session.get("auto_submit_mode"), default=self.default_mode()
        )
        if mode not in AUTO_SUBMIT_AUTO_MODES:
            updated = self._transition(
                handoff_id,
                HandoffState.NEEDS_MANUAL,
                reason=f"auto_submit_mode_{mode}",
                completed_at=utc_now_iso(),
            )
            self._log(updated, "handoff requires manual dispatch")
            return

        attempts_so_far = int(row.get("dispatch_attempts") or 0)
        existing_round = int(row.get("auto_round_count") or 0)
        round_no = existing_round
        if mode == "safe_auto" and attempts_so_far == 0 and existing_round == 0:
            max_diff_lines = max(1, self._cfg_int("auto_handoff_max_diff_lines", 600))
            diff_lines = self._package_diff_lines(package)
            if diff_lines > max_diff_lines:
                updated = self._transition(
                    handoff_id,
                    HandoffState.NEEDS_MANUAL,
                    reason="diff_size_exceeded",
                    last_error=f"diff_lines={diff_lines} > max_diff_lines={max_diff_lines}",
                    completed_at=utc_now_iso(),
                )
                self._log(updated, "handoff blocked: diff too large")
                return

            cooldown = max(0.0, self._cfg_float("auto_handoff_cooldown_seconds", 5.0))
            if cooldown > 0:
                last_ts = self._last_auto_dispatch_epoch(
                    str(row["advisor_session_id"]), exclude_handoff_id=handoff_id
                )
                remaining = cooldown - (float(self._clock()) - last_ts) if last_ts else 0.0
                if remaining > 0.02:
                    wait_ms = int((remaining + 0.03) * 1000)
                    updated = self._transition(
                        handoff_id,
                        HandoffState.RETRY_WAIT,
                        reason="cooldown_active",
                        last_error=None,
                    )
                    self._schedule(handoff_id, wait_ms / 1000.0, self._on_retry_timer)
                    self._log(updated, "handoff waiting for cooldown")
                    return

            max_rounds = max(1, self._cfg_int("auto_handoff_max_auto_rounds", 2))
            current_rounds = self._get_round_count(str(row["advisor_session_id"]))
            if current_rounds >= max_rounds:
                updated = self._transition(
                    handoff_id,
                    HandoffState.NEEDS_MANUAL,
                    reason="max_auto_rounds_exceeded",
                    last_error=f"auto_round_count={current_rounds} >= max_auto_rounds={max_rounds}",
                    completed_at=utc_now_iso(),
                )
                self._log(updated, "handoff blocked: max auto rounds")
                return
            round_no = current_rounds + 1
        elif round_no == 0:
            round_no = self._get_round_count(str(row["advisor_session_id"])) + 1

        row = self._transition(
            handoff_id,
            HandoffState.QUEUED,
            auto_round_count=round_no,
            reason=None,
            last_error=None,
            completed_at=None,
        )
        attempts = attempts_so_far
        if prior_state != HandoffState.DISPATCHED.value:
            attempts += 1
        prompt = ""
        build_prompt = getattr(self.daemon, "build_review_prompt", None)
        if callable(build_prompt):
            try:
                prompt = str(build_prompt(task, mode="review"))
            except Exception:
                prompt = ""
        if not prompt:
            prompt = (
                f"/ag-advisor @antigravity-gemini-advisor-remote 审阅 task {task.get('task_id')}"
                f"（stage {task.get('stage') or 'review'}，snapshot {str(task.get('snapshot_hash') or '')[:12]}）。"
                "请调用 get_review_package 读取任务包并调用 submit_verdict。"
            )

        dispatch_started = time.perf_counter()
        try:
            result = self._call_dispatch(
                session=session,
                task=task,
                handoff=row,
                prompt=prompt,
                mode=mode,
            )
        except Exception as exc:
            updated = self._handle_dispatch_failure(
                handoff_id,
                f"dispatch_exception: {type(exc).__name__}: {exc}",
                code="DISPATCH_FAILED",
                attempts_override=max(1, attempts),
            )
            _ = updated
            return
        connected = (
            (bool(result.get("dispatched")) or bool(result.get("queued")))
            if isinstance(result, Mapping)
            else bool(result) if result is not None else self._bridge_connected()
        )
        if not connected:
            updated = self._transition(
                handoff_id,
                HandoffState.QUEUED,
                reason="bridge_offline",
                dispatch_attempts=attempts_so_far,
                package_cache_json=package.model_dump(),
                package_cached_at=utc_now_iso(),
            )
            _ = updated
            return

        now_iso = utc_now_iso()
        updated = self._transition(
            handoff_id,
            HandoffState.DISPATCHED,
            dispatch_attempts=max(1, attempts),
            dispatched_at=now_iso,
            reason=None,
            last_error=None,
            completed_at=None,
            auto_round_count=round_no,
        )
        with self._lock:
            self._rounds[str(row["advisor_session_id"])] = round_no
            self._last_dispatch_ts[str(row["advisor_session_id"])] = float(self._clock())
            self._metrics["dispatches"] += 1
        dispatch_ms = (time.perf_counter() - dispatch_started) * 1000.0
        total_ms = (
            (time.perf_counter() - self._started_perf[handoff_id]) * 1000.0
            if handoff_id in self._started_perf
            else dispatch_ms
        )
        with self._lock:
            self._last_latency_ms = total_ms
        self._log(updated, "handoff dispatched", duration_ms=int(total_ms))
        _ = prompt

    def _call_dispatch(
        self,
        *,
        session: Mapping[str, Any],
        task: Mapping[str, Any],
        handoff: Mapping[str, Any],
        prompt: str,
        mode: str,
    ) -> dict[str, Any] | None:
        if self._dispatch_fn is not None:
            return self._dispatch_fn(
                session=dict(session),
                task=dict(task),
                handoff=dict(handoff),
                prompt=prompt,
                mode=mode,
            )
        dispatch = getattr(self.daemon, "_dispatch_prompt_now", None)
        if callable(dispatch):
            return dispatch(
                session=dict(session),
                prompt=prompt,
                mode="review",
                task_id=handoff["task_id"],
                ensure_tunnel=True,
                snapshot_hash=handoff["snapshot_hash"],
                notify_missing_bridge=False,
                handoff_id=handoff["handoff_id"],
                idempotency_key=handoff["idempotency_key"],
                auto_submit_mode=mode,
                stage=handoff.get("stage"),
            )
        dispatch_async = getattr(self.daemon, "_dispatch_prompt_async", None)
        if callable(dispatch_async):
            res = dispatch_async(
                session=dict(session),
                prompt=prompt,
                mode="review",
                task_id=handoff["task_id"],
                ensure_tunnel=True,
                snapshot_hash=handoff["snapshot_hash"],
                notify_missing_bridge=False,
                handoff_id=handoff["handoff_id"],
                idempotency_key=handoff["idempotency_key"],
                auto_submit_mode=mode,
                stage=handoff.get("stage"),
            )
            if isinstance(res, Mapping):
                return dict(res)
            return {"dispatched": self._bridge_connected()}
        return {"dispatched": False}

    def _last_auto_dispatch_epoch(
        self, advisor_session_id: str, *, exclude_handoff_id: str | None = None
    ) -> float | None:
        with self._lock:
            mem = self._last_dispatch_ts.get(advisor_session_id)
            if mem is not None:
                # Prefer the in-process clock (may be injected in tests) and
                # only fall back to persisted timestamps after a restart.
                return float(mem)
        candidates: list[float] = []
        try:
            rows = self.daemon.db.list_handoffs(
                advisor_session_id=advisor_session_id, limit=50
            )
        except Exception:
            rows = []
        for row in rows:
            if row.get("handoff_id") == exclude_handoff_id:
                continue
            for key in ("dispatched_at", "submitted_at"):
                ts = _parse_iso_epoch(row.get(key))
                if ts is not None:
                    candidates.append(ts)
                    break
        return max(candidates) if candidates else None

    def _get_round_count(self, advisor_session_id: str) -> int:
        with self._lock:
            if advisor_session_id in self._rounds:
                return int(self._rounds[advisor_session_id])
        try:
            rows = self.daemon.db.list_handoffs(
                advisor_session_id=advisor_session_id, limit=200
            )
            value = max(
                (
                    int(row.get("auto_round_count") or 0)
                    for row in rows
                    if str(row.get("state") or "")
                    not in (
                        HandoffState.SUPERSEDED.value,
                        HandoffState.BLOCKED_BY_KILL_SWITCH.value,
                    )
                ),
                default=0,
            )
        except Exception:
            value = 0
        with self._lock:
            self._rounds[advisor_session_id] = value
        return value

    def reset_auto_rounds(self, advisor_session_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if advisor_session_id:
                self._rounds[advisor_session_id] = 0
            else:
                self._rounds.clear()
        return self.status(advisor_session_id)

    def _handle_dispatch_failure(
        self,
        handoff_id: str,
        error: str,
        *,
        code: str = "DISPATCH_FAILED",
        stage: str = "dispatch",
        attempts_override: int | None = None,
    ) -> dict[str, Any] | None:
        db = self.daemon.db
        row = db.get_handoff(handoff_id)
        if row is None:
            return None
        state = str(row.get("state") or "")
        if state in (
            HandoffState.SUPERSEDED.value,
            HandoffState.NEEDS_MANUAL.value,
            HandoffState.BLOCKED_BY_KILL_SWITCH.value,
            HandoffState.DELIVERED_TO_AG.value,
        ):
            return row
        attempts = (
            int(attempts_override)
            if attempts_override is not None
            else int(row.get("dispatch_attempts") or 0)
        )
        attempts = max(1, attempts)
        max_attempts = max(1, int(row.get("max_attempts") or self._cfg_int("auto_handoff_max_retries", 3)))
        with self._lock:
            self._metrics["failures"] += 1
        # The prompt was sent but Gemini's page did not show it in time. It may
        # well have arrived, and trying again would ask the question twice.
        unconfirmed = code == "SUBMIT_UNCONFIRMED"
        if unconfirmed or attempts >= max_attempts:
            updated = db.update_handoff(
                handoff_id,
                state=HandoffState.NEEDS_MANUAL,
                dispatch_attempts=attempts,
                reason=SUBMIT_UNCONFIRMED_REASON if unconfirmed else "max_retries_exceeded",
                last_error=f"{code}: {error}"[:1000],
                completed_at=utc_now_iso(),
            )
            self._emit(updated)
            self._log(
                updated,
                "handoff submission unconfirmed; needs manual"
                if unconfirmed
                else "handoff retries exhausted; needs manual",
            )
            return updated
        backoff_base = max(10, self._cfg_int("auto_handoff_retry_backoff_ms", 500))
        delay_ms = min(10000, backoff_base * (2 ** max(0, attempts - 1)))
        updated = db.update_handoff(
            handoff_id,
            state=HandoffState.RETRY_WAIT,
            dispatch_attempts=attempts,
            reason=f"retry_{stage}_{code.lower()}",
            last_error=f"{code}: {error}"[:1000],
            completed_at=None,
        )
        with self._lock:
            self._metrics["retries"] += 1
        self._emit(updated)
        self._schedule(handoff_id, delay_ms / 1000.0, self._on_retry_timer)
        self._log(updated, "handoff scheduled for retry")
        return updated

    # ------------------------------------------------------------------
    # Bridge dispatch acknowledgements
    # ------------------------------------------------------------------

    def handle_dispatch_ack(
        self, payload: Mapping[str, Any], advisor_session_id: str | None = None
    ) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            return {"ok": False, "error": "INVALID_ARGUMENT"}
        db = self.daemon.db
        row: dict[str, Any] | None = None
        handoff_id = payload.get("handoff_id")
        if isinstance(handoff_id, str) and handoff_id.strip():
            row = db.get_handoff(handoff_id.strip())
        if row is None:
            idem = payload.get("idempotency_key")
            if isinstance(idem, str) and idem.strip():
                row = db.get_handoff_by_idempotency(idem.strip())
        if row is None:
            task_id = payload.get("task_id")
            if isinstance(task_id, str) and task_id.strip():
                row = db.get_latest_handoff_by_task(task_id.strip())
        if row is None and advisor_session_id:
            try:
                candidates = db.list_handoffs(
                    advisor_session_id=advisor_session_id,
                    states=[
                        HandoffState.DISPATCHED.value,
                        HandoffState.QUEUED.value,
                        HandoffState.RETRY_WAIT.value,
                        HandoffState.SUBMITTED.value,
                    ],
                    limit=1,
                )
                row = candidates[0] if candidates else None
            except Exception:
                row = None
        if row is None:
            return {"ok": False, "error": "HANDOFF_NOT_FOUND"}
        if advisor_session_id and row.get("advisor_session_id") != advisor_session_id:
            return {"ok": False, "error": "HANDOFF_SESSION_MISMATCH"}
        handoff_id = str(row["handoff_id"])

        stage = str(payload.get("stage") or "").strip().upper()
        ok_flag = payload.get("ok")
        if ok_flag is None:
            ok_flag = stage not in ("FAILED", "ERROR")
        success = bool(ok_flag) and stage not in ("FAILED", "ERROR")
        try:
            ts_ms = int(payload.get("ts_ms") or int(time.time() * 1000))
        except Exception:
            ts_ms = int(time.time() * 1000)
        prior_ack: dict[str, Any] = {}
        try:
            prior_raw = row.get("dispatch_ack_json")
            if isinstance(prior_raw, str) and prior_raw.strip():
                parsed_prior = json.loads(prior_raw)
                if isinstance(parsed_prior, dict):
                    prior_ack = parsed_prior
            elif isinstance(prior_raw, dict):
                prior_ack = dict(prior_raw)
        except Exception:
            prior_ack = {}
        ack: dict[str, Any] = {
            "task_id": payload.get("task_id") or row.get("task_id"),
            "idempotency_key": payload.get("idempotency_key") or row.get("idempotency_key"),
            "stage": stage or ("SUBMITTED" if success else "FAILED"),
            "ts_ms": ts_ms,
            "ok": success,
        }
        for optional_key in (
            "duplicate",
            "method",
            "chat_url",
            "code",
            "error",
            "message",
            "request_id",
            "submitted_confirmed",
            "submit_confirmation",
            "submitted_at_ms",
            "injected_at_ms",
            "model",
            "thinking",
            "actual_model",
            "actual_thinking",
            "target_model",
            "target_thinking",
            "model_auto_promoted",
            "model_policy_reason",
            "auto_new_model",
            "model_enforce_failed",
        ):
            if optional_key in payload and payload.get(optional_key) is not None:
                ack[optional_key] = payload.get(optional_key)
        if stage != "INJECTED":
            if "injected" in prior_ack and "injected" not in ack:
                ack["injected"] = prior_ack["injected"]
            if "injected_at_ms" in prior_ack and "injected_at_ms" not in ack:
                ack["injected_at_ms"] = prior_ack["injected_at_ms"]

        state = str(row.get("state") or "")
        if success and stage == "INJECTED":
            merged = dict(prior_ack)
            merged.update(ack)
            merged["stage"] = "INJECTED"
            merged["injected_at_ms"] = ts_ms
            merged["injected"] = ack
            updated = db.update_handoff(handoff_id, dispatch_ack_json=merged)
            self._emit(updated)
            self._log(updated, "handoff prompt injected")
            return {
                "ok": True,
                "accepted": True,
                "staged": True,
                "stage": "INJECTED",
                "state": updated.get("state"),
                "handoff": handoff_summary(updated),
            }
        if success:
            now_iso = utc_now_iso()
            if state in (
                HandoffState.SUPERSEDED.value,
                HandoffState.NEEDS_MANUAL.value,
                HandoffState.BLOCKED_BY_KILL_SWITCH.value,
            ):
                updated = db.update_handoff(
                    handoff_id, dispatch_ack_json=ack, last_error=None
                )
                self._emit(updated)
                return {"ok": True, "accepted": False, "handoff": handoff_summary(updated)}
            target_state = (
                state
                if state
                in (
                    HandoffState.GEMINI_READING.value,
                    HandoffState.VERDICT_SUBMITTED.value,
                    HandoffState.DELIVERED_TO_AG.value,
                )
                else HandoffState.SUBMITTED.value
            )
            fields: dict[str, Any] = {
                "dispatch_ack_json": ack,
                "reason": None,
                "last_error": None,
            }
            if target_state == HandoffState.SUBMITTED.value:
                fields["state"] = HandoffState.SUBMITTED
                if not row.get("submitted_at"):
                    fields["submitted_at"] = now_iso
            updated = db.update_handoff(handoff_id, **fields)
            with self._lock:
                self._metrics["submits"] += 1
                started = self._started_perf.pop(handoff_id, None)
            if started is not None:
                latency_ms = (time.perf_counter() - started) * 1000.0
                with self._lock:
                    self._last_submit_latency_ms = latency_ms
                    self._last_latency_ms = latency_ms
            else:
                latency_ms = None
            self._emit(updated)
            self._log(
                updated,
                "handoff submitted",
                duration_ms=int(latency_ms) if latency_ms is not None else 0,
            )
            return {
                "ok": True,
                "accepted": True,
                "state": updated["state"],
                "handoff": handoff_summary(updated),
                "latency_ms": latency_ms,
            }

        # Failure ack: persist ack and retry with exponential backoff.
        current_attempts = int(row.get("dispatch_attempts") or 0)
        error = str(payload.get("message") or payload.get("error") or "dispatch_ack_failed")
        code = str(payload.get("code") or "DISPATCH_FAILED")
        updated = db.update_handoff(handoff_id, dispatch_ack_json=ack)
        updated = self._handle_dispatch_failure(
            handoff_id,
            error,
            code=code,
            stage="ack",
            attempts_override=max(1, current_attempts),
        ) or updated
        return {
            "ok": True,
            "accepted": False,
            "state": updated.get("state"),
            "needs_manual": updated.get("state") == HandoffState.NEEDS_MANUAL.value,
            "handoff": handoff_summary(updated),
        }

    def on_dispatch_ack(
        self, payload: Mapping[str, Any], advisor_session_id: str | None = None
    ) -> dict[str, Any]:
        return self.handle_dispatch_ack(payload, advisor_session_id)

    # ------------------------------------------------------------------
    # Downstream lifecycle transitions
    # ------------------------------------------------------------------

    def get_in_flight_handoff_for_task(self, task_id: str) -> dict[str, Any] | None:
        if not task_id:
            return None
        try:
            rows = self.daemon.db.list_handoffs(task_id=task_id, limit=50)
        except Exception:
            return None
        for row in rows:
            if str(row.get("state") or "") in IN_FLIGHT_STATES:
                return row
        return None

    def _find_handoff_for_task(self, task: Mapping[str, Any] | str) -> dict[str, Any] | None:
        task_id = task if isinstance(task, str) else str(task.get("task_id") or "")
        if not task_id:
            return None
        try:
            in_flight = self.get_in_flight_handoff_for_task(task_id)
            if in_flight is not None:
                return in_flight
            return self.daemon.db.get_latest_handoff_by_task(task_id)
        except Exception:
            return None

    def on_gemini_reading(self, task: Mapping[str, Any] | str) -> dict[str, Any] | None:
        row = self._find_handoff_for_task(task)
        if row is None:
            return None
        if str(row.get("state") or "") in (
            HandoffState.SUBMITTED.value,
            HandoffState.DISPATCHED.value,
            HandoffState.QUEUED.value,
            HandoffState.RETRY_WAIT.value,
        ):
            return self._transition(
                row["handoff_id"],
                HandoffState.GEMINI_READING,
                reason=None,
                last_error=None,
            )
        return row

    def on_verdict_submitted(
        self,
        task: Mapping[str, Any] | str,
        *,
        accepted: bool = True,
        delivered: bool = False,
    ) -> dict[str, Any] | None:
        row = self._find_handoff_for_task(task)
        if row is None:
            return None
        if not accepted:
            return row
        state = str(row.get("state") or "")
        # A verdict proves that an unconfirmed submission did arrive.
        arrived = row.get("reason") == SUBMIT_UNCONFIRMED_REASON
        if not arrived and state in (
            HandoffState.DELIVERED_TO_AG.value,
            HandoffState.SUPERSEDED.value,
            HandoffState.NEEDS_MANUAL.value,
            HandoffState.BLOCKED_BY_KILL_SWITCH.value,
        ):
            return row
        target = (
            HandoffState.DELIVERED_TO_AG
            if delivered
            else HandoffState.VERDICT_SUBMITTED
        )
        fields: dict[str, Any] = {"reason": None, "last_error": None}
        if target == HandoffState.DELIVERED_TO_AG:
            fields["completed_at"] = utc_now_iso()
        return self._transition(row["handoff_id"], target, **fields)

    def on_delivered_to_ag(self, task: Mapping[str, Any] | str) -> dict[str, Any] | None:
        row = self._find_handoff_for_task(task)
        if row is None:
            return None
        if str(row.get("state") or "") in (
            HandoffState.SUPERSEDED.value,
            HandoffState.NEEDS_MANUAL.value,
            HandoffState.BLOCKED_BY_KILL_SWITCH.value,
        ):
            return row
        return self._transition(
            row["handoff_id"],
            HandoffState.DELIVERED_TO_AG,
            reason=None,
            last_error=None,
            completed_at=utc_now_iso(),
        )

    def on_task_stale(self, task: Mapping[str, Any] | str, reason: str = "task_stale") -> dict[str, Any] | None:
        row = self._find_handoff_for_task(task)
        if row is None:
            return None
        if str(row.get("state") or "") in IN_FLIGHT_STATES or str(row.get("state") or "") in ACTIVE_UNSUBMITTED_STATES:
            self._cancel_timer(str(row["handoff_id"]))
            return self._transition(
                row["handoff_id"],
                HandoffState.SUPERSEDED,
                reason=reason,
                completed_at=utc_now_iso(),
            )
        return row

    # ------------------------------------------------------------------
    # Mode / Kill Switch / bridge lifecycle
    # ------------------------------------------------------------------

    def on_mode_changed(self, advisor_session_id: str, mode: str) -> dict[str, Any]:
        normalized = normalize_auto_submit_mode(mode, default=self.default_mode())
        self.reset_auto_rounds(advisor_session_id)
        if normalized not in AUTO_SUBMIT_AUTO_MODES:
            try:
                active_rows = self.daemon.db.list_handoffs(
                    advisor_session_id=advisor_session_id,
                    states=list(ACTIVE_UNSUBMITTED_STATES),
                    limit=200,
                )
            except Exception:
                active_rows = []
            for old in active_rows:
                self._cancel_timer(str(old["handoff_id"]))
                updated = self._transition(
                    old["handoff_id"],
                    HandoffState.NEEDS_MANUAL,
                    reason=f"auto_submit_mode_{normalized}",
                    completed_at=utc_now_iso(),
                )
                self._log(updated, "handoff cancelled by mode switch")
        status = self.status(advisor_session_id)
        publish = getattr(self.daemon, "_overlay_publish", None)
        if callable(publish):
            try:
                publish(status)
            except Exception:
                pass
        return status

    def on_kill_switch_changed(self, paused: bool) -> dict[str, Any]:
        if paused:
            try:
                active_rows = self.daemon.db.list_handoffs(
                    states=list(ACTIVE_UNSUBMITTED_STATES), limit=500
                )
            except Exception:
                active_rows = []
            for old in active_rows:
                self._cancel_timer(str(old["handoff_id"]))
                updated = self._transition(
                    old["handoff_id"],
                    HandoffState.BLOCKED_BY_KILL_SWITCH,
                    reason="kill_switch_active",
                    completed_at=utc_now_iso(),
                )
                self._log(updated, "handoff blocked by kill switch")
            with self._lock:
                self._metrics["blocked"] += len(active_rows)
        status = self.status()
        publish = getattr(self.daemon, "_overlay_publish", None)
        if callable(publish):
            try:
                publish(status)
            except Exception:
                pass
        return status

    def on_bridge_disconnected(self) -> None:
        with self._lock:
            self._bridge_disconnected_events += 1

    def on_bridge_connected(self) -> dict[str, Any]:
        with self._lock:
            self._bridge_connected_events += 1
        if self._closed:
            return self.status()
        try:
            rows = self.daemon.db.list_handoffs(
                states=[
                    HandoffState.QUEUED.value,
                    HandoffState.RETRY_WAIT.value,
                    HandoffState.DISPATCHED.value,
                    HandoffState.PACKAGING.value,
                ],
                limit=200,
                ascending=True,
            )
        except Exception:
            rows = []
        for row in rows:
            hid = str(row["handoff_id"])
            if self._kill_switch_paused():
                break
            self._schedule(hid, 0.01, self._on_retry_timer)
        return self.status()

    def on_pwa_tab_ready(self) -> dict[str, Any]:
        if self._closed:
            return self.status()
        try:
            rows = self.daemon.db.list_handoffs(
                states=[
                    HandoffState.QUEUED.value,
                    HandoffState.RETRY_WAIT.value,
                    HandoffState.DISPATCHED.value,
                    HandoffState.PACKAGING.value,
                ],
                limit=200,
                ascending=True,
            )
        except Exception:
            rows = []
        for row in rows:
            hid = str(row["handoff_id"])
            if self._kill_switch_paused():
                break
            if str(row.get("state") or "") == HandoffState.DISPATCHED.value and row.get("dispatch_ack_json"):
                continue
            self._schedule(hid, 0.01, self._on_retry_timer)
        return self.status()

    # ------------------------------------------------------------------
    # Startup recovery
    # ------------------------------------------------------------------

    def recover_pending(self) -> dict[str, Any]:
        if self._closed:
            return {"ok": True, "recovered": 0}
        try:
            rows = self.daemon.db.list_handoffs(
                states=list(RECOVERABLE_STATES), limit=500, ascending=True
            )
        except Exception:
            rows = []
        recovered = 0
        suspended = 0
        for row in rows:
            hid = str(row["handoff_id"])
            state = str(row.get("state") or "")
            if self._kill_switch_paused():
                if state in ACTIVE_UNSUBMITTED_STATES:
                    self._transition(
                        hid,
                        HandoffState.BLOCKED_BY_KILL_SWITCH,
                        reason="kill_switch_active",
                        completed_at=utc_now_iso(),
                    )
                    suspended += 1
                continue
            task = None
            try:
                task = self.daemon.db.get_task(str(row.get("task_id") or ""))
            except Exception:
                task = None
            if task is None:
                self._transition(
                    hid,
                    HandoffState.NEEDS_MANUAL,
                    reason="task_or_session_missing",
                    last_error="task not found during restart recovery",
                    completed_at=utc_now_iso(),
                )
                continue
            if str(task.get("review_state") or "") != "PENDING_TRIGGER":
                self._transition(
                    hid,
                    HandoffState.SUPERSEDED,
                    reason=f"task_state_{str(task.get('review_state') or '').lower()}",
                    completed_at=utc_now_iso(),
                )
                continue
            recovered += 1
            if state == HandoffState.PENDING_DEBOUNCE.value:
                debounce_s = self._cfg_int("auto_handoff_debounce_ms", 1500) / 1000.0
                updated_ts = _parse_iso_epoch(row.get("updated_at"))
                elapsed = (time.time() - updated_ts) if updated_ts else debounce_s
                delay = max(0.01, debounce_s - elapsed)
                self._schedule(hid, delay, self._on_debounce_timer)
                if delay >= 0.01:
                    prewarm_delay = max(0.005, min(0.2, delay * 0.2))
                    self._schedule_prewarm(hid, prewarm_delay)
            elif state == HandoffState.PACKAGING.value:
                self._schedule(hid, 0.02, self._on_retry_timer)
            elif state in (
                HandoffState.QUEUED.value,
                HandoffState.RETRY_WAIT.value,
                HandoffState.DISPATCHED.value,
            ):
                if self._bridge_connected():
                    self._schedule(hid, 0.02, self._on_retry_timer)
                # Otherwise leave persisted states untouched; on_bridge_connected
                # will dispatch them when the bridge reconnects.
        with self._lock:
            self._metrics["recovered"] += recovered
        return {
            "ok": True,
            "recovered": recovered,
            "suspended": suspended,
        }

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def shutdown(self) -> None:
        with self._lock:
            self._closed = True
            timers = list(self._timers.values()) + list(self._prewarm_timers.values())
            self._timers.clear()
            self._prewarm_timers.clear()
            self._pending_sessions.clear()
            self._build_locks.clear()
        for timer in timers:
            try:
                timer.cancel()
            except Exception:
                pass

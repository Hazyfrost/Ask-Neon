"""State for the embedded Antigravity overlay and Gemini PWA bridge.

Transient state lives in memory; when an optional JSON snapshot path is supplied
(R16/R17) overlay bubble history and turns are persisted atomically so daemon
restarts do not wipe per-session conversation history. SQLite remains the single
durable source of truth for sessions, tasks, process logs and fork snapshots;
the overlay never touches disk or SQLite directly.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class ShadowCheckpointCache:
    """Per-session ring buffer of the last 16 shadow review checkpoints."""

    def __init__(self, *, max_entries: int = 16, dispatch_interval_seconds: float = 15.0) -> None:
        self.max_entries = max(1, int(max_entries))
        self.dispatch_interval_seconds = max(0.0, float(dispatch_interval_seconds))
        self._lock = threading.RLock()
        self._entries: dict[str, list[dict[str, Any]]] = {}
        self._task_index: dict[str, tuple[str, str]] = {}
        self._last_dispatch_at: dict[str, float] = {}
        self._last_dispatch_hash: dict[str, str] = {}

    def _session_entries(self, session_id: str) -> list[dict[str, Any]]:
        return self._entries.setdefault(session_id, [])

    def _find(self, session_id: str, snapshot_hash: str) -> dict[str, Any] | None:
        for entry in self._entries.get(session_id, []):
            if entry.get("snapshot_hash") == snapshot_hash:
                return entry
        return None

    def should_dispatch(
        self,
        session_id: str,
        snapshot_hash: str,
        *,
        now: float | None = None,
        force: bool = False,
    ) -> tuple[bool, str]:
        """Return (allowed, reason). Same snapshot hash is never re-dispatched."""

        with self._lock:
            existing = self._find(session_id, snapshot_hash)
            if existing is not None and existing.get("status") in ("running", "ready"):
                return False, "snapshot_unchanged"
            if force:
                return True, "forced"
            current = time.monotonic() if now is None else float(now)
            last = self._last_dispatch_at.get(session_id)
            if last is not None and (current - last) < self.dispatch_interval_seconds:
                return False, "throttled"
            return True, "ok"

    def mark_dispatch(self, session_id: str, snapshot_hash: str, *, now: float | None = None) -> None:
        with self._lock:
            self._last_dispatch_at[session_id] = time.monotonic() if now is None else float(now)
            self._last_dispatch_hash[session_id] = snapshot_hash

    def upsert_entry(
        self,
        session_id: str,
        snapshot_hash: str,
        *,
        status: str,
        task_id: str | None = None,
        shadow_verdict: str | None = None,
        risk_hints: list[str] | None = None,
        summary: str | None = None,
        issues: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            entries = self._session_entries(session_id)
            entry = self._find(session_id, snapshot_hash)
            if entry is None:
                entry = {
                    "snapshot_hash": snapshot_hash,
                    "status": status,
                    "task_id": task_id,
                    "shadow_verdict": shadow_verdict,
                    "risk_hints": list(risk_hints or []),
                    "summary": summary,
                    "issues": list(issues or []),
                    "updated_at": now_iso(),
                }
                entries.insert(0, entry)
            else:
                entry["status"] = status
                if task_id is not None:
                    entry["task_id"] = task_id
                if shadow_verdict is not None:
                    entry["shadow_verdict"] = shadow_verdict
                if risk_hints is not None:
                    entry["risk_hints"] = list(risk_hints)
                if summary is not None:
                    entry["summary"] = summary
                if issues is not None:
                    entry["issues"] = list(issues)
                entry["updated_at"] = now_iso()
            if len(entries) > self.max_entries:
                removed = entries[self.max_entries :]
                del entries[self.max_entries :]
                for old in removed:
                    tid = old.get("task_id")
                    if isinstance(tid, str) and self._task_index.get(tid) == (session_id, old.get("snapshot_hash", "")):
                        self._task_index.pop(tid, None)
            if isinstance(entry.get("task_id"), str):
                self._task_index[entry["task_id"]] = (session_id, snapshot_hash)
            return dict(entry)

    def set_running(
        self,
        session_id: str,
        snapshot_hash: str,
        *,
        task_id: str | None = None,
        risk_hints: list[str] | None = None,
    ) -> dict[str, Any]:
        return self.upsert_entry(
            session_id,
            snapshot_hash,
            status="running",
            task_id=task_id,
            shadow_verdict=None,
            risk_hints=risk_hints or [],
        )

    def set_ready(
        self,
        session_id: str,
        snapshot_hash: str,
        *,
        verdict: str,
        risk_hints: list[str] | None = None,
        task_id: str | None = None,
        summary: str | None = None,
        issues: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        hints = list(risk_hints or [])
        if verdict in ("WARN", "BLOCK"):
            hints.insert(0, f"shadow_verdict:{verdict}")
        elif verdict == "PASS":
            hints.insert(0, "shadow_verdict:PASS")
        return self.upsert_entry(
            session_id,
            snapshot_hash,
            status="ready",
            task_id=task_id,
            shadow_verdict=verdict,
            risk_hints=hints,
            summary=summary,
            issues=issues or [],
        )

    def set_ready_by_task(
        self,
        task_id: str,
        *,
        verdict: str,
        risk_hints: list[str] | None = None,
        summary: str | None = None,
        issues: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            mapped = self._task_index.get(task_id)
            if mapped is None:
                # Fall back to scanning entries in case the index was trimmed.
                for session_id, entries in self._entries.items():
                    for entry in entries:
                        if entry.get("task_id") == task_id:
                            mapped = (session_id, str(entry.get("snapshot_hash") or ""))
                            break
                    if mapped is not None:
                        break
            if mapped is None:
                return None
            session_id, snapshot_hash = mapped
            return self.set_ready(
                session_id,
                snapshot_hash,
                verdict=verdict,
                risk_hints=risk_hints,
                task_id=task_id,
                summary=summary,
                issues=issues,
            )

    def get(self, session_id: str, snapshot_hash: str) -> dict[str, Any] | None:
        with self._lock:
            entry = self._find(session_id, snapshot_hash)
            return dict(entry) if entry is not None else None

    def latest(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            entries = self._entries.get(session_id) or []
            return dict(entries[0]) if entries else None

    def list(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(e) for e in self._entries.get(session_id, [])]

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)
            self._last_dispatch_at.pop(session_id, None)
            self._last_dispatch_hash.pop(session_id, None)
            for tid in [k for k, v in self._task_index.items() if v[0] == session_id]:
                self._task_index.pop(tid, None)


class OverlayStore:
    """In-memory bubble history, streaming turns and action cards per session."""

    MAX_MESSAGES_PER_SESSION = 500

    def __init__(self, persist_path: str | os.PathLike[str] | None = None) -> None:
        self._lock = threading.RLock()
        self._messages: dict[str, list[dict[str, Any]]] = {}
        self._turns: dict[str, dict[str, dict[str, Any]]] = {}
        self._actions: dict[str, list[dict[str, Any]]] = {}
        self._persist_path: Path | None = Path(persist_path) if persist_path else None
        self._load_locked()

    def _load_locked(self) -> None:
        if self._persist_path is None:
            return
        try:
            if not self._persist_path.exists():
                return
            raw = json.loads(self._persist_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        messages = raw.get("messages")
        if isinstance(messages, dict):
            for sid, items in messages.items():
                if isinstance(sid, str) and isinstance(items, list):
                    clean = [
                        dict(m) for m in items if isinstance(m, dict)
                    ][-self.MAX_MESSAGES_PER_SESSION :]
                    if clean:
                        self._messages[sid] = clean
        turns = raw.get("turns")
        if isinstance(turns, dict):
            for sid, items in turns.items():
                if isinstance(sid, str) and isinstance(items, dict):
                    self._turns[sid] = {
                        str(k): dict(v) for k, v in items.items() if isinstance(v, dict)
                    }
        actions = raw.get("actions")
        if isinstance(actions, dict):
            for sid, items in actions.items():
                if isinstance(sid, str) and isinstance(items, list):
                    clean_a = [dict(a) for a in items if isinstance(a, dict)][-100:]
                    if clean_a:
                        self._actions[sid] = clean_a

    def _save_locked(self) -> None:
        if self._persist_path is None:
            return
        tmp: Path | None = None
        try:
            self._persist_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "saved_at": now_iso(),
                "messages": self._messages,
                "turns": self._turns,
                "actions": self._actions,
            }
            tmp = self._persist_path.with_name(
                self._persist_path.name + f".tmp.{os.getpid()}.{threading.get_ident()}"
            )
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self._persist_path)
            tmp = None
        except Exception:
            if tmp is not None:
                try:
                    tmp.unlink()
                except Exception:
                    pass

    def _upsert_message_locked(
        self,
        session_id: str,
        *,
        role: str,
        text: str = "",
        kind: str = "chat",
        message_id: str | None = None,
        task_id: str | None = None,
        streaming: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        messages = self._messages.setdefault(session_id, [])
        mid = message_id or f"msg_{uuid.uuid4().hex[:16]}"
        existing = next((m for m in messages if m.get("id") == mid), None)
        if existing is not None:
            existing.update(
                {
                    "role": role,
                    "kind": kind,
                    "text": str(text),
                    "streaming": bool(streaming),
                    "updated_at": now_iso(),
                }
            )
            if task_id is not None:
                existing["task_id"] = task_id
            existing.update(
                {
                    k: v
                    for k, v in extra.items()
                    if v is not None and k != "created_at"
                }
            )
            return dict(existing)
        bubble: dict[str, Any] = {
            "id": mid,
            "role": role,
            "kind": kind,
            "text": str(text),
            "streaming": bool(streaming),
            "task_id": task_id,
            "created_at": str(extra.get("created_at") or now_iso()),
            "updated_at": now_iso(),
        }
        bubble.update({k: v for k, v in extra.items() if v is not None})
        messages.append(bubble)
        if len(messages) > self.MAX_MESSAGES_PER_SESSION:
            del messages[: len(messages) - self.MAX_MESSAGES_PER_SESSION]
        return dict(bubble)

    def add_message(
        self,
        session_id: str,
        *,
        role: str,
        text: str = "",
        kind: str = "chat",
        message_id: str | None = None,
        task_id: str | None = None,
        streaming: bool = False,
        **extra: Any,
    ) -> dict[str, Any]:
        with self._lock:
            bubble = self._upsert_message_locked(
                session_id,
                role=role,
                text=text,
                kind=kind,
                message_id=message_id,
                task_id=task_id,
                streaming=streaming,
                **extra,
            )
            self._save_locked()
            return bubble

    def get_messages(self, session_id: str, limit: int = 300) -> list[dict[str, Any]]:
        with self._lock:
            messages = self._messages.get(session_id, [])
            return [dict(m) for m in messages[-max(1, int(limit)) :]]

    def apply_stream_delta(
        self,
        session_id: str,
        *,
        turn_id: str,
        phase: str,
        delta: str = "",
        is_final: bool = False,
        task_id: str | None = None,
        replace: bool = False,
        final_thinking: str | None = None,
        final_answer: str | None = None,
        model: str | None = None,
        thinking_level: str | None = None,
        request_id: str | None = None,
        retry_of_turn_id: str | None = None,
        event_seq: int | None = None,
    ) -> dict[str, Any]:
        phase_value = "thinking" if str(phase).lower() == "thinking" else "answer"
        turn_key = str(turn_id or f"turn_{uuid.uuid4().hex[:12]}")
        with self._lock:
            turns = self._turns.setdefault(session_id, {})
            turn = turns.setdefault(
                turn_key,
                {
                    "turn_id": turn_key,
                    "task_id": task_id,
                    "request_id": request_id,
                    "retry_of_turn_id": retry_of_turn_id,
                    "model": model,
                    "thinking_level": thinking_level,
                    "thinking": "",
                    "answer": "",
                    "event_seq": 0,
                    "updated_at": now_iso(),
                },
            )
            if task_id is not None:
                turn["task_id"] = task_id
            if model:
                turn["model"] = model
            if thinking_level:
                turn["thinking_level"] = thinking_level
            if request_id:
                turn["request_id"] = request_id
            if retry_of_turn_id:
                turn["retry_of_turn_id"] = retry_of_turn_id
            chunk = str(delta or "")
            if replace:
                turn[phase_value] = chunk
            else:
                turn[phase_value] = str(turn.get(phase_value) or "") + chunk
            reconciled = isinstance(final_thinking, str) or isinstance(final_answer, str)
            updates: list[tuple[str, str]] = []
            if reconciled:
                if isinstance(final_thinking, str) and final_thinking:
                    turn["thinking"] = final_thinking[:40000]
                if isinstance(final_answer, str) and final_answer:
                    turn["answer"] = final_answer[:40000]
                for sync_phase in ("thinking", "answer"):
                    value = str(turn.get(sync_phase) or "")
                    if value:
                        updates.append((sync_phase, value))
            if not any(p == phase_value for p, _ in updates):
                updates.append((phase_value, str(turn.get(phase_value) or "")))
            # Monotonic per-turn event sequence for overlay dedupe (R16 §3).
            if isinstance(event_seq, int) and event_seq > 0:
                turn["event_seq"] = max(int(turn.get("event_seq") or 0), event_seq)
            else:
                turn["event_seq"] = int(turn.get("event_seq") or 0) + 1
            seq_value = int(turn.get("event_seq") or 0)
            turn["updated_at"] = now_iso()
            thinking_text = str(turn.get("thinking") or "")
            bubble: dict[str, Any] | None = None
            for sync_phase, value in updates:
                current = self._upsert_message_locked(
                    session_id,
                    role="gemini",
                    kind=sync_phase,
                    text=value,
                    message_id=f"{turn_key}:{sync_phase}",
                    task_id=turn.get("task_id"),
                    streaming=not bool(is_final),
                    turn_id=turn_key,
                    phase=sync_phase,
                    request_id=turn.get("request_id"),
                    retry_of_turn_id=turn.get("retry_of_turn_id"),
                    model=turn.get("model"),
                    thinking_level=turn.get("thinking_level"),
                    thinking=thinking_text,
                    event_seq=seq_value,
                )
                if sync_phase == phase_value or bubble is None:
                    bubble = current
            self._save_locked()
            return {
                "bubble": bubble,
                "thinking": turn["thinking"],
                "answer": turn["answer"],
                "turn_id": turn_key,
                "phase": phase_value,
                "is_final": bool(is_final),
                "task_id": turn.get("task_id"),
                "event_seq": seq_value,
                "model": turn.get("model"),
                "thinking_level": turn.get("thinking_level"),
                "request_id": turn.get("request_id"),
                "retry_of_turn_id": turn.get("retry_of_turn_id"),
            }

    def mark_turn_complete(
        self,
        session_id: str,
        turn_id: str,
        *,
        fact_warnings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            turns = self._turns.get(session_id, {})
            if turn_id not in turns:
                return None
            turn = turns[turn_id]
            turn["event_seq"] = int(turn.get("event_seq") or 0) + 1
            seq_value = int(turn["event_seq"])
            bubbles: list[dict[str, Any]] = []
            thinking_text = str(turn.get("thinking") or "")
            messages = self._messages.get(session_id, [])
            for msg in messages:
                if msg.get("turn_id") == turn_id:
                    msg["streaming"] = False
                    msg["updated_at"] = now_iso()
                    if thinking_text:
                        msg["thinking"] = thinking_text
                    if seq_value > int(msg.get("event_seq") or 0):
                        msg["event_seq"] = seq_value
                    if (
                        fact_warnings is not None
                        and msg.get("role") == "gemini"
                        and msg.get("kind") == "answer"
                    ):
                        msg["fact_warnings"] = [dict(item) for item in fact_warnings]
                    bubbles.append(dict(msg))
            turn["updated_at"] = now_iso()
            self._save_locked()
            return {
                "turn_id": turn_id,
                "bubbles": bubbles,
                "task_id": turn.get("task_id"),
                "event_seq": seq_value,
                "model": turn.get("model"),
                "thinking_level": turn.get("thinking_level"),
                "request_id": turn.get("request_id"),
                "retry_of_turn_id": turn.get("retry_of_turn_id"),
                "fact_warnings": [dict(item) for item in fact_warnings] if fact_warnings is not None else None,
            }

    def get_turn(self, session_id: str, turn_id: str) -> dict[str, Any] | None:
        with self._lock:
            turn = (self._turns.get(session_id) or {}).get(turn_id)
            return dict(turn) if isinstance(turn, dict) else None

    def get_message(self, session_id: str, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            for msg in self._messages.get(session_id, []):
                if msg.get("id") == message_id:
                    return dict(msg)
            return None

    def update_message(self, session_id: str, message_id: str, **fields: Any) -> dict[str, Any] | None:
        with self._lock:
            messages = self._messages.get(session_id, [])
            for msg in messages:
                if msg.get("id") == message_id:
                    for key, value in fields.items():
                        if value is not None:
                            msg[key] = value
                    msg["updated_at"] = now_iso()
                    self._save_locked()
                    return dict(msg)
            return None

    def delete_messages(
        self,
        session_id: str,
        *,
        message_ids: list[str] | None = None,
        turn_ids: list[str] | None = None,
        exclude_turn_ids: list[str] | None = None,
    ) -> list[str]:
        """Remove matching messages (and empty turn records); returns deleted ids."""

        ids = {str(m) for m in (message_ids or []) if isinstance(m, str) and m}
        turns_to_delete = {str(t) for t in (turn_ids or []) if isinstance(t, str) and t}
        excluded_turns = {str(t) for t in (exclude_turn_ids or []) if isinstance(t, str) and t}
        with self._lock:
            messages = self._messages.get(session_id, [])
            deleted: list[str] = []
            kept: list[dict[str, Any]] = []
            for msg in messages:
                mid = str(msg.get("id") or "")
                mturn = msg.get("turn_id")
                matches_turn = (
                    isinstance(mturn, str)
                    and mturn in turns_to_delete
                    and mturn not in excluded_turns
                )
                if mid in ids or matches_turn:
                    deleted.append(mid)
                else:
                    kept.append(msg)
            if deleted:
                self._messages[session_id] = kept
                turns = self._turns.get(session_id)
                if isinstance(turns, dict) and turns_to_delete:
                    for tid in turns_to_delete:
                        if tid not in excluded_turns:
                            turns.pop(tid, None)
                self._save_locked()
            return deleted

    def add_action(
        self,
        session_id: str,
        *,
        kind: str,
        title: str,
        task_id: str | None = None,
        options: list[dict[str, Any]] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            actions = self._actions.setdefault(session_id, [])
            normalized_options = list(options or [])
            normalized_detail = dict(detail or {})
            for existing in reversed(actions):
                if existing.get("status") != "open":
                    continue
                if (
                    existing.get("kind") == kind
                    and existing.get("title") == title
                    and existing.get("task_id") == task_id
                    and existing.get("options") == normalized_options
                    and existing.get("detail") == normalized_detail
                ):
                    return dict(existing)
            card = {
                "id": f"act_{uuid.uuid4().hex[:12]}",
                "kind": kind,
                "title": title,
                "task_id": task_id,
                "options": normalized_options,
                "detail": normalized_detail,
                "status": "open",
                "created_at": now_iso(),
            }
            actions.append(card)
            if len(actions) > 100:
                del actions[: len(actions) - 100]
            self._save_locked()
            return dict(card)

    def get_actions(self, session_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(a) for a in self._actions.get(session_id, [])[-max(1, int(limit)) :]]

    def resolve_action(self, session_id: str, action_id: str, status: str = "resolved") -> dict[str, Any] | None:
        with self._lock:
            for action in self._actions.get(session_id, []):
                if action.get("id") == action_id:
                    action["status"] = status
                    action["updated_at"] = now_iso()
                    self._save_locked()
                    return dict(action)
            return None

    def claim_action(
        self, session_id: str, action_id: str, *, new_status: str
    ) -> tuple[dict[str, Any] | None, bool]:
        with self._lock:
            for action in self._actions.get(session_id, []):
                if action.get("id") == action_id:
                    if action.get("status") == "open":
                        action["status"] = new_status
                        action["updated_at"] = now_iso()
                        self._save_locked()
                        return dict(action), True
                    return dict(action), False
            return None, False

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            self._messages.pop(session_id, None)
            self._turns.pop(session_id, None)
            self._actions.pop(session_id, None)
            self._save_locked()


class OverlayHub:
    """Container holding overlay shadows, bubbles and action cards."""

    def __init__(self, store_path: str | os.PathLike[str] | None = None) -> None:
        self.shadow = ShadowCheckpointCache()
        self.store = OverlayStore(persist_path=store_path)

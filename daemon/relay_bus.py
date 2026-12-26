"""Bidirectional Antigravity <-> Gemini relay message bus (no local browser login required).

Stores secret-redacted messages in SQLite (`relay_messages`) with a strictly
monotonic `seq` cursor and notifies long-polling waiters immediately via a
`threading.Condition`. Works symmetrically for:
  - Antigravity local MCP / HTTP uploading messages directly to Gemini
  - Any Gemini account (Web or Mobile) via Remote MCP reading, long-poll
    waiting, acknowledging, or sending messages back to Antigravity
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any, Callable, Iterable, Mapping

from daemon.db import Database, utc_now_iso
from daemon.redactor import redact_secrets, redact_value

MAX_BODY_CHARS = 16000
MAX_TITLE_CHARS = 300
MAX_ATTACHMENTS = 16
MAX_WAIT_MS = 60000
MAX_LIMIT = 100

VALID_SENDERS = frozenset({"antigravity", "gemini", "user", "system"})
VALID_RECIPIENTS = frozenset({"antigravity", "gemini", "all"})
VALID_KINDS = frozenset({"message", "report", "directive", "question", "artifact", "status"})


class RelayBusError(RuntimeError):
    def __init__(self, code: str, message: str = "", *, status_code: int = 400) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.status_code = int(status_code)


class RelayBus:
    def __init__(
        self,
        db: Database,
        *,
        publish_cb: Callable[..., Any] | None = None,
    ) -> None:
        self.db = db
        self._publish_cb = publish_cb
        self._lock = threading.RLock()
        self._cond = threading.Condition()
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    self.db._conn.execute(
                        """
                        CREATE TABLE IF NOT EXISTS relay_messages (
                            seq INTEGER PRIMARY KEY AUTOINCREMENT,
                            message_id TEXT UNIQUE NOT NULL,
                            channel TEXT NOT NULL DEFAULT 'default',
                            workspace_id TEXT NOT NULL DEFAULT '',
                            advisor_session_id TEXT NOT NULL DEFAULT '',
                            sender TEXT NOT NULL,
                            recipient TEXT NOT NULL,
                            kind TEXT NOT NULL DEFAULT 'message',
                            title TEXT NOT NULL DEFAULT '',
                            body TEXT NOT NULL,
                            attachments_json TEXT NOT NULL DEFAULT '[]',
                            reply_to TEXT NOT NULL DEFAULT '',
                            acked INTEGER NOT NULL DEFAULT 0,
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    self.db._conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_relay_recipient_seq "
                        "ON relay_messages(recipient, acked, seq)"
                    )
                    self.db._conn.execute(
                        "CREATE INDEX IF NOT EXISTS idx_relay_workspace_seq "
                        "ON relay_messages(workspace_id, seq)"
                    )

    @staticmethod
    def _serialize(row: Mapping[str, Any]) -> dict[str, Any]:
        raw_att = row.get("attachments_json")
        try:
            att = json.loads(raw_att) if isinstance(raw_att, str) and raw_att.strip() else []
        except ValueError:
            att = []
        if not isinstance(att, list):
            att = []
        return {
            "seq": int(row["seq"]),
            "message_id": str(row["message_id"]),
            "channel": str(row.get("channel") or "default"),
            "workspace_id": str(row.get("workspace_id") or ""),
            "advisor_session_id": str(row.get("advisor_session_id") or ""),
            "sender": str(row["sender"]),
            "recipient": str(row["recipient"]),
            "kind": str(row.get("kind") or "message"),
            "title": str(row.get("title") or ""),
            "body": str(row["body"]),
            "attachments": att,
            "reply_to": str(row.get("reply_to") or ""),
            "acked": bool(int(row.get("acked") or 0)),
            "created_at": str(row["created_at"]),
        }

    def post(
        self,
        *,
        sender: str,
        recipient: str,
        body: str,
        title: str = "",
        kind: str = "message",
        workspace_id: str = "",
        advisor_session_id: str = "",
        channel: str = "default",
        reply_to: str = "",
        attachments: Iterable[Any] | None = None,
    ) -> dict[str, Any]:
        sender_clean = str(sender or "").strip().lower()
        if sender_clean not in VALID_SENDERS:
            raise RelayBusError("INVALID_SENDER", f"sender must be one of {sorted(VALID_SENDERS)}", status_code=400)
        recipient_clean = str(recipient or "").strip().lower()
        if recipient_clean not in VALID_RECIPIENTS:
            raise RelayBusError("INVALID_RECIPIENT", f"recipient must be one of {sorted(VALID_RECIPIENTS)}", status_code=400)
        kind_clean = str(kind or "message").strip().lower()
        if kind_clean not in VALID_KINDS:
            kind_clean = "message"
        body_clean = redact_secrets(str(body or "")).strip()[:MAX_BODY_CHARS]
        if not body_clean:
            raise RelayBusError("EMPTY_BODY", "message body is required", status_code=400)
        title_clean = redact_secrets(str(title or "")).strip()[:MAX_TITLE_CHARS]
        channel_clean = str(channel or "default").strip()[:128] or "default"
        ws_clean = str(workspace_id or "").strip()[:128]
        adv_clean = str(advisor_session_id or "").strip()[:128]
        reply_clean = str(reply_to or "").strip()[:128]
        att_list: list[Any] = []
        if attachments is not None and not isinstance(attachments, (str, bytes)):
            for item in list(attachments)[:MAX_ATTACHMENTS]:
                att_list.append(redact_value(item))
        att_json = json.dumps(att_list, ensure_ascii=False, default=str)[:8192]
        mid = f"msg_{uuid.uuid4().hex[:20]}"
        now_str = utc_now_iso()

        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    cur = self.db._conn.execute(
                        """
                        INSERT INTO relay_messages (
                            message_id, channel, workspace_id, advisor_session_id,
                            sender, recipient, kind, title, body, attachments_json,
                            reply_to, acked, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        (
                            mid,
                            channel_clean,
                            ws_clean,
                            adv_clean,
                            sender_clean,
                            recipient_clean,
                            kind_clean,
                            title_clean,
                            body_clean,
                            att_json,
                            reply_clean,
                            now_str,
                        ),
                    )
                    seq = int(cur.lastrowid or 0)
                row = self.db._conn.execute(
                    "SELECT * FROM relay_messages WHERE seq = ?",
                    (seq,),
                ).fetchone()
        msg = self._serialize(dict(row)) if row is not None else {
            "seq": seq,
            "message_id": mid,
            "channel": channel_clean,
            "workspace_id": ws_clean,
            "advisor_session_id": adv_clean,
            "sender": sender_clean,
            "recipient": recipient_clean,
            "kind": kind_clean,
            "title": title_clean,
            "body": body_clean,
            "attachments": att_list,
            "reply_to": reply_clean,
            "acked": False,
            "created_at": now_str,
        }
        with self._cond:
            self._cond.notify_all()
        if callable(self._publish_cb):
            try:
                self._publish_cb(
                    {
                        "type": "relay_message",
                        "step": "relay_message",
                        "message": msg,
                        "advisor_session_id": adv_clean or None,
                    },
                    target_session_id=adv_clean or None,
                )
            except Exception:
                pass
        return msg

    def _query(
        self,
        *,
        since_seq: int = 0,
        recipient: str | None = None,
        sender: str | None = None,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        channel: str | None = None,
        unacked_only: bool = False,
        limit: int = 50,
    ) -> tuple[list[dict[str, Any]], int]:
        clauses: list[str] = ["seq > ?"]
        params: list[Any] = [max(0, int(since_seq or 0))]
        if recipient:
            r = str(recipient).strip().lower()
            if r != "all":
                clauses.append("(recipient = ? OR recipient = 'all')")
                params.append(r)
        if sender:
            clauses.append("sender = ?")
            params.append(str(sender).strip().lower())
        if workspace_id:
            clauses.append("(workspace_id = ? OR workspace_id = '')")
            params.append(str(workspace_id).strip())
        if advisor_session_id:
            clauses.append("(advisor_session_id = ? OR advisor_session_id = '')")
            params.append(str(advisor_session_id).strip())
        if channel:
            clauses.append("channel = ?")
            params.append(str(channel).strip())
        if unacked_only:
            clauses.append("acked = 0")
        lim = max(1, min(int(limit or 50), MAX_LIMIT))
        sql = f"SELECT * FROM relay_messages WHERE {' AND '.join(clauses)} ORDER BY seq ASC LIMIT ?"
        params.append(lim)

        with self._lock:
            with self.db._lock:
                self.db._check_open()
                rows = self.db._conn.execute(sql, tuple(params)).fetchall()
                max_row = self.db._conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM relay_messages").fetchone()
                latest_seq = int(max_row["m"]) if max_row is not None else 0
        messages = [self._serialize(dict(r)) for r in rows]
        if messages:
            latest_seq = max(latest_seq, messages[-1]["seq"])
        return messages, latest_seq

    def poll(
        self,
        *,
        since_seq: int = 0,
        recipient: str | None = None,
        sender: str | None = None,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        channel: str | None = None,
        unacked_only: bool = False,
        limit: int = 50,
        wait_ms: int = 0,
    ) -> dict[str, Any]:
        started = time.monotonic()
        msgs, latest_seq = self._query(
            since_seq=since_seq,
            recipient=recipient,
            sender=sender,
            workspace_id=workspace_id,
            advisor_session_id=advisor_session_id,
            channel=channel,
            unacked_only=unacked_only,
            limit=limit,
        )
        wait_clamped = max(0, min(int(wait_ms or 0), MAX_WAIT_MS))
        if not msgs and wait_clamped > 0:
            deadline = started + (wait_clamped / 1000.0)
            with self._cond:
                while True:
                    msgs, latest_seq = self._query(
                        since_seq=since_seq,
                        recipient=recipient,
                        sender=sender,
                        workspace_id=workspace_id,
                        advisor_session_id=advisor_session_id,
                        channel=channel,
                        unacked_only=unacked_only,
                        limit=limit,
                    )
                    if msgs:
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._cond.wait(timeout=min(remaining, 1.0))
        waited_ms = int((time.monotonic() - started) * 1000)
        return {
            "ok": True,
            "messages": msgs,
            "count": len(msgs),
            "latest_seq": latest_seq,
            "waited_ms": waited_ms,
        }

    def ack(self, message_ids: Iterable[str]) -> dict[str, Any]:
        clean = [str(m).strip() for m in (message_ids or []) if str(m).strip()]
        if not clean:
            return {"ok": True, "acked": 0}
        placeholders = ",".join("?" for _ in clean)
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    cur = self.db._conn.execute(
                        f"UPDATE relay_messages SET acked = 1 WHERE message_id IN ({placeholders})",
                        tuple(clean),
                    )
                    count = int(cur.rowcount or 0)
        return {"ok": True, "acked": count}

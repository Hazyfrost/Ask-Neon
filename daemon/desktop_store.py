"""R45 desktop approvals, workspace bindings and file-op audit store."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime | None = None) -> str:
    return (dt or _utc_now()).isoformat()


def _row(row: Any) -> dict[str, Any] | None:
    return {k: row[k] for k in row.keys()} if row is not None else None


class DesktopStore:
    def __init__(self, db: Any) -> None:
        self.db = db

    # -- approvals -----------------------------------------------------
    def create_approval(
        self,
        *,
        op_type: str,
        op_tier: str,
        workspace_id: str = "",
        workspace_path: str = "",
        advisor_session_id: str = "",
        ag_session_id: str = "",
        request_json: str = "{}",
        preview_json: str = "{}",
        ttl_s: int = 300,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        approval_id = f"apr_{uuid.uuid4().hex[:20]}"
        current = now or _utc_now()
        created_at = _iso(current)
        expires_at = _iso(current + timedelta(seconds=max(30, int(ttl_s or 300))))
        with self.db._lock:
            self.db._conn.execute(
                """INSERT INTO desktop_approvals (
                    approval_id, workspace_id, workspace_path, advisor_session_id,
                    ag_session_id, op_type, op_tier, status, request_json, preview_json,
                    created_at, expires_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    approval_id,
                    workspace_id,
                    workspace_path,
                    advisor_session_id,
                    ag_session_id,
                    op_type,
                    op_tier,
                    "PENDING_LOCAL_APPROVAL",
                    request_json,
                    preview_json,
                    created_at,
                    expires_at,
                ),
            )
            self.db._conn.commit()
        return self.get_approval(approval_id) or {}

    def get_approval(self, approval_id: str, *, now: datetime | None = None) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM desktop_approvals WHERE approval_id = ?", (str(approval_id),)
            ).fetchone()
            item = _row(row)
            if item and item.get("status") == "PENDING_LOCAL_APPROVAL":
                current = now or _utc_now()
                try:
                    expired = datetime.fromisoformat(str(item.get("expires_at"))) <= current
                except Exception:
                    expired = False
                if expired:
                    self.db._conn.execute(
                        "UPDATE desktop_approvals SET status = 'EXPIRED', decided_at = ? WHERE approval_id = ? AND status = 'PENDING_LOCAL_APPROVAL'",
                        (_iso(current), str(approval_id)),
                    )
                    self.db._conn.commit()
                    row = self.db._conn.execute(
                        "SELECT * FROM desktop_approvals WHERE approval_id = ?", (str(approval_id),)
                    ).fetchone()
                    item = _row(row)
        return item

    def list_approvals(
        self,
        *,
        status: str | None = None,
        workspace_id: str | None = None,
        limit: int = 50,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        # Expire first so pending lists never show stale cards.
        with self.db._lock:
            self.db._conn.execute(
                "UPDATE desktop_approvals SET status='EXPIRED', decided_at=? WHERE status='PENDING_LOCAL_APPROVAL' AND expires_at <= ?",
                (_iso(now or _utc_now()), _iso(now or _utc_now())),
            )
            self.db._conn.commit()
        clauses: list[str] = []
        args: list[Any] = []
        if status:
            clauses.append("status = ?")
            args.append(status)
        if workspace_id:
            clauses.append("workspace_id = ?")
            args.append(workspace_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(max(1, min(int(limit or 50), 200)))
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM desktop_approvals {where} ORDER BY created_at DESC LIMIT ?", tuple(args)
            ).fetchall()
        return [x for x in (_row(r) for r in rows) if x is not None]

    def find_approval_by_client_op(
        self,
        client_op_id: str,
        *,
        workspace_id: str = "",
        op_type: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        import json as _json

        target = str(client_op_id or "")
        if not target:
            return None
        clauses = ["status IN ('PENDING_LOCAL_APPROVAL', 'APPROVED', 'COMPLETED')"]
        args: list[Any] = []
        if workspace_id:
            clauses.append("workspace_id = ?")
            args.append(str(workspace_id))
        if op_type:
            clauses.append("op_type = ?")
            args.append(str(op_type))
        current = now or _utc_now()
        args.append(200)
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM desktop_approvals WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                tuple(args),
            ).fetchall()
        for row in rows:
            item = _row(row)
            if item is None:
                continue
            try:
                expires = datetime.fromisoformat(str(item.get("expires_at")))
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=timezone.utc)
                # The deadline is for deciding; a finished operation stays finished.
                if expires <= current and item.get("status") != "COMPLETED":
                    continue
            except Exception:
                pass
            raw = str(item.get("request_json") or "")
            matched = False
            try:
                payload = _json.loads(raw)
                if isinstance(payload, dict):
                    found = payload.get("client_op_id")
                    if found is not None and str(found) == target:
                        matched = True
                elif isinstance(payload, list):
                    matched = any(
                        isinstance(x, dict) and str(x.get("client_op_id", "")) == target for x in payload
                    )
            except Exception:
                matched = False
            if not matched and f'"{target}"' in raw:
                matched = True
            if matched:
                return item
        return None

    def decide_approval(
        self,
        approval_id: str,
        *,
        status: str,
        decided_by: str,
        note: str = "",
        now: datetime | None = None,
    ) -> dict[str, Any] | None:
        """Decide a pending approval. None means it was no longer pending."""

        current = now or _utc_now()
        with self.db._lock:
            cur = self.db._conn.execute(
                """UPDATE desktop_approvals
                   SET status = ?, decided_by = ?, decision_note = ?, decided_at = ?
                   WHERE approval_id = ? AND status = 'PENDING_LOCAL_APPROVAL'""",
                (str(status), str(decided_by), str(note or "")[:500], _iso(current), str(approval_id)),
            )
            self.db._conn.commit()
        return self.get_approval(approval_id, now=current) if cur.rowcount else None

    # -- bindings ------------------------------------------------------
    def create_binding(
        self,
        *,
        advisor_session_id: str = "",
        ag_session_id: str = "",
        workspace_id: str = "",
        workspace_path: str,
        project_root: str = "",
        active_writer: str = "none",
        created_by: str = "local_user",
    ) -> dict[str, Any]:
        binding_id = f"bind_{uuid.uuid4().hex[:20]}"
        now = _iso()
        with self.db._lock:
            self.db._conn.execute(
                """INSERT INTO session_workspace_bindings (
                    binding_id, advisor_session_id, ag_session_id, workspace_id,
                    workspace_path, project_root, binding_state, active_writer,
                    created_by, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    binding_id,
                    advisor_session_id,
                    ag_session_id,
                    workspace_id,
                    workspace_path,
                    project_root or workspace_path,
                    "active",
                    active_writer,
                    created_by,
                    now,
                    now,
                ),
            )
            self.db._conn.commit()
        return self.get_binding(binding_id) or {}

    def get_binding(self, binding_id: str) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM session_workspace_bindings WHERE binding_id = ?", (str(binding_id),)
            ).fetchone()
        return _row(row)

    def list_bindings(self, *, include_archived: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        where = "" if include_archived else "WHERE binding_state = 'active'"
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM session_workspace_bindings {where} ORDER BY updated_at DESC LIMIT ?",
                (max(1, min(int(limit or 50), 200)),),
            ).fetchall()
        return [x for x in (_row(r) for r in rows) if x is not None]

    def list_taken_over_bindings(self) -> list[dict[str, Any]]:
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT * FROM session_workspace_bindings "
                "WHERE binding_state = 'active' AND active_writer = 'local_user'"
            ).fetchall()
        return [dict(row) for row in rows]

    def find_binding_by_session(self, advisor_session_id: str) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM session_workspace_bindings WHERE advisor_session_id = ? AND binding_state = 'active' ORDER BY updated_at DESC LIMIT 1",
                (str(advisor_session_id),),
            ).fetchone()
        return _row(row)

    def find_binding_by_workspace(self, workspace_path: str) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM session_workspace_bindings WHERE workspace_path = ? AND binding_state = 'active' ORDER BY updated_at DESC LIMIT 1",
                (str(workspace_path),),
            ).fetchone()
        return _row(row)

    def update_binding(self, binding_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "advisor_session_id",
            "ag_session_id",
            "workspace_id",
            "workspace_path",
            "project_root",
            "binding_state",
            "active_writer",
            "archived_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        updates["updated_at"] = _iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        with self.db._lock:
            self.db._conn.execute(
                f"UPDATE session_workspace_bindings SET {cols} WHERE binding_id = ?",
                (*updates.values(), str(binding_id)),
            )
            self.db._conn.commit()
        return self.get_binding(binding_id)

    def swap_writer(self, binding_id: str, expected: str, writer: str) -> bool:
        """Change the active writer only if it is still ``expected``."""

        with self.db._lock:
            cur = self.db._conn.execute(
                "UPDATE session_workspace_bindings SET active_writer = ?, updated_at = ? "
                "WHERE binding_id = ? AND active_writer = ?",
                (writer, _iso(), str(binding_id), expected),
            )
            self.db._conn.commit()
        return cur.rowcount > 0

    def release_stale_writers(self) -> int:
        """Free bindings held by a writer that died with the previous daemon.

        A takeover by the local user is a decision, not a running write, so it
        survives the restart.
        """

        with self.db._lock:
            cur = self.db._conn.execute(
                "UPDATE session_workspace_bindings SET active_writer = 'none', updated_at = ? "
                "WHERE active_writer IN ('gemini', 'antigravity')",
                (_iso(),),
            )
            self.db._conn.commit()
        return cur.rowcount

    def archive_binding(self, binding_id: str) -> dict[str, Any] | None:
        now = _iso()
        return self.update_binding(binding_id, binding_state="archived", archived_at=now)

    def set_active_writer_for_workspace(
        self,
        workspace_path: str,
        active_writer: str,
        *,
        advisor_session_id: str = "",
    ) -> dict[str, Any] | None:
        binding: dict[str, Any] | None = None
        if advisor_session_id:
            with self.db._lock:
                row = self.db._conn.execute(
                    """SELECT * FROM session_workspace_bindings
                       WHERE workspace_path = ? AND advisor_session_id = ? AND binding_state = 'active'
                       ORDER BY updated_at DESC LIMIT 1""",
                    (str(workspace_path), str(advisor_session_id)),
                ).fetchone()
            binding = _row(row)
        if binding is None:
            binding = self.find_binding_by_workspace(workspace_path)
        if binding is None:
            return None
        return self.update_binding(str(binding["binding_id"]), active_writer=active_writer)

    # -- file ops ------------------------------------------------------
    def record_file_op(
        self,
        *,
        op_id: str,
        op_kind: str,
        workspace_path: str,
        workspace_id: str = "",
        advisor_session_id: str = "",
        ag_session_id: str = "",
        rel_paths: list[str] | None = None,
        before_sha256: str = "",
        after_sha256: str = "",
        diff_stat: str = "",
        savepoint_dir: str = "",
        status: str = "STARTED",
        error_code: str = "",
    ) -> dict[str, Any]:
        import json as _json

        now = _iso()
        with self.db._lock:
            self.db._conn.execute(
                """INSERT OR REPLACE INTO workspace_file_ops (
                    op_id, workspace_id, workspace_path, advisor_session_id, ag_session_id,
                    op_kind, rel_paths_json, before_sha256, after_sha256, diff_stat,
                    savepoint_dir, status, error_code, created_at, finished_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    op_id,
                    workspace_id,
                    workspace_path,
                    advisor_session_id,
                    ag_session_id,
                    op_kind,
                    _json.dumps(list(rel_paths or []), ensure_ascii=False),
                    before_sha256,
                    after_sha256,
                    diff_stat,
                    savepoint_dir,
                    status,
                    error_code,
                    now,
                    None if status == "STARTED" else now,
                ),
            )
            self.db._conn.commit()
        return self.get_file_op(op_id) or {}

    def update_file_op(self, op_id: str, **fields: Any) -> dict[str, Any] | None:
        allowed = {
            "workspace_id",
            "workspace_path",
            "advisor_session_id",
            "ag_session_id",
            "op_kind",
            "rel_paths_json",
            "before_sha256",
            "after_sha256",
            "diff_stat",
            "savepoint_dir",
            "status",
            "error_code",
            "finished_at",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if updates:
            cols = ", ".join(f"{k} = ?" for k in updates)
            with self.db._lock:
                self.db._conn.execute(
                    f"UPDATE workspace_file_ops SET {cols} WHERE op_id = ?",
                    (*updates.values(), str(op_id)),
                )
                self.db._conn.commit()
        return self.get_file_op(op_id)

    def get_file_op(self, op_id: str) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM workspace_file_ops WHERE op_id = ?", (str(op_id),)
            ).fetchone()
        return _row(row)

    def list_file_ops(self, *, limit: int = 50, workspace_id: str | None = None) -> list[dict[str, Any]]:
        args: list[Any] = []
        where = ""
        if workspace_id:
            where = "WHERE workspace_id = ?"
            args.append(workspace_id)
        args.append(max(1, min(int(limit or 50), 200)))
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM workspace_file_ops {where} ORDER BY created_at DESC LIMIT ?", tuple(args)
            ).fetchall()
        return [x for x in (_row(r) for r in rows) if x is not None]

    def count_recent_consecutive_errors(
        self,
        workspace_id: str,
        error_code: str,
        *,
        limit: int = 10,
    ) -> int:
        row_limit = max(1, min(int(limit or 10), 200))
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT * FROM workspace_file_ops WHERE workspace_id = ? ORDER BY created_at DESC LIMIT ?",
                (str(workspace_id), row_limit),
            ).fetchall()
        count = 0
        for row in rows:
            item = _row(row)
            if item is None:
                break
            if str(item.get("status") or "") == "FAILED" and str(item.get("error_code") or "") == str(error_code):
                count += 1
                continue
            break
        return count

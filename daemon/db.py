"""SQLite WAL single-writer storage, pure-SQL migration runner and DAO.

Only the daemon process may hold a write connection to the database. All writes
go through one shared connection guarded by an RLock; external readers may open
their own read-only connections in WAL mode.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from daemon.contracts import (
    AutoSubmitMode,
    ForkSourceType,
    HandoffState,
    LogType,
    MemoryCategory,
    MemorySource,
    OrbState,
    ReviewState,
    TriggerType,
    VerdictType,
)
from daemon.turn_scheduler import (
    TURN_QUEUE_STATES,
    extract_chat_id_from_url,
    new_session_nonce,
    normalize_chat_id,
    normalize_queue_state,
)


class DatabaseError(RuntimeError):
    """Base class for storage errors."""


class MigrationError(DatabaseError):
    """Raised when a schema migration cannot be applied cleanly."""


class OptimisticLockError(DatabaseError):
    """Raised when a session version precondition does not match."""

    def __init__(self, message: str, *, expected_version: int, actual_version: int) -> None:
        super().__init__(message)
        self.expected_version = expected_version
        self.actual_version = actual_version


class RecordNotFoundError(LookupError):
    """Raised when a requested row does not exist."""


class StateConflictError(RuntimeError):
    """Raised when an optimistic CAS update fails because current status changed."""

    def __init__(self, message: str, *, current_status: str = "") -> None:
        super().__init__(message)
        self.current_status = current_status


class DuplicateRecordError(DatabaseError):
    """Raised when inserting a record that must be unique conflicts."""


def utc_now_iso() -> str:
    """UTC timestamp with millisecond precision, sortable as ISO text."""

    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _enum_value(value: Any, enum_cls: type, field: str) -> str:
    if isinstance(value, enum_cls):
        return value.value
    if isinstance(value, str) and value in {member.value for member in enum_cls}:
        return value
    raise ValueError(f"invalid {field}: {value!r}")


def _require_nonempty_str(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} must be a non-empty string")
    if "\x00" in value:
        raise ValueError(f"{field} contains a NUL byte")
    return value


def _optional_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string or None")
    if "\x00" in value:
        raise ValueError(f"{field} contains a NUL byte")
    return value


def _require_int(value: Any, field: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    return value


def _require_bool_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int) and value in (0, 1):
        return value
    raise ValueError(f"{field} must be a boolean or 0/1")


def _serialize_json(value: Any, field: str, *, allow_none: bool = False) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise ValueError(f"{field} must not be None")
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, str):
        try:
            json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{field} must be valid JSON: {exc}") from exc
        return value
    raise ValueError(f"{field} must be a JSON object, array, or JSON string")


class Database:
    """Single-writer SQLite database using WAL and PRAGMA user_version migrations."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        migrations_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        raw = os.path.expanduser(str(db_path))
        self.db_path = Path(os.path.abspath(raw))
        if self.db_path.exists() and self.db_path.is_dir():
            raise DatabaseError(f"database path is a directory: {self.db_path}")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.migrations_dir = (
            Path(migrations_dir).expanduser().resolve()
            if migrations_dir is not None
            else Path(__file__).resolve().parent / "migrations"
        )
        self._lock = threading.RLock()
        self._closed = False
        self.last_migration_backup_path: Path | None = None
        try:
            self._conn = sqlite3.connect(
                str(self.db_path),
                timeout=5.0,
                check_same_thread=False,
            )
        except sqlite3.Error as exc:
            raise DatabaseError(f"failed to open database {self.db_path}: {exc}") from exc
        self._conn.row_factory = sqlite3.Row
        try:
            self._configure_connection()
            self._run_migrations()
        except Exception:
            try:
                self._conn.close()
            finally:
                self._closed = True
            raise

    # ------------------------------------------------------------------
    # Connection / migration lifecycle
    # ------------------------------------------------------------------

    def _configure_connection(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA busy_timeout = 5000")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.commit()

    def _write_migration_backup_locked(self, backup_path: Path) -> None:
        dest = sqlite3.connect(str(backup_path))
        try:
            self._conn.backup(dest)
            dest.commit()
        finally:
            dest.close()

    def _backup_before_migrations_locked(self, current: int, target: int) -> Path | None:
        if target <= current:
            return None
        if not self.db_path.exists() or self.db_path.stat().st_size == 0:
            return None
        try:
            table_count = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
                ).fetchone()[0]
            )
        except sqlite3.Error as exc:
            raise MigrationError(f"cannot inspect database before migration: {exc}") from exc
        if table_count <= 0:
            return None
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        backup_path = self.db_path.with_name(
            f"{self.db_path.name}.pre-migration-v{current}-to-v{target}-{stamp}.bak"
        )
        try:
            self._write_migration_backup_locked(backup_path)
            check_conn = sqlite3.connect(str(backup_path))
            try:
                check = check_conn.execute("PRAGMA quick_check").fetchone()
            finally:
                check_conn.close()
            if not check or str(check[0]).lower() != "ok":
                raise MigrationError(
                    f"pre-migration backup integrity check failed: {backup_path.name}"
                )
        except Exception as exc:
            try:
                backup_path.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(exc, MigrationError):
                raise
            raise MigrationError(f"pre-migration backup failed: {exc}") from exc
        self.last_migration_backup_path = backup_path
        return backup_path

    def _run_migrations(self) -> None:
        with self._lock:
            current = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if not self.migrations_dir.is_dir():
                raise MigrationError(f"migrations directory not found: {self.migrations_dir}")
            migrations: list[tuple[int, Path]] = []
            seen: set[int] = set()
            for path in sorted(self.migrations_dir.glob("*.sql")):
                match = re.match(r"^(\d+)_", path.name)
                if not match:
                    continue
                version = int(match.group(1))
                if version <= 0:
                    raise MigrationError(f"migration version must be positive: {path.name}")
                if version in seen:
                    raise MigrationError(f"duplicate migration version {version}: {path.name}")
                seen.add(version)
                migrations.append((version, path))
            migrations.sort(key=lambda item: item[0])
            target = max((version for version, _path in migrations), default=current)
            self._backup_before_migrations_locked(current, target)

            for version, path in migrations:
                if version <= current:
                    continue
                try:
                    sql = path.read_text(encoding="utf-8")
                except OSError as exc:
                    raise MigrationError(f"cannot read migration {path}: {exc}") from exc
                try:
                    if version >= 5:
                        self._execute_idempotent_migration_locked(sql, version)
                    else:
                        self._conn.executescript(sql)
                        self._conn.commit()
                    new_version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
                except sqlite3.Error as exc:
                    self._conn.rollback()
                    raise MigrationError(f"migration failed ({path.name}): {exc}") from exc
                if new_version != version:
                    raise MigrationError(
                        f"migration {path.name} left user_version={new_version}, expected {version}"
                    )
                current = new_version
            if current >= 3:
                self._post_migration_backfill_locked(current)

    def _execute_idempotent_migration_locked(self, sql: str, version: int) -> None:
        """Execute a migration statement-by-statement, tolerating existing ADD COLUMN."""
        lines: list[str] = []
        for line in sql.splitlines():
            if line.lstrip().startswith("--"):
                continue
            lines.append(line)
        statements = [part.strip() for part in "\n".join(lines).split(";") if part.strip()]
        fk_off = any(
            re.match(r"(?is)^PRAGMA\s+foreign_keys\s*=\s*OFF$", s) for s in statements
        )
        fk_on = any(
            re.match(r"(?is)^PRAGMA\s+foreign_keys\s*=\s*ON$", s) for s in statements
        )
        if fk_off:
            # Foreign-key enforcement cannot be toggled inside a transaction in SQLite;
            # table-rebuild migrations (e.g. 011 sessions CHECK update) need it off first.
            self._conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self._conn.execute("BEGIN")
            try:
                for statement in statements:
                    if re.match(r"(?is)^PRAGMA\s+foreign_keys\s*=", statement):
                        continue
                    alter_match = re.match(
                        r"(?is)^ALTER\s+TABLE\s+[\"`\[]?([A-Za-z0-9_]+)[\"`\]]?\s+ADD\s+COLUMN\s+[\"`\[]?([A-Za-z0-9_]+)",
                        statement,
                    )
                    if alter_match:
                        table_name, column_name = alter_match.groups()
                        existing = {
                            row[1]
                            for row in self._conn.execute(f"PRAGMA table_info({table_name})").fetchall()
                        }
                        if column_name in existing:
                            continue
                    if re.match(r"(?is)^PRAGMA\s+user_version\s*=", statement):
                        continue
                    self._conn.execute(statement)
                self._conn.execute(f"PRAGMA user_version = {version}")
                self._conn.commit()
            except sqlite3.Error:
                self._conn.rollback()
                raise
        finally:
            if fk_off or fk_on:
                try:
                    self._conn.execute("PRAGMA foreign_keys = ON")
                except sqlite3.Error:
                    pass

    def _post_migration_backfill_locked(self, version: int) -> None:
        """R16: backfill per-session nonce/chat-id binding fields idempotently."""

        if version < 3:
            return
        try:
            cols = {row[1] for row in self._conn.execute("PRAGMA table_info(sessions)").fetchall()}
        except sqlite3.Error:
            return
        required = {"session_nonce", "gemini_chat_id", "chat_binding_state"}
        if not required.issubset(cols):
            return
        rows = self._conn.execute(
            "SELECT advisor_session_id, gemini_chat_url, session_nonce, gemini_chat_id, chat_binding_state FROM sessions"
        ).fetchall()
        seen_nonces = {str(row["session_nonce"]) for row in rows if row["session_nonce"]}
        with self._conn:
            for row in rows:
                assignments: list[str] = []
                params: list[Any] = []
                nonce = str(row["session_nonce"] or "")
                if not nonce:
                    nonce = new_session_nonce()
                    while nonce in seen_nonces:
                        nonce = new_session_nonce()
                    seen_nonces.add(nonce)
                    assignments.append("session_nonce = ?")
                    params.append(nonce)
                parsed = extract_chat_id_from_url(row["gemini_chat_url"])
                current_chat = row["gemini_chat_id"]
                state = row["chat_binding_state"]
                if parsed:
                    if current_chat != parsed:
                        assignments.append("gemini_chat_id = ?")
                        params.append(parsed)
                    if state != "bound":
                        assignments.append("chat_binding_state = ?")
                        params.append("bound")
                else:
                    if current_chat:
                        assignments.append("gemini_chat_id = NULL")
                    if state != "unbound":
                        assignments.append("chat_binding_state = ?")
                        params.append("unbound")
                if assignments:
                    params.append(row["advisor_session_id"])
                    self._conn.execute(
                        f"UPDATE sessions SET {', '.join(assignments)} WHERE advisor_session_id = ?",
                        tuple(params),
                    )

    @property
    def schema_version(self) -> int:
        with self._lock:
            self._check_open()
            return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    @property
    def journal_mode(self) -> str:
        with self._lock:
            self._check_open()
            return str(self._conn.execute("PRAGMA journal_mode").fetchone()[0])

    def _check_open(self) -> None:
        if self._closed:
            raise DatabaseError("database connection is closed")

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._closed = True

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            self._check_open()
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            self._check_open()
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    # ------------------------------------------------------------------
    # Sessions
    # ------------------------------------------------------------------

    def create_session(
        self,
        *,
        ag_session_id: str,
        workspace_id: str,
        workspace_path: str,
        advisor_session_id: str | None = None,
        title: str = "未命名会话",
        gemini_chat_url: str | None = None,
        parent_ag_session_id: str | None = None,
        fork_snapshot_id: str | None = None,
        auto_submit_mode: AutoSubmitMode | str = AutoSubmitMode.SAFE_AUTO,
        observed_exec_state: OrbState | str = OrbState.IDLE,
        session_nonce: str | None = None,
        gemini_chat_id: str | None = None,
        chat_binding_state: str | None = None,
        preferred_model: str | None = None,
        preferred_thinking: str | None = None,
        history_epoch: int = 1,
        collab_mode: str = "daily",
        active_loop_id: str | None = None,
    ) -> dict[str, Any]:
        ag_sid = _require_nonempty_str(ag_session_id, "ag_session_id")
        ws_id = _require_nonempty_str(workspace_id, "workspace_id")
        ws_path = _require_nonempty_str(workspace_path, "workspace_path")
        adv_id = (
            _require_nonempty_str(advisor_session_id, "advisor_session_id")
            if advisor_session_id is not None
            else f"adv_{uuid.uuid4().hex[:16]}"
        )
        title_val = _require_nonempty_str(title, "title")
        url_val = _optional_str(gemini_chat_url, "gemini_chat_url")
        parent_val = _optional_str(parent_ag_session_id, "parent_ag_session_id")
        fork_val = _optional_str(fork_snapshot_id, "fork_snapshot_id")
        mode_val = _enum_value(auto_submit_mode, AutoSubmitMode, "auto_submit_mode")
        state_val = _enum_value(observed_exec_state, OrbState, "observed_exec_state")
        nonce_val = (
            _require_nonempty_str(session_nonce, "session_nonce")
            if session_nonce is not None
            else new_session_nonce()
        )
        if gemini_chat_id is not None:
            chat_id_val = normalize_chat_id(gemini_chat_id)
            if not chat_id_val:
                raise ValueError("gemini_chat_id must be a valid Gemini chat id")
        else:
            chat_id_val = extract_chat_id_from_url(url_val)
        binding_val = (
            chat_binding_state
            if chat_binding_state is not None
            else ("bound" if chat_id_val else "unbound")
        )
        if binding_val not in ("unbound", "bound", "broken_404"):
            raise ValueError(f"invalid chat_binding_state: {binding_val!r}")
        pref_model_val = _optional_str(preferred_model, "preferred_model")
        pref_thinking_val = _optional_str(preferred_thinking, "preferred_thinking")
        history_epoch_val = _require_int(history_epoch, "history_epoch", minimum=1)
        if collab_mode not in ("daily", "deep", "gemini_lead"):
            raise ValueError(f"invalid collab_mode: {collab_mode!r}")
        collab_mode_val = str(collab_mode)
        active_loop_val = _optional_str(active_loop_id, "active_loop_id")
        now = utc_now_iso()
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO sessions (
                            advisor_session_id, ag_session_id, workspace_id, workspace_path,
                            title, gemini_chat_url, parent_ag_session_id, fork_snapshot_id,
                            current_generation, auto_submit_mode, observed_exec_state,
                            session_nonce, gemini_chat_id, chat_binding_state,
                            preferred_model, preferred_thinking, history_epoch,
                            collab_mode, active_loop_id,
                            version, archived_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?)
                        """,
                        (
                            adv_id,
                            ag_sid,
                            ws_id,
                            ws_path,
                            title_val,
                            url_val,
                            parent_val,
                            fork_val,
                            mode_val,
                            state_val,
                            nonce_val,
                            chat_id_val,
                            binding_val,
                            pref_model_val,
                            pref_thinking_val,
                            history_epoch_val,
                            collab_mode_val,
                            active_loop_val,
                            now,
                            now,
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecordError(f"session already exists: {exc}") from exc
        return self.get_session(adv_id)  # type: ignore[return-value]

    def get_session(self, advisor_session_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM sessions WHERE advisor_session_id = ?",
            (_require_nonempty_str(advisor_session_id, "advisor_session_id"),),
        )

    def get_session_by_ag(self, ag_session_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM sessions WHERE ag_session_id = ?",
            (_require_nonempty_str(ag_session_id, "ag_session_id"),),
        )

    def list_sessions(
        self,
        workspace_id: str | None = None,
        *,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(_require_nonempty_str(workspace_id, "workspace_id"))
        if not include_archived:
            clauses.append("archived_at IS NULL")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return self._fetchall(
            f"SELECT * FROM sessions {where} ORDER BY updated_at DESC, advisor_session_id ASC",
            tuple(params),
        )

    _SESSION_UPDATABLE = {
        "title",
        "gemini_chat_url",
        "parent_ag_session_id",
        "fork_snapshot_id",
        "current_generation",
        "auto_submit_mode",
        "observed_exec_state",
        "archived_at",
        "session_nonce",
        "gemini_chat_id",
        "chat_binding_state",
        "preferred_model",
        "preferred_thinking",
        "history_epoch",
        "collab_mode",
        "active_loop_id",
    }

    def update_session_fields(
        self,
        advisor_session_id: str,
        *,
        expected_version: int,
        **fields: Any,
    ) -> dict[str, Any]:
        adv_id = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        expected = _require_int(expected_version, "expected_version", minimum=1)
        if not fields:
            raise ValueError("at least one session field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        sync_chat_binding = (
            "gemini_chat_url" in fields
            and "gemini_chat_id" not in fields
            and "chat_binding_state" not in fields
        )
        for key, value in fields.items():
            if key not in self._SESSION_UPDATABLE:
                raise ValueError(f"session field is not updatable: {key}")
            if key == "title":
                value = _require_nonempty_str(value, "title")
            elif key in ("gemini_chat_url", "parent_ag_session_id", "fork_snapshot_id", "archived_at"):
                value = _optional_str(value, key)
            elif key == "current_generation":
                value = _require_int(value, "current_generation", minimum=1)
            elif key == "history_epoch":
                value = _require_int(value, "history_epoch", minimum=1)
            elif key == "auto_submit_mode":
                value = _enum_value(value, AutoSubmitMode, "auto_submit_mode")
            elif key == "observed_exec_state":
                value = _enum_value(value, OrbState, "observed_exec_state")
            elif key == "session_nonce":
                value = _require_nonempty_str(value, "session_nonce")
            elif key == "gemini_chat_id":
                if value is not None:
                    normalized = normalize_chat_id(value)
                    if not normalized:
                        raise ValueError("gemini_chat_id must be a valid Gemini chat id")
                    value = normalized
            elif key == "chat_binding_state":
                if value not in ("unbound", "bound", "broken_404"):
                    raise ValueError(f"invalid chat_binding_state: {value!r}")
            elif key in ("preferred_model", "preferred_thinking"):
                value = _optional_str(value, key)
            elif key == "collab_mode":
                if value not in ("daily", "deep", "gemini_lead"):
                    raise ValueError(f"invalid collab_mode: {value!r}")
            elif key == "active_loop_id":
                value = _optional_str(value, key)
            assignments.append(f"{key} = ?")
            params.append(value)
        if sync_chat_binding:
            derived_chat_id = extract_chat_id_from_url(fields.get("gemini_chat_url"))
            assignments.append("gemini_chat_id = ?")
            params.append(derived_chat_id)
            assignments.append("chat_binding_state = ?")
            params.append("bound" if derived_chat_id else "unbound")
        now = utc_now_iso()
        assignments.append("version = version + 1")
        assignments.append("updated_at = ?")
        params.extend([now, adv_id, expected])
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE sessions SET {', '.join(assignments)} "
                    "WHERE advisor_session_id = ? AND version = ?",
                    tuple(params),
                )
                changed = cur.rowcount
            if changed == 0:
                current = self.get_session(adv_id)
                if current is None:
                    raise RecordNotFoundError(f"session not found: {adv_id}")
                raise OptimisticLockError(
                    f"session version conflict for {adv_id}: expected {expected}, actual {current['version']}",
                    expected_version=expected,
                    actual_version=int(current["version"]),
                )
        return self.get_session(adv_id)  # type: ignore[return-value]

    def archive_session(
        self,
        advisor_session_id: str,
        *,
        expected_version: int | None = None,
    ) -> dict[str, Any]:
        current = self.get_session(advisor_session_id)
        if current is None:
            raise RecordNotFoundError(f"session not found: {advisor_session_id}")
        version = int(current["version"]) if expected_version is None else expected_version
        return self.update_session_fields(
            advisor_session_id,
            expected_version=version,
            archived_at=utc_now_iso(),
        )

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    _TASK_UPDATABLE = {
        "review_state",
        "verdict",
        "verdict_json",
        "user_confirmed",
        "error_msg",
        "snapshot_hash",
        "input_manifest_json",
        "intent",
        "question",
        "stage",
        "step_seq",
        "generation",
    }

    def create_task(
        self,
        *,
        advisor_session_id: str,
        workspace_id: str,
        ag_session_id: str,
        execution_id: str,
        event_id: str,
        generation: int,
        trigger_type: TriggerType | str,
        stage: str,
        snapshot_hash: str,
        review_state: ReviewState | str = ReviewState.PENDING_TRIGGER,
        intent: str = "",
        question: str = "",
        step_seq: int = 0,
        input_manifest_json: str | dict[str, Any] | list[Any] = "{}",
        task_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        adv_sid = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        ws_id = _require_nonempty_str(workspace_id, "workspace_id")
        ag_sid = _require_nonempty_str(ag_session_id, "ag_session_id")
        exec_id = _require_nonempty_str(execution_id, "execution_id")
        evt_id = _require_nonempty_str(event_id, "event_id")
        gen = _require_int(generation, "generation", minimum=1)
        trig = _enum_value(trigger_type, TriggerType, "trigger_type")
        stage_val = _require_nonempty_str(stage, "stage")
        hash_val = _require_nonempty_str(snapshot_hash, "snapshot_hash")
        state_val = _enum_value(review_state, ReviewState, "review_state")
        intent_val = _optional_str(intent, "intent")
        question_val = _optional_str(question, "question")
        step_val = _require_int(step_seq, "step_seq", minimum=0)
        manifest_val = _serialize_json(input_manifest_json, "input_manifest_json")
        tid = (
            _require_nonempty_str(task_id, "task_id")
            if task_id is not None
            else f"task_{uuid.uuid4().hex[:20]}"
        )
        if self.get_session(adv_sid) is None:
            raise RecordNotFoundError(f"advisor session not found: {adv_sid}")
        now = utc_now_iso()
        created = False
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    cur = self._conn.execute(
                        """
                        INSERT INTO tasks (
                            task_id, advisor_session_id, workspace_id, ag_session_id,
                            execution_id, event_id, step_seq, generation, trigger_type,
                            stage, review_state, intent, question, snapshot_hash,
                            input_manifest_json, verdict, verdict_json, user_confirmed,
                            error_msg, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, NULL, ?, ?)
                        ON CONFLICT(workspace_id, ag_session_id, execution_id, event_id) DO NOTHING
                        """,
                        (
                            tid,
                            adv_sid,
                            ws_id,
                            ag_sid,
                            exec_id,
                            evt_id,
                            step_val,
                            gen,
                            trig,
                            stage_val,
                            state_val,
                            intent_val,
                            question_val,
                            hash_val,
                            manifest_val,
                            now,
                            now,
                        ),
                    )
                    created = cur.rowcount == 1
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(f"failed to create task: {exc}") from exc
        if created:
            row = self.get_task(tid)
            assert row is not None
            return row, True
        existing = self.get_task_by_unique(
            workspace_id=ws_id,
            ag_session_id=ag_sid,
            execution_id=exec_id,
            event_id=evt_id,
        )
        if existing is None:
            raise DatabaseError("idempotent task insert conflicted but existing row was not found")
        return existing, False

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM tasks WHERE task_id = ?",
            (_require_nonempty_str(task_id, "task_id"),),
        )

    def get_task_by_unique(
        self,
        *,
        workspace_id: str,
        ag_session_id: str,
        execution_id: str,
        event_id: str,
    ) -> dict[str, Any] | None:
        return self._fetchone(
            """
            SELECT * FROM tasks
            WHERE workspace_id = ? AND ag_session_id = ? AND execution_id = ? AND event_id = ?
            """,
            (
                _require_nonempty_str(workspace_id, "workspace_id"),
                _require_nonempty_str(ag_session_id, "ag_session_id"),
                _require_nonempty_str(execution_id, "execution_id"),
                _require_nonempty_str(event_id, "event_id"),
            ),
        )

    def list_tasks(
        self,
        *,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        review_state: ReviewState | str | None = None,
        verdict: VerdictType | str | None = None,
        generation: int | None = None,
        limit: int = 500,
        include_shadow: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_shadow:
            clauses.append("COALESCE(stage, '') NOT LIKE 'shadow:%'" )
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(_require_nonempty_str(workspace_id, "workspace_id"))
        if advisor_session_id is not None:
            clauses.append("advisor_session_id = ?")
            params.append(_require_nonempty_str(advisor_session_id, "advisor_session_id"))
        if review_state is not None:
            clauses.append("review_state = ?")
            params.append(_enum_value(review_state, ReviewState, "review_state"))
        if verdict is not None:
            clauses.append("verdict = ?")
            params.append(_enum_value(verdict, VerdictType, "verdict"))
        if generation is not None:
            clauses.append("generation = ?")
            params.append(_require_int(generation, "generation", minimum=1))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = _require_int(limit, "limit", minimum=1)
        return self._fetchall(
            f"SELECT * FROM tasks {where} "
            "ORDER BY created_at DESC, step_seq DESC, task_id ASC LIMIT ?",
            tuple(params) + (limit_val,),
        )

    def update_task(self, task_id: str, **fields: Any) -> dict[str, Any]:
        tid = _require_nonempty_str(task_id, "task_id")
        if not fields:
            raise ValueError("at least one task field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self._TASK_UPDATABLE:
                raise ValueError(f"task field is not updatable: {key}")
            if key == "review_state":
                value = _enum_value(value, ReviewState, "review_state")
            elif key == "verdict":
                value = None if value is None else _enum_value(value, VerdictType, "verdict")
            elif key == "verdict_json":
                value = _serialize_json(value, "verdict_json", allow_none=True)
            elif key == "user_confirmed":
                value = _require_bool_int(value, "user_confirmed")
            elif key == "error_msg":
                value = _optional_str(value, "error_msg")
            elif key == "snapshot_hash":
                value = _require_nonempty_str(value, "snapshot_hash")
            elif key == "input_manifest_json":
                value = _serialize_json(value, "input_manifest_json")
            elif key in ("intent", "question"):
                value = _optional_str(value, key)
            elif key == "stage":
                value = _require_nonempty_str(value, "stage")
            elif key == "step_seq":
                value = _require_int(value, "step_seq", minimum=0)
            elif key == "generation":
                value = _require_int(value, "generation", minimum=1)
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), tid])
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE tasks SET {', '.join(assignments)} WHERE task_id = ?",
                    tuple(params),
                )
                changed = cur.rowcount
            if changed == 0:
                raise RecordNotFoundError(f"task not found: {tid}")
        return self.get_task(tid)  # type: ignore[return-value]

    def find_cached_verdict(
        self,
        *,
        workspace_id: str,
        snapshot_hash: str,
        stage: str,
        verdict: VerdictType | str | None = None,
    ) -> dict[str, Any] | None:
        clauses = [
            "workspace_id = ?",
            "snapshot_hash = ?",
            "stage = ?",
            "review_state = ?",
            "verdict IS NOT NULL",
        ]
        params: list[Any] = [
            _require_nonempty_str(workspace_id, "workspace_id"),
            _require_nonempty_str(snapshot_hash, "snapshot_hash"),
            _require_nonempty_str(stage, "stage"),
            ReviewState.READY.value,
        ]
        if verdict is not None:
            clauses.append("verdict = ?")
            params.append(_enum_value(verdict, VerdictType, "verdict"))
        return self._fetchone(
            f"SELECT * FROM tasks WHERE {' AND '.join(clauses)} "
            "ORDER BY updated_at DESC, created_at DESC, task_id ASC LIMIT 1",
            tuple(params),
        )

    def count_pending_tasks(
        self,
        *,
        workspace_id: str,
        ag_session_id: str | None = None,
        include_shadow: bool = False,
    ) -> int:
        clauses = [
            "workspace_id = ?",
            "review_state IN (?, ?)",
        ]
        if not include_shadow:
            clauses.append("COALESCE(stage, '') NOT LIKE 'shadow:%'" )
        params: list[Any] = [
            _require_nonempty_str(workspace_id, "workspace_id"),
            ReviewState.PENDING_TRIGGER.value,
            ReviewState.GEMINI_READING.value,
        ]
        if ag_session_id is not None:
            clauses.append("ag_session_id = ?")
            params.append(_require_nonempty_str(ag_session_id, "ag_session_id"))
        row = self._fetchone(
            f"SELECT COUNT(*) AS n FROM tasks WHERE {' AND '.join(clauses)}",
            tuple(params),
        )
        return int(row["n"]) if row else 0

    # ------------------------------------------------------------------
    # R6 auto-handoff tasks (SQLite-backed state machine)
    # ------------------------------------------------------------------

    _HANDOFF_UPDATABLE = {
        "task_id",
        "trigger_type",
        "stage",
        "snapshot_hash",
        "generation",
        "idempotency_key",
        "state",
        "auto_round_count",
        "dispatch_attempts",
        "max_attempts",
        "reason",
        "last_error",
        "dispatch_ack_json",
        "package_cache_json",
        "package_cached_at",
        "dispatched_at",
        "submitted_at",
        "completed_at",
    }

    def create_handoff(
        self,
        *,
        task_id: str,
        advisor_session_id: str,
        workspace_id: str,
        ag_session_id: str,
        trigger_type: str,
        stage: str,
        snapshot_hash: str,
        idempotency_key: str,
        generation: int = 1,
        state: HandoffState | str = HandoffState.PENDING_DEBOUNCE,
        auto_round_count: int = 0,
        dispatch_attempts: int = 0,
        max_attempts: int = 3,
        reason: str | None = None,
        last_error: str | None = None,
        handoff_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        tid = _require_nonempty_str(task_id, "task_id")
        adv_sid = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        ws_id = _require_nonempty_str(workspace_id, "workspace_id")
        ag_sid = _require_nonempty_str(ag_session_id, "ag_session_id")
        trig = _require_nonempty_str(trigger_type, "trigger_type")
        stage_val = _require_nonempty_str(stage, "stage")
        hash_val = _require_nonempty_str(snapshot_hash, "snapshot_hash")
        idem = _require_nonempty_str(idempotency_key, "idempotency_key")
        gen = _require_int(generation, "generation", minimum=1)
        state_val = _enum_value(state, HandoffState, "state")
        round_val = _require_int(auto_round_count, "auto_round_count", minimum=0)
        attempts_val = _require_int(dispatch_attempts, "dispatch_attempts", minimum=0)
        max_val = _require_int(max_attempts, "max_attempts", minimum=1)
        reason_val = _optional_str(reason, "reason")
        err_val = _optional_str(last_error, "last_error")
        hid = (
            _require_nonempty_str(handoff_id, "handoff_id")
            if handoff_id is not None
            else f"ho_{uuid.uuid4().hex[:20]}"
        )
        if self.get_session(adv_sid) is None:
            raise RecordNotFoundError(f"advisor session not found: {adv_sid}")
        now = utc_now_iso()
        created = False
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    cur = self._conn.execute(
                        """
                        INSERT INTO handoff_tasks (
                            handoff_id, task_id, advisor_session_id, workspace_id, ag_session_id,
                            trigger_type, stage, snapshot_hash, generation, idempotency_key,
                            state, auto_round_count, dispatch_attempts, max_attempts,
                            reason, last_error, dispatch_ack_json, package_cache_json,
                            package_cached_at, created_at, updated_at,
                            dispatched_at, submitted_at, completed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, NULL, NULL, NULL)
                        ON CONFLICT(idempotency_key) DO NOTHING
                        """,
                        (
                            hid,
                            tid,
                            adv_sid,
                            ws_id,
                            ag_sid,
                            trig,
                            stage_val,
                            hash_val,
                            gen,
                            idem,
                            state_val,
                            round_val,
                            attempts_val,
                            max_val,
                            reason_val,
                            err_val,
                            now,
                            now,
                        ),
                    )
                    created = cur.rowcount == 1
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(f"failed to create handoff: {exc}") from exc
        if created:
            row = self.get_handoff(hid)
            assert row is not None
            return row, True
        existing = self.get_handoff_by_idempotency(idem)
        if existing is None:
            raise DatabaseError("idempotent handoff insert conflicted but existing row was not found")
        return existing, False

    def get_handoff(self, handoff_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM handoff_tasks WHERE handoff_id = ?",
            (_require_nonempty_str(handoff_id, "handoff_id"),),
        )

    def get_handoff_by_idempotency(self, idempotency_key: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM handoff_tasks WHERE idempotency_key = ?",
            (_require_nonempty_str(idempotency_key, "idempotency_key"),),
        )

    def get_latest_handoff_by_task(self, task_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM handoff_tasks WHERE task_id = ? "
            "ORDER BY created_at DESC, handoff_id DESC LIMIT 1",
            (_require_nonempty_str(task_id, "task_id"),),
        )

    def list_handoffs(
        self,
        *,
        advisor_session_id: str | None = None,
        workspace_id: str | None = None,
        task_id: str | None = None,
        state: HandoffState | str | None = None,
        states: list[HandoffState | str] | tuple[HandoffState | str, ...] | None = None,
        limit: int = 500,
        ascending: bool = False,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if advisor_session_id is not None:
            clauses.append("advisor_session_id = ?")
            params.append(_require_nonempty_str(advisor_session_id, "advisor_session_id"))
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(_require_nonempty_str(workspace_id, "workspace_id"))
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(_require_nonempty_str(task_id, "task_id"))
        if state is not None:
            clauses.append("state = ?")
            params.append(_enum_value(state, HandoffState, "state"))
        if states:
            placeholders = ",".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            params.extend(_enum_value(item, HandoffState, "state") for item in states)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = _require_int(limit, "limit", minimum=1)
        direction = "ASC" if ascending else "DESC"
        return self._fetchall(
            f"SELECT * FROM handoff_tasks {where} "
            f"ORDER BY created_at {direction}, handoff_id {direction} LIMIT ?",
            tuple(params) + (limit_val,),
        )

    def update_handoff(self, handoff_id: str, **fields: Any) -> dict[str, Any]:
        hid = _require_nonempty_str(handoff_id, "handoff_id")
        if not fields:
            raise ValueError("at least one handoff field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self._HANDOFF_UPDATABLE:
                raise ValueError(f"handoff field is not updatable: {key}")
            if key in ("task_id", "trigger_type", "stage", "snapshot_hash", "idempotency_key"):
                value = _require_nonempty_str(value, key)
            elif key == "generation":
                value = _require_int(value, key, minimum=1)
            elif key == "state":
                value = _enum_value(value, HandoffState, "state")
            elif key in ("auto_round_count", "dispatch_attempts"):
                value = _require_int(value, key, minimum=0)
            elif key == "max_attempts":
                value = _require_int(value, key, minimum=1)
            elif key in ("reason", "last_error", "package_cached_at", "dispatched_at", "submitted_at", "completed_at"):
                value = _optional_str(value, key)
            elif key in ("dispatch_ack_json", "package_cache_json"):
                value = _serialize_json(value, key, allow_none=True)
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), hid])
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    cur = self._conn.execute(
                        f"UPDATE handoff_tasks SET {', '.join(assignments)} WHERE handoff_id = ?",
                        tuple(params),
                    )
                    changed = cur.rowcount
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(f"failed to update handoff: {exc}") from exc
            if changed == 0:
                raise RecordNotFoundError(f"handoff not found: {hid}")
        return self.get_handoff(hid)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Process logs
    # ------------------------------------------------------------------

    def add_log(
        self,
        *,
        workspace_id: str,
        log_type: LogType | str,
        title: str,
        detail: Any = None,
        advisor_session_id: str | None = None,
        task_id: str | None = None,
        duration_ms: int = 0,
    ) -> dict[str, Any]:
        ws_id = _require_nonempty_str(workspace_id, "workspace_id")
        ltype = _enum_value(log_type, LogType, "log_type")
        title_val = _require_nonempty_str(title, "title")
        detail_val = _serialize_json({} if detail is None else detail, "detail_json")
        adv_val = _optional_str(advisor_session_id, "advisor_session_id")
        task_val = _optional_str(task_id, "task_id")
        dur = _require_int(duration_ms, "duration_ms", minimum=0)
        now = utc_now_iso()
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    cur = self._conn.execute(
                        """
                        INSERT INTO process_logs (
                            workspace_id, advisor_session_id, task_id, log_type,
                            title, detail_json, duration_ms, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (ws_id, adv_val, task_val, ltype, title_val, detail_val, dur, now),
                    )
                    log_id = cur.lastrowid
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(f"failed to add process log: {exc}") from exc
        return self._fetchone("SELECT * FROM process_logs WHERE log_id = ?", (log_id,))  # type: ignore[return-value]

    def list_logs(
        self,
        *,
        workspace_id: str | None = None,
        task_id: str | None = None,
        advisor_session_id: str | None = None,
        log_type: LogType | str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(_require_nonempty_str(workspace_id, "workspace_id"))
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(_require_nonempty_str(task_id, "task_id"))
        if advisor_session_id is not None:
            clauses.append("advisor_session_id = ?")
            params.append(_require_nonempty_str(advisor_session_id, "advisor_session_id"))
        if log_type is not None:
            clauses.append("log_type = ?")
            params.append(_enum_value(log_type, LogType, "log_type"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = _require_int(limit, "limit", minimum=1)
        return self._fetchall(
            f"SELECT * FROM process_logs {where} ORDER BY created_at DESC, log_id DESC LIMIT ?",
            tuple(params) + (limit_val,),
        )

    def delete_logs_older_than(self, cutoff_iso: str) -> int:
        cutoff = _require_nonempty_str(cutoff_iso, "cutoff_iso")
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    "DELETE FROM process_logs WHERE created_at < ?",
                    (cutoff,),
                )
                return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Fork snapshots
    # ------------------------------------------------------------------

    def save_fork_snapshot(
        self,
        *,
        snapshot_id: str,
        workspace_id: str,
        source_ag_session_id: str,
        inherited_payload_json: str | dict[str, Any] | list[Any],
        source_type: ForkSourceType | str,
        target_ag_session_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        sid = _require_nonempty_str(snapshot_id, "snapshot_id")
        ws_id = _require_nonempty_str(workspace_id, "workspace_id")
        src = _require_nonempty_str(source_ag_session_id, "source_ag_session_id")
        payload = _serialize_json(inherited_payload_json, "inherited_payload_json")
        stype = _enum_value(source_type, ForkSourceType, "source_type")
        target = _optional_str(target_ag_session_id, "target_ag_session_id")
        created = created_at or utc_now_iso()
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO fork_snapshots (
                            snapshot_id, workspace_id, source_ag_session_id,
                            target_ag_session_id, inherited_payload_json,
                            source_type, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (sid, ws_id, src, target, payload, stype, created),
                    )
            except sqlite3.IntegrityError as exc:
                raise DuplicateRecordError(f"fork snapshot already exists: {sid}") from exc
        return self.get_fork_snapshot(sid)  # type: ignore[return-value]

    def get_fork_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM fork_snapshots WHERE snapshot_id = ?",
            (_require_nonempty_str(snapshot_id, "snapshot_id"),),
        )

    def get_latest_fork_snapshot(
        self,
        *,
        workspace_id: str,
        source_ag_session_id: str,
        source_type: ForkSourceType | str | None = None,
    ) -> dict[str, Any] | None:
        clauses = ["workspace_id = ?", "source_ag_session_id = ?"]
        params: list[Any] = [
            _require_nonempty_str(workspace_id, "workspace_id"),
            _require_nonempty_str(source_ag_session_id, "source_ag_session_id"),
        ]
        if source_type is not None:
            clauses.append("source_type = ?")
            params.append(_enum_value(source_type, ForkSourceType, "source_type"))
        return self._fetchone(
            f"SELECT * FROM fork_snapshots WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            tuple(params),
        )

    def bind_fork_snapshot_target(
        self,
        snapshot_id: str,
        target_ag_session_id: str | None,
    ) -> dict[str, Any]:
        sid = _require_nonempty_str(snapshot_id, "snapshot_id")
        target = _optional_str(target_ag_session_id, "target_ag_session_id")
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE fork_snapshots SET target_ag_session_id = ? WHERE snapshot_id = ?",
                    (target, sid),
                )
                changed = cur.rowcount
            if changed == 0:
                raise RecordNotFoundError(f"fork snapshot not found: {sid}")
        return self.get_fork_snapshot(sid)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # Project memory
    # ------------------------------------------------------------------

    def upsert_memory(
        self,
        *,
        mem_id: str,
        workspace_id: str,
        category: MemoryCategory | str,
        title: str,
        content: str,
        source: MemorySource | str,
        active: bool | int = True,
    ) -> dict[str, Any]:
        mid = _require_nonempty_str(mem_id, "mem_id")
        ws_id = _require_nonempty_str(workspace_id, "workspace_id")
        cat = _enum_value(category, MemoryCategory, "category")
        title_val = _require_nonempty_str(title, "title")
        content_val = _require_nonempty_str(content, "content")
        src = _enum_value(source, MemorySource, "source")
        active_val = _require_bool_int(active, "active")
        now = utc_now_iso()
        with self._lock:
            self._check_open()
            existing = self.get_memory(mid)
            if existing is not None and existing["workspace_id"] != ws_id:
                raise DatabaseError(
                    f"memory {mid} belongs to workspace {existing['workspace_id']}, not {ws_id}"
                )
            try:
                with self._conn:
                    if existing is None:
                        self._conn.execute(
                            """
                            INSERT INTO project_memory (
                                mem_id, workspace_id, category, title, content,
                                source, active, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (mid, ws_id, cat, title_val, content_val, src, active_val, now, now),
                        )
                    else:
                        self._conn.execute(
                            """
                            UPDATE project_memory
                            SET category = ?, title = ?, content = ?, source = ?,
                                active = ?, updated_at = ?
                            WHERE mem_id = ?
                            """,
                            (cat, title_val, content_val, src, active_val, now, mid),
                        )
            except sqlite3.Error as exc:
                raise DatabaseError(f"failed to upsert memory: {exc}") from exc
        return self.get_memory(mid)  # type: ignore[return-value]

    def get_memory(self, mem_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM project_memory WHERE mem_id = ?",
            (_require_nonempty_str(mem_id, "mem_id"),),
        )

    def list_memories(
        self,
        workspace_id: str,
        *,
        active_only: bool = True,
        category: MemoryCategory | str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["workspace_id = ?"]
        params: list[Any] = [_require_nonempty_str(workspace_id, "workspace_id")]
        if active_only:
            clauses.append("active = 1")
        if category is not None:
            clauses.append("category = ?")
            params.append(_enum_value(category, MemoryCategory, "category"))
        return self._fetchall(
            f"SELECT * FROM project_memory WHERE {' AND '.join(clauses)} "
            "ORDER BY category ASC, updated_at DESC, mem_id ASC",
            tuple(params),
        )

    def set_memory_active(self, mem_id: str, *, active: bool) -> dict[str, Any]:
        mid = _require_nonempty_str(mem_id, "mem_id")
        active_val = _require_bool_int(active, "active")
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE project_memory SET active = ?, updated_at = ? WHERE mem_id = ?",
                    (active_val, utc_now_iso(), mid),
                )
                changed = cur.rowcount
            if changed == 0:
                raise RecordNotFoundError(f"memory not found: {mid}")
        return self.get_memory(mid)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # R43: session-scoped numbered memory
    # ------------------------------------------------------------------

    _MEMORY_KINDS = {"req", "files", "idea", "plan", "exec", "decision"}
    _MEMORY_STATUSES = {"draft", "active", "superseded", "archived"}

    def get_memory_session(self, session_code: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM memory_sessions WHERE session_code = ?",
            (_require_nonempty_str(session_code, "session_code"),),
        )

    def allocate_memory_session(
        self,
        *,
        workspace_id: str,
        advisor_session_id: str,
        topic: str = "",
    ) -> dict[str, Any]:
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        adv = _optional_str(advisor_session_id, "advisor_session_id") or ""
        topic_val = _optional_str(topic, "topic") or ""
        with self._lock:
            self._check_open()
            existing = self._fetchone(
                "SELECT * FROM memory_sessions WHERE workspace_id = ? AND advisor_session_id = ? "
                "AND status = 'active' ORDER BY created_at DESC LIMIT 1",
                (ws, adv),
            )
            if existing is not None:
                return existing
            row = self._conn.execute(
                "SELECT session_code FROM memory_sessions "
                "ORDER BY LENGTH(session_code) DESC, session_code DESC LIMIT 1"
            ).fetchone()
            next_num = int(row[0][1:]) + 1 if row and re.fullmatch(r"S\d{3,}", row[0]) else 1
            code = f"S{next_num:03d}"
            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    "INSERT INTO memory_sessions "
                    "(session_code, advisor_session_id, workspace_id, status, topic, next_doc_seq, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'active', ?, 1, ?, ?)",
                    (code, adv, ws, topic_val, now, now),
                )
        return self.get_memory_session(code)  # type: ignore[return-value]

    def ensure_legacy_memory_session(
        self,
        *,
        workspace_id: str,
        topic: str = "Legacy plans import",
    ) -> dict[str, Any]:
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        topic_val = _optional_str(topic, "topic") or ""
        with self._lock:
            self._check_open()
            existing = self._fetchone(
                "SELECT * FROM memory_sessions WHERE session_code = 'S000'"
            )
            if existing is not None:
                return existing
            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    "INSERT INTO memory_sessions "
                    "(session_code, advisor_session_id, workspace_id, status, topic, "
                    "next_doc_seq, created_at, updated_at) "
                    "VALUES ('S000', '', ?, 'active', ?, 1, ?, ?)",
                    (ws, topic_val, now, now),
                )
        return self.get_memory_session("S000")  # type: ignore[return-value]

    def next_memory_doc_seq(self, session_code: str) -> int:
        code = _require_nonempty_str(session_code, "session_code")
        with self._lock:
            self._check_open()
            row = self._conn.execute(
                "SELECT next_doc_seq FROM memory_sessions WHERE session_code = ?",
                (code,),
            ).fetchone()
            if row is None:
                raise RecordNotFoundError(f"memory session not found: {session_code}")
            seq = int(row[0])
            with self._conn:
                self._conn.execute(
                    "UPDATE memory_sessions SET next_doc_seq = ?, updated_at = ? WHERE session_code = ?",
                    (seq + 1, utc_now_iso(), code),
                )
            return seq

    def upsert_memory_doc(
        self,
        *,
        doc_id: str,
        session_code: str,
        workspace_id: str,
        kind: str,
        rel_path: str,
        title: str = "",
        status: str = "draft",
        summary: str = "",
        sha256: str = "",
        byte_size: int = 0,
        line_count: int = 0,
        est_tokens: int = 0,
        refs: Any = None,
        superseded_by: str = "",
        updated_by: str = "",
    ) -> dict[str, Any]:
        did = _require_nonempty_str(doc_id, "doc_id")
        code = _require_nonempty_str(session_code, "session_code")
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        if kind not in self._MEMORY_KINDS:
            raise ValueError(f"invalid memory kind: {kind!r}")
        if status not in self._MEMORY_STATUSES:
            raise ValueError(f"invalid memory status: {status!r}")
        now = utc_now_iso()
        params = (
            did,
            code,
            ws,
            kind,
            _optional_str(title, "title") or "",
            status,
            _optional_str(summary, "summary") or "",
            _require_nonempty_str(rel_path, "rel_path"),
            _optional_str(sha256, "sha256") or "",
            _require_int(byte_size, "byte_size", minimum=0),
            _require_int(line_count, "line_count", minimum=0),
            _require_int(est_tokens, "est_tokens", minimum=0),
            _serialize_json([] if refs is None else refs, "refs"),
            _optional_str(superseded_by, "superseded_by") or "",
            _optional_str(updated_by, "updated_by") or "",
            now,
            now,
        )
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO memory_docs (doc_id, session_code, workspace_id, kind, title, status, "
                        "summary, rel_path, sha256, byte_size, line_count, est_tokens, refs_json, "
                        "superseded_by, created_at, updated_at, updated_by) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                        "ON CONFLICT(doc_id) DO UPDATE SET "
                        "session_code = excluded.session_code, workspace_id = excluded.workspace_id, "
                        "kind = excluded.kind, title = excluded.title, status = excluded.status, "
                        "summary = excluded.summary, rel_path = excluded.rel_path, sha256 = excluded.sha256, "
                        "byte_size = excluded.byte_size, line_count = excluded.line_count, "
                        "est_tokens = excluded.est_tokens, refs_json = excluded.refs_json, "
                        "superseded_by = excluded.superseded_by, updated_at = excluded.updated_at, "
                        "updated_by = excluded.updated_by",
                        params,
                    )
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(f"failed to upsert memory doc: {exc}") from exc
        return self.get_memory_doc(did)  # type: ignore[return-value]

    def get_memory_doc(self, doc_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM memory_docs WHERE doc_id = ?",
            (_require_nonempty_str(doc_id, "doc_id"),),
        )

    def list_memory_docs(
        self,
        *,
        session_code: str | None = None,
        workspace_id: str | None = None,
        status: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_code is not None:
            clauses.append("session_code = ?")
            params.append(_require_nonempty_str(session_code, "session_code"))
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(_require_nonempty_str(workspace_id, "workspace_id"))
        if status is not None:
            if status not in self._MEMORY_STATUSES:
                raise ValueError(f"invalid memory status: {status!r}")
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM memory_docs{where} ORDER BY session_code ASC, doc_id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_require_int(limit, "limit", minimum=1))
        return self._fetchall(sql, tuple(params))

    def update_memory_doc_status(
        self,
        doc_id: str,
        status: str,
        *,
        superseded_by: str = "",
    ) -> dict[str, Any] | None:
        did = _require_nonempty_str(doc_id, "doc_id")
        if status not in self._MEMORY_STATUSES:
            raise ValueError(f"invalid memory status: {status!r}")
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    "UPDATE memory_docs SET status = ?, superseded_by = ?, updated_at = ? WHERE doc_id = ?",
                    (status, _optional_str(superseded_by, "superseded_by") or "", utc_now_iso(), did),
                )
                if cur.rowcount == 0:
                    return None
        return self.get_memory_doc(did)

    def search_memory_docs(
        self,
        *,
        workspace_id: str,
        session_code: str | None = None,
        kind: str | None = None,
        keyword: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        lim = _require_int(limit, "limit", minimum=1)
        if lim > 50:
            raise ValueError("limit must be <= 50")
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws]
        if session_code is not None:
            clauses.append("session_code = ?")
            params.append(_require_nonempty_str(session_code, "session_code"))
        if kind is not None:
            if kind not in self._MEMORY_KINDS:
                raise ValueError(f"invalid memory kind: {kind!r}")
            clauses.append("kind = ?")
            params.append(kind)
        kw = _optional_str(keyword, "keyword") or ""
        if kw.strip():
            pattern = f"%{kw.strip()}%"
            clauses.append("(title LIKE ? OR summary LIKE ?)")
            params.extend([pattern, pattern])
        sql = (
            "SELECT * FROM memory_docs WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_at DESC LIMIT ?"
        )
        params.append(lim)
        return self._fetchall(sql, tuple(params))

    def get_active_memory_session(
        self, workspace_id: str, advisor_session_id: str
    ) -> dict[str, Any] | None:
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        adv = _optional_str(advisor_session_id, "advisor_session_id") or ""
        return self._fetchone(
            "SELECT * FROM memory_sessions WHERE workspace_id = ? "
            "AND advisor_session_id = ? AND status = 'active' "
            "ORDER BY session_code DESC LIMIT 1",
            (ws, adv),
        )

    def list_memory_sessions(
        self,
        workspace_id: str,
        *,
        status: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        clauses = ["workspace_id = ?"]
        params: list[Any] = [ws]
        if status is not None:
            if status not in self._MEMORY_STATUSES:
                raise ValueError(f"invalid memory session status: {status!r}")
            clauses.append("status = ?")
            params.append(status)
        sql = (
            "SELECT * FROM memory_sessions WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_at DESC, session_code DESC"
        )
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_require_int(limit, "limit", minimum=1))
        return self._fetchall(sql, tuple(params))

    def update_memory_session(
        self,
        session_code: str,
        *,
        status: str | None = None,
        topic: str | None = None,
        manifest_rel_path: str | None = None,
        summary_rel_path: str | None = None,
        archived_at: str | None = None,
    ) -> dict[str, Any]:
        code = _require_nonempty_str(session_code, "session_code")
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            if status not in self._MEMORY_STATUSES:
                raise ValueError(f"invalid memory session status: {status!r}")
            sets.append("status = ?")
            params.append(status)
        for column, value in (
            ("topic", topic),
            ("manifest_rel_path", manifest_rel_path),
            ("summary_rel_path", summary_rel_path),
            ("archived_at", archived_at),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(_optional_str(value, column))
        sets.append("updated_at = ?")
        params.append(utc_now_iso())
        params.append(code)
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE memory_sessions SET {', '.join(sets)} WHERE session_code = ?",
                    tuple(params),
                )
                if cur.rowcount == 0:
                    raise RecordNotFoundError(f"memory session not found: {code}")
        return self.get_memory_session(code)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # R44: Gemini-as-lead command router
    # ------------------------------------------------------------------

    _LEAD_COMMAND_STATUSES = frozenset({
        "RECEIVED", "CLASSIFIED", "PENDING_USER_APPROVAL", "QUEUED", "DISPATCHED",
        "RUNNING", "VERIFYING", "COMPLETED", "FAILED", "TIMED_OUT", "CANCELLED",
        "REJECTED", "INTERRUPTED",
    })

    def create_lead_command(
        self,
        *,
        command_id: str,
        idempotency_key: str,
        advisor_session_id: str,
        ag_session_id: str,
        session_nonce: str,
        workspace_id: str,
        gemini_chat_id: str,
        command_kind: str,
        permission_tier: str = "T0",
        status: str = "RECEIVED",
        summary: str = "",
        payload: dict | None = None,
        user_confirmed: bool = False,
        auth_source: str = "",
        result: dict | None = None,
        error_code: str = "",
        exec_memory_doc_id: str = "",
    ) -> dict[str, Any]:
        cid = _require_nonempty_str(command_id, "command_id")
        idem = _require_nonempty_str(idempotency_key, "idempotency_key")
        adv = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        ag = _require_nonempty_str(ag_session_id, "ag_session_id")
        nonce = _require_nonempty_str(session_nonce, "session_nonce")
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        chat = _require_nonempty_str(gemini_chat_id, "gemini_chat_id")
        kind = _require_nonempty_str(command_kind, "command_kind")
        if permission_tier not in ("T0", "T1", "T2", "T3"):
            raise ValueError(f"invalid permission_tier: {permission_tier!r}")
        if status not in self._LEAD_COMMAND_STATUSES:
            raise ValueError(f"invalid lead command status: {status!r}")
        payload_val = _serialize_json({} if payload is None else payload, "payload_json")
        result_val = _serialize_json({} if result is None else result, "result_json")
        confirmed_val = _require_bool_int(user_confirmed, "user_confirmed")
        now = utc_now_iso()
        with self._lock:
            self._check_open()
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO lead_commands (
                        command_id, idempotency_key, advisor_session_id, ag_session_id,
                        session_nonce, workspace_id, gemini_chat_id, command_kind,
                        permission_tier, status, summary, payload_json, user_confirmed,
                        auth_source, result_json, error_code, exec_memory_doc_id,
                        created_at, updated_at, started_at, completed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        cid, idem, adv, ag, nonce, ws, chat, kind, permission_tier, status,
                        _optional_str(summary, "summary") or "",
                        payload_val,
                        confirmed_val,
                        _optional_str(auth_source, "auth_source") or "",
                        result_val,
                        _optional_str(error_code, "error_code") or "",
                        _optional_str(exec_memory_doc_id, "exec_memory_doc_id") or "",
                        now, now,
                    ),
                )
        return self.get_lead_command(cid)  # type: ignore[return-value]

    def get_lead_command(self, command_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM lead_commands WHERE command_id = ?",
            (_require_nonempty_str(command_id, "command_id"),),
        )

    def get_lead_command_by_idempotency(self, idempotency_key: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM lead_commands WHERE idempotency_key = ?",
            (_require_nonempty_str(idempotency_key, "idempotency_key"),),
        )

    def list_lead_commands(
        self,
        *,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
        status: str | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(_require_nonempty_str(workspace_id, "workspace_id"))
        if advisor_session_id is not None:
            clauses.append("advisor_session_id = ?")
            params.append(_require_nonempty_str(advisor_session_id, "advisor_session_id"))
        if status is not None:
            if status not in self._LEAD_COMMAND_STATUSES:
                raise ValueError(f"invalid lead command status: {status!r}")
            clauses.append("status = ?")
            params.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM lead_commands{where} ORDER BY created_at DESC, command_id DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_require_int(limit, "limit", minimum=1))
        return self._fetchall(sql, tuple(params))

    def update_lead_command(
        self,
        command_id: str,
        *,
        status: str | None = None,
        expected_status: str | None = None,
        summary: str | None = None,
        payload: dict | None = None,
        permission_tier: str | None = None,
        user_confirmed: bool | None = None,
        auth_source: str | None = None,
        result: dict | None = None,
        error_code: str | None = None,
        exec_memory_doc_id: str | None = None,
        started_at: str | None = None,
        completed_at: str | None = None,
    ) -> dict[str, Any]:
        cid = _require_nonempty_str(command_id, "command_id")
        sets: list[str] = []
        params: list[Any] = []
        if status is not None:
            if status not in self._LEAD_COMMAND_STATUSES:
                raise ValueError(f"invalid lead command status: {status!r}")
            sets.append("status = ?")
            params.append(status)
        if permission_tier is not None:
            if permission_tier not in ("T0", "T1", "T2", "T3"):
                raise ValueError(f"invalid permission_tier: {permission_tier!r}")
            sets.append("permission_tier = ?")
            params.append(permission_tier)
        for column, value in (
            ("summary", summary),
            ("auth_source", auth_source),
            ("error_code", error_code),
            ("exec_memory_doc_id", exec_memory_doc_id),
            ("started_at", started_at),
            ("completed_at", completed_at),
        ):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(_optional_str(value, column))
        if payload is not None:
            sets.append("payload_json = ?")
            params.append(_serialize_json(payload, "payload_json"))
        if result is not None:
            sets.append("result_json = ?")
            params.append(_serialize_json(result, "result_json"))
        if user_confirmed is not None:
            sets.append("user_confirmed = ?")
            params.append(_require_bool_int(user_confirmed, "user_confirmed"))
        sets.append("updated_at = ?")
        params.append(utc_now_iso())
        where_clause = "command_id = ?"
        params.append(cid)
        if expected_status is not None:
            if expected_status not in self._LEAD_COMMAND_STATUSES:
                raise ValueError(f"invalid expected_status: {expected_status!r}")
            where_clause += " AND status = ?"
            params.append(expected_status)
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE lead_commands SET {', '.join(sets)} WHERE {where_clause}",
                    tuple(params),
                )
                if cur.rowcount == 0:
                    if expected_status is not None:
                        existing = self._conn.execute(
                            "SELECT status FROM lead_commands WHERE command_id = ?",
                            (cid,),
                        ).fetchone()
                        if existing is not None:
                            raise StateConflictError(
                                f"lead command {cid} status changed concurrently: expected {expected_status}, found {existing[0]}",
                                current_status=str(existing[0]),
                            )
                    raise RecordNotFoundError(f"lead command not found: {cid}")
        return self.get_lead_command(cid)  # type: ignore[return-value]

    def append_lead_command_event(
        self,
        command_id: str,
        *,
        from_status: str = "",
        to_status: str,
        actor: str = "",
        detail: dict | None = None,
    ) -> dict[str, Any]:
        cid = _require_nonempty_str(command_id, "command_id")
        if to_status not in self._LEAD_COMMAND_STATUSES:
            raise ValueError(f"invalid lead command status: {to_status!r}")
        now = utc_now_iso()
        detail_val = _serialize_json({} if detail is None else detail, "detail_json")
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO lead_command_events (
                        command_id, from_status, to_status, actor, detail_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        _optional_str(from_status, "from_status") or "",
                        to_status,
                        _optional_str(actor, "actor") or "",
                        detail_val,
                        now,
                    ),
                )
                event_id = cur.lastrowid
        return self._fetchone(
            "SELECT * FROM lead_command_events WHERE event_id = ?", (event_id,)
        )  # type: ignore[return-value]

    def list_lead_command_events(
        self,
        command_id: str,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        cid = _require_nonempty_str(command_id, "command_id")
        sql = "SELECT * FROM lead_command_events WHERE command_id = ? ORDER BY event_id ASC"
        params: list[Any] = [cid]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(_require_int(limit, "limit", minimum=1))
        return self._fetchall(sql, tuple(params))

    # ------------------------------------------------------------------
    # R47: harness execution ledger (file analysis offload)
    # ------------------------------------------------------------------

    def record_harness_ledger_entry(
        self,
        *,
        workspace_id: str,
        analysis_id: str = "",
        binding_id: str = "",
        lead_command_id: str = "",
        task_kind: str = "file_analysis_offload",
        billing_domain: str = "external_free",
        provider_id: str = "",
        worker_id: str = "",
        model_slug: str = "",
        chunk_count: int = 0,
        input_bytes_redacted: int = 0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        est_cost_usd: float = 0.0,
        duration_ms: int = 0,
        citation_verify_pass_rate: float = 0.0,
        cache_hit: bool = False,
        report_doc_id: str = "",
        status: str = "",
    ) -> dict[str, Any]:
        ws = _require_nonempty_str(workspace_id, "workspace_id")
        if billing_domain not in ("external_free", "external_cheap"):
            raise ValueError(f"invalid billing_domain: {billing_domain!r}")
        now = utc_now_iso()
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO harness_execution_ledger (
                        workspace_id, analysis_id, binding_id, lead_command_id,
                        task_kind, billing_domain, provider_id, worker_id, model_slug,
                        chunk_count, input_bytes_redacted, tokens_in, tokens_out,
                        est_cost_usd, duration_ms, citation_verify_pass_rate,
                        cache_hit, report_doc_id, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ws,
                        _optional_str(analysis_id, "analysis_id") or "",
                        _optional_str(binding_id, "binding_id") or "",
                        _optional_str(lead_command_id, "lead_command_id") or "",
                        _require_nonempty_str(task_kind, "task_kind"),
                        billing_domain,
                        _optional_str(provider_id, "provider_id") or "",
                        _optional_str(worker_id, "worker_id") or "",
                        _optional_str(model_slug, "model_slug") or "",
                        _require_int(chunk_count, "chunk_count", minimum=0),
                        _require_int(input_bytes_redacted, "input_bytes_redacted", minimum=0),
                        _require_int(tokens_in, "tokens_in", minimum=0),
                        _require_int(tokens_out, "tokens_out", minimum=0),
                        float(est_cost_usd),
                        _require_int(duration_ms, "duration_ms", minimum=0),
                        float(citation_verify_pass_rate),
                        1 if cache_hit else 0,
                        _optional_str(report_doc_id, "report_doc_id") or "",
                        _optional_str(status, "status") or "",
                        now,
                    ),
                )
                ledger_id = cur.lastrowid
        return self._fetchone(
            "SELECT * FROM harness_execution_ledger WHERE ledger_id = ?", (ledger_id,)
        )  # type: ignore[return-value]

    def list_harness_ledger_entries(
        self,
        *,
        workspace_id: str | None = None,
        analysis_id: str | None = None,
        task_kind: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id = ?")
            params.append(_require_nonempty_str(workspace_id, "workspace_id"))
        if analysis_id is not None:
            clauses.append("analysis_id = ?")
            params.append(_require_nonempty_str(analysis_id, "analysis_id"))
        if task_kind is not None:
            clauses.append("task_kind = ?")
            params.append(_require_nonempty_str(task_kind, "task_kind"))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = f"SELECT * FROM harness_execution_ledger{where} ORDER BY ledger_id DESC LIMIT ?"
        params.append(_require_int(limit, "limit", minimum=1))
        return self._fetchall(sql, tuple(params))

    # ------------------------------------------------------------------
    # Event journal
    # ------------------------------------------------------------------

    def append_event(
        self,
        *,
        boot_id: str,
        event_type: str,
        payload: Any = None,
        workspace_id: str | None = None,
        advisor_session_id: str | None = None,
    ) -> dict[str, Any]:
        bid = _require_nonempty_str(boot_id, "boot_id")
        etype = _require_nonempty_str(event_type, "event_type")
        payload_val = _serialize_json({} if payload is None else payload, "payload_json")
        ws_val = _optional_str(workspace_id, "workspace_id")
        adv_val = _optional_str(advisor_session_id, "advisor_session_id")
        now = utc_now_iso()
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    """
                    INSERT INTO event_journal (
                        boot_id, workspace_id, advisor_session_id,
                        event_type, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (bid, ws_val, adv_val, etype, payload_val, now),
                )
                seq = cur.lastrowid
        return self._fetchone("SELECT * FROM event_journal WHERE seq = ?", (seq,))  # type: ignore[return-value]

    def list_events(
        self,
        *,
        boot_id: str,
        after_seq: int = 0,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        bid = _require_nonempty_str(boot_id, "boot_id")
        after = _require_int(after_seq, "after_seq", minimum=0)
        limit_val = _require_int(limit, "limit", minimum=1)
        return self._fetchall(
            "SELECT * FROM event_journal WHERE boot_id = ? AND seq > ? "
            "ORDER BY seq ASC LIMIT ?",
            (bid, after, limit_val),
        )

    def latest_event_seq(self, boot_id: str) -> int:
        row = self._fetchone(
            "SELECT MAX(seq) AS seq FROM event_journal WHERE boot_id = ?",
            (_require_nonempty_str(boot_id, "boot_id"),),
        )
        return int(row["seq"] or 0) if row is not None else 0

    # ------------------------------------------------------------------
    # R16: daemon metadata, persisted session messages, durable turn queue
    # ------------------------------------------------------------------

    def get_daemon_meta(self, key: str) -> str | None:
        row = self._fetchone(
            "SELECT value FROM daemon_meta WHERE key = ?",
            (_require_nonempty_str(key, "key"),),
        )
        return str(row["value"]) if row is not None else None

    def set_daemon_meta(self, key: str, value: Any) -> str:
        k = _require_nonempty_str(key, "key")
        v = str(value)
        now = utc_now_iso()
        with self._lock:
            self._check_open()
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO daemon_meta (key, value, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (k, v, now),
                )
        return v

    def get_bridge_epoch(self) -> int:
        raw = self.get_daemon_meta("bridge_epoch")
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def bump_bridge_epoch(self) -> int:
        with self._lock:
            self._check_open()
            current = self.get_bridge_epoch()
            nxt = current + 1
            now = utc_now_iso()
            with self._conn:
                self._conn.execute(
                    """
                    INSERT INTO daemon_meta (key, value, updated_at) VALUES ('bridge_epoch', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (str(nxt), now),
                )
            return nxt

    @staticmethod
    def _normalize_message_attachments(value: Any) -> str:
        if value is None:
            return "[]"
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return "[]"
            return json.dumps(parsed if isinstance(parsed, list) else [], ensure_ascii=False)
        if isinstance(value, list):
            return json.dumps(value, ensure_ascii=False)
        return "[]"

    def upsert_session_message(
        self,
        *,
        message_id: str,
        advisor_session_id: str,
        role: str,
        content: str = "",
        kind: str = "chat",
        turn_id: str | None = None,
        request_id: str | None = None,
        thinking: str = "",
        attachments_json: Any = None,
        model: str | None = None,
        thinking_level: str | None = None,
        status: str = "complete",
        event_seq: int = 0,
        retry_of_turn_id: str | None = None,
        created_at: str | None = None,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        mid = _require_nonempty_str(message_id, "message_id")
        sid = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        role_val = _require_nonempty_str(role, "role")
        kind_val = _require_nonempty_str(kind, "kind")
        content_val = "" if content is None else str(content)
        thinking_val = "" if thinking is None else str(thinking)
        attachments_val = self._normalize_message_attachments(attachments_json)
        turn_val = _optional_str(turn_id, "turn_id")
        request_val = _optional_str(request_id, "request_id")
        model_val = _optional_str(model, "model")
        thinking_level_val = _optional_str(thinking_level, "thinking_level")
        status_val = _require_nonempty_str(status, "status")
        seq_val = _require_int(event_seq, "event_seq", minimum=0)
        retry_val = _optional_str(retry_of_turn_id, "retry_of_turn_id")
        now = utc_now_iso()
        created_val = created_at or now
        updated_val = updated_at or now
        if self.get_session(sid) is None:
            raise RecordNotFoundError(f"advisor session not found: {sid}")
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO session_messages (
                            message_id, advisor_session_id, turn_id, request_id, role, kind,
                            content, thinking, attachments_json, model, thinking_level,
                            status, event_seq, retry_of_turn_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(message_id) DO UPDATE SET
                            turn_id = COALESCE(excluded.turn_id, session_messages.turn_id),
                            request_id = COALESCE(excluded.request_id, session_messages.request_id),
                            role = excluded.role,
                            kind = excluded.kind,
                            content = excluded.content,
                            thinking = excluded.thinking,
                            attachments_json = excluded.attachments_json,
                            model = COALESCE(excluded.model, session_messages.model),
                            thinking_level = COALESCE(excluded.thinking_level, session_messages.thinking_level),
                            status = excluded.status,
                            event_seq = MAX(session_messages.event_seq, excluded.event_seq),
                            retry_of_turn_id = COALESCE(excluded.retry_of_turn_id, session_messages.retry_of_turn_id),
                            updated_at = excluded.updated_at
                        """,
                        (
                            mid,
                            sid,
                            turn_val,
                            request_val,
                            role_val,
                            kind_val,
                            content_val,
                            thinking_val,
                            attachments_val,
                            model_val,
                            thinking_level_val,
                            status_val,
                            seq_val,
                            retry_val,
                            created_val,
                            updated_val,
                        ),
                    )
            except sqlite3.IntegrityError:
                # UNIQUE(advisor_session_id, request_id, role): fall back to the
                # existing row for the same idempotency key so retries never
                # duplicate user turns.
                if request_val is not None:
                    existing = self._fetchone(
                        "SELECT * FROM session_messages WHERE advisor_session_id = ? AND request_id = ? AND role = ?",
                        (sid, request_val, role_val),
                    )
                    if existing is not None:
                        return existing
                raise
        return self._fetchone("SELECT * FROM session_messages WHERE message_id = ?", (mid,))  # type: ignore[return-value]

    def get_session_message(self, message_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM session_messages WHERE message_id = ?",
            (_require_nonempty_str(message_id, "message_id"),),
        )

    def list_session_messages(
        self,
        advisor_session_id: str,
        *,
        limit: int = 300,
    ) -> list[dict[str, Any]]:
        sid = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        limit_val = _require_int(limit, "limit", minimum=1)
        rows = self._fetchall(
            "SELECT * FROM session_messages WHERE advisor_session_id = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (sid,),
        )
        return rows[-limit_val:]

    _SESSION_MESSAGE_UPDATABLE = {
        "kind",
        "content",
        "thinking",
        "attachments_json",
        "model",
        "thinking_level",
        "status",
        "event_seq",
        "retry_of_turn_id",
    }

    def update_session_message(self, message_id: str, **fields: Any) -> dict[str, Any]:
        mid = _require_nonempty_str(message_id, "message_id")
        if not fields:
            raise ValueError("at least one message field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self._SESSION_MESSAGE_UPDATABLE:
                raise ValueError(f"session message field is not updatable: {key}")
            if key in ("kind", "status"):
                value = _require_nonempty_str(value, key)
            elif key in ("content", "thinking"):
                value = "" if value is None else str(value)
            elif key == "attachments_json":
                value = self._normalize_message_attachments(value)
            elif key in ("model", "thinking_level", "retry_of_turn_id"):
                value = _optional_str(value, key)
            elif key == "event_seq":
                value = _require_int(value, "event_seq", minimum=0)
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), mid])
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    f"UPDATE session_messages SET {', '.join(assignments)} WHERE message_id = ?",
                    tuple(params),
                )
                changed = cur.rowcount
            if changed == 0:
                raise RecordNotFoundError(f"session message not found: {mid}")
        return self._fetchone("SELECT * FROM session_messages WHERE message_id = ?", (mid,))  # type: ignore[return-value]

    def delete_session_messages(
        self,
        advisor_session_id: str,
        *,
        message_ids: list[str] | None = None,
        turn_ids: list[str] | None = None,
    ) -> int:
        sid = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        clauses: list[str] = []
        params: list[Any] = [sid]
        if message_ids:
            clean_ids = [str(m) for m in message_ids if isinstance(m, str) and m]
            if clean_ids:
                clauses.append(f"message_id IN ({','.join('?' for _ in clean_ids)})")
                params.extend(clean_ids)
        if turn_ids:
            clean_turns = [str(t) for t in turn_ids if isinstance(t, str) and t]
            if clean_turns:
                clauses.append(f"turn_id IN ({','.join('?' for _ in clean_turns)})")
                params.extend(clean_turns)
        if not clauses:
            return 0
        where = " OR ".join(clauses)
        with self._lock:
            self._check_open()
            with self._conn:
                cur = self._conn.execute(
                    f"DELETE FROM session_messages WHERE advisor_session_id = ? AND ({where})",
                    tuple(params),
                )
                return int(cur.rowcount)

    def save_turn_queue_entry(
        self,
        *,
        turn_id: str,
        advisor_session_id: str,
        ag_session_id: str,
        queue_seq: int,
        state: str,
        prompt: str = "",
        mode: str = "user",
        request_id: str | None = None,
        task_id: str | None = None,
        handoff_id: str | None = None,
        retry_of_turn_id: str | None = None,
        requires_mcp: bool | int = False,
        bridge_epoch: int | None = None,
        expires_at: str | None = None,
        queue_position: int | None = None,
        blocking_session_id: str | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        payload_json: Any = None,
        result_json: Any = None,
        created_at: str | None = None,
        dispatched_at: str | None = None,
        completed_at: str | None = None,
    ) -> dict[str, Any]:
        tid = _require_nonempty_str(turn_id, "turn_id")
        sid = _require_nonempty_str(advisor_session_id, "advisor_session_id")
        ag_sid = _require_nonempty_str(ag_session_id, "ag_session_id")
        seq_val = _require_int(queue_seq, "queue_seq", minimum=0)
        state_val = normalize_queue_state(state)
        if state_val not in TURN_QUEUE_STATES:
            raise ValueError(f"invalid turn queue state: {state!r}")
        request_val = _optional_str(request_id, "request_id")
        task_val = _optional_str(task_id, "task_id")
        handoff_val = _optional_str(handoff_id, "handoff_id")
        retry_val = _optional_str(retry_of_turn_id, "retry_of_turn_id")
        req_mcp_val = _require_bool_int(requires_mcp, "requires_mcp")
        if bridge_epoch is not None:
            bridge_epoch = _require_int(bridge_epoch, "bridge_epoch", minimum=0)
        expires_val = _optional_str(expires_at, "expires_at")
        pos_val = None if queue_position is None else _require_int(queue_position, "queue_position", minimum=0)
        block_val = _optional_str(blocking_session_id, "blocking_session_id")
        err_code_val = _optional_str(error_code, "error_code")
        err_msg_val = _optional_str(error_message, "error_message")
        payload_val = _serialize_json({} if payload_json is None else payload_json, "payload_json")
        result_val = _serialize_json(result_json, "result_json", allow_none=True)
        now = utc_now_iso()
        created_val = created_at or now
        if self.get_session(sid) is None:
            raise RecordNotFoundError(f"advisor session not found: {sid}")
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    self._conn.execute(
                        """
                        INSERT INTO turn_queue (
                            turn_id, advisor_session_id, ag_session_id, request_id,
                            queue_seq, state, prompt, mode, task_id, handoff_id,
                            retry_of_turn_id, requires_mcp, bridge_epoch, expires_at,
                            queue_position, blocking_session_id, error_code, error_message,
                            payload_json, result_json, created_at, updated_at,
                            dispatched_at, completed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(turn_id) DO UPDATE SET
                            advisor_session_id = excluded.advisor_session_id,
                            ag_session_id = excluded.ag_session_id,
                            request_id = COALESCE(excluded.request_id, turn_queue.request_id),
                            queue_seq = excluded.queue_seq,
                            state = excluded.state,
                            prompt = excluded.prompt,
                            mode = excluded.mode,
                            task_id = COALESCE(excluded.task_id, turn_queue.task_id),
                            handoff_id = COALESCE(excluded.handoff_id, turn_queue.handoff_id),
                            retry_of_turn_id = COALESCE(excluded.retry_of_turn_id, turn_queue.retry_of_turn_id),
                            requires_mcp = excluded.requires_mcp,
                            bridge_epoch = COALESCE(excluded.bridge_epoch, turn_queue.bridge_epoch),
                            expires_at = excluded.expires_at,
                            queue_position = excluded.queue_position,
                            blocking_session_id = excluded.blocking_session_id,
                            error_code = excluded.error_code,
                            error_message = excluded.error_message,
                            payload_json = excluded.payload_json,
                            result_json = COALESCE(excluded.result_json, turn_queue.result_json),
                            updated_at = excluded.updated_at,
                            dispatched_at = COALESCE(excluded.dispatched_at, turn_queue.dispatched_at),
                            completed_at = COALESCE(excluded.completed_at, turn_queue.completed_at)
                        """,
                        (
                            tid,
                            sid,
                            ag_sid,
                            request_val,
                            seq_val,
                            state_val,
                            str(prompt or ""),
                            str(mode or "user"),
                            task_val,
                            handoff_val,
                            retry_val,
                            req_mcp_val,
                            bridge_epoch,
                            expires_val,
                            pos_val,
                            block_val,
                            err_code_val,
                            err_msg_val,
                            payload_val,
                            result_val,
                            created_val,
                            now,
                            dispatched_at,
                            completed_at,
                        ),
                    )
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(f"failed to save turn queue entry: {exc}") from exc
        return self.get_turn_queue(tid)  # type: ignore[return-value]

    def get_turn_queue(self, turn_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM turn_queue WHERE turn_id = ?",
            (_require_nonempty_str(turn_id, "turn_id"),),
        )

    def find_turn_queue_by_request(
        self,
        advisor_session_id: str,
        request_id: str,
    ) -> dict[str, Any] | None:
        if not isinstance(request_id, str) or not request_id:
            return None
        return self._fetchone(
            "SELECT * FROM turn_queue WHERE advisor_session_id = ? AND request_id = ?",
            (
                _require_nonempty_str(advisor_session_id, "advisor_session_id"),
                request_id,
            ),
        )

    _TURN_QUEUE_UPDATABLE = {
        "advisor_session_id",
        "ag_session_id",
        "request_id",
        "queue_seq",
        "state",
        "prompt",
        "mode",
        "task_id",
        "handoff_id",
        "retry_of_turn_id",
        "requires_mcp",
        "bridge_epoch",
        "expires_at",
        "queue_position",
        "blocking_session_id",
        "error_code",
        "error_message",
        "payload_json",
        "result_json",
        "dispatched_at",
        "completed_at",
    }

    def update_turn_queue(self, turn_id: str, **fields: Any) -> dict[str, Any] | None:
        tid = _require_nonempty_str(turn_id, "turn_id")
        if not fields:
            raise ValueError("at least one turn queue field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self._TURN_QUEUE_UPDATABLE:
                raise ValueError(f"turn queue field is not updatable: {key}")
            if key in ("advisor_session_id", "ag_session_id", "prompt", "mode"):
                value = _require_nonempty_str(value, key)
            elif key == "queue_seq":
                value = _require_int(value, "queue_seq", minimum=0)
            elif key == "state":
                value = normalize_queue_state(value)
                if value not in TURN_QUEUE_STATES:
                    raise ValueError(f"invalid turn queue state: {value!r}")
            elif key == "requires_mcp":
                value = _require_bool_int(value, key)
            elif key == "bridge_epoch":
                value = None if value is None else _require_int(value, key, minimum=0)
            elif key == "queue_position":
                value = None if value is None else _require_int(value, key, minimum=0)
            elif key in ("request_id", "task_id", "handoff_id", "retry_of_turn_id", "expires_at", "blocking_session_id", "error_code", "error_message", "dispatched_at", "completed_at"):
                value = _optional_str(value, key)
            elif key in ("payload_json", "result_json"):
                value = _serialize_json(value, key, allow_none=True)
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), tid])
        with self._lock:
            self._check_open()
            try:
                with self._conn:
                    cur = self._conn.execute(
                        f"UPDATE turn_queue SET {', '.join(assignments)} WHERE turn_id = ?",
                        tuple(params),
                    )
                    changed = cur.rowcount
            except sqlite3.IntegrityError as exc:
                raise DatabaseError(f"failed to update turn queue entry: {exc}") from exc
            if changed == 0:
                return None
        return self.get_turn_queue(tid)

    def list_turn_queue(
        self,
        *,
        states: list[str] | tuple[str, ...] | None = None,
        advisor_session_id: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if states:
            normalized = [normalize_queue_state(s) for s in states]
            clauses.append(f"state IN ({','.join('?' for _ in normalized)})")
            params.extend(normalized)
        if advisor_session_id is not None:
            clauses.append("advisor_session_id = ?")
            params.append(_require_nonempty_str(advisor_session_id, "advisor_session_id"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        limit_val = _require_int(limit, "limit", minimum=1)
        return self._fetchall(
            f"SELECT * FROM turn_queue {where} ORDER BY queue_seq ASC, created_at ASC, turn_id ASC LIMIT ?",
            tuple(params) + (limit_val,),
        )

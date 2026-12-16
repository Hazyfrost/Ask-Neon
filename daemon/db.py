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
    LogType,
    MemoryCategory,
    MemorySource,
    OrbState,
    ReviewState,
    TriggerType,
    VerdictType,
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

            for version, path in migrations:
                if version <= current:
                    continue
                try:
                    sql = path.read_text(encoding="utf-8")
                except OSError as exc:
                    raise MigrationError(f"cannot read migration {path}: {exc}") from exc
                try:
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
        auto_submit_mode: AutoSubmitMode | str = AutoSubmitMode.KEY_ONLY,
        observed_exec_state: OrbState | str = OrbState.IDLE,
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
                            version, archived_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1, NULL, ?, ?)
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
        for key, value in fields.items():
            if key not in self._SESSION_UPDATABLE:
                raise ValueError(f"session field is not updatable: {key}")
            if key == "title":
                value = _require_nonempty_str(value, "title")
            elif key in ("gemini_chat_url", "parent_ag_session_id", "fork_snapshot_id", "archived_at"):
                value = _optional_str(value, key)
            elif key == "current_generation":
                value = _require_int(value, "current_generation", minimum=1)
            elif key == "auto_submit_mode":
                value = _enum_value(value, AutoSubmitMode, "auto_submit_mode")
            elif key == "observed_exec_state":
                value = _enum_value(value, OrbState, "observed_exec_state")
            assignments.append(f"{key} = ?")
            params.append(value)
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
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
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
    ) -> int:
        clauses = [
            "workspace_id = ?",
            "review_state IN (?, ?)",
        ]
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

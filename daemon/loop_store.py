"""Persistence layer for R15 deep-collaboration loop tables (migration 004)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from typing import Any, Mapping, Sequence

from daemon.db import Database, OptimisticLockError, RecordNotFoundError, utc_now_iso


class LoopStoreError(RuntimeError):
    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        return {"ok": False, "error": self.code, "message": self.message, **self.details}


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class LoopStore:
    """Owns reads/writes for loop_* tables and optimistic-lock transitions."""

    LOOP_RUN_UPDATE_FIELDS = {
        "root_goal",
        "status",
        "executor_profile_json",
        "workspace_strategy",
        "worktree_path",
        "base_snapshot_hash",
        "mode_b_enabled",
        "active_shadow_id",
        "baseline_snapshot_hash",
        "baseline_test_json",
        "max_retries",
        "kill_switch_override",
        "advisor_session_id",
        "generation",
        "auto_policy_mode",
        "auto_consecutive_count",
        "total_duration_ms",
    }
    ROADMAP_UPDATE_FIELDS = {
        "status",
        "plan_json",
        "plan_verdict_task_id",
        "approved_by_user",
        "snapshot_hash",
        "release_armed",
        "armed_phase_id",
        "armed_roadmap_version",
        "armed_scope_hash",
        "armed_idempotency_key",
        "armed_at",
        "armed_expires_at",
        "armed_risk_level",
        "armed_allowed_files_json",
        "armed_base_scope_hash",
        "armed_result_json",
    }
    PHASE_UPDATE_FIELDS = {
        "title",
        "objective",
        "state",
        "mode_hint",
        "risk_level",
        "allowed_files_json",
        "acceptance_criteria_json",
        "attempt_count",
        "savepoint_ref",
        "last_error_sig",
        "same_error_streak",
        "review_task_id",
        "shadow_id",
        "escalation_count",
        "l3_status",
        "generation",
        "blind_review_required",
        "blind_review_task_id",
        "blind_review_session_id",
        "cost_summary_json",
        "batch_group_id",
        "review_round",
        "pre_gate_status",
        "active_review_slot_hash",
        "sealed_summary",
        "needs_session_rotate",
    }
    ORDER_UPDATE_FIELDS = {
        "status",
        "order_json",
        "order_sha256",
        "expected_base_hash",
        "validation_errors_json",
        "created_by",
        "confirmed_by_user",
        "recovery_of_order_id",
        "streak_reset_by",
        "runner_profile_id",
        "max_tool_steps",
        "max_duration_s",
        "auto_approved",
        "auto_policy_reason",
        "duration_ms",
        "auth_source",
        "auth_grant_id",
    }
    REPORT_UPDATE_FIELDS = {
        "status",
        "mode_used",
        "pre_snapshot_hash",
        "post_snapshot_hash",
        "changed_files_json",
        "diff_stat_json",
        "l1_l2_l3_json",
        "verify_exit_code",
        "log_excerpt_redacted",
        "diff_excerpt_redacted",
        "error_sig",
        "same_error_streak",
        "failure_reason",
        "suggested_next",
        "restored_from_savepoint",
        "duration_ms",
    }

    def __init__(self, db: Database) -> None:
        self.db = db
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # low-level helpers
    # ------------------------------------------------------------------
    def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> dict[str, Any] | None:
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                row = self.db._conn.execute(sql, tuple(params)).fetchone()
                return dict(row) if row is not None else None

    def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                rows = self.db._conn.execute(sql, tuple(params)).fetchall()
                return [dict(row) for row in rows]

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> int:
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    cur = self.db._conn.execute(sql, tuple(params))
                    return int(cur.rowcount)

    # ------------------------------------------------------------------
    # loop_runs
    # ------------------------------------------------------------------
    def create_loop_run(
        self,
        *,
        workspace_path: str,
        workspace_id: str,
        root_goal: str,
        executor_profile: Mapping[str, Any] | None = None,
        workspace_strategy: str = "inplace_savepoint",
        base_snapshot_hash: str = "",
        baseline_test: Mapping[str, Any] | None = None,
        max_retries: int = 4,
        advisor_session_id: str | None = None,
        loop_run_id: str | None = None,
        mode_b_enabled: bool | int = False,
    ) -> dict[str, Any]:
        run_id = loop_run_id or f"loop_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_runs (
                loop_run_id, workspace_path, workspace_id, root_goal, status, generation,
                executor_profile_json, workspace_strategy, worktree_path,
                base_snapshot_hash, baseline_test_json, max_retries,
                kill_switch_override, advisor_session_id, created_at, updated_at,
                mode_b_enabled, active_shadow_id, baseline_snapshot_hash
            ) VALUES (?, ?, ?, ?, 'ACTIVE', 1, ?, ?, NULL, ?, ?, ?, 0, ?, ?, ?, ?, NULL, NULL)
            """,
            (
                run_id,
                workspace_path,
                workspace_id,
                root_goal,
                _canonical_json(dict(executor_profile or {})),
                workspace_strategy,
                base_snapshot_hash,
                _canonical_json(dict(baseline_test or {})),
                int(max_retries),
                advisor_session_id,
                now,
                now,
                int(bool(mode_b_enabled)),
            ),
        )
        return self.get_loop_run(run_id)  # type: ignore[return-value]

    def get_loop_run(self, loop_run_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_runs WHERE loop_run_id = ?", (loop_run_id,))

    def list_loop_runs(
        self,
        *,
        workspace_path: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_path is not None:
            clauses.append("workspace_path = ?")
            params.append(workspace_path)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        return self._fetchall(
            f"SELECT * FROM loop_runs {where} ORDER BY created_at DESC, loop_run_id DESC LIMIT ?",
            params,
        )

    def update_loop_run(
        self,
        loop_run_id: str,
        *,
        expected_generation: int | None = None,
        bump_generation: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one loop_run field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.LOOP_RUN_UPDATE_FIELDS:
                raise ValueError(f"loop_run field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        if bump_generation:
            assignments.append("generation = generation + 1")
        assignments.append("updated_at = ?")
        params.append(utc_now_iso())
        where = "loop_run_id = ?"
        params.append(loop_run_id)
        if expected_generation is not None:
            where += " AND generation = ?"
            params.append(int(expected_generation))
        changed = self._execute(f"UPDATE loop_runs SET {', '.join(assignments)} WHERE {where}", params)
        if changed == 0:
            current = self.get_loop_run(loop_run_id)
            if current is None:
                raise RecordNotFoundError(f"loop run not found: {loop_run_id}")
            raise OptimisticLockError(
                f"loop run generation conflict for {loop_run_id}",
                expected_version=int(expected_generation or 0),
                actual_version=int(current.get("generation") or 0),
            )
        return self.get_loop_run(loop_run_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # loop_roadmaps
    # ------------------------------------------------------------------
    def create_roadmap(
        self,
        loop_run_id: str,
        plan: Mapping[str, Any],
        *,
        snapshot_hash: str = "",
        plan_verdict_task_id: str | None = None,
    ) -> dict[str, Any]:
        latest = self._fetchone(
            "SELECT COALESCE(MAX(version), 0) AS v FROM loop_roadmaps WHERE loop_run_id = ?",
            (loop_run_id,),
        )
        version = int((latest or {}).get("v") or 0) + 1
        roadmap_id = f"rm_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_roadmaps (
                roadmap_id, loop_run_id, version, status, plan_json,
                plan_verdict_task_id, approved_by_user, snapshot_hash,
                created_at, updated_at
            ) VALUES (?, ?, ?, 'draft', ?, ?, 0, ?, ?, ?)
            """,
            (
                roadmap_id,
                loop_run_id,
                version,
                _canonical_json(dict(plan)),
                plan_verdict_task_id,
                snapshot_hash,
                now,
                now,
            ),
        )
        return self.get_roadmap(roadmap_id)  # type: ignore[return-value]

    def get_roadmap(self, roadmap_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_roadmaps WHERE roadmap_id = ?", (roadmap_id,))

    def get_latest_roadmap(self, loop_run_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_roadmaps WHERE loop_run_id = ? ORDER BY version DESC LIMIT 1",
            (loop_run_id,),
        )

    def update_roadmap(self, roadmap_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one roadmap field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.ROADMAP_UPDATE_FIELDS:
                raise ValueError(f"roadmap field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), roadmap_id])
        changed = self._execute(
            f"UPDATE loop_roadmaps SET {', '.join(assignments)} WHERE roadmap_id = ?",
            params,
        )
        if changed == 0:
            raise RecordNotFoundError(f"roadmap not found: {roadmap_id}")
        return self.get_roadmap(roadmap_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # loop_phases
    # ------------------------------------------------------------------
    def create_phase(
        self,
        *,
        loop_run_id: str,
        roadmap_id: str,
        phase_seq: int,
        title: str,
        objective: str = "",
        mode_hint: str = "A",
        risk_level: str = "low",
        allowed_files: Sequence[str] = (),
        acceptance_criteria: Sequence[str] = (),
        phase_id: str | None = None,
        shadow_id: str | None = None,
        escalation_count: int = 0,
        l3_status: str | None = None,
    ) -> dict[str, Any]:
        pid = phase_id or f"ph_{loop_run_id[-6:]}_{int(phase_seq):02d}_{uuid.uuid4().hex[:6]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_phases (
                phase_id, loop_run_id, roadmap_id, phase_seq, title, objective, state,
                mode_hint, risk_level, allowed_files_json, acceptance_criteria_json,
                attempt_count, generation, created_at, updated_at,
                shadow_id, escalation_count, l3_status
            ) VALUES (?, ?, ?, ?, ?, ?, 'PLANNED', ?, ?, ?, ?, 0, 1, ?, ?, ?, ?, ?)
            """,
            (
                pid,
                loop_run_id,
                roadmap_id,
                int(phase_seq),
                title,
                objective,
                mode_hint,
                risk_level,
                _canonical_json(list(allowed_files)),
                _canonical_json(list(acceptance_criteria)),
                now,
                now,
                shadow_id,
                int(escalation_count),
                l3_status,
            ),
        )
        return self.get_phase(pid)  # type: ignore[return-value]

    def get_phase(self, phase_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_phases WHERE phase_id = ?", (phase_id,))

    def list_phases(self, loop_run_id: str) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_phases WHERE loop_run_id = ? ORDER BY phase_seq ASC",
            (loop_run_id,),
        )

    def update_phase(
        self,
        phase_id: str,
        *,
        expected_generation: int | None = None,
        bump_generation: bool = True,
        **fields: Any,
    ) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one phase field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.PHASE_UPDATE_FIELDS:
                raise ValueError(f"phase field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        if bump_generation:
            assignments.append("generation = generation + 1")
        assignments.append("updated_at = ?")
        params.append(utc_now_iso())
        where = "phase_id = ?"
        params.append(phase_id)
        if expected_generation is not None:
            where += " AND generation = ?"
            params.append(int(expected_generation))
        changed = self._execute(
            f"UPDATE loop_phases SET {', '.join(assignments)} WHERE {where}", params
        )
        if changed == 0:
            current = self.get_phase(phase_id)
            if current is None:
                raise RecordNotFoundError(f"phase not found: {phase_id}")
            raise OptimisticLockError(
                f"phase generation conflict for {phase_id}",
                expected_version=int(expected_generation or 0),
                actual_version=int(current.get("generation") or 0),
            )
        return self.get_phase(phase_id)  # type: ignore[return-value]

    def list_executing_phases(self) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_phases WHERE state = 'EXECUTING' ORDER BY updated_at ASC"
        )

    # ------------------------------------------------------------------
    # loop_orders
    # ------------------------------------------------------------------
    def create_order(
        self,
        *,
        phase_id: str,
        loop_run_id: str,
        order_payload: Mapping[str, Any],
        expected_base_hash: str,
        mode: str = "A",
        status: str = "staged",
        created_by: str = "gemini",
        validation_errors: Sequence[Mapping[str, Any]] = (),
        order_id: str | None = None,
        recovery_of_order_id: str | None = None,
        streak_reset_by: str | None = None,
        runner_profile_id: str | None = None,
        max_tool_steps: int | None = None,
        max_duration_s: int | None = None,
        auth_source: str = "user",
        auth_grant_id: str = "",
    ) -> dict[str, Any]:
        latest = self._fetchone(
            "SELECT COALESCE(MAX(order_version), 0) AS v FROM loop_orders WHERE phase_id = ?",
            (phase_id,),
        )
        order_version = int((latest or {}).get("v") or 0) + 1
        oid = order_id or f"ord_{uuid.uuid4().hex[:16]}"
        order_json = _canonical_json(dict(order_payload))
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_orders (
                order_id, phase_id, loop_run_id, order_version, mode, status,
                order_json, order_sha256, expected_base_hash, validation_errors_json,
                created_by, confirmed_by_user, created_at, updated_at,
                recovery_of_order_id, streak_reset_by, runner_profile_id,
                max_tool_steps, max_duration_s, auth_source, auth_grant_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                oid,
                phase_id,
                loop_run_id,
                order_version,
                mode,
                status,
                order_json,
                _sha256_text(order_json),
                expected_base_hash,
                _canonical_json(list(validation_errors)),
                created_by,
                now,
                now,
                recovery_of_order_id,
                streak_reset_by,
                runner_profile_id,
                max_tool_steps,
                max_duration_s,
                str(auth_source or "user"),
                str(auth_grant_id or ""),
            ),
        )
        return self.get_order(oid)  # type: ignore[return-value]

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_orders WHERE order_id = ?", (order_id,))

    def list_orders(self, phase_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_orders WHERE phase_id = ? ORDER BY order_version DESC LIMIT ?",
            (phase_id, int(limit)),
        )

    def get_latest_order(self, phase_id: str, *, statuses: Sequence[str] | None = None) -> dict[str, Any] | None:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            return self._fetchone(
                f"SELECT * FROM loop_orders WHERE phase_id = ? AND status IN ({placeholders}) "
                "ORDER BY order_version DESC LIMIT 1",
                [phase_id, *statuses],
            )
        return self._fetchone(
            "SELECT * FROM loop_orders WHERE phase_id = ? ORDER BY order_version DESC LIMIT 1",
            (phase_id,),
        )

    def update_order(self, order_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one order field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.ORDER_UPDATE_FIELDS:
                raise ValueError(f"order field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), order_id])
        changed = self._execute(
            f"UPDATE loop_orders SET {', '.join(assignments)} WHERE order_id = ?",
            params,
        )
        if changed == 0:
            raise RecordNotFoundError(f"order not found: {order_id}")
        return self.get_order(order_id)  # type: ignore[return-value]

    def list_running_orders(self) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_orders WHERE status IN ('approved', 'running') ORDER BY updated_at ASC"
        )

    # ------------------------------------------------------------------
    # loop_reports
    # ------------------------------------------------------------------
    def create_report(
        self,
        *,
        phase_id: str,
        loop_run_id: str,
        order_id: str | None = None,
        attempt_no: int = 1,
        status: str = "running",
        mode_used: str = "A",
        pre_snapshot_hash: str = "",
        post_snapshot_hash: str = "",
        changed_files: Sequence[Mapping[str, Any]] = (),
        diff_stat: Mapping[str, Any] | None = None,
        l1_l2_l3: Mapping[str, Any] | None = None,
        verify_exit_code: int | None = None,
        log_excerpt_redacted: str = "",
        diff_excerpt_redacted: str = "",
        error_sig: str | None = None,
        same_error_streak: int = 0,
        failure_reason: str | None = None,
        suggested_next: str | None = None,
        restored_from_savepoint: bool = False,
        duration_ms: int = 0,
        report_id: str | None = None,
    ) -> dict[str, Any]:
        rid = report_id or f"rep_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_reports (
                report_id, phase_id, loop_run_id, order_id, attempt_no, status, mode_used,
                pre_snapshot_hash, post_snapshot_hash, changed_files_json, diff_stat_json,
                l1_l2_l3_json, verify_exit_code, log_excerpt_redacted, diff_excerpt_redacted,
                error_sig, same_error_streak, failure_reason, suggested_next,
                restored_from_savepoint, duration_ms, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rid,
                phase_id,
                loop_run_id,
                order_id,
                int(attempt_no),
                status,
                mode_used,
                pre_snapshot_hash,
                post_snapshot_hash,
                _canonical_json(list(changed_files)),
                _canonical_json(dict(diff_stat or {})),
                _canonical_json(dict(l1_l2_l3 or {})),
                verify_exit_code,
                log_excerpt_redacted,
                diff_excerpt_redacted,
                error_sig,
                int(same_error_streak),
                failure_reason,
                suggested_next,
                1 if restored_from_savepoint else 0,
                int(duration_ms),
                now,
                now,
            ),
        )
        return self.get_report(rid)  # type: ignore[return-value]

    def get_report(self, report_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_reports WHERE report_id = ?", (report_id,))

    def list_reports(self, phase_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_reports WHERE phase_id = ? ORDER BY attempt_no DESC, created_at DESC LIMIT ?",
            (phase_id, int(limit)),
        )

    def get_latest_report(self, phase_id: str, *, status: str | None = None) -> dict[str, Any] | None:
        if status:
            return self._fetchone(
                "SELECT * FROM loop_reports WHERE phase_id = ? AND status = ? "
                "ORDER BY attempt_no DESC, created_at DESC LIMIT 1",
                (phase_id, status),
            )
        return self._fetchone(
            "SELECT * FROM loop_reports WHERE phase_id = ? ORDER BY attempt_no DESC, created_at DESC LIMIT 1",
            (phase_id,),
        )

    def update_report(self, report_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one report field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.REPORT_UPDATE_FIELDS:
                raise ValueError(f"report field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), report_id])
        changed = self._execute(
            f"UPDATE loop_reports SET {', '.join(assignments)} WHERE report_id = ?",
            params,
        )
        if changed == 0:
            raise RecordNotFoundError(f"report not found: {report_id}")
        return self.get_report(report_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # loop_acceptances
    # ------------------------------------------------------------------
    def create_acceptance(
        self,
        *,
        phase_id: str,
        report_id: str | None,
        decision: str,
        diff_verdict: str | None = None,
        diff_gate_task_id: str | None = None,
        snapshot_hash: str = "",
        user_confirmed: bool = False,
        reason: str = "",
        acceptance_id: str | None = None,
        auth_source: str = "user",
        auth_grant_id: str = "",
        actor: str = "local_user",
    ) -> dict[str, Any]:
        aid = acceptance_id or f"acc_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        existing = self._fetchone(
            "SELECT * FROM loop_acceptances WHERE phase_id = ? AND report_id IS ? AND decision = ?",
            (phase_id, report_id, decision),
        )
        if existing is not None:
            return existing
        try:
            self._execute(
                """
                INSERT INTO loop_acceptances (
                    acceptance_id, phase_id, report_id, decision, diff_verdict,
                    diff_gate_task_id, snapshot_hash, user_confirmed, reason, decided_at,
                    auth_source, auth_grant_id, actor
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    phase_id,
                    report_id,
                    decision,
                    diff_verdict,
                    diff_gate_task_id,
                    snapshot_hash,
                    1 if user_confirmed else 0,
                    reason,
                    now,
                    str(auth_source or "user"),
                    str(auth_grant_id or ""),
                    str(actor or "local_user"),
                ),
            )
        except sqlite3.IntegrityError:
            existing = self._fetchone(
                "SELECT * FROM loop_acceptances WHERE phase_id = ? AND report_id IS ? AND decision = ?",
                (phase_id, report_id, decision),
            )
            if existing is not None:
                return existing
            raise
        return self.get_acceptance(aid)  # type: ignore[return-value]

    def get_acceptance(self, acceptance_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_acceptances WHERE acceptance_id = ?", (acceptance_id,)
        )

    def list_acceptances(self, phase_id: str) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_acceptances WHERE phase_id = ? ORDER BY decided_at DESC, acceptance_id DESC",
            (phase_id,),
        )

    def get_latest_acceptance(self, phase_id: str, *, decision: str | None = None) -> dict[str, Any] | None:
        if decision:
            return self._fetchone(
                "SELECT * FROM loop_acceptances WHERE phase_id = ? AND decision = ? "
                "ORDER BY decided_at DESC, acceptance_id DESC LIMIT 1",
                (phase_id, decision),
            )
        return self._fetchone(
            "SELECT * FROM loop_acceptances WHERE phase_id = ? ORDER BY decided_at DESC, acceptance_id DESC LIMIT 1",
            (phase_id,),
        )

    # ------------------------------------------------------------------
    # loop_snapshots
    # ------------------------------------------------------------------
    def save_snapshot(
        self,
        loop_run_id: str,
        *,
        advisor_session_id: str | None = None,
        trigger_reason: str = "manual",
        snapshot: Mapping[str, Any],
        base_snapshot_hash: str = "",
    ) -> dict[str, Any]:
        sid = f"snap_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_snapshots (
                snapshot_id, loop_run_id, advisor_session_id, trigger_reason,
                snapshot_json, base_snapshot_hash, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                loop_run_id,
                advisor_session_id,
                trigger_reason,
                _canonical_json(dict(snapshot)),
                base_snapshot_hash,
                now,
            ),
        )
        return self.get_snapshot(sid)  # type: ignore[return-value]

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_snapshots WHERE snapshot_id = ?", (snapshot_id,))

    def get_latest_snapshot(self, loop_run_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_snapshots WHERE loop_run_id = ? ORDER BY created_at DESC, snapshot_id DESC LIMIT 1",
            (loop_run_id,),
        )

    def list_snapshots(self, loop_run_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_snapshots WHERE loop_run_id = ? ORDER BY created_at DESC LIMIT ?",
            (loop_run_id, int(limit)),
        )

    # ------------------------------------------------------------------
    # loop_events
    # ------------------------------------------------------------------
    def append_event(
        self,
        loop_run_id: str,
        event_type: str,
        *,
        phase_id: str | None = None,
        order_id: str | None = None,
        actor: str = "daemon",
        from_state: str | None = None,
        to_state: str | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    cur = self.db._conn.execute(
                        """
                        INSERT INTO loop_events (
                            loop_run_id, phase_id, order_id, event_type, actor,
                            from_state, to_state, payload_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            loop_run_id,
                            phase_id,
                            order_id,
                            event_type,
                            actor,
                            from_state,
                            to_state,
                            _canonical_json(dict(payload or {})),
                            now,
                        ),
                    )
                    event_id = int(cur.lastrowid)
        return self.get_event(event_id)  # type: ignore[return-value]

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_events WHERE event_id = ?", (int(event_id),))

    def list_events(
        self,
        loop_run_id: str,
        *,
        since_event_id: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_events WHERE loop_run_id = ? AND event_id > ? "
            "ORDER BY event_id ASC LIMIT ?",
            (loop_run_id, int(since_event_id), int(limit)),
        )

    def list_recent_events_by_type(
        self, loop_run_id: str, event_type: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        rows = self._fetchall(
            "SELECT * FROM loop_events WHERE loop_run_id = ? AND event_type = ? "
            "ORDER BY event_id DESC LIMIT ?",
            (loop_run_id, str(event_type), int(limit)),
        )
        return list(reversed(rows))

    # ------------------------------------------------------------------
    # M2: loop_shadows
    # ------------------------------------------------------------------
    def create_shadow(
        self,
        *,
        loop_run_id: str,
        phase_id: str,
        shadow_path: str,
        base_snapshot_hash: str,
        main_tree_digest: str,
        manifest_path: str,
        status: str = "seeding",
        file_count: int = 0,
        total_bytes: int = 0,
        excluded_summary: Mapping[str, Any] | None = None,
        conflict_artifact_path: str | None = None,
        shadow_id: str | None = None,
    ) -> dict[str, Any]:
        sid = shadow_id or f"sh_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_shadows (
                shadow_id, loop_run_id, phase_id, shadow_path, base_snapshot_hash,
                main_tree_digest, manifest_path, status, file_count, total_bytes,
                excluded_summary_json, conflict_artifact_path, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                loop_run_id,
                phase_id,
                shadow_path,
                base_snapshot_hash,
                main_tree_digest,
                manifest_path,
                status,
                int(file_count),
                int(total_bytes),
                _canonical_json(dict(excluded_summary or {})),
                conflict_artifact_path,
                now,
                now,
            ),
        )
        return self.get_shadow(sid)  # type: ignore[return-value]

    def get_shadow(self, shadow_id: str) -> dict[str, Any] | None:
        return self._fetchone("SELECT * FROM loop_shadows WHERE shadow_id = ?", (shadow_id,))

    def list_shadows(
        self,
        loop_run_id: str | None = None,
        *,
        statuses: Sequence[str] | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if loop_run_id is not None:
            clauses.append("loop_run_id = ?")
            params.append(loop_run_id)
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        return self._fetchall(
            f"SELECT * FROM loop_shadows {where} ORDER BY created_at DESC, shadow_id DESC LIMIT ?",
            params,
        )

    def update_shadow(self, shadow_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one shadow field must be supplied")
        allowed = {
            "shadow_path",
            "base_snapshot_hash",
            "main_tree_digest",
            "manifest_path",
            "status",
            "file_count",
            "total_bytes",
            "excluded_summary_json",
            "conflict_artifact_path",
        }
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key == "excluded_summary":
                key = "excluded_summary_json"
                value = _canonical_json(dict(value or {}))
            if key not in allowed:
                raise ValueError(f"shadow field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), shadow_id])
        changed = self._execute(
            f"UPDATE loop_shadows SET {', '.join(assignments)} WHERE shadow_id = ?",
            params,
        )
        if changed == 0:
            raise RecordNotFoundError(f"shadow not found: {shadow_id}")
        return self.get_shadow(shadow_id)  # type: ignore[return-value]

    def list_orphan_shadows(
        self,
        *,
        statuses: Sequence[str] = ("seeding", "seeded", "running", "verifying"),
        loop_run_id: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        return self.list_shadows(loop_run_id, statuses=statuses, limit=limit)

    # ------------------------------------------------------------------
    # M2: loop_baseline_suites
    # ------------------------------------------------------------------
    def upsert_baseline_suite(
        self,
        *,
        workspace_path: str,
        snapshot_hash: str,
        suite_id: str,
        interpreter_sig: str,
        config_hash: str,
        collected_count: int,
        executed_count: int,
        exit_code: int,
        failed_keys: Sequence[str] = (),
        passed_keys: Sequence[str] = (),
        duration_ms: int = 0,
        baseline_id: str | None = None,
    ) -> dict[str, Any]:
        bid = baseline_id or f"bl_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    self.db._conn.execute(
                        """
                        INSERT INTO loop_baseline_suites (
                            baseline_id, workspace_path, snapshot_hash, suite_id,
                            interpreter_sig, config_hash, collected_count, executed_count,
                            exit_code, failed_keys_json, passed_keys_json, duration_ms, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(workspace_path, snapshot_hash, suite_id, interpreter_sig, config_hash)
                        DO UPDATE SET
                            collected_count = excluded.collected_count,
                            executed_count = excluded.executed_count,
                            exit_code = excluded.exit_code,
                            failed_keys_json = excluded.failed_keys_json,
                            passed_keys_json = excluded.passed_keys_json,
                            duration_ms = excluded.duration_ms,
                            created_at = excluded.created_at
                        """,
                        (
                            bid,
                            workspace_path,
                            snapshot_hash,
                            suite_id,
                            interpreter_sig,
                            config_hash,
                            int(collected_count),
                            int(executed_count),
                            int(exit_code),
                            _canonical_json(sorted({str(k) for k in failed_keys})),
                            _canonical_json(sorted({str(k) for k in passed_keys})),
                            int(duration_ms),
                            now,
                        ),
                    )
        row = self.get_baseline_suite(
            workspace_path,
            snapshot_hash,
            suite_id,
            interpreter_sig,
            config_hash,
        )
        return row  # type: ignore[return-value]

    def get_baseline_suite(
        self,
        workspace_path: str | None = None,
        snapshot_hash: str | None = None,
        suite_id: str | None = None,
        interpreter_sig: str | None = None,
        config_hash: str | None = None,
        *,
        baseline_id: str | None = None,
    ) -> dict[str, Any] | None:
        if baseline_id is not None:
            return self._fetchone(
                "SELECT * FROM loop_baseline_suites WHERE baseline_id = ?", (baseline_id,)
            )
        return self._fetchone(
            "SELECT * FROM loop_baseline_suites WHERE workspace_path = ? AND snapshot_hash = ? "
            "AND suite_id = ? AND interpreter_sig = ? AND config_hash = ?",
            (workspace_path, snapshot_hash, suite_id, interpreter_sig, config_hash),
        )

    # ------------------------------------------------------------------
    # M2: loop_escalation_bundles
    # ------------------------------------------------------------------
    def save_escalation_bundle(
        self,
        *,
        loop_run_id: str,
        phase_id: str,
        trigger_reason: str,
        bundle: Mapping[str, Any] | None = None,
        bundle_json: str | None = None,
        gate_task_id: str | None = None,
        error_sig: str | None = None,
        bundle_id: str | None = None,
    ) -> dict[str, Any]:
        bid = bundle_id or f"esc_{uuid.uuid4().hex[:16]}"
        if bundle_json is None:
            bundle_json = _canonical_json(dict(bundle or {}))
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_escalation_bundles (
                bundle_id, loop_run_id, phase_id, gate_task_id, trigger_reason,
                error_sig, bundle_json, resolution_action, resolved_by_order_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?)
            """,
            (
                bid,
                loop_run_id,
                phase_id,
                gate_task_id,
                trigger_reason,
                error_sig,
                bundle_json,
                now,
            ),
        )
        return self.get_escalation_bundle(bid)  # type: ignore[return-value]

    def get_escalation_bundle(self, bundle_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_escalation_bundles WHERE bundle_id = ?", (bundle_id,)
        )

    def list_escalation_bundles(
        self, phase_id: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        return self._fetchall(
            "SELECT * FROM loop_escalation_bundles WHERE phase_id = ? "
            "ORDER BY created_at DESC, bundle_id DESC LIMIT ?",
            (phase_id, int(limit)),
        )

    def update_escalation_bundle(self, bundle_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one escalation bundle field must be supplied")
        allowed = {"gate_task_id", "resolution_action", "resolved_by_order_id", "bundle_json"}
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"escalation bundle field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        params.append(bundle_id)
        changed = self._execute(
            f"UPDATE loop_escalation_bundles SET {', '.join(assignments)} WHERE bundle_id = ?",
            params,
        )
        if changed == 0:
            raise RecordNotFoundError(f"escalation bundle not found: {bundle_id}")
        return self.get_escalation_bundle(bundle_id)  # type: ignore[return-value]

    def resolve_escalation_bundle(
        self,
        bundle_id: str,
        resolution_action: str,
        resolved_by_order_id: str | None = None,
    ) -> dict[str, Any]:
        return self.update_escalation_bundle(
            bundle_id,
            resolution_action=resolution_action,
            resolved_by_order_id=resolved_by_order_id,
        )

    # ------------------------------------------------------------------
    # M2: loop_capability_cache
    # ------------------------------------------------------------------
    def get_capability_cache(self, profile_hash: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_capability_cache WHERE profile_hash = ?", (profile_hash,)
        )

    def put_capability_cache(
        self, profile_hash: str, executor_tier: str, probe: Mapping[str, Any]
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    self.db._conn.execute(
                        """
                        INSERT INTO loop_capability_cache (
                            profile_hash, executor_tier, probe_json, created_at
                        ) VALUES (?, ?, ?, ?)
                        ON CONFLICT(profile_hash) DO UPDATE SET
                            executor_tier = excluded.executor_tier,
                            probe_json = excluded.probe_json,
                            created_at = excluded.created_at
                        """,
                        (profile_hash, executor_tier, _canonical_json(dict(probe)), now),
                    )
        return self.get_capability_cache(profile_hash)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # M2: counters / recovery helper
    # ------------------------------------------------------------------
    def increment_phase_escalation(self, phase_id: str) -> int:
        now = utc_now_iso()
        changed = self._execute(
            "UPDATE loop_phases SET escalation_count = escalation_count + 1, updated_at = ? "
            "WHERE phase_id = ?",
            (now, phase_id),
        )
        if changed == 0:
            raise RecordNotFoundError(f"phase not found: {phase_id}")
        row = self.get_phase(phase_id) or {}
        return int(row.get("escalation_count") or 0)

    def stage_recovery_order(
        self,
        *,
        phase_id: str,
        loop_run_id: str,
        order_payload: Mapping[str, Any],
        expected_base_hash: str,
        mode: str = "A",
        recovery_of_order_id: str | None = None,
        streak_reset_by: str | None = None,
        runner_profile_id: str | None = None,
        max_tool_steps: int | None = None,
        max_duration_s: int | None = None,
        created_by: str = "user",
        validation_errors: Sequence[Mapping[str, Any]] = (),
        order_id: str | None = None,
    ) -> dict[str, Any]:
        return self.create_order(
            phase_id=phase_id,
            loop_run_id=loop_run_id,
            order_payload=order_payload,
            expected_base_hash=expected_base_hash,
            mode=mode,
            status="staged",
            created_by=created_by,
            validation_errors=validation_errors,
            order_id=order_id,
            recovery_of_order_id=recovery_of_order_id,
            streak_reset_by=streak_reset_by,
            runner_profile_id=runner_profile_id,
            max_tool_steps=max_tool_steps,
            max_duration_s=max_duration_s,
        )

    # ------------------------------------------------------------------
    # M3: event filtering / phase metrics / GC audit
    # ------------------------------------------------------------------
    def list_events_filtered(
        self,
        loop_run_id: str,
        *,
        event_type: str | None = None,
        actor: str | None = None,
        phase_id: str | None = None,
        since_event_id: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        limit_n = max(1, min(int(limit or 200), 1000))
        since_n = max(0, int(since_event_id or 0))
        where = ["loop_run_id = ?"]
        params: list[Any] = [loop_run_id]
        if event_type:
            where.append("event_type = ?")
            params.append(str(event_type))
        if actor:
            where.append("actor = ?")
            params.append(str(actor))
        if phase_id:
            where.append("phase_id = ?")
            params.append(str(phase_id))
        where.append("event_id > ?")
        params.append(since_n)
        params.append(limit_n)
        sql = (
            "SELECT * FROM loop_events WHERE "
            + " AND ".join(where)
            + " ORDER BY event_id ASC LIMIT ?"
        )
        return self._fetchall(sql, params)

    def create_phase_metric(
        self,
        *,
        loop_run_id: str,
        phase_id: str,
        order_id: str | None = None,
        seed_ms: int = 0,
        exec_ms: int = 0,
        verify_ms: int = 0,
        diff_gate_ms: int = 0,
        retry_count: int = 0,
        added_lines: int = 0,
        deleted_lines: int = 0,
        est_prompt_chars: int = 0,
        metric_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        mid = metric_id or f"pm_{uuid.uuid4().hex[:16]}"
        now = created_at or utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_phase_metrics (
                metric_id, loop_run_id, phase_id, order_id, seed_ms, exec_ms,
                verify_ms, diff_gate_ms, retry_count, added_lines, deleted_lines,
                est_prompt_chars, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                mid,
                loop_run_id,
                phase_id,
                order_id,
                int(seed_ms or 0),
                int(exec_ms or 0),
                int(verify_ms or 0),
                int(diff_gate_ms or 0),
                int(retry_count or 0),
                int(added_lines or 0),
                int(deleted_lines or 0),
                int(est_prompt_chars or 0),
                now,
            ),
        )
        return self.get_phase_metric(mid)  # type: ignore[return-value]

    def get_phase_metric(self, metric_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_phase_metrics WHERE metric_id = ?",
            (str(metric_id),),
        )

    def list_phase_metrics(
        self,
        loop_run_id: str,
        *,
        phase_id: str | None = None,
        order_id: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        limit_n = max(1, min(int(limit or 500), 5000))
        where = ["loop_run_id = ?"]
        params: list[Any] = [loop_run_id]
        if phase_id:
            where.append("phase_id = ?")
            params.append(str(phase_id))
        if order_id:
            where.append("order_id = ?")
            params.append(str(order_id))
        params.append(limit_n)
        sql = (
            "SELECT * FROM loop_phase_metrics WHERE "
            + " AND ".join(where)
            + " ORDER BY created_at ASC, metric_id ASC LIMIT ?"
        )
        return self._fetchall(sql, params)

    def record_gc_run(
        self,
        *,
        dry_run: bool,
        candidates: Any,
        deleted_count: int = 0,
        reclaimed_bytes: int = 0,
        skipped_protected_count: int = 0,
        error_summary: Any = None,
        gc_run_id: str | None = None,
        created_at: str | None = None,
    ) -> dict[str, Any]:
        gid = gc_run_id or f"gc_{uuid.uuid4().hex[:16]}"
        now = created_at or utc_now_iso()
        if isinstance(candidates, str):
            candidates_json = candidates
        else:
            candidates_json = _canonical_json(list(candidates or []))
        if error_summary is None:
            errors_json = "[]"
        elif isinstance(error_summary, str):
            errors_json = error_summary
        else:
            errors_json = _canonical_json(error_summary)
        self._execute(
            """
            INSERT INTO loop_gc_runs (
                gc_run_id, dry_run, candidates_json, deleted_count,
                reclaimed_bytes, skipped_protected_count, error_summary, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                gid,
                1 if dry_run else 0,
                candidates_json,
                int(deleted_count or 0),
                int(reclaimed_bytes or 0),
                int(skipped_protected_count or 0),
                errors_json,
                now,
            ),
        )
        return self.get_gc_run(gid)  # type: ignore[return-value]

    def get_gc_run(self, gc_run_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_gc_runs WHERE gc_run_id = ?",
            (str(gc_run_id),),
        )

    def list_gc_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        limit_n = max(1, min(int(limit or 50), 1000))
        return self._fetchall(
            "SELECT * FROM loop_gc_runs ORDER BY created_at DESC, gc_run_id DESC LIMIT ?",
            (limit_n,),
        )

    # ------------------------------------------------------------------
    # loop_phase_grants (R25 phase-scoped conversation authorization)
    # ------------------------------------------------------------------
    GRANT_UPDATE_FIELDS = {
        "status",
        "summary",
        "allowed_actions_json",
        "user_confirmed",
        "consumed_at",
        "revoked_at",
        "revoked_reason",
        "audit_json",
    }

    def create_phase_grant(
        self,
        *,
        loop_run_id: str,
        roadmap_id: str,
        phase_id: str,
        phase_seq: int = 0,
        status: str = "ACTIVE",
        source: str = "antigravity_conversation",
        actor: str = "conversation_agent",
        summary: str = "",
        allowed_actions: Sequence[str] | None = None,
        user_confirmed: bool = True,
        granted_by_session: str | None = None,
        audit: Mapping[str, Any] | None = None,
        grant_id: str | None = None,
    ) -> dict[str, Any]:
        gid = grant_id or f"grant_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_phase_grants (
                grant_id, loop_run_id, roadmap_id, phase_id, phase_seq, status,
                source, actor, summary, allowed_actions_json, user_confirmed,
                granted_at, granted_by_session, consumed_at, revoked_at,
                revoked_reason, audit_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, '', ?)
            """,
            (
                gid,
                str(loop_run_id),
                str(roadmap_id),
                str(phase_id),
                int(phase_seq or 0),
                str(status or "ACTIVE"),
                str(source or "antigravity_conversation"),
                str(actor or "conversation_agent"),
                str(summary or "")[:800],
                _canonical_json(list(allowed_actions or [])),
                1 if user_confirmed else 0,
                now,
                str(granted_by_session) if granted_by_session else None,
                _canonical_json(dict(audit or {})),
            ),
        )
        return self.get_phase_grant(gid)  # type: ignore[return-value]

    def get_phase_grant(self, grant_id: str) -> dict[str, Any] | None:
        return self._fetchone(
            "SELECT * FROM loop_phase_grants WHERE grant_id = ?",
            (str(grant_id),),
        )

    def get_latest_phase_grant(
        self,
        loop_run_id: str,
        roadmap_id: str,
        phase_id: str,
        *,
        active_only: bool = False,
    ) -> dict[str, Any] | None:
        if active_only:
            return self._fetchone(
                "SELECT * FROM loop_phase_grants WHERE loop_run_id = ? AND roadmap_id = ? AND phase_id = ? AND status = 'ACTIVE' AND revoked_at IS NULL ORDER BY granted_at DESC, grant_id DESC LIMIT 1",
                (str(loop_run_id), str(roadmap_id), str(phase_id)),
            )
        return self._fetchone(
            "SELECT * FROM loop_phase_grants WHERE loop_run_id = ? AND roadmap_id = ? AND phase_id = ? ORDER BY granted_at DESC, grant_id DESC LIMIT 1",
            (str(loop_run_id), str(roadmap_id), str(phase_id)),
        )

    def list_phase_grants(
        self,
        loop_run_id: str,
        *,
        phase_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        where = ["loop_run_id = ?"]
        params: list[Any] = [str(loop_run_id)]
        if phase_id:
            where.append("phase_id = ?")
            params.append(str(phase_id))
        if status:
            where.append("status = ?")
            params.append(str(status).upper())
        limit_n = max(1, min(int(limit or 50), 500))
        params.append(limit_n)
        sql = (
            "SELECT * FROM loop_phase_grants WHERE "
            + " AND ".join(where)
            + " ORDER BY granted_at DESC, grant_id DESC LIMIT ?"
        )
        return self._fetchall(sql, params)

    def update_phase_grant(self, grant_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one phase grant field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.GRANT_UPDATE_FIELDS:
                raise ValueError(f"phase grant field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(value)
        params.append(str(grant_id))
        with self._lock:
            with self.db._lock:
                self.db._check_open()
                with self.db._conn:
                    self.db._conn.execute(
                        f"UPDATE loop_phase_grants SET {', '.join(assignments)} WHERE grant_id = ?",
                        tuple(params),
                    )
        return self.get_phase_grant(grant_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # R27: loop_autonomy_grants
    # ------------------------------------------------------------------
    AUTONOMY_GRANT_UPDATE_FIELDS = {
        "status",
        "authorized_plan_hash",
        "authorized_scope_hash",
        "keep_checkpoints_json",
        "max_phases",
        "max_retries_per_phase",
        "expires_at",
        "issued_by",
        "issued_via",
        "revoked_reason",
        "progress_json",
        "blocker_json",
        "scope_summary_json",
        "plan_summary_json",
        "superseded_by",
        "started_at",
        "completed_at",
    }

    @staticmethod
    def _augment_autonomy_grant(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        for raw_key, parsed_key, default in (
            ("keep_checkpoints_json", "keep_checkpoints", []),
            ("progress_json", "progress", {}),
            ("blocker_json", "blocker", {}),
            ("scope_summary_json", "scope_summary", {}),
            ("plan_summary_json", "plan_summary", {}),
        ):
            try:
                out[parsed_key] = json.loads(out.get(raw_key) or "null")
                if out[parsed_key] is None:
                    out[parsed_key] = default
            except Exception:
                out[parsed_key] = default
        return out

    def create_autonomy_grant(
        self,
        *,
        loop_run_id: str,
        authorized_plan_hash: str,
        authorized_scope_hash: str,
        keep_checkpoints: Sequence[str] = (),
        max_phases: int = 12,
        max_retries_per_phase: int = 2,
        expires_at: str | None = None,
        issued_by: str = "local_user",
        issued_via: str = "local_overlay_http",
        scope_summary: Mapping[str, Any] | None = None,
        plan_summary: Mapping[str, Any] | None = None,
        grant_id: str | None = None,
    ) -> dict[str, Any]:
        gid = grant_id or f"agrant_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_autonomy_grants (
                grant_id, loop_run_id, status, authorized_plan_hash,
                authorized_scope_hash, keep_checkpoints_json, max_phases,
                max_retries_per_phase, expires_at, issued_by, issued_via,
                revoked_reason, progress_json, blocker_json, scope_summary_json,
                plan_summary_json, superseded_by, started_at, completed_at,
                created_at, updated_at
            ) VALUES (?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, ?, '', '{}', '{}', ?, ?, '', NULL, NULL, ?, ?)
            """,
            (
                gid,
                str(loop_run_id),
                str(authorized_plan_hash),
                str(authorized_scope_hash),
                _canonical_json(list(keep_checkpoints or [])),
                int(max_phases),
                int(max_retries_per_phase),
                expires_at,
                str(issued_by or "local_user"),
                str(issued_via or "local_overlay_http"),
                _canonical_json(dict(scope_summary or {})),
                _canonical_json(dict(plan_summary or {})),
                now,
                now,
            ),
        )
        return self.get_autonomy_grant(gid)  # type: ignore[return-value]

    def get_autonomy_grant(self, grant_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._fetchone(
                "SELECT * FROM loop_autonomy_grants WHERE grant_id = ?",
                (str(grant_id),),
            )
        return self._augment_autonomy_grant(row)

    def get_latest_autonomy_grant(
        self, loop_run_id: str, *, active_only: bool = False
    ) -> dict[str, Any] | None:
        with self._lock:
            if active_only:
                row = self._fetchone(
                    "SELECT * FROM loop_autonomy_grants WHERE loop_run_id = ? AND status = 'active' "
                    "ORDER BY created_at DESC, grant_id DESC LIMIT 1",
                    (str(loop_run_id),),
                )
            else:
                row = self._fetchone(
                    "SELECT * FROM loop_autonomy_grants WHERE loop_run_id = ? "
                    "ORDER BY created_at DESC, grant_id DESC LIMIT 1",
                    (str(loop_run_id),),
                )
        return self._augment_autonomy_grant(row)

    def list_autonomy_grants(
        self, loop_run_id: str, *, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        where = ["loop_run_id = ?"]
        params: list[Any] = [str(loop_run_id)]
        if status:
            where.append("status = ?")
            params.append(str(status))
        params.append(max(1, min(int(limit or 50), 500)))
        with self._lock:
            rows = self._fetchall(
                "SELECT * FROM loop_autonomy_grants WHERE "
                + " AND ".join(where)
                + " ORDER BY created_at DESC, grant_id DESC LIMIT ?",
                params,
            )
        return [self._augment_autonomy_grant(r) or {} for r in rows]

    def update_autonomy_grant(self, grant_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one autonomy grant field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.AUTONOMY_GRANT_UPDATE_FIELDS:
                raise ValueError(f"autonomy grant field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(_canonical_json(value) if key.endswith("_json") and not isinstance(value, str) else value)
        assignments.append("updated_at = ?")
        params.extend([utc_now_iso(), str(grant_id)])
        with self._lock:
            changed = self._execute(
                f"UPDATE loop_autonomy_grants SET {', '.join(assignments)} WHERE grant_id = ?",
                params,
            )
        if changed == 0:
            raise RecordNotFoundError(f"autonomy grant not found: {grant_id}")
        return self.get_autonomy_grant(grant_id)  # type: ignore[return-value]

    # ------------------------------------------------------------------
    # R30: loop_plan_reviews
    # ------------------------------------------------------------------
    PLAN_REVIEW_UPDATE_FIELDS = {
        "plan_hash",
        "backend_id",
        "model_name",
        "status",
        "prompt_sha256",
        "report_json",
        "user_decision",
        "decision_note",
        "reviewer_kind",
        "reviewer_id",
        "reviewer_role",
        "reviewer_provider",
        "error_code",
        "error_message",
        "bundle_bytes",
        "duration_ms",
        "decided_at",
        "actor",
        "finished_at",
    }

    @staticmethod
    def _augment_plan_review(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if row is None:
            return None
        out = dict(row)
        try:
            out["report"] = json.loads(out.get("report_json") or "{}")
            if not isinstance(out["report"], dict):
                out["report"] = {}
        except Exception:
            out["report"] = {}
        return out

    def create_plan_review(
        self,
        *,
        loop_run_id: str,
        plan_hash: str = "",
        backend_id: str = "",
        model_name: str = "",
        status: str = "running",
        prompt_sha256: str = "",
        report: Mapping[str, Any] | None = None,
        reviewer_kind: str = "subagent_hub",
        reviewer_id: str = "",
        reviewer_role: str = "",
        reviewer_provider: str = "",
        bundle_bytes: int = 0,
        actor: str = "local_user",
        review_id: str | None = None,
    ) -> dict[str, Any]:
        rid = review_id or f"prev_{uuid.uuid4().hex[:16]}"
        now = utc_now_iso()
        self._execute(
            """
            INSERT INTO loop_plan_reviews (
                review_id, loop_run_id, plan_hash, backend_id, model_name, status,
                prompt_sha256, report_json, user_decision, decision_note,
                reviewer_kind, reviewer_id, reviewer_role, reviewer_provider,
                error_code, error_message, bundle_bytes, duration_ms,
                decided_at, actor, created_at, finished_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', '', ?, ?, ?, ?, '', '', ?, 0, NULL, ?, ?, NULL)
            """,
            (
                rid,
                str(loop_run_id),
                str(plan_hash or ""),
                str(backend_id or ""),
                str(model_name or ""),
                str(status or "running"),
                str(prompt_sha256 or ""),
                _canonical_json(dict(report or {})),
                str(reviewer_kind or "subagent_hub"),
                str(reviewer_id or ""),
                str(reviewer_role or ""),
                str(reviewer_provider or ""),
                int(bundle_bytes or 0),
                str(actor or "local_user"),
                now,
            ),
        )
        return self.get_plan_review(rid)  # type: ignore[return-value]

    def get_plan_review(self, review_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._fetchone(
                "SELECT * FROM loop_plan_reviews WHERE review_id = ?", (str(review_id),)
            )
        return self._augment_plan_review(row)

    def list_plan_reviews(
        self, loop_run_id: str, *, limit: int = 30
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._fetchall(
                "SELECT * FROM loop_plan_reviews WHERE loop_run_id = ? "
                "ORDER BY created_at DESC, review_id DESC LIMIT ?",
                (str(loop_run_id), max(1, min(int(limit or 30), 200))),
            )
        return [self._augment_plan_review(r) or {} for r in rows]

    def get_active_plan_review(self, loop_run_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._fetchone(
                "SELECT * FROM loop_plan_reviews WHERE loop_run_id = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (str(loop_run_id),),
            )
        return self._augment_plan_review(row)

    def update_plan_review(self, review_id: str, **fields: Any) -> dict[str, Any]:
        if not fields:
            raise ValueError("at least one plan review field must be supplied")
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in self.PLAN_REVIEW_UPDATE_FIELDS:
                raise ValueError(f"plan review field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(_canonical_json(value) if key == "report_json" and not isinstance(value, str) else value)
        params.append(str(review_id))
        with self._lock:
            changed = self._execute(
                f"UPDATE loop_plan_reviews SET {', '.join(assignments)} WHERE review_id = ?",
                params,
            )
        if changed == 0:
            raise RecordNotFoundError(f"plan review not found: {review_id}")
        return self.get_plan_review(review_id)  # type: ignore[return-value]

    def get_max_event_id(self, loop_run_id: str) -> int:
        row = self._fetchone(
            "SELECT COALESCE(MAX(event_id), 0) AS m FROM loop_events WHERE loop_run_id = ?",
            (str(loop_run_id),),
        )
        return int((row or {}).get("m") or 0)

    # ------------------------------------------------------------------
    # R31: loop_decision_points
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_decision_row(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        out = dict(row)
        try:
            payload = json.loads(out.get("payload_json") or "{}")
        except Exception:
            payload = {}
        out["payload"] = payload if isinstance(payload, dict) else {}
        out["auto_allow_recommended"] = bool(int(out.get("auto_allow_recommended") or 0))
        for key, value in out["payload"].items():
            if key not in out or out.get(key) in (None, ""):
                out[key] = value
        return out

    def replace_roadmap_decision_points(
        self,
        loop_run_id: str,
        roadmap_id: str,
        roadmap_version: int,
        points: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Persist decision_points for a roadmap version with cross-version inheritance."""
        loop_id = str(loop_run_id)
        version = int(roadmap_version)
        now = utc_now_iso()
        new_ids = {str(p.get("decision_id") or "") for p in points}
        prior = self._fetchall(
            "SELECT * FROM loop_decision_points WHERE loop_run_id = ? AND roadmap_version < ? "
            "ORDER BY roadmap_version DESC",
            (loop_id, version),
        )
        latest_prev: dict[str, dict[str, Any]] = {}
        for row in prior:
            did = str(row.get("decision_id") or "")
            if did and did not in latest_prev:
                latest_prev[did] = row
        with self._lock:
            for idx, point in enumerate(points):
                did = str(point.get("decision_id") or "")
                if not did:
                    continue
                payload_json = _canonical_json(dict(point))
                prev = latest_prev.get(did) or {}
                same_sha = bool(prev) and str(prev.get("payload_sha256") or "") == str(
                    point.get("payload_sha256") or ""
                )
                status = "pending"
                chosen = ""
                rationale = ""
                decided_by = ""
                decided_at = None
                auto_allow = 0
                grant_actor = ""
                grant_at = None
                if same_sha and str(prev.get("status") or "") in (
                    "decided",
                    "auto_recommended_applied",
                ):
                    status = str(prev.get("status"))
                    chosen = str(prev.get("chosen_option_id") or "")
                    rationale = str(prev.get("decision_rationale") or "")
                    decided_by = str(prev.get("decided_by") or "")
                    decided_at = prev.get("decided_at")
                elif same_sha and prev:
                    auto_allow = int(prev.get("auto_allow_recommended") or 0)
                    grant_actor = str(prev.get("auto_grant_actor") or "")
                    grant_at = prev.get("auto_grant_at")
                self._execute(
                    """
                    INSERT OR REPLACE INTO loop_decision_points (
                        loop_run_id, roadmap_version, decision_id, roadmap_id,
                        trigger_phase_seq, trigger_point, title, category,
                        payload_json, payload_sha256, status,
                        chosen_option_id, decision_rationale, decided_by,
                        auto_allow_recommended, auto_grant_actor, auto_grant_at,
                        decided_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        loop_id,
                        version,
                        did,
                        str(roadmap_id),
                        int(point.get("trigger_phase_seq") or 0),
                        str(point.get("trigger_point") or "before_plan_approve"),
                        str(point.get("title") or ""),
                        str(point.get("category") or "direction"),
                        payload_json,
                        str(point.get("payload_sha256") or ""),
                        status,
                        chosen,
                        rationale,
                        decided_by,
                        auto_allow,
                        grant_actor,
                        grant_at,
                        decided_at,
                        now,
                        now,
                    ),
                )
                # Supersede prior active/different-semantics entries for this decision_id.
                for old in prior:
                    if str(old.get("decision_id") or "") != did:
                        continue
                    if int(old.get("roadmap_version") or 0) == version:
                        continue
                    if str(old.get("payload_sha256") or "") != str(point.get("payload_sha256") or ""):
                        self._execute(
                            "UPDATE loop_decision_points SET status='superseded', updated_at=? "
                            "WHERE loop_run_id=? AND roadmap_version=? AND decision_id=? "
                            "AND status IN ('pending','waiting_user','decided','auto_recommended_applied')",
                            (now, loop_id, int(old.get("roadmap_version") or 0), did),
                        )
            # Decisions removed from the new roadmap are superseded if still active.
            for did, old in latest_prev.items():
                if did in new_ids:
                    continue
                self._execute(
                    "UPDATE loop_decision_points SET status='superseded', updated_at=? "
                    "WHERE loop_run_id=? AND roadmap_version=? AND decision_id=? "
                    "AND status IN ('pending','waiting_user','decided','auto_recommended_applied')",
                    (now, loop_id, int(old.get("roadmap_version") or 0), did),
                )
        return self.list_decision_points(loop_id, roadmap_version=version)

    def list_decision_points(
        self,
        loop_run_id: str,
        *,
        roadmap_version: int | None = None,
        roadmap_id: str | None = None,
        status: str | None = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["loop_run_id = ?"]
        params: list[Any] = [str(loop_run_id)]
        if roadmap_version is not None:
            clauses.append("roadmap_version = ?")
            params.append(int(roadmap_version))
        if roadmap_id:
            clauses.append("roadmap_id = ?")
            params.append(str(roadmap_id))
        if status:
            clauses.append("status = ?")
            params.append(str(status))
        if active_only:
            clauses.append("status IN ('pending','waiting_user')")
        params.append(max(1, min(int(limit or 100), 500)))
        rows = self._fetchall(
            f"SELECT * FROM loop_decision_points WHERE {' AND '.join(clauses)} "
            "ORDER BY roadmap_version DESC, trigger_phase_seq ASC, decision_id ASC LIMIT ?",
            params,
        )
        return [self._parse_decision_row(r) or {} for r in rows]

    def get_decision_point(
        self, loop_run_id: str, decision_id: str, *, roadmap_version: int | None = None
    ) -> dict[str, Any] | None:
        if roadmap_version is not None:
            row = self._fetchone(
                "SELECT * FROM loop_decision_points WHERE loop_run_id=? AND roadmap_version=? AND decision_id=?",
                (str(loop_run_id), int(roadmap_version), str(decision_id)),
            )
        else:
            row = self._fetchone(
                "SELECT * FROM loop_decision_points WHERE loop_run_id=? AND decision_id=? "
                "ORDER BY roadmap_version DESC LIMIT 1",
                (str(loop_run_id), str(decision_id)),
            )
        return self._parse_decision_row(row)

    def update_decision_point(
        self, loop_run_id: str, roadmap_version: int, decision_id: str, **fields: Any
    ) -> dict[str, Any]:
        allowed = {
            "status",
            "chosen_option_id",
            "decision_rationale",
            "decided_by",
            "auto_allow_recommended",
            "auto_grant_actor",
            "auto_grant_at",
            "decided_at",
        }
        assignments: list[str] = []
        params: list[Any] = []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"decision point field is not updatable: {key}")
            assignments.append(f"{key} = ?")
            params.append(int(bool(value)) if key == "auto_allow_recommended" else value)
        assignments.append("updated_at = ?")
        params.append(utc_now_iso())
        params.extend([str(loop_run_id), int(roadmap_version), str(decision_id)])
        changed = self._execute(
            f"UPDATE loop_decision_points SET {', '.join(assignments)} "
            "WHERE loop_run_id = ? AND roadmap_version = ? AND decision_id = ?",
            params,
        )
        if changed == 0:
            raise RecordNotFoundError(f"decision point not found: {decision_id}")
        return self.get_decision_point(
            str(loop_run_id), str(decision_id), roadmap_version=int(roadmap_version)
        ) or {}



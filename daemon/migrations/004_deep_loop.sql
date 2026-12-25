-- Migration 004 (R15 M1): deep collaboration loop state, phase orders, reports,
-- acceptances, handoff snapshots and append-only loop events.
-- Also adds per-session collaboration mode and active loop pointer.

PRAGMA foreign_keys = OFF;
BEGIN;

ALTER TABLE sessions ADD COLUMN collab_mode TEXT NOT NULL DEFAULT 'daily'
    CHECK (collab_mode IN ('daily', 'deep'));
ALTER TABLE sessions ADD COLUMN active_loop_id TEXT;

CREATE TABLE IF NOT EXISTS loop_runs (
    loop_run_id              TEXT PRIMARY KEY,
    workspace_path           TEXT NOT NULL,
    workspace_id             TEXT NOT NULL DEFAULT '',
    root_goal                TEXT NOT NULL DEFAULT '',
    status                   TEXT NOT NULL DEFAULT 'ACTIVE',
    generation               INTEGER NOT NULL DEFAULT 1,
    executor_profile_json    TEXT NOT NULL DEFAULT '{}',
    workspace_strategy       TEXT NOT NULL DEFAULT 'inplace_savepoint',
    worktree_path            TEXT,
    base_snapshot_hash       TEXT NOT NULL DEFAULT '',
    baseline_test_json       TEXT NOT NULL DEFAULT '{}',
    max_retries              INTEGER NOT NULL DEFAULT 4,
    kill_switch_override     INTEGER NOT NULL DEFAULT 0,
    advisor_session_id       TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_runs_ws_status
    ON loop_runs(workspace_path, status);
CREATE INDEX IF NOT EXISTS idx_loop_runs_session
    ON loop_runs(advisor_session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS loop_roadmaps (
    roadmap_id               TEXT PRIMARY KEY,
    loop_run_id              TEXT NOT NULL REFERENCES loop_runs(loop_run_id) ON DELETE CASCADE,
    version                  INTEGER NOT NULL,
    status                   TEXT NOT NULL DEFAULT 'draft',
    plan_json                TEXT NOT NULL DEFAULT '{}',
    plan_verdict_task_id     TEXT,
    approved_by_user         INTEGER NOT NULL DEFAULT 0,
    snapshot_hash            TEXT NOT NULL DEFAULT '',
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    UNIQUE(loop_run_id, version)
);
CREATE INDEX IF NOT EXISTS idx_loop_roadmaps_run
    ON loop_roadmaps(loop_run_id, version DESC);

CREATE TABLE IF NOT EXISTS loop_phases (
    phase_id                 TEXT PRIMARY KEY,
    loop_run_id              TEXT NOT NULL REFERENCES loop_runs(loop_run_id) ON DELETE CASCADE,
    roadmap_id               TEXT NOT NULL REFERENCES loop_roadmaps(roadmap_id) ON DELETE CASCADE,
    phase_seq                INTEGER NOT NULL,
    title                    TEXT NOT NULL DEFAULT '',
    objective                TEXT NOT NULL DEFAULT '',
    state                    TEXT NOT NULL DEFAULT 'PLANNED',
    mode_hint                TEXT NOT NULL DEFAULT 'A',
    risk_level               TEXT NOT NULL DEFAULT 'low',
    allowed_files_json       TEXT NOT NULL DEFAULT '[]',
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
    attempt_count            INTEGER NOT NULL DEFAULT 0,
    generation               INTEGER NOT NULL DEFAULT 1,
    savepoint_ref            TEXT,
    last_error_sig           TEXT,
    same_error_streak        INTEGER NOT NULL DEFAULT 0,
    review_task_id           TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    UNIQUE(roadmap_id, phase_seq)
);
CREATE INDEX IF NOT EXISTS idx_loop_phases_run_state
    ON loop_phases(loop_run_id, state);

CREATE TABLE IF NOT EXISTS loop_orders (
    order_id                 TEXT PRIMARY KEY,
    phase_id                 TEXT NOT NULL REFERENCES loop_phases(phase_id) ON DELETE CASCADE,
    loop_run_id              TEXT NOT NULL REFERENCES loop_runs(loop_run_id) ON DELETE CASCADE,
    order_version            INTEGER NOT NULL,
    mode                     TEXT NOT NULL DEFAULT 'A',
    status                   TEXT NOT NULL DEFAULT 'staged',
    order_json               TEXT NOT NULL DEFAULT '{}',
    order_sha256             TEXT NOT NULL DEFAULT '',
    expected_base_hash       TEXT NOT NULL DEFAULT '',
    validation_errors_json   TEXT NOT NULL DEFAULT '[]',
    created_by               TEXT NOT NULL DEFAULT 'gemini',
    confirmed_by_user        INTEGER NOT NULL DEFAULT 0,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    UNIQUE(phase_id, order_version)
);
CREATE INDEX IF NOT EXISTS idx_loop_orders_phase
    ON loop_orders(phase_id, order_version DESC);
CREATE INDEX IF NOT EXISTS idx_loop_orders_status
    ON loop_orders(status, updated_at DESC);

CREATE TABLE IF NOT EXISTS loop_reports (
    report_id                TEXT PRIMARY KEY,
    phase_id                 TEXT NOT NULL REFERENCES loop_phases(phase_id) ON DELETE CASCADE,
    loop_run_id              TEXT NOT NULL REFERENCES loop_runs(loop_run_id) ON DELETE CASCADE,
    order_id                 TEXT,
    attempt_no               INTEGER NOT NULL DEFAULT 1,
    status                   TEXT NOT NULL DEFAULT 'running',
    mode_used                TEXT NOT NULL DEFAULT 'A',
    pre_snapshot_hash        TEXT NOT NULL DEFAULT '',
    post_snapshot_hash       TEXT NOT NULL DEFAULT '',
    changed_files_json       TEXT NOT NULL DEFAULT '[]',
    diff_stat_json           TEXT NOT NULL DEFAULT '{}',
    l1_l2_l3_json            TEXT NOT NULL DEFAULT '{}',
    verify_exit_code         INTEGER,
    log_excerpt_redacted     TEXT NOT NULL DEFAULT '',
    diff_excerpt_redacted    TEXT NOT NULL DEFAULT '',
    error_sig                TEXT,
    same_error_streak        INTEGER NOT NULL DEFAULT 0,
    failure_reason           TEXT,
    suggested_next           TEXT,
    restored_from_savepoint  INTEGER NOT NULL DEFAULT 0,
    duration_ms              INTEGER NOT NULL DEFAULT 0,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_reports_phase_attempt
    ON loop_reports(phase_id, attempt_no DESC);
CREATE INDEX IF NOT EXISTS idx_loop_reports_run
    ON loop_reports(loop_run_id, created_at DESC);

CREATE TABLE IF NOT EXISTS loop_acceptances (
    acceptance_id            TEXT PRIMARY KEY,
    phase_id                 TEXT NOT NULL REFERENCES loop_phases(phase_id) ON DELETE CASCADE,
    report_id                TEXT,
    decision                 TEXT NOT NULL,
    diff_verdict             TEXT,
    diff_gate_task_id        TEXT,
    snapshot_hash            TEXT NOT NULL DEFAULT '',
    user_confirmed           INTEGER NOT NULL DEFAULT 0,
    reason                   TEXT NOT NULL DEFAULT '',
    decided_at               TEXT NOT NULL,
    UNIQUE(phase_id, report_id, decision)
);
CREATE INDEX IF NOT EXISTS idx_loop_acceptances_phase
    ON loop_acceptances(phase_id, decided_at DESC);

CREATE TABLE IF NOT EXISTS loop_snapshots (
    snapshot_id              TEXT PRIMARY KEY,
    loop_run_id              TEXT NOT NULL REFERENCES loop_runs(loop_run_id) ON DELETE CASCADE,
    advisor_session_id       TEXT,
    trigger_reason           TEXT NOT NULL DEFAULT 'manual',
    snapshot_json            TEXT NOT NULL DEFAULT '{}',
    base_snapshot_hash       TEXT NOT NULL DEFAULT '',
    created_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_snapshots_run_created
    ON loop_snapshots(loop_run_id, created_at DESC);

CREATE TABLE IF NOT EXISTS loop_events (
    event_id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    loop_run_id              TEXT NOT NULL REFERENCES loop_runs(loop_run_id) ON DELETE CASCADE,
    phase_id                 TEXT,
    order_id                 TEXT,
    event_type               TEXT NOT NULL,
    actor                    TEXT NOT NULL DEFAULT 'daemon',
    from_state               TEXT,
    to_state                 TEXT,
    payload_json             TEXT NOT NULL DEFAULT '{}',
    created_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_events_run_event
    ON loop_events(loop_run_id, event_id ASC);

PRAGMA user_version = 4;
COMMIT;
PRAGMA foreign_keys = ON;

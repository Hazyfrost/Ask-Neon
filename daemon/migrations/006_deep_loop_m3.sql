-- R15 M3: Semi-auto policy, blind review metadata, metrics and safe GC audit.
-- The migration runner handles ALTER TABLE ADD COLUMN idempotently for version >= 5.

ALTER TABLE loop_runs ADD COLUMN auto_policy_mode TEXT NOT NULL DEFAULT 'manual';
ALTER TABLE loop_runs ADD COLUMN auto_consecutive_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_runs ADD COLUMN total_duration_ms INTEGER NOT NULL DEFAULT 0;

ALTER TABLE loop_phases ADD COLUMN blind_review_required INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_phases ADD COLUMN blind_review_task_id TEXT NULL;
ALTER TABLE loop_phases ADD COLUMN blind_review_session_id TEXT NULL;
ALTER TABLE loop_phases ADD COLUMN cost_summary_json TEXT NOT NULL DEFAULT '{}';

ALTER TABLE loop_orders ADD COLUMN auto_approved INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_orders ADD COLUMN auto_policy_reason TEXT NULL;
ALTER TABLE loop_orders ADD COLUMN duration_ms INTEGER NOT NULL DEFAULT 0;

CREATE INDEX IF NOT EXISTS idx_loop_events_filter
    ON loop_events(loop_run_id, event_type, actor, phase_id, event_id);

CREATE TABLE IF NOT EXISTS loop_phase_metrics (
    metric_id            TEXT PRIMARY KEY,
    loop_run_id          TEXT NOT NULL,
    phase_id             TEXT NOT NULL,
    order_id             TEXT NULL,
    seed_ms              INTEGER NOT NULL DEFAULT 0,
    exec_ms              INTEGER NOT NULL DEFAULT 0,
    verify_ms            INTEGER NOT NULL DEFAULT 0,
    diff_gate_ms         INTEGER NOT NULL DEFAULT 0,
    retry_count          INTEGER NOT NULL DEFAULT 0,
    added_lines          INTEGER NOT NULL DEFAULT 0,
    deleted_lines        INTEGER NOT NULL DEFAULT 0,
    est_prompt_chars     INTEGER NOT NULL DEFAULT 0,
    created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_phase_metrics_run
    ON loop_phase_metrics(loop_run_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_loop_phase_metrics_phase
    ON loop_phase_metrics(phase_id, created_at DESC);

CREATE TABLE IF NOT EXISTS loop_gc_runs (
    gc_run_id                TEXT PRIMARY KEY,
    dry_run                  INTEGER NOT NULL DEFAULT 1,
    candidates_json          TEXT NOT NULL DEFAULT '[]',
    deleted_count            INTEGER NOT NULL DEFAULT 0,
    reclaimed_bytes          INTEGER NOT NULL DEFAULT 0,
    skipped_protected_count  INTEGER NOT NULL DEFAULT 0,
    error_summary            TEXT NOT NULL DEFAULT '[]',
    created_at               TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_gc_runs_created
    ON loop_gc_runs(created_at DESC);

PRAGMA user_version = 6;

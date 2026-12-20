-- R27/R28/R29/R30: unattended autonomy grants, isolated plan reviews,
-- and audit columns for autonomous decisions.
-- The migration runner handles ALTER TABLE ADD COLUMN idempotently for version >= 5.

CREATE TABLE IF NOT EXISTS loop_autonomy_grants (
    grant_id TEXT PRIMARY KEY,
    loop_run_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    authorized_plan_hash TEXT NOT NULL DEFAULT '',
    authorized_scope_hash TEXT NOT NULL DEFAULT '',
    keep_checkpoints_json TEXT NOT NULL DEFAULT '[]',
    max_phases INTEGER NOT NULL DEFAULT 12,
    max_retries_per_phase INTEGER NOT NULL DEFAULT 2,
    expires_at TEXT NULL,
    issued_by TEXT NOT NULL DEFAULT 'local_user',
    issued_via TEXT NOT NULL DEFAULT 'local_overlay_http',
    revoked_reason TEXT NOT NULL DEFAULT '',
    progress_json TEXT NOT NULL DEFAULT '{}',
    blocker_json TEXT NOT NULL DEFAULT '{}',
    scope_summary_json TEXT NOT NULL DEFAULT '{}',
    plan_summary_json TEXT NOT NULL DEFAULT '{}',
    superseded_by TEXT NOT NULL DEFAULT '',
    started_at TEXT NULL,
    completed_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_autonomy_grants_run
    ON loop_autonomy_grants(loop_run_id, created_at DESC);

CREATE TABLE IF NOT EXISTS loop_plan_reviews (
    review_id TEXT PRIMARY KEY,
    loop_run_id TEXT NOT NULL,
    plan_hash TEXT NOT NULL DEFAULT '',
    backend_id TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    prompt_sha256 TEXT NOT NULL DEFAULT '',
    report_json TEXT NOT NULL DEFAULT '{}',
    user_decision TEXT NOT NULL DEFAULT 'pending',
    decision_note TEXT NOT NULL DEFAULT '',
    reviewer_kind TEXT NOT NULL DEFAULT 'subagent_hub',
    reviewer_id TEXT NOT NULL DEFAULT '',
    reviewer_role TEXT NOT NULL DEFAULT '',
    reviewer_provider TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    bundle_bytes INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    decided_at TEXT NULL,
    actor TEXT NOT NULL DEFAULT 'local_user',
    created_at TEXT NOT NULL,
    finished_at TEXT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_plan_reviews_run
    ON loop_plan_reviews(loop_run_id, created_at DESC);

ALTER TABLE loop_orders ADD COLUMN auth_source TEXT NOT NULL DEFAULT 'user';
ALTER TABLE loop_orders ADD COLUMN auth_grant_id TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_acceptances ADD COLUMN auth_source TEXT NOT NULL DEFAULT 'user';
ALTER TABLE loop_acceptances ADD COLUMN auth_grant_id TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_acceptances ADD COLUMN actor TEXT NOT NULL DEFAULT 'local_user';

PRAGMA user_version = 8;

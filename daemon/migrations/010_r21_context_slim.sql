-- R21: context-slimming state ledgers, archives, pull cache and phase tracking.
CREATE TABLE IF NOT EXISTS loop_state_ledgers (
    loop_run_id TEXT PRIMARY KEY,
    ledger_version INTEGER NOT NULL DEFAULT 1,
    ledger_json TEXT NOT NULL DEFAULT '{}',
    est_tokens INTEGER NOT NULL DEFAULT 0,
    last_phase_id TEXT NOT NULL DEFAULT '',
    last_snapshot_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS loop_context_archives (
    archive_id TEXT PRIMARY KEY,
    loop_run_id TEXT NOT NULL,
    phase_id TEXT NOT NULL DEFAULT '',
    review_round INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'review_raw',
    content_path_or_blob TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    byte_size INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lca_phase_kind
    ON loop_context_archives(phase_id, review_round, kind);
CREATE INDEX IF NOT EXISTS idx_lca_run_created
    ON loop_context_archives(loop_run_id, created_at);

CREATE TABLE IF NOT EXISTS loop_review_pulls (
    pull_id TEXT PRIMARY KEY,
    gate_task_id TEXT NOT NULL,
    phase_id TEXT NOT NULL DEFAULT '',
    pull_round INTEGER NOT NULL DEFAULT 0,
    request_key TEXT NOT NULL,
    paths_json TEXT NOT NULL DEFAULT '[]',
    lines_returned INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'returned',
    created_at TEXT NOT NULL,
    UNIQUE(gate_task_id, request_key)
);
CREATE INDEX IF NOT EXISTS idx_lrp_task_round
    ON loop_review_pulls(gate_task_id, pull_round);

CREATE TABLE IF NOT EXISTS loop_repo_map_cache (
    cache_key TEXT PRIMARY KEY,
    extractor TEXT NOT NULL DEFAULT '',
    skeleton_text TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

ALTER TABLE loop_phases ADD COLUMN batch_group_id TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_phases ADD COLUMN review_round INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_phases ADD COLUMN pre_gate_status TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_phases ADD COLUMN active_review_slot_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_phases ADD COLUMN sealed_summary TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_phases ADD COLUMN needs_session_rotate INTEGER NOT NULL DEFAULT 0;

PRAGMA user_version = 10;

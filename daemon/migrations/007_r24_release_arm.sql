-- R24: combined approve-and-release one-time release arm on loop_roadmaps.
-- The migration runner handles ALTER TABLE ADD COLUMN idempotently for version >= 5.

ALTER TABLE loop_roadmaps ADD COLUMN release_armed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_roadmaps ADD COLUMN armed_phase_id TEXT NULL;
ALTER TABLE loop_roadmaps ADD COLUMN armed_roadmap_version INTEGER NULL;
ALTER TABLE loop_roadmaps ADD COLUMN armed_scope_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_roadmaps ADD COLUMN armed_idempotency_key TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_roadmaps ADD COLUMN armed_at TEXT NULL;
ALTER TABLE loop_roadmaps ADD COLUMN armed_expires_at TEXT NULL;
ALTER TABLE loop_roadmaps ADD COLUMN armed_risk_level TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_roadmaps ADD COLUMN armed_allowed_files_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE loop_roadmaps ADD COLUMN armed_base_scope_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE loop_roadmaps ADD COLUMN armed_result_json TEXT NOT NULL DEFAULT '{}';

CREATE TABLE IF NOT EXISTS loop_phase_grants (
    grant_id TEXT PRIMARY KEY,
    loop_run_id TEXT NOT NULL,
    roadmap_id TEXT NOT NULL,
    phase_id TEXT NOT NULL,
    phase_seq INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ACTIVE',
    source TEXT NOT NULL DEFAULT 'antigravity_conversation',
    actor TEXT NOT NULL DEFAULT 'conversation_agent',
    summary TEXT NOT NULL DEFAULT '',
    allowed_actions_json TEXT NOT NULL DEFAULT '[]',
    user_confirmed INTEGER NOT NULL DEFAULT 1,
    granted_at TEXT NOT NULL,
    granted_by_session TEXT NULL,
    consumed_at TEXT NULL,
    revoked_at TEXT NULL,
    revoked_reason TEXT NOT NULL DEFAULT '',
    audit_json TEXT NOT NULL DEFAULT '{}'
);

PRAGMA user_version = 7;

-- Migration 002 (R6): auto-handoff state machine and extended auto_submit_mode

PRAGMA foreign_keys = OFF;
BEGIN;

CREATE TABLE sessions_r6 (
    advisor_session_id   TEXT PRIMARY KEY,
    ag_session_id        TEXT NOT NULL UNIQUE,
    workspace_id         TEXT NOT NULL,
    workspace_path       TEXT NOT NULL,
    title                TEXT NOT NULL DEFAULT '未命名会话',
    gemini_chat_url      TEXT,
    parent_ag_session_id TEXT,
    fork_snapshot_id     TEXT,
    current_generation   INTEGER NOT NULL DEFAULT 1,
    auto_submit_mode     TEXT NOT NULL DEFAULT 'safe_auto' CHECK (auto_submit_mode IN ('off','safe_auto','full_auto','auto','key_only','paused')),
    observed_exec_state  TEXT NOT NULL DEFAULT 'IDLE',
    version              INTEGER NOT NULL DEFAULT 1,
    archived_at          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

INSERT INTO sessions_r6 (
    advisor_session_id, ag_session_id, workspace_id, workspace_path, title,
    gemini_chat_url, parent_ag_session_id, fork_snapshot_id, current_generation,
    auto_submit_mode, observed_exec_state, version, archived_at, created_at, updated_at
)
SELECT
    advisor_session_id, ag_session_id, workspace_id, workspace_path, title,
    gemini_chat_url, parent_ag_session_id, fork_snapshot_id, current_generation,
    auto_submit_mode, observed_exec_state, version, archived_at, created_at, updated_at
FROM sessions;

DROP TABLE sessions;
ALTER TABLE sessions_r6 RENAME TO sessions;
CREATE INDEX IF NOT EXISTS idx_sessions_ws ON sessions(workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS handoff_tasks (
    handoff_id           TEXT PRIMARY KEY,
    task_id              TEXT NOT NULL,
    advisor_session_id   TEXT NOT NULL REFERENCES sessions(advisor_session_id),
    workspace_id         TEXT NOT NULL,
    ag_session_id        TEXT NOT NULL,
    trigger_type         TEXT NOT NULL DEFAULT 'hook',
    stage                TEXT NOT NULL DEFAULT 'review',
    snapshot_hash        TEXT NOT NULL,
    generation           INTEGER NOT NULL DEFAULT 1,
    idempotency_key      TEXT NOT NULL UNIQUE,
    state                TEXT NOT NULL CHECK (state IN (
                             'PENDING_DEBOUNCE','PACKAGING','QUEUED','DISPATCHED','SUBMITTED',
                             'GEMINI_READING','VERDICT_SUBMITTED','DELIVERED_TO_AG',
                             'SUPERSEDED','RETRY_WAIT','NEEDS_MANUAL','BLOCKED_BY_KILL_SWITCH'
                         )),
    auto_round_count     INTEGER NOT NULL DEFAULT 0,
    dispatch_attempts    INTEGER NOT NULL DEFAULT 0,
    max_attempts         INTEGER NOT NULL DEFAULT 3,
    reason               TEXT,
    last_error           TEXT,
    dispatch_ack_json    TEXT,
    package_cache_json   TEXT,
    package_cached_at    TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    dispatched_at        TEXT,
    submitted_at         TEXT,
    completed_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_handoff_session ON handoff_tasks(advisor_session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_handoff_task ON handoff_tasks(task_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_handoff_state ON handoff_tasks(state, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_handoff_idem ON handoff_tasks(idempotency_key);

PRAGMA user_version = 2;
COMMIT;
PRAGMA foreign_keys = ON;

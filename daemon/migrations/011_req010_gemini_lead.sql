-- REQ-010: Gemini-lead (BOSS) directive bridge state, reports, boss facts and lead scopes.
PRAGMA foreign_keys = OFF;

-- Extend sessions.collab_mode CHECK constraint to allow the third mode: gemini_lead.
CREATE TABLE sessions_r40 (
    advisor_session_id   TEXT PRIMARY KEY,
    ag_session_id        TEXT NOT NULL UNIQUE,
    workspace_id         TEXT NOT NULL,
    workspace_path       TEXT NOT NULL,
    title                TEXT NOT NULL DEFAULT '未命名会话',
    gemini_chat_url      TEXT,
    parent_ag_session_id TEXT,
    fork_snapshot_id     TEXT,
    current_generation   INTEGER NOT NULL DEFAULT 1,
    auto_submit_mode     TEXT NOT NULL DEFAULT 'safe_auto'
        CHECK (auto_submit_mode IN ('off','safe_auto','full_auto','auto','key_only','paused')),
    observed_exec_state  TEXT NOT NULL DEFAULT 'IDLE',
    version              INTEGER NOT NULL DEFAULT 1,
    archived_at          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    session_nonce        TEXT NOT NULL DEFAULT '',
    gemini_chat_id       TEXT,
    chat_binding_state   TEXT NOT NULL DEFAULT 'unbound'
        CHECK (chat_binding_state IN ('unbound', 'bound', 'broken_404')),
    preferred_model      TEXT,
    preferred_thinking   TEXT,
    history_epoch        INTEGER NOT NULL DEFAULT 1,
    collab_mode          TEXT NOT NULL DEFAULT 'daily'
        CHECK (collab_mode IN ('daily', 'deep', 'gemini_lead')),
    active_loop_id       TEXT
);

INSERT INTO sessions_r40 (
    advisor_session_id, ag_session_id, workspace_id, workspace_path, title,
    gemini_chat_url, parent_ag_session_id, fork_snapshot_id, current_generation,
    auto_submit_mode, observed_exec_state, version, archived_at, created_at, updated_at,
    session_nonce, gemini_chat_id, chat_binding_state, preferred_model, preferred_thinking,
    history_epoch, collab_mode, active_loop_id
)
SELECT
    advisor_session_id, ag_session_id, workspace_id, workspace_path, title,
    gemini_chat_url, parent_ag_session_id, fork_snapshot_id, current_generation,
    auto_submit_mode, observed_exec_state, version, archived_at, created_at, updated_at,
    session_nonce, gemini_chat_id, chat_binding_state, preferred_model, preferred_thinking,
    history_epoch, collab_mode, active_loop_id
FROM sessions;

DROP TABLE sessions;
ALTER TABLE sessions_r40 RENAME TO sessions;
CREATE INDEX IF NOT EXISTS idx_sessions_ws ON sessions(workspace_id, updated_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_nonce ON sessions(session_nonce);
CREATE INDEX IF NOT EXISTS idx_sessions_chat_id ON sessions(gemini_chat_id);

CREATE TABLE IF NOT EXISTS advisor_directives (
    directive_id TEXT PRIMARY KEY,
    chain_id TEXT NOT NULL DEFAULT '',
    hop_count INTEGER NOT NULL DEFAULT 1,
    max_hops INTEGER NOT NULL DEFAULT 3,
    status TEXT NOT NULL DEFAULT 'PENDING_LOCAL_CONFIRMATION',
    workspace_id TEXT NOT NULL,
    workspace_path TEXT NOT NULL,
    advisor_session_id TEXT NOT NULL DEFAULT '',
    ag_session_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'task_packet',
    permission_mode TEXT NOT NULL DEFAULT 'plan',
    allow_shell INTEGER NOT NULL DEFAULT 0,
    objective TEXT NOT NULL DEFAULT '',
    acceptance_criteria_json TEXT NOT NULL DEFAULT '[]',
    write_domain TEXT NOT NULL DEFAULT '.',
    allowed_paths_json TEXT NOT NULL DEFAULT '[]',
    target_driver TEXT NOT NULL DEFAULT 'api_agent',
    budget_json TEXT NOT NULL DEFAULT '{}',
    snapshot_hash TEXT NOT NULL DEFAULT '',
    origin_surface TEXT NOT NULL DEFAULT 'remote_mcp',
    confirmed_by_user INTEGER NOT NULL DEFAULT 0,
    confirmed_at TEXT NOT NULL DEFAULT '',
    rejected_at TEXT NOT NULL DEFAULT '',
    reject_reason TEXT NOT NULL DEFAULT '',
    claimed_at TEXT NOT NULL DEFAULT '',
    claimed_by TEXT NOT NULL DEFAULT '',
    terminal_at TEXT NOT NULL DEFAULT '',
    report_status TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_advisor_directives_workspace_status
    ON advisor_directives(workspace_id, status, expires_at);
CREATE INDEX IF NOT EXISTS idx_advisor_directives_session_status
    ON advisor_directives(advisor_session_id, status, expires_at);

CREATE TABLE IF NOT EXISTS advisor_directive_reports (
    report_id TEXT PRIMARY KEY,
    directive_id TEXT NOT NULL,
    status TEXT NOT NULL,
    code TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    modified_paths_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_advisor_reports_directive
    ON advisor_directive_reports(directive_id, created_at);

CREATE TABLE IF NOT EXISTS advisor_boss_facts (
    facts_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    advisor_session_id TEXT NOT NULL DEFAULT '',
    facts_sha256 TEXT NOT NULL DEFAULT '',
    facts_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_advisor_facts_workspace
    ON advisor_boss_facts(workspace_id, created_at);
CREATE INDEX IF NOT EXISTS idx_advisor_facts_expires
    ON advisor_boss_facts(expires_at);

CREATE TABLE IF NOT EXISTS advisor_lead_sessions (
    advisor_session_id TEXT PRIMARY KEY,
    ag_session_id TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    parent_advisor_session_id TEXT NOT NULL DEFAULT '',
    session_ids_json TEXT NOT NULL DEFAULT '[]',
    previous_architecture_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active',
    hub_connected INTEGER NOT NULL DEFAULT 0,
    entered_at TEXT NOT NULL,
    exited_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_advisor_lead_workspace
    ON advisor_lead_sessions(workspace_id, status);
CREATE INDEX IF NOT EXISTS idx_advisor_lead_ag
    ON advisor_lead_sessions(ag_session_id, status);

PRAGMA user_version = 11;
PRAGMA foreign_keys = ON;

-- R43/R44: session-scoped numbered memory and Gemini-as-lead controlled commands.
CREATE TABLE IF NOT EXISTS memory_sessions (
    session_code TEXT PRIMARY KEY,
    advisor_session_id TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    topic TEXT NOT NULL DEFAULT '',
    next_doc_seq INTEGER NOT NULL DEFAULT 1,
    manifest_rel_path TEXT NOT NULL DEFAULT '',
    summary_rel_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_memory_sessions_ws ON memory_sessions(workspace_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS memory_docs (
    doc_id TEXT PRIMARY KEY,
    session_code TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('req','files','idea','plan','exec','decision')),
    title TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft','active','superseded','archived')),
    summary TEXT NOT NULL DEFAULT '',
    rel_path TEXT NOT NULL,
    sha256 TEXT NOT NULL DEFAULT '',
    byte_size INTEGER NOT NULL DEFAULT 0,
    line_count INTEGER NOT NULL DEFAULT 0,
    est_tokens INTEGER NOT NULL DEFAULT 0,
    refs_json TEXT NOT NULL DEFAULT '[]',
    superseded_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_memory_docs_session ON memory_docs(session_code, kind, status);
CREATE INDEX IF NOT EXISTS idx_memory_docs_ws ON memory_docs(workspace_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS lead_commands (
    command_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    advisor_session_id TEXT NOT NULL DEFAULT '',
    ag_session_id TEXT NOT NULL DEFAULT '',
    session_nonce TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL,
    gemini_chat_id TEXT NOT NULL DEFAULT '',
    command_kind TEXT NOT NULL,
    permission_tier TEXT NOT NULL DEFAULT 'T0' CHECK (permission_tier IN ('T0','T1','T2','T3')),
    status TEXT NOT NULL DEFAULT 'RECEIVED',
    summary TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    user_confirmed INTEGER NOT NULL DEFAULT 0,
    auth_source TEXT NOT NULL DEFAULT '',
    result_json TEXT NOT NULL DEFAULT '{}',
    error_code TEXT NOT NULL DEFAULT '',
    exec_memory_doc_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_lead_commands_ws_status ON lead_commands(workspace_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_lead_commands_session ON lead_commands(advisor_session_id, created_at DESC);

CREATE TABLE IF NOT EXISTS lead_command_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    command_id TEXT NOT NULL,
    from_status TEXT NOT NULL DEFAULT '',
    to_status TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_lead_command_events_cmd ON lead_command_events(command_id, event_id);

PRAGMA user_version = 12;

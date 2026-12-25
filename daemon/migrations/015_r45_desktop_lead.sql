-- R45: Gemini desktop lead workspace bindings, local approvals and file-op audit.
CREATE TABLE IF NOT EXISTS session_workspace_bindings (
    binding_id TEXT PRIMARY KEY,
    advisor_session_id TEXT NOT NULL DEFAULT '',
    ag_session_id TEXT NOT NULL DEFAULT '',
    workspace_id TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL,
    project_root TEXT NOT NULL DEFAULT '',
    binding_state TEXT NOT NULL DEFAULT 'active',
    active_writer TEXT NOT NULL DEFAULT 'none',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_bindings_ws ON session_workspace_bindings(workspace_id, binding_state, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_bindings_session ON session_workspace_bindings(advisor_session_id, binding_state);

CREATE TABLE IF NOT EXISTS desktop_approvals (
    approval_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    advisor_session_id TEXT NOT NULL DEFAULT '',
    ag_session_id TEXT NOT NULL DEFAULT '',
    op_type TEXT NOT NULL,
    op_tier TEXT NOT NULL DEFAULT 'T1',
    status TEXT NOT NULL DEFAULT 'PENDING_LOCAL_APPROVAL',
    request_json TEXT NOT NULL DEFAULT '{}',
    preview_json TEXT NOT NULL DEFAULT '{}',
    decision_note TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_desktop_approvals_status ON desktop_approvals(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_desktop_approvals_ws ON desktop_approvals(workspace_id, created_at DESC);

CREATE TABLE IF NOT EXISTS workspace_file_ops (
    op_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL,
    advisor_session_id TEXT NOT NULL DEFAULT '',
    ag_session_id TEXT NOT NULL DEFAULT '',
    op_kind TEXT NOT NULL,
    rel_paths_json TEXT NOT NULL DEFAULT '[]',
    before_sha256 TEXT NOT NULL DEFAULT '',
    after_sha256 TEXT NOT NULL DEFAULT '',
    diff_stat TEXT NOT NULL DEFAULT '',
    savepoint_dir TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_workspace_file_ops_ws ON workspace_file_ops(workspace_id, created_at DESC);

PRAGMA user_version = 15;

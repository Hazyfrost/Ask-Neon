-- R46: native Antigravity subagent ledger compatibility, execution metadata and turbo grants.
-- Rebuild the R47 ledger to allow external_mid / antigravity_native billing domains
-- while keeping every legacy R47 column intact.
CREATE TABLE IF NOT EXISTS harness_execution_ledger_r46 (
    ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL,
    analysis_id TEXT NOT NULL DEFAULT '',
    binding_id TEXT NOT NULL DEFAULT '',
    lead_command_id TEXT NOT NULL DEFAULT '',
    task_kind TEXT NOT NULL DEFAULT 'file_analysis_offload',
    billing_domain TEXT NOT NULL,
    provider_id TEXT NOT NULL DEFAULT '',
    worker_id TEXT NOT NULL DEFAULT '',
    model_slug TEXT NOT NULL DEFAULT '',
    chunk_count INTEGER NOT NULL DEFAULT 0,
    input_bytes_redacted INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    est_cost_usd REAL NOT NULL DEFAULT 0.0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    citation_verify_pass_rate REAL NOT NULL DEFAULT 0.0,
    cache_hit INTEGER NOT NULL DEFAULT 0,
    report_doc_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    actor_role TEXT NOT NULL DEFAULT '',
    harness_task_id TEXT NOT NULL DEFAULT '',
    tier TEXT NOT NULL DEFAULT '',
    exit_code INTEGER,
    token_usage_json TEXT NOT NULL DEFAULT '{}',
    receipt_sha256 TEXT NOT NULL DEFAULT '',
    fallback_from TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
INSERT OR IGNORE INTO harness_execution_ledger_r46 (
    ledger_id, workspace_id, analysis_id, binding_id, lead_command_id, task_kind,
    billing_domain, provider_id, worker_id, model_slug, chunk_count, input_bytes_redacted,
    tokens_in, tokens_out, est_cost_usd, duration_ms, citation_verify_pass_rate,
    cache_hit, report_doc_id, status, created_at
)
SELECT
    ledger_id, workspace_id, analysis_id, binding_id, lead_command_id, task_kind,
    billing_domain, provider_id, worker_id, model_slug, chunk_count, input_bytes_redacted,
    tokens_in, tokens_out, est_cost_usd, duration_ms, citation_verify_pass_rate,
    cache_hit, report_doc_id, status, created_at
FROM harness_execution_ledger;
DROP TABLE harness_execution_ledger;
ALTER TABLE harness_execution_ledger_r46 RENAME TO harness_execution_ledger;
CREATE INDEX IF NOT EXISTS idx_harness_ledger_ws ON harness_execution_ledger(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_harness_ledger_analysis ON harness_execution_ledger(analysis_id);
CREATE INDEX IF NOT EXISTS idx_harness_ledger_domain ON harness_execution_ledger(billing_domain, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_harness_ledger_receipt ON harness_execution_ledger(receipt_sha256);

CREATE TABLE IF NOT EXISTS turbo_grants (
    grant_id TEXT PRIMARY KEY,
    workspace_id TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'task',
    max_ttl_min INTEGER NOT NULL DEFAULT 20,
    granted_by TEXT NOT NULL DEFAULT 'local_user',
    reason TEXT NOT NULL DEFAULT '',
    revoked_at TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turbo_grants_ws ON turbo_grants(workspace_id, expires_at DESC);

PRAGMA user_version = 14;

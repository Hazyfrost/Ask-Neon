-- R47: harness execution ledger for read-only file analysis offload.
CREATE TABLE IF NOT EXISTS harness_execution_ledger (
    ledger_id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL,
    analysis_id TEXT NOT NULL DEFAULT '',
    binding_id TEXT NOT NULL DEFAULT '',
    lead_command_id TEXT NOT NULL DEFAULT '',
    task_kind TEXT NOT NULL DEFAULT 'file_analysis_offload',
    billing_domain TEXT NOT NULL CHECK (billing_domain IN ('external_free', 'external_cheap')),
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
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_harness_ledger_ws ON harness_execution_ledger(workspace_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_harness_ledger_analysis ON harness_execution_ledger(analysis_id);

PRAGMA user_version = 13;

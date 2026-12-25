-- R15 M2: Shadow sandbox, Mode B, L3 baseline diff, escalation bundles, Tier-1 probe cache.
-- The migration runner handles ALTER TABLE ADD COLUMN idempotently for version >= 5.

ALTER TABLE loop_runs ADD COLUMN mode_b_enabled INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_runs ADD COLUMN active_shadow_id TEXT NULL;
ALTER TABLE loop_runs ADD COLUMN baseline_snapshot_hash TEXT NULL;

ALTER TABLE loop_phases ADD COLUMN shadow_id TEXT NULL;
ALTER TABLE loop_phases ADD COLUMN escalation_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE loop_phases ADD COLUMN l3_status TEXT NULL;

ALTER TABLE loop_orders ADD COLUMN recovery_of_order_id TEXT NULL;
ALTER TABLE loop_orders ADD COLUMN streak_reset_by TEXT NULL;
ALTER TABLE loop_orders ADD COLUMN runner_profile_id TEXT NULL;
ALTER TABLE loop_orders ADD COLUMN max_tool_steps INTEGER NULL;
ALTER TABLE loop_orders ADD COLUMN max_duration_s INTEGER NULL;

CREATE TABLE IF NOT EXISTS loop_shadows (
  shadow_id TEXT PRIMARY KEY,
  loop_run_id TEXT NOT NULL,
  phase_id TEXT NOT NULL,
  shadow_path TEXT NOT NULL,
  base_snapshot_hash TEXT NOT NULL,
  main_tree_digest TEXT NOT NULL,
  manifest_path TEXT NOT NULL,
  status TEXT NOT NULL,
  file_count INTEGER NOT NULL DEFAULT 0,
  total_bytes INTEGER NOT NULL DEFAULT 0,
  excluded_summary_json TEXT NOT NULL DEFAULT '{}',
  conflict_artifact_path TEXT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_shadows_run_status ON loop_shadows(loop_run_id, status);

CREATE TABLE IF NOT EXISTS loop_baseline_suites (
  baseline_id TEXT PRIMARY KEY,
  workspace_path TEXT NOT NULL,
  snapshot_hash TEXT NOT NULL,
  suite_id TEXT NOT NULL,
  interpreter_sig TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  collected_count INTEGER NOT NULL,
  executed_count INTEGER NOT NULL,
  exit_code INTEGER NOT NULL,
  failed_keys_json TEXT NOT NULL,
  passed_keys_json TEXT NOT NULL,
  duration_ms INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(workspace_path, snapshot_hash, suite_id, interpreter_sig, config_hash)
);

CREATE TABLE IF NOT EXISTS loop_escalation_bundles (
  bundle_id TEXT PRIMARY KEY,
  loop_run_id TEXT NOT NULL,
  phase_id TEXT NOT NULL,
  gate_task_id TEXT NULL,
  trigger_reason TEXT NOT NULL,
  error_sig TEXT NULL,
  bundle_json TEXT NOT NULL,
  resolution_action TEXT NULL,
  resolved_by_order_id TEXT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_loop_escalation_phase ON loop_escalation_bundles(phase_id, created_at DESC);

CREATE TABLE IF NOT EXISTS loop_capability_cache (
  profile_hash TEXT PRIMARY KEY,
  executor_tier TEXT NOT NULL,
  probe_json TEXT NOT NULL,
  created_at TEXT NOT NULL
);

PRAGMA user_version = 5;

-- R31: Gemini major decision points declared per roadmap version.
CREATE TABLE IF NOT EXISTS loop_decision_points (
    loop_run_id TEXT NOT NULL,
    roadmap_version INTEGER NOT NULL,
    decision_id TEXT NOT NULL,
    roadmap_id TEXT NOT NULL DEFAULT '',
    trigger_phase_seq INTEGER NOT NULL DEFAULT 0,
    trigger_point TEXT NOT NULL DEFAULT 'before_plan_approve',
    title TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'direction',
    payload_json TEXT NOT NULL DEFAULT '{}',
    payload_sha256 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    chosen_option_id TEXT NOT NULL DEFAULT '',
    decision_rationale TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL DEFAULT '',
    auto_allow_recommended INTEGER NOT NULL DEFAULT 0,
    auto_grant_actor TEXT NOT NULL DEFAULT '',
    auto_grant_at TEXT NULL,
    decided_at TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (loop_run_id, roadmap_version, decision_id)
);
CREATE INDEX IF NOT EXISTS idx_dp_run_status
    ON loop_decision_points(loop_run_id, status, trigger_phase_seq);
CREATE INDEX IF NOT EXISTS idx_dp_roadmap
    ON loop_decision_points(loop_run_id, roadmap_id, decision_id);

PRAGMA user_version = 9;

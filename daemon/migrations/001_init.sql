PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

-- 1. 会话绑定表：AG Session <-> 顾问会话 + Gemini 网页对话 URL 映射
CREATE TABLE IF NOT EXISTS sessions (
    advisor_session_id   TEXT PRIMARY KEY,
    ag_session_id        TEXT NOT NULL UNIQUE,
    workspace_id         TEXT NOT NULL,
    workspace_path       TEXT NOT NULL,
    title                TEXT NOT NULL DEFAULT '未命名会话',
    gemini_chat_url      TEXT,
    parent_ag_session_id TEXT,
    fork_snapshot_id     TEXT,
    current_generation   INTEGER NOT NULL DEFAULT 1,
    auto_submit_mode     TEXT NOT NULL DEFAULT 'key_only' CHECK (auto_submit_mode IN ('auto','key_only','paused')),
    observed_exec_state  TEXT NOT NULL DEFAULT 'IDLE',
    version              INTEGER NOT NULL DEFAULT 1,
    archived_at          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_ws ON sessions(workspace_id, updated_at DESC);

-- 2. 审阅任务收发箱（支持幂等去重、快照绑定、防跨代污染）
CREATE TABLE IF NOT EXISTS tasks (
    task_id              TEXT PRIMARY KEY,
    advisor_session_id   TEXT NOT NULL REFERENCES sessions(advisor_session_id),
    workspace_id         TEXT NOT NULL,
    ag_session_id        TEXT NOT NULL,
    execution_id         TEXT NOT NULL,
    event_id             TEXT NOT NULL,
    step_seq             INTEGER NOT NULL DEFAULT 0,
    generation           INTEGER NOT NULL,
    trigger_type         TEXT NOT NULL CHECK (trigger_type IN ('mcp','hook','manual')),
    stage                TEXT NOT NULL,
    review_state         TEXT NOT NULL CHECK (review_state IN (
                             'PENDING_TRIGGER','GEMINI_READING','READY','STALE','CANCELLED','ERROR'
                         )),
    intent               TEXT NOT NULL DEFAULT '',
    question             TEXT NOT NULL DEFAULT '',
    snapshot_hash        TEXT NOT NULL,
    input_manifest_json  TEXT NOT NULL DEFAULT '{}',
    verdict              TEXT CHECK (verdict IN ('PASS','WARN','BLOCK','STALE','ERROR')),
    verdict_json         TEXT,
    user_confirmed       INTEGER NOT NULL DEFAULT 0,
    error_msg            TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    UNIQUE(workspace_id, ag_session_id, execution_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_tasks_session_gen ON tasks(advisor_session_id, generation, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_cache ON tasks(workspace_id, snapshot_hash, stage, verdict);

-- 3. 详细过程审计日志（管理台与悬浮球审计视图数据源）
CREATE TABLE IF NOT EXISTS process_logs (
    log_id             INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id       TEXT NOT NULL,
    advisor_session_id TEXT REFERENCES sessions(advisor_session_id),
    task_id            TEXT REFERENCES tasks(task_id),
    log_type           TEXT NOT NULL CHECK (log_type IN (
                           'ag_input','file_read','remote_call','ignored_event','stale_check','auth_event','timing'
                       )),
    title              TEXT NOT NULL,
    detail_json        TEXT NOT NULL,
    duration_ms        INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_time ON process_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_logs_task ON process_logs(task_id, log_id ASC);

-- 4. Fork 6 要素结构化交接快照表
CREATE TABLE IF NOT EXISTS fork_snapshots (
    snapshot_id             TEXT PRIMARY KEY,
    workspace_id            TEXT NOT NULL,
    source_ag_session_id    TEXT NOT NULL,
    target_ag_session_id    TEXT,
    inherited_payload_json  TEXT NOT NULL, -- 固定包含 6 要素 JSON
    source_type             TEXT NOT NULL CHECK (source_type IN ('gemini_curated','local_fallback')),
    created_at              TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fork_source ON fork_snapshots(workspace_id, source_ag_session_id, created_at DESC);

-- 5. 跨端共享项目备忘录（借鉴 local_memory，过滤临时噪音，辅助 Fork 兜底）
CREATE TABLE IF NOT EXISTS project_memory (
    mem_id        TEXT PRIMARY KEY,
    workspace_id  TEXT NOT NULL,
    category      TEXT NOT NULL CHECK (category IN ('constraint','decision','pitfall','glossary')),
    title         TEXT NOT NULL,
    content       TEXT NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('ag','gemini','user')),
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memory_ws ON project_memory(workspace_id, active, category);

-- 6. 粗粒度事件日志表（用于悬浮球 WS 断线后按 seq 无损追赶）
CREATE TABLE IF NOT EXISTS event_journal (
    seq                 INTEGER PRIMARY KEY AUTOINCREMENT,
    boot_id             TEXT NOT NULL,
    workspace_id        TEXT,
    advisor_session_id  TEXT,
    event_type          TEXT NOT NULL,
    payload_json        TEXT NOT NULL,
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_journal_boot_seq ON event_journal(boot_id, seq);

PRAGMA user_version = 1;

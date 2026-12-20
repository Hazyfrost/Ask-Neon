-- Migration 003 (R16/R17/R18): per-session identity tuple, durable turn queue,
-- persisted overlay session messages and daemon metadata.

PRAGMA foreign_keys = OFF;
BEGIN;

ALTER TABLE sessions ADD COLUMN session_nonce TEXT NOT NULL DEFAULT '';
ALTER TABLE sessions ADD COLUMN gemini_chat_id TEXT;
ALTER TABLE sessions ADD COLUMN chat_binding_state TEXT NOT NULL DEFAULT 'unbound'
    CHECK (chat_binding_state IN ('unbound', 'bound', 'broken_404'));
ALTER TABLE sessions ADD COLUMN preferred_model TEXT;
ALTER TABLE sessions ADD COLUMN preferred_thinking TEXT;
ALTER TABLE sessions ADD COLUMN history_epoch INTEGER NOT NULL DEFAULT 1;

UPDATE sessions
SET session_nonce = lower(hex(randomblob(5)))
WHERE session_nonce IS NULL OR session_nonce = '';

UPDATE sessions
SET gemini_chat_id = substr(
        gemini_chat_url,
        instr(gemini_chat_url, '/app/') + 5
    )
WHERE gemini_chat_id IS NULL
  AND gemini_chat_url IS NOT NULL
  AND instr(gemini_chat_url, '/app/') > 0;

UPDATE sessions
SET gemini_chat_id = substr(gemini_chat_id, 1, instr(gemini_chat_id || '/', '/') - 1)
WHERE gemini_chat_id LIKE '%/%';

UPDATE sessions
SET gemini_chat_id = substr(gemini_chat_id, 1, instr(gemini_chat_id || '?', '?') - 1)
WHERE gemini_chat_id LIKE '%?%';

UPDATE sessions
SET gemini_chat_id = substr(gemini_chat_id, 1, instr(gemini_chat_id || '#', '#') - 1)
WHERE gemini_chat_id LIKE '%#%';

UPDATE sessions
SET gemini_chat_id = NULL
WHERE gemini_chat_id = '';

UPDATE sessions
SET chat_binding_state = 'bound'
WHERE gemini_chat_id IS NOT NULL AND gemini_chat_id != '';

UPDATE sessions
SET chat_binding_state = 'unbound'
WHERE gemini_chat_id IS NULL OR gemini_chat_id = '';

CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_nonce ON sessions(session_nonce);
CREATE INDEX IF NOT EXISTS idx_sessions_chat_id ON sessions(gemini_chat_id);

CREATE TABLE IF NOT EXISTS session_messages (
    message_id          TEXT PRIMARY KEY,
    advisor_session_id  TEXT NOT NULL REFERENCES sessions(advisor_session_id) ON DELETE CASCADE,
    turn_id             TEXT,
    request_id          TEXT,
    role                TEXT NOT NULL,
    kind                TEXT NOT NULL DEFAULT 'chat',
    content             TEXT NOT NULL DEFAULT '',
    thinking            TEXT NOT NULL DEFAULT '',
    attachments_json    TEXT NOT NULL DEFAULT '[]',
    model               TEXT,
    thinking_level      TEXT,
    status              TEXT NOT NULL DEFAULT 'complete',
    event_seq           INTEGER NOT NULL DEFAULT 0,
    retry_of_turn_id    TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE(advisor_session_id, request_id, role)
);
CREATE INDEX IF NOT EXISTS idx_session_messages_sid_time
    ON session_messages(advisor_session_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_session_messages_turn
    ON session_messages(turn_id, created_at ASC);

CREATE TABLE IF NOT EXISTS turn_queue (
    turn_id             TEXT PRIMARY KEY,
    advisor_session_id  TEXT NOT NULL REFERENCES sessions(advisor_session_id) ON DELETE CASCADE,
    ag_session_id       TEXT NOT NULL,
    request_id          TEXT,
    queue_seq           INTEGER NOT NULL,
    state               TEXT NOT NULL CHECK (state IN (
                             'WAITING_BRIDGE','QUEUED','DISPATCHING','ACTIVE','CANCELLING',
                             'COMPLETE','FAILED','CANCELLED','INTERRUPTED','SUPERSEDED'
                         )),
    prompt              TEXT NOT NULL DEFAULT '',
    mode                TEXT NOT NULL DEFAULT 'user',
    task_id             TEXT,
    handoff_id          TEXT,
    retry_of_turn_id    TEXT,
    requires_mcp        INTEGER NOT NULL DEFAULT 0,
    bridge_epoch        INTEGER,
    expires_at          TEXT,
    queue_position      INTEGER,
    blocking_session_id TEXT,
    error_code          TEXT,
    error_message       TEXT,
    payload_json        TEXT NOT NULL DEFAULT '{}',
    result_json         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    dispatched_at       TEXT,
    completed_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_turn_queue_state_seq
    ON turn_queue(state, queue_seq ASC, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_turn_queue_session
    ON turn_queue(advisor_session_id, queue_seq ASC, created_at ASC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_turn_queue_session_request
    ON turn_queue(advisor_session_id, request_id)
    WHERE request_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS daemon_meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

INSERT OR IGNORE INTO daemon_meta (key, value, updated_at)
VALUES ('bridge_epoch', '0', strftime('%Y-%m-%dT%H:%M:%fZ', 'now'));

PRAGMA user_version = 3;
COMMIT;
PRAGMA foreign_keys = ON;

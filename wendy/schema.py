"""SQLite tables and backwards-compatible upgrades, shared by all connections."""
import sqlite3

CORE_SCHEMA = """
CREATE TABLE IF NOT EXISTS channel_sessions (
    channel_id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER,
    message_count INTEGER DEFAULT 0,
    total_input_tokens INTEGER DEFAULT 0,
    total_output_tokens INTEGER DEFAULT 0,
    total_cache_read_tokens INTEGER DEFAULT 0,
    total_cache_create_tokens INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS channel_last_seen (
    channel_id INTEGER PRIMARY KEY,
    last_message_id INTEGER NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS conversation_turns (
    turn_id TEXT PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('running','finished')),
    outcome TEXT,
    saved_cursor INTEGER,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_conversation_turn_owner
    ON conversation_turns(channel_id) WHERE phase='running';
CREATE TABLE IF NOT EXISTS conversation_sends (
    send_id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('sending','confirmed','unknown')),
    message_id INTEGER,
    preview TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conversation_sends_turn ON conversation_sends(turn_id);

CREATE TABLE IF NOT EXISTS conversation_environment (
    channel_id INTEGER PRIMARY KEY,
    message_delivery TEXT NOT NULL DEFAULT 'manual',
    keep_warm INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS pending_message_attachments (
    message_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_attachments_channel
    ON pending_message_attachments(channel_id, message_id);

CREATE TABLE IF NOT EXISTS message_history (
    message_id INTEGER PRIMARY KEY,
    channel_id INTEGER NOT NULL,
    guild_id INTEGER,
    author_id INTEGER,
    author_nickname TEXT,
    is_bot INTEGER DEFAULT 0,
    is_webhook INTEGER DEFAULT 0,
    content TEXT,
    timestamp INTEGER,
    attachment_urls TEXT,
    reply_to_id INTEGER,
    delivered INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_message_history_channel
    ON message_history(channel_id, message_id);

CREATE TABLE IF NOT EXISTS memory_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL, channel_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_export_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS memory_audit_seen (
    run_id TEXT NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY(run_id,message_id)
);
CREATE TRIGGER IF NOT EXISTS memory_insert AFTER INSERT ON message_history
WHEN NEW.message_id < 9000000000000000000 BEGIN
    INSERT INTO memory_outbox(message_id,channel_id) VALUES (NEW.message_id,NEW.channel_id);
END;
CREATE TRIGGER IF NOT EXISTS memory_edit AFTER UPDATE OF content,attachment_urls,author_nickname,
    timestamp,reply_to_id ON message_history
WHEN NEW.message_id < 9000000000000000000 BEGIN
    INSERT INTO memory_outbox(message_id,channel_id) VALUES (NEW.message_id,NEW.channel_id);
END;
CREATE TRIGGER IF NOT EXISTS memory_delete AFTER DELETE ON message_history
WHEN OLD.message_id < 9000000000000000000 BEGIN
    INSERT INTO memory_outbox(message_id,channel_id) VALUES (OLD.message_id,OLD.channel_id);
END;

CREATE TABLE IF NOT EXISTS scheduled_wakes (
    channel_id INTEGER NOT NULL, name TEXT NOT NULL, message TEXT NOT NULL,
    due_at INTEGER NOT NULL, interval_seconds INTEGER,
    PRIMARY KEY(channel_id, name)
);
CREATE INDEX IF NOT EXISTS idx_wakes_due ON scheduled_wakes(due_at);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    source TEXT NOT NULL,
    channel_id INTEGER,
    title TEXT NOT NULL,
    payload TEXT,
    seen_by_wendy INTEGER DEFAULT 0,
    seen_by_proxy INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_notifications_unseen_wendy
    ON notifications(seen_by_wendy) WHERE seen_by_wendy = 0;
CREATE INDEX IF NOT EXISTS idx_notifications_unseen_proxy
    ON notifications(seen_by_proxy) WHERE seen_by_proxy = 0;

CREATE TABLE IF NOT EXISTS thread_registry (
    thread_id INTEGER PRIMARY KEY,
    parent_channel_id INTEGER NOT NULL,
    folder_name TEXT NOT NULL,
    thread_name TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS usage_state (
    key TEXT PRIMARY KEY,
    value INTEGER NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bash_tool_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT,
    command TEXT NOT NULL,
    description TEXT,
    cwd TEXT,
    exit_code INTEGER,
    output TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_bash_tool_log_session
    ON bash_tool_log(session_id);
CREATE INDEX IF NOT EXISTS idx_bash_tool_log_created
    ON bash_tool_log(created_at);

CREATE TABLE IF NOT EXISTS session_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    folder TEXT NOT NULL,
    started_at INTEGER NOT NULL,
    ended_at INTEGER,
    message_count INTEGER DEFAULT 0,
    total_input_tokens INTEGER DEFAULT 0,
    total_output_tokens INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_session_history_channel
    ON session_history(channel_id, started_at);
"""

TASK_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_tasks (
    key TEXT PRIMARY KEY, bd_id TEXT NOT NULL, queue TEXT NOT NULL,
    origin_channel INTEGER NOT NULL, source_session TEXT, title TEXT NOT NULL,
    description TEXT NOT NULL, context TEXT NOT NULL DEFAULT '', workspace TEXT NOT NULL,
    request_id TEXT,
    prerequisites TEXT NOT NULL DEFAULT '[]',
    model TEXT NOT NULL, phase TEXT NOT NULL DEFAULT 'queued', attempt_id TEXT,
    note TEXT NOT NULL DEFAULT '', bd_synced TEXT, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, parallel INTEGER NOT NULL DEFAULT 0, UNIQUE(queue, bd_id)
);
CREATE TABLE IF NOT EXISTS agent_attempts (
    id TEXT PRIMARY KEY, task_key TEXT NOT NULL, model TEXT NOT NULL,
    quota_key TEXT NOT NULL, quota_day TEXT NOT NULL, charged INTEGER NOT NULL DEFAULT 0,
    session_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'reserved',
    pid INTEGER, process_identity TEXT, log_path TEXT, checkpoint TEXT NOT NULL DEFAULT '',
    report TEXT, started_at TEXT, ended_at TEXT, last_activity TEXT
);
CREATE INDEX IF NOT EXISTS idx_agent_quota ON agent_attempts(quota_key, quota_day, status);
CREATE TABLE IF NOT EXISTS agent_mailbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, task_key TEXT NOT NULL, text TEXT NOT NULL,
    created_at TEXT NOT NULL, delivered_at TEXT, acknowledged_at TEXT
);
CREATE TABLE IF NOT EXISTS agent_runner_lease (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT NOT NULL, expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS project_sessions (
    id TEXT PRIMARY KEY, queue TEXT NOT NULL, channel_id INTEGER NOT NULL,
    name TEXT COLLATE NOCASE, workspace TEXT NOT NULL, created_at TEXT NOT NULL, model TEXT NOT NULL,
    UNIQUE(queue,channel_id,name), UNIQUE(queue,workspace)
);
CREATE TABLE IF NOT EXISTS project_jobs (
    task_key TEXT PRIMARY KEY REFERENCES agent_tasks(key),
    project_id TEXT NOT NULL REFERENCES project_sessions(id)
);
CREATE INDEX IF NOT EXISTS idx_project_jobs ON project_jobs(project_id);
CREATE TABLE IF NOT EXISTS agent_deliverables (
    id INTEGER PRIMARY KEY, task_key TEXT NOT NULL REFERENCES agent_tasks(key),
    attempt_id TEXT NOT NULL REFERENCES agent_attempts(id), created_at TEXT NOT NULL,
    version TEXT NOT NULL, stage TEXT NOT NULL, artifact TEXT NOT NULL,
    sha256 TEXT NOT NULL, revision TEXT NOT NULL, note TEXT NOT NULL,
    UNIQUE(attempt_id, version, stage, artifact, sha256, revision, note)
);
CREATE INDEX IF NOT EXISTS idx_deliverables_task ON agent_deliverables(task_key,id);
"""


def initialize_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(CORE_SCHEMA)
    conn.executescript(TASK_SCHEMA)
    # Serialize legacy upgrades across processes. Surface actual migration errors.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for table, column, definition in (
            ("thread_registry", "thread_name", "TEXT"),
            ("message_history", "delivered", "INTEGER DEFAULT 0"),
            ("project_sessions", "remote", "TEXT"),
            ("project_jobs", "remote", "TEXT"),
            ("project_jobs", "requested_model", "TEXT"),
            ("agent_tasks", "parallel", "INTEGER NOT NULL DEFAULT 0"),
        ):
            columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

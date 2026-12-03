CREATE TABLE IF NOT EXISTS machines (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    schedulers_json TEXT NOT NULL,
    snapshot_json TEXT NOT NULL DEFAULT '[]',
    registered_at INTEGER NOT NULL,
    last_seen INTEGER
);
CREATE TABLE IF NOT EXISTS commands (
    id TEXT PRIMARY KEY,
    machine_id TEXT NOT NULL REFERENCES machines(id),
    scheduler_id TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    claim_token TEXT,
    claimed_at INTEGER,
    completed_at INTEGER,
    result_json TEXT,
    chat_id TEXT NOT NULL,
    thread_id INTEGER,
    notify_pending INTEGER NOT NULL DEFAULT 0,
    notify_lease INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS commands_by_machine ON commands(machine_id, status, created_at);

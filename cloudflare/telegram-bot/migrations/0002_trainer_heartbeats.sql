CREATE TABLE IF NOT EXISTS trainer_events (
    update_id INTEGER PRIMARY KEY,
    sender_id TEXT NOT NULL,
    message_id INTEGER NOT NULL,
    machine_id TEXT NOT NULL,
    scheduler_id TEXT NOT NULL,
    profile TEXT NOT NULL,
    scheme TEXT NOT NULL,
    task TEXT NOT NULL,
    run_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('heartbeat', 'error', 'vpn_error')),
    uptime TEXT,
    detail TEXT NOT NULL,
    sent_at INTEGER NOT NULL,
    received_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS trainer_events_by_profile
    ON trainer_events(profile, scheme, task, sent_at DESC);
CREATE TABLE IF NOT EXISTS trainer_alerts (
    update_id INTEGER PRIMARY KEY,
    message TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    delivered_at INTEGER,
    lease_until INTEGER NOT NULL DEFAULT 0
);

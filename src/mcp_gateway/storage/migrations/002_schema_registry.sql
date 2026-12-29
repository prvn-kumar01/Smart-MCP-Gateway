-- Phase 4: Tool schema registry (TOFU SHA-256 pinning) and immutable audit events.

CREATE TABLE IF NOT EXISTS tool_schemas (
    tool_name      TEXT PRIMARY KEY,
    server_name    TEXT NOT NULL,
    raw_tool_name  TEXT NOT NULL,
    canonical_hash TEXT NOT NULL,
    pinned_hash    TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN ('trusted', 'quarantined')),
    schema_json    TEXT NOT NULL,
    pinned_json    TEXT NOT NULL,
    diff_json      TEXT NOT NULL DEFAULT '[]',
    unicode_json   TEXT NOT NULL DEFAULT '[]',
    first_seen_at  TEXT NOT NULL,
    last_seen_at   TEXT NOT NULL,
    approved_at    TEXT,
    approved_by    TEXT
);

CREATE INDEX IF NOT EXISTS idx_tool_schemas_status
    ON tool_schemas (status);

CREATE INDEX IF NOT EXISTS idx_tool_schemas_server
    ON tool_schemas (server_name);

CREATE TABLE IF NOT EXISTS schema_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    tool_name  TEXT NOT NULL,
    event_type TEXT NOT NULL CHECK (event_type IN ('pinned', 'drifted', 'approved', 'restored')),
    old_hash   TEXT,
    new_hash   TEXT NOT NULL,
    diff_json  TEXT NOT NULL DEFAULT '[]',
    actor      TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_schema_events_tool_time
    ON schema_events (tool_name, created_at DESC);

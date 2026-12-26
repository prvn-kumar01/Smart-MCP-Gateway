-- Initial schema for Smart MCP Gateway trace capture & replay.

CREATE TABLE IF NOT EXISTS traces (
    trace_id          TEXT PRIMARY KEY,
    parent_trace_id   TEXT,
    client_id         TEXT NOT NULL DEFAULT 'default',
    server_name       TEXT,
    tool_name         TEXT NOT NULL,
    raw_tool_name     TEXT,
    request_json      TEXT NOT NULL,
    response_json     TEXT,
    error_json        TEXT,
    status            TEXT NOT NULL CHECK (status IN ('ok', 'error', 'timeout', 'blocked')),
    latency_ms        REAL NOT NULL,
    stage_timings_json TEXT NOT NULL DEFAULT '{}',
    token_estimate    INTEGER NOT NULL DEFAULT 0,
    is_replay         INTEGER NOT NULL DEFAULT 0 CHECK (is_replay IN (0, 1)),
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_traces_created_at
    ON traces (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_traces_server_tool
    ON traces (server_name, tool_name);

CREATE INDEX IF NOT EXISTS idx_traces_status
    ON traces (status);

CREATE INDEX IF NOT EXISTS idx_traces_parent
    ON traces (parent_trace_id);

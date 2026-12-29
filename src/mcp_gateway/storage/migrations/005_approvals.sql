-- Phase 7: Durable Human-in-the-Loop (HITL) approval queue.

CREATE TABLE IF NOT EXISTS approvals (
    id             TEXT PRIMARY KEY,
    trace_id       TEXT NOT NULL,
    client_id      TEXT NOT NULL,
    tool_name      TEXT NOT NULL,
    request_json   TEXT NOT NULL,
    rule_id        TEXT NOT NULL,
    reason         TEXT NOT NULL,
    risk_level     TEXT NOT NULL CHECK (risk_level IN ('low', 'medium', 'high', 'critical')),
    triage_summary TEXT,
    status         TEXT NOT NULL CHECK (
        status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')
    ),
    decided_by     TEXT,
    decision_note  TEXT,
    created_at     TEXT NOT NULL,
    expires_at     TEXT NOT NULL,
    decided_at     TEXT
);

CREATE INDEX IF NOT EXISTS idx_approvals_status_time
    ON approvals (status, created_at DESC);

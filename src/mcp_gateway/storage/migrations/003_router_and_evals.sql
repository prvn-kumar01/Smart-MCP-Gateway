-- Phase 5: SQLite FTS5 BM25 index, cached embedding blobs, and router eval runs.

CREATE VIRTUAL TABLE IF NOT EXISTS tool_fts USING fts5(
    tool_name UNINDEXED,
    content,
    tokenize = 'porter unicode61'
);

CREATE TABLE IF NOT EXISTS tool_embeddings (
    tool_name   TEXT PRIMARY KEY,
    schema_hash TEXT NOT NULL,
    model_name  TEXT NOT NULL,
    dim         INTEGER NOT NULL,
    vector_blob BLOB NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy          TEXT NOT NULL,
    k                 INTEGER NOT NULL,
    query_count       INTEGER NOT NULL,
    catalog_size      INTEGER NOT NULL,
    recall_at_k       REAL NOT NULL,
    precision_at_k    REAL NOT NULL,
    mrr               REAL NOT NULL,
    avg_latency_ms    REAL NOT NULL,
    p95_latency_ms    REAL NOT NULL,
    avg_full_tokens   INTEGER NOT NULL,
    avg_routed_tokens INTEGER NOT NULL,
    token_savings_pct REAL NOT NULL,
    failures_json     TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_created_at
    ON eval_runs (created_at DESC);

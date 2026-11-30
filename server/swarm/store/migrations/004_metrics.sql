-- ABOUTME: Metrics groundwork: per-run token usage as each harness reported it, and the run
-- ABOUTME: timestamps (dispatch, first output) that latency metrics are computed from.
CREATE TABLE run_usage (
    run_id TEXT PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    input_tokens BIGINT NOT NULL DEFAULT 0,       -- uncached input
    output_tokens BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens BIGINT NOT NULL DEFAULT 0,
    reasoning_tokens BIGINT NOT NULL DEFAULT 0,
    api_calls INT NOT NULL DEFAULT 0,             -- 0 = harness did not report it
    api_ms INT,                                   -- NULL = harness did not report it
    cost_usd DOUBLE PRECISION,                    -- NULL = unknown, never a guessed zero
    cost_source TEXT NOT NULL DEFAULT 'unknown',  -- reported | estimated | unknown
    usage_source TEXT NOT NULL,                   -- e.g. claude.result, codex.turn
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE runs ADD COLUMN dispatched_at TIMESTAMPTZ;   -- the dispatcher handed the run over
ALTER TABLE runs ADD COLUMN first_output_at TIMESTAMPTZ; -- first event that is not the session

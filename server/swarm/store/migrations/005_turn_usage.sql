-- ABOUTME: Per-turn usage: one row per model call a run made, so context growth per turn is
-- ABOUTME: measurable. Additive; runs recorded before this migration simply have no rows.
CREATE TABLE run_turns (
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    turn INT NOT NULL,                            -- 1-based, in stream order
    input_tokens BIGINT NOT NULL DEFAULT 0,       -- uncached input
    output_tokens BIGINT NOT NULL DEFAULT 0,
    cache_read_tokens BIGINT NOT NULL DEFAULT 0,
    cache_write_tokens BIGINT NOT NULL DEFAULT 0,
    reasoning_tokens BIGINT NOT NULL DEFAULT 0,   -- 0 = the stream did not expose it
    PRIMARY KEY (run_id, turn)
);

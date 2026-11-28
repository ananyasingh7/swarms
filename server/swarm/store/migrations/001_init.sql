-- ABOUTME: Initial schema: projects, agents, tasks, runs, the event log, messages,
-- ABOUTME: checkpoints, quota state, and per-run API tokens.
CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    spec JSONB NOT NULL,
    spec_yaml TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'paused',  -- running | paused | stopped | done
    merge_mode TEXT NOT NULL DEFAULT 'auto',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE agents (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    ordinal INT NOT NULL,
    harness TEXT NOT NULL,
    model TEXT,
    provider TEXT,
    status TEXT NOT NULL DEFAULT 'idle',  -- idle | running | stopped
    session_id TEXT,
    session_target TEXT,  -- harness:model the session belongs to
    swap_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (project_id, role, ordinal)
);

CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,
    -- ready | running | review | verifying | merging | done | failed | cancelled
    status TEXT NOT NULL DEFAULT 'ready',
    depends_on TEXT[] NOT NULL DEFAULT '{}',
    parent_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    review_of TEXT REFERENCES tasks(id) ON DELETE CASCADE,
    assignee TEXT REFERENCES agents(id) ON DELETE SET NULL,
    author_account TEXT,
    branch TEXT,
    worktree TEXT,
    attempts INT NOT NULL DEFAULT 0,
    turns INT NOT NULL DEFAULT 0,
    summary TEXT,
    review_notes TEXT,
    merge_sha TEXT,
    created_by TEXT NOT NULL DEFAULT 'user',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX tasks_project_status ON tasks (project_id, status);

CREATE TABLE runs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL REFERENCES agents(id) ON DELETE CASCADE,
    task_id TEXT REFERENCES tasks(id) ON DELETE SET NULL,
    kind TEXT NOT NULL,  -- work | chief | verify
    harness TEXT NOT NULL,
    model TEXT,
    provider TEXT,
    account TEXT NOT NULL,
    -- running | succeeded | failed | rate_limited | stalled | killed | timeout
    status TEXT NOT NULL DEFAULT 'running',
    session_id TEXT,
    resumed_session TEXT,
    pid INT,
    argv JSONB,
    prompt TEXT NOT NULL,
    instructions TEXT NOT NULL,
    exit_code INT,
    exit_reason TEXT,
    cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_event_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    ended_at TIMESTAMPTZ
);
CREATE INDEX runs_project_started ON runs (project_id, started_at DESC);
CREATE INDEX runs_status ON runs (status);

CREATE TABLE events (
    id BIGSERIAL PRIMARY KEY,
    project_id TEXT REFERENCES projects(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES runs(id) ON DELETE CASCADE,
    agent_id TEXT,
    task_id TEXT,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX events_project ON events (project_id, id);
CREATE INDEX events_run ON events (run_id, id);

CREATE TABLE messages (
    id BIGSERIAL PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    from_agent TEXT,  -- NULL = the user
    to_agent TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at TIMESTAMPTZ
);
CREATE INDEX messages_pending ON messages (to_agent) WHERE delivered_at IS NULL;

CREATE TABLE checkpoints (
    id BIGSERIAL PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES runs(id) ON DELETE SET NULL,
    source TEXT NOT NULL,  -- agent | synthesized
    summary_md TEXT NOT NULL,
    git_sha TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE quota_state (
    account TEXT NOT NULL,
    window_name TEXT NOT NULL,
    used_pct DOUBLE PRECISION,
    resets_at TIMESTAMPTZ,
    status TEXT NOT NULL,  -- allowed | blocked
    source TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (account, window_name)
);

CREATE TABLE quota_samples (
    id BIGSERIAL PRIMARY KEY,
    account TEXT NOT NULL,
    window_name TEXT NOT NULL,
    used_pct DOUBLE PRECISION,
    resets_at TIMESTAMPTZ,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    ts TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX quota_samples_account ON quota_samples (account, ts DESC);

-- Manual cool-downs and overrides, e.g. after an error-text rate limit with no reset time.
CREATE TABLE account_holds (
    account TEXT PRIMARY KEY,
    until_at TIMESTAMPTZ NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE run_tokens (
    token_hash TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    task_id TEXT,
    kind TEXT NOT NULL,
    revoked BOOLEAN NOT NULL DEFAULT false
);

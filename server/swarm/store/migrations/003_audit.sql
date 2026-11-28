-- ABOUTME: Internal audit trail for performance reviews: every user action, agent swarmctl
-- ABOUTME: call, and dashboard screen view, with who, what, where, outcome, and how long it took.
CREATE TABLE audit_log (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor TEXT NOT NULL,          -- tailnet login, "local", an agent id, or "system"
    actor_kind TEXT NOT NULL,     -- user | agent | screen | system
    action TEXT NOT NULL,         -- e.g. "POST /api/projects/{project_id}/goal" or "view"
    project_id TEXT,
    target TEXT,                  -- the concrete path or screen
    status INT,
    duration_ms INT,
    details JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX audit_log_ts ON audit_log (ts DESC);
CREATE INDEX audit_log_project ON audit_log (project_id, ts DESC);
CREATE INDEX audit_log_actor ON audit_log (actor, ts DESC);

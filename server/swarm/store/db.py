# ABOUTME: Postgres access for the control plane (asyncpg). Runs migrations on connect and
# ABOUTME: exposes one method per query so the rest of the code never writes SQL.
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime
from importlib import resources
from typing import Any

import asyncpg

from swarm.adapters.base import QuotaSample, RunUsage, TurnUsage


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(4)}"


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


def _row(record: asyncpg.Record | None) -> dict[str, Any] | None:
    return dict(record) if record is not None else None


def _rows(records: list[asyncpg.Record]) -> list[dict[str, Any]]:
    return [dict(record) for record in records]


# Every tasks column except the heavy text fields (description, review_notes).
_TASK_SUMMARY_COLUMNS = ", ".join(
    (
        "id", "project_id", "title", "role", "status", "depends_on", "parent_id", "review_of",
        "assignee", "author_account", "branch", "worktree", "attempts", "turns", "summary",
        "merge_sha", "created_by", "created_at", "updated_at", "tier", "mode", "why",
    )
)  # fmt: skip

_TASK_FIELDS = frozenset(
    {
        "title",
        "description",
        "status",
        "assignee",
        "author_account",
        "branch",
        "worktree",
        "attempts",
        "turns",
        "summary",
        "review_notes",
        "merge_sha",
        "depends_on",
        "role",
        "tier",
        "mode",
        "why",
    }
)
_RUN_FIELDS = frozenset(
    {
        "status",
        "session_id",
        "pid",
        "argv",
        "exit_code",
        "exit_reason",
        "cost_usd",
        "ended_at",
        "first_output_at",
    }
)


class Store:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self.pool = pool

    @classmethod
    async def connect(cls, dsn: str) -> Store:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10, init=_init_connection)
        store = cls(pool)
        await store.migrate()
        return store

    async def close(self) -> None:
        await self.pool.close()

    async def migrate(self) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(7101)")
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations "
                "(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
            )
            applied = {r["name"] for r in await conn.fetch("SELECT name FROM schema_migrations")}
            folder = resources.files("swarm.store") / "migrations"
            for entry in sorted(folder.iterdir(), key=lambda item: item.name):
                if entry.name.endswith(".sql") and entry.name not in applied:
                    await conn.execute(entry.read_text())
                    await conn.execute(
                        "INSERT INTO schema_migrations (name) VALUES ($1)", entry.name
                    )

    # -- projects ---------------------------------------------------------------------

    async def create_project(self, project_id: str, spec: dict, spec_yaml: str) -> dict:
        return _row(
            await self.pool.fetchrow(
                "INSERT INTO projects (id, spec, spec_yaml, merge_mode) VALUES ($1,$2,$3,$4) "
                "RETURNING *",
                project_id,
                spec,
                spec_yaml,
                spec.get("policy", {}).get("merge", "auto"),
            )
        )

    async def update_project_spec(self, project_id: str, spec: dict, spec_yaml: str) -> None:
        await self.pool.execute(
            "UPDATE projects SET spec=$2, spec_yaml=$3, merge_mode=$4, updated_at=now() "
            "WHERE id=$1",
            project_id,
            spec,
            spec_yaml,
            spec.get("policy", {}).get("merge", "auto"),
        )

    async def get_project(self, project_id: str) -> dict | None:
        return _row(await self.pool.fetchrow("SELECT * FROM projects WHERE id=$1", project_id))

    async def list_projects(self) -> list[dict]:
        return _rows(await self.pool.fetch("SELECT * FROM projects ORDER BY created_at"))

    async def set_project_status(self, project_id: str, status: str) -> None:
        await self.pool.execute(
            "UPDATE projects SET status=$2, updated_at=now() WHERE id=$1", project_id, status
        )

    async def set_merge_mode(self, project_id: str, mode: str) -> None:
        await self.pool.execute(
            "UPDATE projects SET merge_mode=$2, updated_at=now() WHERE id=$1", project_id, mode
        )

    async def delete_project(self, project_id: str) -> None:
        await self.pool.execute("DELETE FROM projects WHERE id=$1", project_id)

    # -- agents -----------------------------------------------------------------------

    async def upsert_agent(
        self,
        project_id: str,
        role: str,
        kind: str,
        ordinal: int,
        harness: str,
        model: str | None,
        provider: str | None,
    ) -> dict:
        """Create the agent, or re-enable it. An existing agent keeps any swapped target."""
        agent_id = f"{project_id}.{role}-{ordinal}"
        return _row(
            await self.pool.fetchrow(
                "INSERT INTO agents (id, project_id, role, kind, ordinal, harness, model, provider)"
                " VALUES ($1,$2,$3,$4,$5,$6,$7,$8) ON CONFLICT (project_id, role, ordinal) DO "
                "UPDATE SET status = CASE WHEN agents.status='stopped' THEN 'idle' "
                "ELSE agents.status END, kind=EXCLUDED.kind, updated_at=now() RETURNING *",
                agent_id,
                project_id,
                role,
                kind,
                ordinal,
                harness,
                model,
                provider,
            )
        )

    async def list_agents(self, project_id: str) -> list[dict]:
        return _rows(
            await self.pool.fetch(
                "SELECT * FROM agents WHERE project_id=$1 ORDER BY kind<>'chief', role, ordinal",
                project_id,
            )
        )

    async def get_agent(self, agent_id: str) -> dict | None:
        return _row(await self.pool.fetchrow("SELECT * FROM agents WHERE id=$1", agent_id))

    async def set_agent_target(
        self,
        agent_id: str,
        harness: str,
        model: str | None,
        provider: str | None,
        reason: str | None,
    ) -> None:
        await self.pool.execute(
            "UPDATE agents SET harness=$2, model=$3, provider=$4, swap_reason=$5, "
            "updated_at=now() WHERE id=$1",
            agent_id,
            harness,
            model,
            provider,
            reason,
        )

    async def set_agent_status(self, agent_id: str, status: str) -> None:
        await self.pool.execute(
            "UPDATE agents SET status=$2, updated_at=now() WHERE id=$1", agent_id, status
        )

    async def set_agent_session(
        self, agent_id: str, session_id: str | None, target: str | None
    ) -> None:
        await self.pool.execute(
            "UPDATE agents SET session_id=$2, session_target=$3, updated_at=now() WHERE id=$1",
            agent_id,
            session_id,
            target,
        )

    async def stop_agents_beyond(self, project_id: str, role: str, count: int) -> None:
        await self.pool.execute(
            "UPDATE agents SET status='stopped', updated_at=now() "
            "WHERE project_id=$1 AND role=$2 AND ordinal>$3 AND status<>'running'",
            project_id,
            role,
            count,
        )

    async def stop_roles_not_in(self, project_id: str, roles: list[str]) -> None:
        await self.pool.execute(
            "UPDATE agents SET status='stopped', updated_at=now() "
            "WHERE project_id=$1 AND NOT (role = ANY($2::text[])) AND status<>'running'",
            project_id,
            roles,
        )

    async def max_ordinal(self, project_id: str, role: str) -> int:
        value = await self.pool.fetchval(
            "SELECT max(ordinal) FROM agents WHERE project_id=$1 AND role=$2", project_id, role
        )
        return value or 0

    # -- tasks ------------------------------------------------------------------------

    async def create_task(
        self,
        project_id: str,
        title: str,
        role: str | None,
        description: str = "",
        depends_on: list[str] | None = None,
        created_by: str = "user",
        parent_id: str | None = None,
        review_of: str | None = None,
        status: str = "ready",
        assignee: str | None = None,
        tier: str | None = None,
        mode: str = "work",
        why: str | None = None,
    ) -> dict:
        return _row(
            await self.pool.fetchrow(
                "INSERT INTO tasks (id, project_id, title, description, role, depends_on, "
                "created_by, parent_id, review_of, status, assignee, tier, mode, why) VALUES "
                "($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14) RETURNING *",
                new_id("t"),
                project_id,
                title,
                description,
                role,
                depends_on or [],
                created_by,
                parent_id,
                review_of,
                status,
                assignee,
                tier,
                mode,
                why,
            )
        )

    async def get_task(self, task_id: str) -> dict | None:
        return _row(await self.pool.fetchrow("SELECT * FROM tasks WHERE id=$1", task_id))

    async def list_tasks(self, project_id: str) -> list[dict]:
        return _rows(
            await self.pool.fetch(
                "SELECT * FROM tasks WHERE project_id=$1 ORDER BY created_at", project_id
            )
        )

    async def list_task_summaries(self, project_id: str, note_chars: int = 0) -> list[dict]:
        """Task rows without the heavy text columns (description, review_notes).

        The board and the chief digest never show those, so Postgres does not send them.
        A caller that shows a short note passes note_chars: review_notes then arrives cut to
        that many characters (left()), which is all the caller can display anyway.
        """
        cols = _TASK_SUMMARY_COLUMNS
        if note_chars > 0:
            cols += ", left(review_notes, $2) AS review_notes"
        args: tuple[Any, ...] = (project_id, note_chars) if note_chars > 0 else (project_id,)
        return _rows(
            await self.pool.fetch(
                f"SELECT {cols} FROM tasks WHERE project_id=$1 ORDER BY created_at",
                *args,
            )
        )

    async def task_status_counts(self) -> dict[str, dict[str, int]]:
        """{project_id: {status: count}} for every project, in one query."""
        out: dict[str, dict[str, int]] = {}
        for row in await self.pool.fetch(
            "SELECT project_id, status, count(*) AS n FROM tasks GROUP BY project_id, status"
        ):
            out.setdefault(row["project_id"], {})[row["status"]] = row["n"]
        return out

    async def active_run_counts(self) -> dict[str, int]:
        """{project_id: running runs} for every project, in one query."""
        return {
            row["project_id"]: row["n"]
            for row in await self.pool.fetch(
                "SELECT project_id, count(*) AS n FROM runs "
                "WHERE status='running' GROUP BY project_id"
            )
        }

    async def update_task(self, task_id: str, **fields: Any) -> dict | None:
        unknown = set(fields) - _TASK_FIELDS
        if unknown:
            raise ValueError(f"unknown task fields {unknown}")
        if not fields:
            return await self.get_task(task_id)
        names = list(fields)
        assignments = ", ".join(f"{name}=${index + 2}" for index, name in enumerate(names))
        return _row(
            await self.pool.fetchrow(
                f"UPDATE tasks SET {assignments}, updated_at=now() WHERE id=$1 RETURNING *",  # noqa: S608
                task_id,
                *[fields[name] for name in names],
            )
        )

    async def ready_tasks(self, project_id: str) -> list[dict]:
        """Ready tasks whose dependencies are all done, oldest first."""
        return _rows(
            await self.pool.fetch(
                "SELECT t.* FROM tasks t WHERE t.project_id=$1 AND t.status='ready' AND NOT EXISTS"
                " (SELECT 1 FROM tasks d WHERE d.id = ANY(t.depends_on) AND d.status<>'done') "
                "ORDER BY t.created_at",
                project_id,
            )
        )

    # -- runs -------------------------------------------------------------------------

    async def create_run(self, **fields: Any) -> dict:
        fields.setdefault("id", new_id("r"))
        names = list(fields)
        placeholders = ", ".join(f"${index + 1}" for index in range(len(names)))
        return _row(
            await self.pool.fetchrow(
                f"INSERT INTO runs ({', '.join(names)}) VALUES ({placeholders}) RETURNING *",  # noqa: S608
                *[fields[name] for name in names],
            )
        )

    async def update_run(self, run_id: str, **fields: Any) -> None:
        unknown = set(fields) - _RUN_FIELDS
        if unknown:
            raise ValueError(f"unknown run fields {unknown}")
        names = list(fields)
        assignments = ", ".join(f"{name}=${index + 2}" for index, name in enumerate(names))
        await self.pool.execute(
            f"UPDATE runs SET {assignments} WHERE id=$1",  # noqa: S608
            run_id,
            *[fields[name] for name in names],
        )

    async def touch_run(self, run_id: str, cost_delta: float = 0.0) -> None:
        await self.pool.execute(
            "UPDATE runs SET last_event_at=now(), cost_usd=cost_usd+$2 WHERE id=$1",
            run_id,
            cost_delta,
        )

    async def record_run_usage(self, run_id: str, usage: RunUsage) -> None:
        """One usage row per run; a second write for the same run replaces the first."""
        await self.pool.execute(
            "INSERT INTO run_usage (run_id, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_tokens, reasoning_tokens, api_calls, api_ms, cost_usd, cost_source, "
            "usage_source) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) "
            "ON CONFLICT (run_id) DO UPDATE SET input_tokens=EXCLUDED.input_tokens, "
            "output_tokens=EXCLUDED.output_tokens, cache_read_tokens=EXCLUDED.cache_read_tokens, "
            "cache_write_tokens=EXCLUDED.cache_write_tokens, "
            "reasoning_tokens=EXCLUDED.reasoning_tokens, api_calls=EXCLUDED.api_calls, "
            "api_ms=EXCLUDED.api_ms, cost_usd=EXCLUDED.cost_usd, "
            "cost_source=EXCLUDED.cost_source, usage_source=EXCLUDED.usage_source",
            run_id,
            usage.input_tokens,
            usage.output_tokens,
            usage.cache_read_tokens,
            usage.cache_write_tokens,
            usage.reasoning_tokens,
            usage.api_calls,
            usage.api_ms,
            usage.cost_usd,
            usage.cost_source,
            usage.source,
        )

    async def session_cost(self, session_id: str, exclude_run_id: str) -> float:
        """What the session has cost so far across its other runs (each stored as its own delta)."""
        value = await self.pool.fetchval(
            "SELECT coalesce(sum(u.cost_usd),0) FROM run_usage u JOIN runs r ON r.id=u.run_id "
            "WHERE r.session_id=$1 AND r.id<>$2",
            session_id,
            exclude_run_id,
        )
        return float(value)

    async def record_run_turns(self, run_id: str, turns: list[TurnUsage]) -> None:
        """One row per model call, numbered from 1 in stream order. A rewrite replaces them."""
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute("DELETE FROM run_turns WHERE run_id=$1", run_id)
            await conn.executemany(
                "INSERT INTO run_turns (run_id, turn, input_tokens, output_tokens, "
                "cache_read_tokens, cache_write_tokens, reasoning_tokens) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7)",
                [
                    (
                        run_id,
                        number,
                        turn.input_tokens,
                        turn.output_tokens,
                        turn.cache_read_tokens,
                        turn.cache_write_tokens,
                        turn.reasoning_tokens,
                    )
                    for number, turn in enumerate(turns, start=1)
                ],
            )

    async def get_run_usage(self, run_id: str) -> dict | None:
        return _row(await self.pool.fetchrow("SELECT * FROM run_usage WHERE run_id=$1", run_id))

    async def get_last_run_turn(self, run_id: str) -> dict | None:
        """The run's final model call (highest turn number), or None when no per-turn rows."""
        return _row(
            await self.pool.fetchrow(
                "SELECT input_tokens, cache_read_tokens, cache_write_tokens FROM run_turns "
                "WHERE run_id=$1 ORDER BY turn DESC LIMIT 1",
                run_id,
            )
        )

    async def get_run(self, run_id: str) -> dict | None:
        return _row(await self.pool.fetchrow("SELECT * FROM runs WHERE id=$1", run_id))

    async def active_runs(self, project_id: str | None = None) -> list[dict]:
        if project_id is None:
            return _rows(await self.pool.fetch("SELECT * FROM runs WHERE status='running'"))
        return _rows(
            await self.pool.fetch(
                "SELECT * FROM runs WHERE status='running' AND project_id=$1", project_id
            )
        )

    async def list_runs(
        self,
        project_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        limit: int = 100,
    ) -> list[dict]:
        return _rows(
            await self.pool.fetch(
                "SELECT id, project_id, agent_id, task_id, kind, harness, model, provider, account,"
                " status, session_id, resumed_session, exit_code, exit_reason, cost_usd, "
                "started_at, last_event_at, ended_at FROM runs WHERE "
                "($1::text IS NULL OR project_id=$1) AND ($2::text IS NULL OR agent_id=$2) AND "
                "($3::text IS NULL OR task_id=$3) ORDER BY started_at DESC LIMIT $4",
                project_id,
                agent_id,
                task_id,
                limit,
            )
        )

    async def count_task_runs(self, task_id: str) -> int:
        return await self.pool.fetchval("SELECT count(*) FROM runs WHERE task_id=$1", task_id)

    async def cost_today(self, account: str) -> float:
        value = await self.pool.fetchval(
            "SELECT coalesce(sum(cost_usd),0) FROM runs WHERE account=$1 AND "
            "started_at >= date_trunc('day', now())",
            account,
        )
        return float(value)

    # -- events -----------------------------------------------------------------------

    async def add_event(
        self,
        kind: str,
        payload: dict,
        project_id: str | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
    ) -> dict:
        return _row(
            await self.pool.fetchrow(
                "INSERT INTO events (project_id, run_id, agent_id, task_id, kind, payload) "
                "VALUES ($1,$2,$3,$4,$5,$6) RETURNING *",
                project_id,
                run_id,
                agent_id,
                task_id,
                kind,
                payload,
            )
        )

    async def list_events(
        self,
        project_id: str | None = None,
        run_id: str | None = None,
        agent_id: str | None = None,
        task_id: str | None = None,
        after_id: int = 0,
        kinds: list[str] | None = None,
        limit: int = 500,
        newest: bool = False,
    ) -> list[dict]:
        order = "DESC" if newest else "ASC"
        rows = _rows(
            await self.pool.fetch(
                "SELECT * FROM events WHERE ($1::text IS NULL OR project_id=$1) AND "
                "($2::text IS NULL OR run_id=$2) AND ($3::text IS NULL OR agent_id=$3) AND "
                "($4::text IS NULL OR task_id=$4) AND id>$5 AND "
                f"($6::text[] IS NULL OR kind = ANY($6)) ORDER BY id {order} LIMIT $7",  # noqa: S608
                project_id,
                run_id,
                agent_id,
                task_id,
                after_id,
                kinds,
                limit,
            )
        )
        return list(reversed(rows)) if newest else rows

    async def max_event_id(self) -> int:
        return await self.pool.fetchval("SELECT coalesce(max(id), 0) FROM events")

    # -- messages ---------------------------------------------------------------------

    async def add_message(
        self, project_id: str, to_agent: str, body: str, from_agent: str | None
    ) -> dict:
        return _row(
            await self.pool.fetchrow(
                "INSERT INTO messages (project_id, to_agent, body, from_agent) VALUES ($1,$2,$3,$4)"
                " RETURNING *",
                project_id,
                to_agent,
                body,
                from_agent,
            )
        )

    async def pending_messages(self, agent_id: str) -> list[dict]:
        return _rows(
            await self.pool.fetch(
                "SELECT * FROM messages WHERE to_agent=$1 AND delivered_at IS NULL ORDER BY id",
                agent_id,
            )
        )

    async def mark_delivered(self, message_ids: list[int]) -> None:
        if message_ids:
            await self.pool.execute(
                "UPDATE messages SET delivered_at=now() WHERE id = ANY($1::bigint[])", message_ids
            )

    async def list_messages(self, project_id: str, limit: int = 200) -> list[dict]:
        rows = await self.pool.fetch(
            "SELECT * FROM messages WHERE project_id=$1 ORDER BY id DESC LIMIT $2",
            project_id,
            limit,
        )
        return list(reversed(_rows(rows)))

    async def agent_roles(self, project_id: str) -> dict[str, dict]:
        """What each agent has been doing, by role: chief, engineer, reviewer, researcher.
        Team members switch roles per task, so this comes from their runs."""
        rows = await self.pool.fetch(
            """
            SELECT r.agent_id,
                CASE WHEN r.kind = 'chief' THEN 'chief'
                     WHEN r.kind = 'verify' THEN 'reviewer'
                     WHEN t.mode = 'research' THEN 'researcher'
                     ELSE 'engineer' END AS role,
                count(DISTINCT coalesce(r.task_id, r.id)) AS jobs,
                max(r.started_at) AS last_at,
                bool_or(r.status = 'running') AS active
            FROM runs r LEFT JOIN tasks t ON t.id = r.task_id
            WHERE r.project_id = $1
            GROUP BY 1, 2
            """,
            project_id,
        )
        out: dict[str, dict] = {}
        for row in rows:
            entry = out.setdefault(row["agent_id"], {"counts": {}, "now": None, "last": None})
            entry["counts"][row["role"]] = row["jobs"]
            if row["active"]:
                entry["now"] = row["role"]
            if entry.get("_last_at") is None or row["last_at"] > entry["_last_at"]:
                entry["_last_at"], entry["last"] = row["last_at"], row["role"]
        for entry in out.values():
            entry.pop("_last_at", None)
        return out

    # -- audit trail ------------------------------------------------------------------

    async def add_audit(
        self,
        actor: str,
        actor_kind: str,
        action: str,
        project_id: str | None = None,
        target: str | None = None,
        status: int | None = None,
        duration_ms: int | None = None,
        details: dict | None = None,
    ) -> None:
        await self.pool.execute(
            "INSERT INTO audit_log (actor, actor_kind, action, project_id, target, status, "
            "duration_ms, details) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
            actor,
            actor_kind,
            action,
            project_id,
            target,
            status,
            duration_ms,
            details or {},
        )

    async def list_audit(
        self,
        project_id: str | None = None,
        actor: str | None = None,
        actor_kind: str | None = None,
        before_id: int | None = None,
        limit: int = 200,
    ) -> list[dict]:
        return _rows(
            await self.pool.fetch(
                "SELECT * FROM audit_log WHERE ($1::text IS NULL OR project_id=$1) AND "
                "($2::text IS NULL OR actor=$2) AND ($3::text IS NULL OR actor_kind=$3) AND "
                "($4::bigint IS NULL OR id < $4) ORDER BY id DESC LIMIT $5",
                project_id,
                actor,
                actor_kind,
                before_id,
                limit,
            )
        )

    async def performance(self, project_id: str | None = None) -> dict[str, list[dict]]:
        """Per-agent and per-model scorecards from runs, tasks, and verdicts."""
        agents = _rows(
            await self.pool.fetch(
                """
                WITH r AS (
                    SELECT agent_id, project_id, count(*) AS runs,
                        count(*) FILTER (WHERE status='succeeded') AS succeeded,
                        count(*) FILTER (WHERE status IN ('failed','rate_limited','timeout',
                            'stalled')) AS failed,
                        count(*) FILTER (WHERE status='running') AS running,
                        count(*) FILTER (WHERE kind='verify') AS review_runs,
                        avg(extract(epoch FROM ended_at - started_at))
                            FILTER (WHERE ended_at IS NOT NULL) AS avg_seconds,
                        sum(cost_usd) AS cost_usd
                    FROM runs WHERE ($1::text IS NULL OR project_id=$1)
                    GROUP BY agent_id, project_id
                ), t AS (
                    SELECT assignee AS agent_id,
                        count(*) FILTER (WHERE review_of IS NULL AND status='done')
                            AS tasks_done,
                        count(*) FILTER (WHERE review_of IS NULL AND merge_sha IS NOT NULL)
                            AS merged,
                        count(*) FILTER (WHERE review_of IS NOT NULL AND status='done')
                            AS reviews_done,
                        count(*) FILTER (WHERE review_of IS NULL AND status='failed')
                            AS tasks_failed
                    FROM tasks WHERE assignee IS NOT NULL
                        AND ($1::text IS NULL OR project_id=$1)
                    GROUP BY assignee
                ), v AS (
                    SELECT t.assignee AS agent_id,
                        count(*) FILTER (WHERE NOT (e.payload->>'approve')::boolean)
                            AS rejected,
                        count(*) FILTER (WHERE (e.payload->>'approve')::boolean) AS approved
                    FROM events e JOIN tasks t ON t.id = e.task_id
                    WHERE e.kind='verdict' AND ($1::text IS NULL OR e.project_id=$1)
                    GROUP BY t.assignee
                )
                SELECT r.*, a.harness, a.model, a.kind, a.role,
                    coalesce(t.tasks_done,0) AS tasks_done, coalesce(t.merged,0) AS merged,
                    coalesce(t.reviews_done,0) AS reviews_done,
                    coalesce(t.tasks_failed,0) AS tasks_failed,
                    coalesce(v.approved,0) AS approved, coalesce(v.rejected,0) AS rejected
                FROM r JOIN agents a ON a.id = r.agent_id
                LEFT JOIN t ON t.agent_id = r.agent_id LEFT JOIN v ON v.agent_id = r.agent_id
                ORDER BY r.project_id, r.cost_usd DESC
                """,
                project_id,
            )
        )
        models = _rows(
            await self.pool.fetch(
                """
                SELECT harness, coalesce(model, 'default') AS model, count(*) AS runs,
                    count(*) FILTER (WHERE status='succeeded') AS succeeded,
                    count(*) FILTER (WHERE status IN ('failed','rate_limited','timeout',
                        'stalled')) AS failed,
                    count(*) FILTER (WHERE status='running') AS running,
                    avg(extract(epoch FROM ended_at - started_at))
                        FILTER (WHERE ended_at IS NOT NULL) AS avg_seconds,
                    sum(cost_usd) AS cost_usd
                FROM runs WHERE ($1::text IS NULL OR project_id=$1)
                GROUP BY 1, 2 ORDER BY runs DESC
                """,
                project_id,
            )
        )
        return {"agents": agents, "models": models}

    # -- checkpoints ------------------------------------------------------------------

    async def add_checkpoint(
        self, task_id: str, run_id: str | None, source: str, summary_md: str, git_sha: str | None
    ) -> dict:
        return _row(
            await self.pool.fetchrow(
                "INSERT INTO checkpoints (task_id, run_id, source, summary_md, git_sha) "
                "VALUES ($1,$2,$3,$4,$5) RETURNING *",
                task_id,
                run_id,
                source,
                summary_md,
                git_sha,
            )
        )

    async def latest_checkpoint(self, task_id: str) -> dict | None:
        return _row(
            await self.pool.fetchrow(
                "SELECT * FROM checkpoints WHERE task_id=$1 ORDER BY id DESC LIMIT 1", task_id
            )
        )

    async def latest_project_checkpoint(self, project_id: str) -> dict | None:
        return _row(
            await self.pool.fetchrow(
                "SELECT c.* FROM checkpoints c JOIN tasks t ON t.id = c.task_id "
                "WHERE t.project_id=$1 ORDER BY c.id DESC LIMIT 1",
                project_id,
            )
        )

    async def list_checkpoints(self, task_id: str) -> list[dict]:
        return _rows(
            await self.pool.fetch("SELECT * FROM checkpoints WHERE task_id=$1 ORDER BY id", task_id)
        )

    # -- quota ------------------------------------------------------------------------

    async def record_quota(self, sample: QuotaSample) -> None:
        async with self.pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO quota_samples (account, window_name, used_pct, resets_at, status, "
                "source) VALUES ($1,$2,$3,$4,$5,$6)",
                sample.account,
                sample.window,
                sample.used_pct,
                sample.resets_at,
                sample.status,
                sample.source,
            )
            await conn.execute(
                "INSERT INTO quota_state (account, window_name, used_pct, resets_at, status, "
                "source, updated_at) VALUES ($1,$2,$3,$4,$5,$6,now()) ON CONFLICT "
                "(account, window_name) DO UPDATE SET used_pct=EXCLUDED.used_pct, "
                "resets_at=coalesce(EXCLUDED.resets_at, quota_state.resets_at), "
                "status=EXCLUDED.status, source=EXCLUDED.source, updated_at=now()",
                sample.account,
                sample.window,
                sample.used_pct,
                sample.resets_at,
                sample.status,
                sample.source,
            )

    async def quota_state(self) -> list[dict]:
        return _rows(
            await self.pool.fetch("SELECT * FROM quota_state ORDER BY account, window_name")
        )

    async def quota_history(self, account: str, limit: int = 200) -> list[dict]:
        return _rows(
            await self.pool.fetch(
                "SELECT * FROM quota_samples WHERE account=$1 ORDER BY ts DESC LIMIT $2",
                account,
                limit,
            )
        )

    async def set_hold(self, account: str, until_at: datetime, reason: str) -> None:
        await self.pool.execute(
            "INSERT INTO account_holds (account, until_at, reason) VALUES ($1,$2,$3) "
            "ON CONFLICT (account) DO UPDATE SET until_at=greatest(account_holds.until_at, "
            "EXCLUDED.until_at), reason=EXCLUDED.reason, created_at=now()",
            account,
            until_at,
            reason,
        )

    async def clear_hold(self, account: str) -> None:
        await self.pool.execute("DELETE FROM account_holds WHERE account=$1", account)

    async def active_holds(self) -> list[dict]:
        return _rows(
            await self.pool.fetch(
                "SELECT * FROM account_holds WHERE until_at > $1 ORDER BY account",
                datetime.now(UTC),
            )
        )

    # -- tokens -----------------------------------------------------------------------

    async def issue_token(
        self, run_id: str, agent_id: str, project_id: str, task_id: str | None, kind: str
    ) -> str:
        token = secrets.token_urlsafe(32)
        await self.pool.execute(
            "INSERT INTO run_tokens (token_hash, run_id, agent_id, project_id, task_id, kind) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            hash_token(token),
            run_id,
            agent_id,
            project_id,
            task_id,
            kind,
        )
        return token

    async def resolve_token(self, token: str) -> dict | None:
        return _row(
            await self.pool.fetchrow(
                "SELECT * FROM run_tokens WHERE token_hash=$1 AND NOT revoked", hash_token(token)
            )
        )

    async def revoke_run_tokens(self, run_id: str) -> None:
        await self.pool.execute("UPDATE run_tokens SET revoked=true WHERE run_id=$1", run_id)

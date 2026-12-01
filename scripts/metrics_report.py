# ABOUTME: Read-only baseline report over runs, run_usage, tasks, events, and audit_log.
# ABOUTME: Prints markdown or --json; a section whose table or column is missing says not recorded.
# ruff: noqa: S608  (every query is a constant; user input is bound as $n parameters only)
"""Usage: cd server && python ../scripts/metrics_report.py [--since 7d] [--project ID] [--json]

The DSN comes from the server config (SWARM_DATABASE_URL or ~/swarm-data/.env). The whole report
runs in one READ ONLY transaction, so it cannot write even if a query were wrong.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import asyncpg

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
NOT_RECORDED = "not recorded"
TABLES_OF_INTEREST = [
    "events",
    "runs",
    "tasks",
    "run_usage",
    "audit_log",
    "quota_samples",
    "messages",
    "checkpoints",
    "chief_ticks",
]

# One row per run with its usage (zeros when the harness reported none). Every section starts
# from this CTE so that the --project and --since filters apply identically everywhere.
# $1 = project id or NULL, $2 = interval window or NULL.
RUN_CTE = """
WITH per_run AS (
    SELECT r.id, r.kind, r.harness, COALESCE(r.model, '-') AS model, r.task_id, r.status,
           r.started_at, r.ended_at, r.dispatched_at, r.first_output_at,
           r.resumed_session IS NOT NULL AS resumed,
           r.autocompact_window, r.max_session_turns,
           u.run_id IS NOT NULL AS has_usage,
           COALESCE(u.input_tokens, 0) AS input_tokens,
           COALESCE(u.output_tokens, 0) AS output_tokens,
           COALESCE(u.cache_read_tokens, 0) AS cache_read_tokens,
           COALESCE(u.cache_write_tokens, 0) AS cache_write_tokens,
           COALESCE(u.reasoning_tokens, 0) AS reasoning_tokens,
           COALESCE(u.input_tokens + u.output_tokens + u.cache_read_tokens
                    + u.cache_write_tokens, 0) AS total_tokens,
           u.cost_usd,
           COALESCE(u.cost_source, 'unknown') AS cost_source
    FROM runs r LEFT JOIN run_usage u ON u.run_id = r.id
    WHERE ($1::text IS NULL OR r.project_id = $1::text)
      AND ($2::interval IS NULL OR r.started_at >= now() - $2::interval)
)
"""


# Dispatch and first-output timestamps for the latency section. dispatched_at and first_output_at
# come from migration 004, so on a database that is behind, latency reports not recorded.
# Durations select only started_at/ended_at in their own CTE and still work there.
RUN_TIMES_CTE = """
WITH per_run AS (
    SELECT r.harness, r.started_at, r.ended_at, r.dispatched_at, r.first_output_at
    FROM runs r
    WHERE ($1::text IS NULL OR r.project_id = $1::text)
      AND ($2::interval IS NULL OR r.started_at >= now() - $2::interval)
)
"""


@dataclass(frozen=True)
class Scope:
    project: str | None
    since: timedelta | None
    limit: int
    group_by: str | None = None  # a key of SETTING_COLUMNS, or None for no settings section


# Run settings recorded by migration 006. Keys are the CLI names; values are the SQL columns, so
# the column name is never user input.
SETTING_COLUMNS = {
    "autocompact": "autocompact_window",
    "max_session_turns": "max_session_turns",
}


SectionBuilder = Callable[[Any, Scope], Awaitable[dict[str, Any]]]
SECTIONS: list[SectionBuilder] = []


def section(section_id: str, title: str, note: str) -> Callable[[SectionBuilder], SectionBuilder]:
    """Registers a report section and turns a missing table or column into a visible gap."""

    def register(build: SectionBuilder) -> SectionBuilder:
        async def run(conn: Any, scope: Scope) -> dict[str, Any]:
            try:
                # A savepoint per section: one failing query must not abort the others.
                async with conn.transaction():
                    body = await build(conn, scope)
            except (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError) as error:
                return {
                    "id": section_id,
                    "title": title,
                    "note": note,
                    "status": NOT_RECORDED,
                    "reason": str(error),
                    "rows": [],
                }
            return {"id": section_id, "title": title, "note": note, "status": "ok", **body}

        SECTIONS.append(run)
        return build

    return register


@section(
    "tokens_by_setting",
    "Tokens by run setting (autocompact window, max_session_turns)",
    "Needs --group-by. Groups runs by the limit they ran with; NULL = no such limit was set "
    "or the run predates migration 006. Same total and p50 definitions as tokens_by_kind.",
)
async def tokens_by_setting(conn: Any, scope: Scope) -> dict[str, Any]:
    if scope.group_by is None:
        return {"rows": [], "reason": "pass --group-by autocompact or max_session_turns"}
    column = SETTING_COLUMNS[scope.group_by]
    rows = await conn.fetch(
        RUN_CTE
        + f"""
        SELECT kind, harness, COALESCE(CAST({column} AS TEXT), 'NULL') AS setting,
               count(*) AS runs,
               count(*) FILTER (WHERE has_usage) AS runs_with_usage,
               sum(total_tokens)::bigint AS total_tokens,
               round(avg(total_tokens) FILTER (WHERE has_usage))::bigint AS avg_tokens_per_run,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY total_tokens)
                     FILTER (WHERE has_usage))::bigint AS p50_tokens_per_run
        FROM per_run
        GROUP BY 1, 2, 3 ORDER BY 1, 2, 3
        """,
        *_args(scope),
    )
    return {"rows": _records(rows)}


def _args(scope: Scope, limited: bool = False) -> tuple[Any, ...]:
    return (scope.project, scope.since, scope.limit) if limited else (scope.project, scope.since)


@section(
    "tokens_by_kind",
    "Tokens by run kind, harness, model",
    "Totals per group. "
    "total = input + output + cache_read + cache_write; reasoning is not added. "
    "p50/p95 are per run and only over runs with usage.",
)
async def tokens_by_kind(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        RUN_CTE
        + """
        SELECT kind, harness, model, count(*) AS runs,
               count(*) FILTER (WHERE has_usage) AS runs_with_usage,
               sum(input_tokens)::bigint AS input_tokens,
               sum(output_tokens)::bigint AS output_tokens,
               sum(cache_read_tokens)::bigint AS cache_read_tokens,
               sum(cache_write_tokens)::bigint AS cache_write_tokens,
               sum(reasoning_tokens)::bigint AS reasoning_tokens,
               sum(total_tokens)::bigint AS total_tokens,
               round((sum(cost_usd))::numeric, 4)::float AS reported_cost_usd,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY total_tokens)
                     FILTER (WHERE has_usage))::bigint AS p50_tokens_per_run,
               round(percentile_cont(0.95) WITHIN GROUP (ORDER BY total_tokens)
                     FILTER (WHERE has_usage))::bigint AS p95_tokens_per_run,
               count(*) FILTER (WHERE cost_source = 'unknown') AS cost_unknown_runs
        FROM per_run GROUP BY kind, harness, model ORDER BY kind, harness, model
        """,
        *_args(scope),
    )
    return {"rows": _records(rows)}


@section(
    "tokens_per_task",
    "Tokens per task",
    "Work and verify runs grouped by task; chief runs "
    "have no task and are reported in the chief section. Summary is across tasks with usage.",
)
async def tokens_per_task(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        RUN_CTE
        + """
        SELECT p.task_id, COALESCE(t.title, '-') AS title, count(*) AS runs,
               sum(p.total_tokens) FILTER (WHERE p.kind = 'work')::bigint AS work_tokens,
               sum(p.total_tokens) FILTER (WHERE p.kind = 'verify')::bigint AS verify_tokens,
               sum(p.total_tokens)::bigint AS total_tokens,
               sum(p.input_tokens)::bigint AS input_tokens,
               sum(p.output_tokens)::bigint AS output_tokens,
               sum(p.cache_read_tokens)::bigint AS cache_read_tokens
        FROM per_run p LEFT JOIN tasks t ON t.id = p.task_id
        WHERE p.task_id IS NOT NULL AND p.has_usage
        GROUP BY p.task_id, t.title ORDER BY total_tokens DESC LIMIT $3::int
        """,
        *_args(scope, limited=True),
    )
    summary = await conn.fetchrow(
        RUN_CTE
        + """
        SELECT count(*) AS tasks,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY tot))::bigint
               AS p50_tokens_per_task,
               round(percentile_cont(0.95) WITHIN GROUP (ORDER BY tot))::bigint
               AS p95_tokens_per_task,
               sum(tot)::bigint AS total_tokens
        FROM (SELECT p.task_id, sum(p.total_tokens) AS tot FROM per_run p
              WHERE p.task_id IS NOT NULL AND p.has_usage GROUP BY p.task_id) s
        """,
        *_args(scope),
    )
    return {"rows": _records(rows), "summary": _record(summary)}


@section(
    "chief_per_tick",
    "Chief tokens per tick",
    "A tick is one chief run; chief_ticks is not "
    "recorded yet, so trigger and news count are unavailable. Split by fresh vs resumed session. "
    "ticks_per_hour is null with fewer than 2 ticks or a span under 60s.",
)
async def chief_per_tick(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        RUN_CTE
        + """
        SELECT CASE WHEN resumed THEN 'resumed' ELSE 'fresh' END AS session,
               count(*) AS ticks,
               count(*) FILTER (WHERE has_usage) AS ticks_with_usage,
               round(avg(total_tokens) FILTER (WHERE has_usage))::bigint AS avg_tokens_per_tick,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY total_tokens)
                     FILTER (WHERE has_usage))::bigint AS p50_tokens_per_tick,
               round(percentile_cont(0.95) WITHIN GROUP (ORDER BY total_tokens)
                     FILTER (WHERE has_usage))::bigint AS p95_tokens_per_tick,
               sum(total_tokens)::bigint AS total_tokens,
               sum(cache_read_tokens)::bigint AS cache_read_tokens
        FROM per_run WHERE kind = 'chief' GROUP BY 1 ORDER BY 1
        """,
        *_args(scope),
    )
    summary = await conn.fetchrow(
        RUN_CTE
        + """
        SELECT count(*) AS ticks,
               CASE WHEN count(*) >= 2
                     AND EXTRACT(EPOCH FROM (max(started_at) - min(started_at))) >= 60
               THEN round((count(*) / (EXTRACT(EPOCH FROM (max(started_at)
                     - min(started_at))) / 3600.0))::numeric, 2)::float
               END AS ticks_per_hour
        FROM per_run WHERE kind = 'chief'
        """,
        *_args(scope),
    )
    return {"rows": _records(rows), "summary": _record(summary)}


@section(
    "cache",
    "Cache hit ratio by harness",
    "hit ratio = cache_read / (input + cache_read + "
    "cache_write). input_tokens is uncached input per the run_usage schema.",
)
async def cache(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        RUN_CTE
        + """
        SELECT harness, count(*) AS runs_with_usage,
               sum(input_tokens)::bigint AS input_tokens,
               sum(cache_read_tokens)::bigint AS cache_read_tokens,
               sum(cache_write_tokens)::bigint AS cache_write_tokens,
               round((sum(cache_read_tokens)::numeric
                      / NULLIF(sum(input_tokens + cache_read_tokens + cache_write_tokens), 0)),
                     4)::float AS cache_hit_ratio
        FROM per_run WHERE has_usage GROUP BY harness ORDER BY harness
        """,
        *_args(scope),
    )
    return {"rows": _records(rows)}


@section(
    "turns",
    "Per-turn context by harness",
    "A turn is one model call from run_turns (recorded from the stream). context = input + "
    "cache_read + cache_write, what each call re-sent. first/last = a run's first and last turn "
    "context, over runs with 2+ turns: their gap is the growth a run accumulates. Runs recorded "
    "before run_turns have no turns.",
)
async def turns(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        RUN_CTE
        + """
        , per_turn AS (
            SELECT p.id, p.harness, t.turn,
                   t.input_tokens + t.cache_read_tokens + t.cache_write_tokens AS context,
                   t.output_tokens, t.reasoning_tokens
            FROM per_run p JOIN run_turns t ON t.run_id = p.id
        ), per_run_turns AS (
            SELECT id, harness, count(*) AS turn_count,
                   (array_agg(context ORDER BY turn))[1] AS first_context,
                   (array_agg(context ORDER BY turn))[count(*)] AS last_context
            FROM per_turn GROUP BY id, harness
        )
        SELECT t.harness,
               count(DISTINCT t.id) AS runs_with_turns,
               count(*) AS turns,
               round(count(*)::numeric / count(DISTINCT t.id), 1)::float AS avg_turns_per_run,
               round(avg(t.context))::bigint AS avg_context_per_turn,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY t.context))::bigint
                   AS p50_context_per_turn,
               round(percentile_cont(0.95) WITHIN GROUP (ORDER BY t.context))::bigint
                   AS p95_context_per_turn,
               round(avg(t.output_tokens))::bigint AS avg_output_per_turn,
               round(avg(t.reasoning_tokens))::bigint AS avg_reasoning_per_turn,
               (SELECT round(avg(r.first_context))::bigint FROM per_run_turns r
                 WHERE r.harness = t.harness AND r.turn_count >= 2) AS avg_first_turn_context,
               (SELECT round(avg(r.last_context))::bigint FROM per_run_turns r
                 WHERE r.harness = t.harness AND r.turn_count >= 2) AS avg_last_turn_context
        FROM per_turn t GROUP BY t.harness ORDER BY t.harness
        """,
        *_args(scope),
    )
    return {"rows": _records(rows)}


@section(
    "durations", "Run duration by harness", "Seconds from started_at to ended_at, ended runs only."
)
async def durations(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        """
        WITH per_run AS (
            SELECT r.harness, r.started_at, r.ended_at FROM runs r
            WHERE ($1::text IS NULL OR r.project_id = $1::text)
              AND ($2::interval IS NULL OR r.started_at >= now() - $2::interval)
        )
        SELECT harness, count(*) AS ended_runs,
               round((percentile_cont(0.5) WITHIN GROUP (
                      ORDER BY EXTRACT(EPOCH FROM (ended_at - started_at))))::numeric, 2)::float
                      AS p50_seconds,
               round((percentile_cont(0.95) WITHIN GROUP (
                      ORDER BY EXTRACT(EPOCH FROM (ended_at - started_at))))::numeric, 2)::float
                      AS p95_seconds
        FROM per_run WHERE ended_at IS NOT NULL GROUP BY harness ORDER BY harness
        """,
        *_args(scope),
    )
    return {"rows": _records(rows)}


@section(
    "latency",
    "Dispatch and first-output latency by harness",
    "dispatch_to_start = "
    "started_at - dispatched_at; start_to_first_output = first_output_at - started_at. "
    "Reported as not recorded until the columns are populated.",
)
async def latency(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = _records(
        await conn.fetch(
            RUN_TIMES_CTE
            + """
            SELECT harness,
                   count(dispatched_at) AS dispatch_samples,
                   round((percentile_cont(0.5) WITHIN GROUP (
                          ORDER BY EXTRACT(EPOCH FROM (started_at - dispatched_at))))::numeric,
                         3)::float AS dispatch_to_start_p50_s,
                   round((percentile_cont(0.95) WITHIN GROUP (
                          ORDER BY EXTRACT(EPOCH FROM (started_at - dispatched_at))))::numeric,
                         3)::float AS dispatch_to_start_p95_s,
                   count(first_output_at) AS first_output_samples,
                   round((percentile_cont(0.5) WITHIN GROUP (
                          ORDER BY EXTRACT(EPOCH FROM (first_output_at - started_at))))::numeric,
                         3)::float AS start_to_first_output_p50_s,
                   round((percentile_cont(0.95) WITHIN GROUP (
                          ORDER BY EXTRACT(EPOCH FROM (first_output_at - started_at))))::numeric,
                         3)::float AS start_to_first_output_p95_s
            FROM per_run GROUP BY harness ORDER BY harness
            """,
            *_args(scope),
        )
    )
    if not any(row["dispatch_samples"] or row["first_output_samples"] for row in rows):
        return {"status": NOT_RECORDED, "rows": [], "reason": "no runs have phase timestamps"}
    return {"rows": rows}


@section(
    "table_sizes",
    "Table sizes",
    "Total size including indexes and TOAST. est_rows comes "
    "from pg_class.reltuples (planner estimate, not an exact count).",
)
async def table_sizes(conn: Any, scope: Scope) -> dict[str, Any]:
    found = await conn.fetch(
        """
        SELECT c.relname AS table_name, pg_total_relation_size(c.oid)::bigint AS total_bytes,
               GREATEST(c.reltuples, 0)::bigint AS est_rows
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname = ANY($1::text[])
        ORDER BY total_bytes DESC
        """,
        TABLES_OF_INTEREST,
    )
    rows = [
        {
            "table": record["table_name"],
            "total_bytes": record["total_bytes"],
            "size": human_bytes(record["total_bytes"]),
            "est_rows": record["est_rows"],
        }
        for record in found
    ]
    missing = sorted(set(TABLES_OF_INTEREST) - {record["table_name"] for record in found})
    return {"rows": rows, "missing_tables": missing}


@section(
    "event_bytes",
    "Event payload bytes by kind",
    "pg_column_size of events.payload, which is "
    "the stored (possibly compressed) size. Time window and project filters apply.",
)
async def event_bytes(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        """
        SELECT e.kind, count(*) AS events,
               sum(pg_column_size(e.payload))::bigint AS payload_bytes,
               round(avg(pg_column_size(e.payload)))::bigint AS avg_bytes,
               round(percentile_cont(0.95) WITHIN GROUP (
                   ORDER BY pg_column_size(e.payload)))::bigint AS p95_bytes
        FROM events e
        WHERE ($1::text IS NULL OR e.project_id = $1::text)
          AND ($2::interval IS NULL OR e.ts >= now() - $2::interval)
        GROUP BY e.kind ORDER BY payload_bytes DESC LIMIT $3::int
        """,
        *_args(scope, limited=True),
    )
    return {"rows": _records(rows)}


@section(
    "api_latency",
    "API latency (interim)",
    "audit_log only: mutating and agent routes. GET "
    "requests are not timed, so dashboard polling is absent.",
)
async def api_latency(conn: Any, scope: Scope) -> dict[str, Any]:
    rows = await conn.fetch(
        """
        SELECT action, count(*) AS requests,
               round(percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms))::int AS p50_ms,
               round(percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms))::int AS p95_ms,
               count(*) FILTER (WHERE status >= 500) AS server_errors
        FROM audit_log
        WHERE duration_ms IS NOT NULL
          AND ($1::text IS NULL OR project_id = $1::text)
          AND ($2::interval IS NULL OR ts >= now() - $2::interval)
        GROUP BY action ORDER BY requests DESC LIMIT $3::int
        """,
        *_args(scope, limited=True),
    )
    return {"rows": _records(rows)}


def _record(row: Any) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _records(rows: list[Any]) -> list[dict[str, Any]]:
    return [dict(row) for row in rows]


def human_bytes(count: int) -> str:
    if count < 1024:
        return f"{count} B"
    size = count / 1024
    for unit in ("KiB", "MiB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GiB"


async def collect(conn: Any, scope: Scope) -> dict[str, Any]:
    """Runs every section inside one READ ONLY transaction on the given connection."""
    async with conn.transaction(readonly=True):
        sections = [await run(conn, scope) for run in SECTIONS]
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "filters": {
            "project": scope.project,
            "since_seconds": int(scope.since.total_seconds()) if scope.since else None,
        },
        "sections": sections,
    }


async def connect(dsn: str) -> Any:
    # The session itself refuses writes, in addition to the read-only transaction in collect().
    return await asyncpg.connect(dsn, server_settings={"default_transaction_read_only": "on"})


def default_dsn() -> str:
    """The DSN the control plane uses, read from swarm.config (imported from ../server)."""
    sys.path.insert(0, str(SERVER_DIR))
    from swarm.config import Settings

    return Settings().database_url


def format_value(value: Any) -> str:
    if value is None:
        return "-"
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    return str(value)


def render_table(rows: list[dict[str, Any]]) -> list[str]:
    if not rows:
        return ["_no rows_", ""]
    columns = list(rows[0])
    lines = ["| " + " | ".join(columns) + " |", "|" + "|".join("---" for _ in columns) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(format_value(row[column]) for column in columns) + " |")
    return [*lines, ""]


def render_markdown(report: dict[str, Any]) -> str:
    filters = report["filters"]
    lines = [
        "# Swarm metrics report",
        "",
        f"Generated {report['generated_at']} · project={filters['project'] or 'all'} · "
        f"since={filters['since_seconds'] or 'all time'}s",
        "",
    ]
    for body in report["sections"]:
        lines += [f"## {body['title']}", "", body["note"], ""]
        if body["status"] == NOT_RECORDED:
            lines += [f"**{NOT_RECORDED}** ({body.get('reason', 'no data')})", ""]
            continue
        lines += render_table(body["rows"])
        if body.get("summary"):
            lines += render_table([body["summary"]])
        if body.get("missing_tables"):
            lines += [f"Tables not created: {', '.join(body['missing_tables'])}", ""]
    return "\n".join(lines)


def parse_since(text: str) -> timedelta:
    match = re.fullmatch(r"(\d+)([smhd])", text)
    if not match:
        raise argparse.ArgumentTypeError("use a number and s, m, h, or d, e.g. 7d")
    unit = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}[match.group(2)]
    return timedelta(**{unit: int(match.group(1))})


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read-only token, latency, and bytes baseline.")
    parser.add_argument("--project", help="limit to one project id")
    parser.add_argument("--since", type=parse_since, help="window, e.g. 24h or 7d")
    parser.add_argument("--limit", type=int, default=20, help="rows per ranked table")
    parser.add_argument("--dsn", help="override the server database URL")
    parser.add_argument("--json", action="store_true", help="print machine-readable output")
    parser.add_argument(
        "--group-by",
        choices=sorted(SETTING_COLUMNS),
        help="group tokens by a run setting: autocompact window or max_session_turns",
    )
    return parser


async def main_async(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    conn = await connect(args.dsn or default_dsn())
    try:
        report = await collect(conn, Scope(args.project, args.since, args.limit, args.group_by))
    finally:
        await conn.close()
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_markdown(report))
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(main_async()))


if __name__ == "__main__":
    main()

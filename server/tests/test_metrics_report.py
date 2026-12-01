# ABOUTME: Tests scripts/metrics_report.py against a migrated test database with known runs,
# ABOUTME: usage, and audit rows, checking the numbers, the filters, and the read-only guarantee.
import argparse
import importlib.util
import sys
from datetime import timedelta
from pathlib import Path

import asyncpg
import pytest

from swarm.store.db import Store
from tests.conftest import TEST_DSN

pytestmark = pytest.mark.postgres

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "metrics_report.py"
_spec = importlib.util.spec_from_file_location("metrics_report", SCRIPT)
metrics_report = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = metrics_report  # dataclasses looks the module up by name
_spec.loader.exec_module(metrics_report)


async def _seed(store: Store) -> None:
    pool = store.pool
    await store.create_project("p1", {}, "name: p1\n")
    await store.create_project("p2", {}, "name: p2\n")
    await pool.execute(
        "INSERT INTO agents (id, project_id, role, kind, ordinal, harness) "
        "VALUES ('a1', 'p1', 'worker', 'worker', 1, 'claude')"
    )
    await pool.execute(
        "INSERT INTO tasks (id, project_id, title, role) VALUES ('t1', 'p1', 'Task one', 'worker')"
    )
    runs = [
        # id, project, kind, harness, model, task, resumed, ended_s, dispatched_s, first_s
        ("r1", "p1", "work", "claude", "m-a", "t1", None, 10, -2, 1),
        ("r2", "p1", "work", "claude", "m-a", "t1", None, 20, None, None),
        ("r3", "p1", "chief", "codex", "gpt", None, "sess-1", None, None, None),
        ("r4", "p1", "work", "codex", "gpt", None, None, 5, None, None),
        ("r5", "p2", "work", "claude", "m-a", None, None, 99, None, None),
    ]
    for run_id, project, kind, harness, model, task, resumed, ended, dispatched, first in runs:
        await pool.execute(
            "INSERT INTO runs (id, project_id, agent_id, task_id, kind, harness, model, account, "
            "prompt, instructions, status, resumed_session, started_at, ended_at, dispatched_at, "
            "first_output_at) VALUES ($1, $2, 'a1', $3, $4, $5, $6, 'acct', '', '', 'succeeded', "
            "$7, now(), CASE WHEN $8::int IS NULL THEN NULL ELSE now() + make_interval(secs => $8::int) END, "
            "CASE WHEN $9::int IS NULL THEN NULL ELSE now() + make_interval(secs => $9::int) END, "
            "CASE WHEN $10::int IS NULL THEN NULL ELSE now() + make_interval(secs => $10::int) END)",
            run_id,
            project,
            task,
            kind,
            harness,
            model,
            resumed,
            ended,
            dispatched,
            first,
        )
    usage = [
        # run, input, output, cache_read, cache_write, cost_usd, cost_source
        ("r1", 10, 5, 85, 0, 0.5, "reported"),
        ("r2", 20, 10, 70, 0, None, "unknown"),
        ("r3", 5, 5, 0, 0, None, "unknown"),
        ("r5", 1, 1, 0, 0, None, "unknown"),
    ]
    for run_id, inp, out, cache_read, cache_write, cost, source in usage:
        await pool.execute(
            "INSERT INTO run_usage (run_id, input_tokens, output_tokens, cache_read_tokens, "
            "cache_write_tokens, cost_usd, cost_source, usage_source) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,'claude.result')",
            run_id,
            inp,
            out,
            cache_read,
            cache_write,
            cost,
            source,
        )
    # r1's two model calls: context 95 then 135 (input + cache_read + cache_write).
    await pool.execute(
        "INSERT INTO run_turns (run_id, turn, input_tokens, output_tokens, cache_read_tokens, "
        "cache_write_tokens, reasoning_tokens) VALUES ('r1', 1, 10, 3, 85, 0, 1), "
        "('r1', 2, 5, 2, 120, 10, 1)"
    )
    await pool.execute(
        "INSERT INTO audit_log (actor, actor_kind, action, project_id, status, duration_ms) "
        "VALUES ('local', 'user', 'POST /api/projects/p1/goal', 'p1', 500, 40)"
    )


def _section(report: dict, section_id: str) -> dict:
    return next(body for body in report["sections"] if body["id"] == section_id)


async def test_report_numbers_match_seeded_runs(store: Store):
    await _seed(store)
    async with store.pool.acquire() as conn:
        report = await metrics_report.collect(conn, metrics_report.Scope("p1", None, 20))

    kinds = {
        (row["kind"], row["harness"]): row for row in _section(report, "tokens_by_kind")["rows"]
    }
    claude_work = kinds[("work", "claude")]
    assert claude_work["runs"] == 2
    assert claude_work["runs_with_usage"] == 2
    assert claude_work["total_tokens"] == 200  # 100 + 100; project p2's run is excluded
    assert claude_work["p50_tokens_per_run"] == 100
    assert claude_work["reported_cost_usd"] == 0.5
    assert claude_work["cost_unknown_runs"] == 1
    assert kinds[("work", "codex")]["runs_with_usage"] == 0

    tasks = _section(report, "tokens_per_task")
    assert tasks["rows"] == [
        {
            "task_id": "t1",
            "title": "Task one",
            "runs": 2,
            "work_tokens": 200,
            "verify_tokens": None,
            "total_tokens": 200,
            "input_tokens": 30,
            "output_tokens": 15,
            "cache_read_tokens": 155,
        }
    ]
    assert tasks["summary"]["tasks"] == 1

    turns = _section(report, "turns")
    assert turns["status"] == "ok"
    assert turns["rows"] == [
        {
            "harness": "claude",
            "runs_with_turns": 1,
            "turns": 2,
            "avg_turns_per_run": 2.0,
            "avg_context_per_turn": 115,
            "p50_context_per_turn": 115,
            "p95_context_per_turn": 133,
            "avg_output_per_turn": 3,
            "avg_reasoning_per_turn": 1,
            "avg_first_turn_context": 95,
            "avg_last_turn_context": 135,
        }
    ]
    assert "turn" in metrics_report.render_markdown(report).lower()

    chief = _section(report, "chief_per_tick")
    assert chief["rows"][0]["session"] == "resumed"
    assert chief["rows"][0]["total_tokens"] == 10
    assert chief["summary"]["ticks"] == 1
    assert chief["summary"]["ticks_per_hour"] is None  # one tick has no rate

    claude_cache = next(r for r in _section(report, "cache")["rows"] if r["harness"] == "claude")
    assert claude_cache["cache_hit_ratio"] == pytest.approx(155 / 185, abs=1e-4)

    claude_durations = next(
        r for r in _section(report, "durations")["rows"] if r["harness"] == "claude"
    )
    assert claude_durations["ended_runs"] == 2
    assert claude_durations["p50_seconds"] == pytest.approx(15.0, abs=0.01)

    latency = next(r for r in _section(report, "latency")["rows"] if r["harness"] == "claude")
    assert latency["dispatch_to_start_p50_s"] == pytest.approx(2.0, abs=0.01)
    assert latency["first_output_samples"] == 1

    api = _section(report, "api_latency")
    assert api["rows"][0] == {
        "action": "POST /api/projects/p1/goal",
        "requests": 1,
        "p50_ms": 40,
        "p95_ms": 40,
        "server_errors": 1,
    }

    sizes = _section(report, "table_sizes")
    assert "runs" in {row["table"] for row in sizes["rows"]}
    assert "chief_ticks" in sizes["missing_tables"]

    markdown = metrics_report.render_markdown(report)
    assert "## Tokens by run kind, harness, model" in markdown


async def test_chief_ticks_per_hour_uses_real_span(store: Store):
    await _seed(store)
    # The seeded chief run started now(); add one two hours earlier so two ticks span 2h.
    await store.pool.execute(
        "INSERT INTO runs (id, project_id, agent_id, kind, harness, model, account, prompt, "
        "instructions, status, started_at, ended_at) VALUES ('r6', 'p1', 'a1', 'chief', 'codex', "
        "'gpt', 'acct', '', '', 'succeeded', now() - interval '2 hours', now() - interval '2 hours')"
    )
    async with store.pool.acquire() as conn:
        report = await metrics_report.collect(conn, metrics_report.Scope("p1", None, 20))
    summary = _section(report, "chief_per_tick")["summary"]
    assert summary["ticks"] == 2
    assert summary["ticks_per_hour"] == pytest.approx(1.0, abs=0.01)


async def test_missing_table_is_reported_not_fatal(store: Store):
    await _seed(store)
    await store.pool.execute("DROP TABLE audit_log")
    async with store.pool.acquire() as conn:
        report = await metrics_report.collect(conn, metrics_report.Scope(None, None, 20))

    api = _section(report, "api_latency")
    assert api["status"] == metrics_report.NOT_RECORDED
    assert _section(report, "tokens_by_kind")["status"] == "ok"
    assert "not recorded" in metrics_report.render_markdown(report)


async def test_connection_refuses_writes():
    conn = await metrics_report.connect(TEST_DSN)
    try:
        assert await conn.fetchval("SHOW default_transaction_read_only") == "on"
        with pytest.raises(asyncpg.ReadOnlySQLTransactionError):
            await conn.execute("CREATE TABLE should_not_exist (id int)")
    finally:
        await conn.close()


def test_parse_since_accepts_units_and_rejects_others():
    assert metrics_report.parse_since("7d") == timedelta(days=7)
    assert metrics_report.parse_since("90m") == timedelta(minutes=90)
    with pytest.raises(argparse.ArgumentTypeError, match="use a number"):
        metrics_report.parse_since("yesterday")


async def test_run_settings_are_stored_and_grouped(store: Store):
    await _seed(store)
    pool = store.pool
    # Settings are written by the runner at create time (migration 006); seed them directly here.
    await pool.execute("UPDATE runs SET autocompact_window = '100000' WHERE id IN ('r1', 'r2')")
    await pool.execute("UPDATE runs SET autocompact_window = 'auto' WHERE id = 'r4'")
    await pool.execute("UPDATE runs SET max_session_turns = 3 WHERE id = 'r3'")
    row = await pool.fetchrow(
        "SELECT autocompact_window, max_session_turns FROM runs WHERE id='r1'"
    )
    assert dict(row) == {"autocompact_window": "100000", "max_session_turns": None}

    async with store.pool.acquire() as conn:
        by_window = await metrics_report.collect(
            conn, metrics_report.Scope("p1", None, 20, "autocompact")
        )
        by_turns = await metrics_report.collect(
            conn, metrics_report.Scope("p1", None, 20, "max_session_turns")
        )
        ungrouped = await metrics_report.collect(conn, metrics_report.Scope("p1", None, 20))

    windows = {
        (r["kind"], r["harness"], r["setting"]): r
        for r in _section(by_window, "tokens_by_setting")["rows"]
    }
    assert windows[("work", "claude", "100000")]["runs"] == 2
    assert windows[("work", "claude", "100000")]["total_tokens"] == 200
    assert windows[("work", "codex", "auto")]["runs"] == 1
    assert windows[("chief", "codex", "NULL")]["runs"] == 1  # no window set
    turns = _section(by_turns, "tokens_by_setting")["rows"]
    assert {(r["setting"], r["runs"]) for r in turns if r["kind"] == "chief"} == {("3", 1)}

    # Without --group-by the section is present but empty, and says how to get rows.
    unset = _section(ungrouped, "tokens_by_setting")
    assert unset["status"] == "ok"
    assert unset["rows"] == []
    assert "--group-by" in unset["reason"]

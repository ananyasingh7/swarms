# ABOUTME: Unit tests for the staging seed helper: spec generation, token and wall-time math, and
# ABOUTME: the per-project report. The helper lives in scripts/, so it is loaded by file path.
import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest
import yaml

from tests.conftest import CHECKOUT_TAG

_HELPER = Path(__file__).resolve().parents[2] / "scripts" / "staging_seed.py"
_spec = importlib.util.spec_from_file_location("staging_seed", _HELPER)
staging = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = staging  # dataclasses look the module up by name
_spec.loader.exec_module(staging)

PROJECT = staging.SMOKE_PROJECTS[0]


def test_smoke_projects_are_the_four_small_ones_with_one_or_two_tasks():
    names = [project.name for project in staging.SMOKE_PROJECTS]
    assert names == ["wc-lite", "wisp-maze", "sleigh-watch", "unit-swap"]
    assert all(1 <= len(project.tasks) <= 2 for project in staging.SMOKE_PROJECTS)


def test_fake_spec_uses_the_fake_harness_and_no_turn_cap():
    spec = yaml.safe_load(staging.project_yaml(PROJECT, Path("/tmp/r/wc-lite"), live=False))
    assert spec["project"] == "wc-lite"
    assert spec["repo"] == "/tmp/r/wc-lite"
    assert spec["chief"]["harness"] == "fake"
    assert spec["roles"][0]["harness"] == "fake"
    assert [role["kind"] for role in spec["roles"]] == ["worker", "verifier"]
    assert "policy" not in spec


def test_live_spec_is_cheap_tier_only_with_a_hard_turn_cap():
    spec = yaml.safe_load(staging.project_yaml(PROJECT, Path("/tmp/r/wc-lite"), live=True))
    assert spec["chief"]["harness"] == "pi"
    assert spec["roles"][0]["tier"] == "cheap"
    assert spec["policy"]["max_turns_per_task"] == staging.LIVE_TURN_CAP
    assert spec["policy"]["max_attempts_per_task"] == 1
    assert spec["policy"]["daily_budget_usd"] == {"openrouter": 0.5}


def test_settled_needs_tasks_and_all_terminal_statuses():
    assert not staging.settled([])
    assert not staging.settled([{"status": "done"}, {"status": "running"}])
    assert staging.settled([{"status": "done"}, {"status": "failed"}])


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"usage": {"input_tokens": 100, "output_tokens": 20, "cached_input_tokens": 80}}, 120),
        ({"tokens": {"input": 10, "output": 5, "reasoning": 2, "cache": {"read": 99}}}, 17),
        ({"tokens": {"total": 42}}, 42),
        ({"tokens": 7}, 7),
        ({"tokens": True}, None),
        ({"cost_usd": 0.01}, None),
        ({}, None),
    ],
)
def test_tokens_in_reads_each_harness_shape(payload, expected):
    assert staging.tokens_in(payload) == expected


def test_run_tokens_prefers_step_usage_over_the_final_result():
    events = [
        ("usage", {"tokens": {"input": 10, "output": 5}}),
        ("usage", {"tokens": {"input": 20, "output": 5}}),
        ("result", {"usage": {"input_tokens": 999, "output_tokens": 999}}),
    ]
    assert staging.run_tokens(events) == 40


def test_run_tokens_falls_back_to_result_and_is_none_without_counts():
    assert staging.run_tokens([("result", {"usage": {"input_tokens": 3, "output_tokens": 4}})]) == 7
    assert staging.run_tokens([("result", {"success": True, "cost_usd": 0.01})]) is None


def test_wall_seconds_is_none_until_every_task_settles():
    created = "2026-11-29T10:00:00+00:00"
    tasks = [
        {"status": "done", "updated_at": "2026-11-29T10:00:30+00:00"},
        {"status": "failed", "updated_at": "2026-11-29T10:01:10+00:00"},
    ]
    assert staging.wall_seconds(created, tasks) == 70
    assert (
        staging.wall_seconds(created, [*tasks, {"status": "running", "updated_at": created}])
        is None
    )


def test_build_report_counts_outcomes_and_keeps_unknown_tokens_visible():
    views = {
        "wc-lite": {
            "created_at": "2026-11-29T10:00:00+00:00",
            "tasks": [
                {"status": "done", "updated_at": "2026-11-29T10:00:20+00:00"},
                {"status": "failed", "updated_at": "2026-11-29T10:00:40+00:00"},
            ],
        }
    }
    usage = {"wc-lite": staging.Usage(tokens=None, cost_usd=0.02, runs=3)}
    (row,) = staging.build_report(views, usage)
    assert (row.done, row.failed, row.runs, row.tokens, row.wall_s) == (1, 1, 3, None, 40)
    text = staging.format_report([row])
    assert "n/a" in text and "$0.0200" in text and "40s" in text


def test_review_tasks_do_not_count_as_done_work_but_their_failures_show():
    created = "2026-11-29T10:00:00+00:00"
    views = {
        "wc-lite": {
            "created_at": created,
            "tasks": [
                {"status": "done", "updated_at": created, "review_of": None},
                {"status": "done", "updated_at": created, "review_of": "t_work"},
                {"status": "failed", "updated_at": created, "review_of": "t_other"},
            ],
        }
    }
    (row,) = staging.build_report(views, {})
    assert (row.done, row.failed) == (1, 1)


# Named per checkout so concurrent test runs never drop each other's probe database.
PROBE_DB = f"swarm_staging_probe_{CHECKOUT_TAG}"
PROBE_DSN = f"postgresql://localhost/{PROBE_DB}"


@pytest.fixture
async def probe_db():
    """A throwaway database named like a staging one; the seed helper only reads it."""
    admin = await asyncpg.connect("postgresql://localhost/postgres")
    await admin.execute(f'DROP DATABASE IF EXISTS "{PROBE_DB}" WITH (FORCE)')
    await admin.execute(f'CREATE DATABASE "{PROBE_DB}"')
    await admin.close()
    conn = await asyncpg.connect(PROBE_DSN)
    try:
        yield conn
    finally:
        await conn.close()
        admin = await asyncpg.connect("postgresql://localhost/postgres")
        await admin.execute(f'DROP DATABASE IF EXISTS "{PROBE_DB}" WITH (FORCE)')
        await admin.close()


@pytest.mark.postgres
async def test_usage_reads_run_usage_and_leaves_cache_reads_out(probe_db):
    await probe_db.execute(
        """
        CREATE TABLE runs (id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                            cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0);
        CREATE TABLE run_usage (run_id TEXT PRIMARY KEY, input_tokens BIGINT NOT NULL DEFAULT 0,
                                output_tokens BIGINT NOT NULL DEFAULT 0,
                                cache_read_tokens BIGINT NOT NULL DEFAULT 0);
        INSERT INTO runs VALUES ('r1', 'p', 0.5), ('r2', 'p', 0.25), ('r3', 'p', 0), ('r4', 'q', 1);
        INSERT INTO run_usage VALUES ('r1', 100, 20, 9999), ('r2', 0, 0, 0);
        """
    )
    result = await staging.usage_by_project(PROBE_DSN, ["p", "q"])
    assert result["p"] == staging.Usage(tokens=120, cost_usd=0.75, runs=3)
    assert result["q"] == staging.Usage(tokens=None, cost_usd=1.0, runs=1)


@pytest.mark.postgres
async def test_usage_falls_back_to_usage_events_without_run_usage(probe_db):
    await probe_db.execute(
        """
        CREATE TABLE runs (id TEXT PRIMARY KEY, project_id TEXT NOT NULL,
                            cost_usd DOUBLE PRECISION NOT NULL DEFAULT 0);
        CREATE TABLE events (id BIGSERIAL PRIMARY KEY, project_id TEXT, run_id TEXT,
                             kind TEXT NOT NULL, payload JSONB NOT NULL DEFAULT '{}');
        INSERT INTO runs VALUES ('r1', 'p', 0.1), ('r2', 'p', 0);
        INSERT INTO events (project_id, run_id, kind, payload) VALUES
          ('p', 'r1', 'usage', '{"tokens": {"input": 10, "output": 5}}'),
          ('p', 'r1', 'result', '{"usage": {"input_tokens": 999, "output_tokens": 999}}'),
          ('p', 'r2', 'result', '{"success": true, "cost_usd": 0.0}');
        """
    )
    result = await staging.usage_by_project(PROBE_DSN, ["p"])
    assert result["p"] == staging.Usage(tokens=15, cost_usd=0.1, runs=2)


def test_live_spec_passes_the_product_spec_validator():
    from swarm.spec import ProjectSpec

    text = staging.project_yaml(PROJECT, Path("/tmp/r/wc-lite"), live=True)
    spec = ProjectSpec.from_yaml(text)
    assert {role.tier for role in spec.roles} == {"cheap"}
    assert spec.policy.max_turns_per_task == staging.LIVE_TURN_CAP
    assert spec.policy.max_review_turns == 1
    assert spec.policy.daily_budget_usd == {"openrouter": 0.5}


def test_fake_spec_passes_the_product_spec_validator():
    from swarm.spec import ProjectSpec

    text = staging.project_yaml(PROJECT, Path("/tmp/r/wc-lite"), live=False)
    spec = ProjectSpec.from_yaml(text)
    assert [role.kind for role in spec.roles] == ["worker", "verifier"]
    assert all(role.harness == "fake" for role in spec.roles)


def test_seed_refuses_a_repo_folder_left_by_an_earlier_seed(tmp_path, capsys, monkeypatch):
    """Re-seeding a staging run reuses its folder; that must fail cleanly, not with a traceback."""
    (tmp_path / "repos" / PROJECT.name).mkdir(parents=True)
    dsn = "postgresql://localhost/swarm_staging_reseed"
    args = ["--url", "http://127.0.0.1:1", "--stage-dir", str(tmp_path), "--dsn", dsn]
    monkeypatch.setattr(sys, "argv", ["staging_seed.py", *args])

    assert staging.main() == 1

    captured = capsys.readouterr()
    assert "seed failed: " in captured.err
    assert "already seeded" in captured.err
    assert "Traceback" not in captured.err
    assert not (tmp_path / "repos" / "unit-swap").exists()  # nothing created before the refusal


def test_seed_refusal_happens_before_any_project_is_created(tmp_path, monkeypatch):
    """A half-seeded folder would leave some projects behind, so the check covers every repo."""
    (tmp_path / "repos" / "unit-swap").mkdir(parents=True)
    args = SimpleNamespace(
        url="http://127.0.0.1:1",
        stage_dir=str(tmp_path),
        dsn="postgresql://localhost/swarm_staging_reseed",
        live=False,
        timeout=1,
    )

    def no_api(*_args, **_kwargs):
        raise AssertionError("the API must not be called once a repo already exists")

    monkeypatch.setattr(staging, "api", no_api)
    with pytest.raises(staging.SeedError, match="already seeded"):
        asyncio.run(staging.seed(args))
    assert not (tmp_path / "repos" / "wc-lite").exists()

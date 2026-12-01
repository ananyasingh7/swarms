# ABOUTME: Chief resume is reset on the measured size of the last tick (input + cache read + write),
# ABOUTME: not on tick count. Multi-tick flows with fake agents: a small session resumes, a grown one
# ABOUTME: starts fresh, and the checkpoint seed carries the goal across the reset.
from datetime import UTC, datetime, timedelta

import pytest

from swarm.adapters.base import RunUsage
from swarm.dispatcher import spec_of
from tests.test_team import CHEAP, team_yaml

pytestmark = pytest.mark.postgres

CHIEF_ID = "demo.chief-1"
CHIEF = "{harness: fake, model: chief-team, provider: chief, heartbeat_minutes: 10}"
GOAL_CHECKPOINT = "GOAL: ship the measured chief reset"
SMALL = dict(input_tokens=3_000, cache_read_tokens=6_000, cache_write_tokens=0)  # 9k < 15k cap
GROWN = dict(input_tokens=2_000, cache_read_tokens=150_000, cache_write_tokens=30_000)  # 182k


async def project_with_goal_checkpoint(svc) -> None:
    await svc.dispatcher.create_project(team_yaml(svc.tmp / "repo", [CHEAP], chief=CHIEF))
    task = await svc.store.create_task("demo", "a task", None, status="done")
    await svc.store.add_checkpoint(task["id"], None, "worker", GOAL_CHECKPOINT, None)


async def finish_chief_tick(svc, session_id: str, usage: dict, ended_ago=timedelta(minutes=121)):
    """Record one finished chief run that owns `session_id` and reported `usage`, and make it the
    chief's current session for the target the dispatcher resolves."""
    project = await svc.store.get_project("demo")
    chief = next(a for a in await svc.store.list_agents("demo") if a["id"] == CHIEF_ID)
    target = await svc.dispatcher.resolve_target(
        project, spec_of(project), chief, between_tasks=True
    )
    run = await svc.store.create_run(
        project_id="demo",
        agent_id=CHIEF_ID,
        kind="chief",
        harness="fake",
        model="chief-team",
        provider="chief",
        account="chief",
        prompt="p",
        instructions="i",
    )
    await svc.store.update_run(
        run["id"],
        status="succeeded",
        ended_at=datetime.now(UTC) - ended_ago,
        session_id=session_id,
    )
    await svc.store.record_run_usage(run["id"], RunUsage(source="test", **usage))
    await svc.store.set_agent_session(CHIEF_ID, session_id, target.label())
    await svc.store.set_agent_status(CHIEF_ID, "idle")


async def tick(svc, monkeypatch) -> dict:
    """One chief wake. Returns the kwargs the dispatcher handed the runner."""
    started: list[dict] = []

    async def record(**kwargs):
        started.append(kwargs)

    monkeypatch.setattr(svc.dispatcher.runner, "start", record)
    project = await svc.store.get_project("demo")
    await svc.dispatcher._maybe_wake_chief(project, spec_of(project), datetime.now(UTC))
    assert len(started) == 1
    return started[0]


async def test_small_session_under_the_measured_cap_resumes(swarm, monkeypatch):
    await project_with_goal_checkpoint(swarm)
    await finish_chief_tick(swarm, "sess-1", SMALL)
    kwargs = await tick(swarm, monkeypatch)
    assert kwargs["resume_session"] == "sess-1"
    assert GOAL_CHECKPOINT not in kwargs["prompt"]


async def test_grown_session_over_the_measured_cap_is_dropped_and_seeded(swarm, monkeypatch):
    await project_with_goal_checkpoint(swarm)
    await finish_chief_tick(swarm, "sess-1", GROWN)
    kwargs = await tick(swarm, monkeypatch)
    assert kwargs["resume_session"] is None
    assert GOAL_CHECKPOINT in kwargs["prompt"]


async def test_measured_cap_drops_a_run_whose_per_call_size_is_small(swarm, monkeypatch):
    # 20 model calls of ~9k prompt each: the per-call size passes _cheap_resume, but the run's
    # measured total (182k) is over the 15k cap, so the measured check drops the resume.
    await project_with_goal_checkpoint(swarm)
    await finish_chief_tick(swarm, "sess-1", {**GROWN, "api_calls": 20})
    kwargs = await tick(swarm, monkeypatch)
    assert kwargs["resume_session"] is None
    assert GOAL_CHECKPOINT in kwargs["prompt"]
    skipped = await swarm.store.list_events(project_id="demo", kinds=["resume_skipped"], limit=5)
    assert skipped and skipped[0]["payload"]["reason"] == "measured-context-cap"


async def test_multi_tick_flow_resumes_small_then_resets_on_growth(swarm, monkeypatch):
    await project_with_goal_checkpoint(swarm)

    # Tick 1: no session yet, so a fresh start seeded with the goal.
    first = await tick(swarm, monkeypatch)
    assert first["resume_session"] is None
    assert GOAL_CHECKPOINT in first["prompt"]

    # Tick 2: the first run stayed small, so the session resumes and no seed is sent.
    await finish_chief_tick(swarm, "sess-1", SMALL)
    second = await tick(swarm, monkeypatch)
    assert second["resume_session"] == "sess-1"
    assert GOAL_CHECKPOINT not in second["prompt"]

    # Tick 3: the second run grew past the cap, so the resume is dropped and the goal reseeded.
    await finish_chief_tick(swarm, "sess-1", GROWN)
    third = await tick(swarm, monkeypatch)
    assert third["resume_session"] is None
    assert GOAL_CHECKPOINT in third["prompt"]


async def test_no_tick_count_gate_resumes_many_small_ticks(swarm, monkeypatch):
    # Ten small ticks in a row keep resuming: the reset follows size, not how many ticks ran.
    await project_with_goal_checkpoint(swarm)
    for _ in range(10):
        await finish_chief_tick(swarm, "sess-1", SMALL)
        kwargs = await tick(swarm, monkeypatch)
        assert kwargs["resume_session"] == "sess-1"

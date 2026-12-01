# ABOUTME: Chief heartbeat cadence: an idle board (no open tasks, no news) wakes the chief on the
# ABOUTME: long idle heartbeat, while open work or news keeps the regular heartbeat and wake path.
from datetime import UTC, datetime, timedelta

import pytest

from swarm.dispatcher import spec_of
from tests.test_team import CHEAP, team_yaml

pytestmark = pytest.mark.postgres

CHIEF_ID = "demo.chief-1"
HEARTBEAT_10 = "{harness: fake, model: chief-team, provider: chief, heartbeat_minutes: 10}"


async def start_chief_after(svc, ended_ago: timedelta, chief: str = HEARTBEAT_10) -> None:
    """Project with a finished chief run that ended `ended_ago` ago, and its run_started cursor."""
    await svc.dispatcher.create_project(team_yaml(svc.tmp / "repo", [CHEAP], chief=chief))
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
    await svc.bus.emit("run_started", project_id="demo", run_id=run["id"], agent_id=CHIEF_ID)
    await svc.store.update_run(
        run["id"], status="succeeded", ended_at=datetime.now(UTC) - ended_ago
    )


async def wakes(svc, monkeypatch) -> list[dict]:
    """Runs `_maybe_wake_chief` now and returns the chief runs it would have started."""
    started: list[dict] = []

    async def record(**kwargs):
        started.append(kwargs)

    monkeypatch.setattr(svc.dispatcher.runner, "start", record)
    project = await svc.store.get_project("demo")
    await svc.dispatcher._maybe_wake_chief(project, spec_of(project), datetime.now(UTC))
    return started


async def test_idle_board_without_news_waits_out_the_idle_heartbeat(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(minutes=30))
    assert await wakes(swarm, monkeypatch) == []


async def test_idle_board_without_news_wakes_after_the_idle_heartbeat(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(minutes=121))
    assert len(await wakes(swarm, monkeypatch)) == 1


async def test_open_task_keeps_the_regular_heartbeat(swarm, monkeypatch):
    # 16 min clears the 10-min heartbeat and the 15-min routine batch that flowing work uses.
    await start_chief_after(swarm, timedelta(minutes=16))
    await swarm.store.create_task("demo", "still going", None, status="ready")
    assert len(await wakes(swarm, monkeypatch)) == 1


async def test_news_wakes_an_idle_board_at_once(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(minutes=30))
    await swarm.bus.emit("task_done", project_id="demo", task_id=None)
    assert len(await wakes(swarm, monkeypatch)) == 1


async def test_merge_on_a_dry_board_waits_the_routine_batch(swarm, monkeypatch):
    # A merge is routine: five minutes after the last turn is inside the 15-minute batch.
    await start_chief_after(swarm, timedelta(minutes=5))
    await swarm.bus.emit("merged", project_id="demo", task_id=None)
    assert await wakes(swarm, monkeypatch) == []


async def test_planning_news_coalesces_over_the_two_minute_floor(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(seconds=60))
    await swarm.bus.emit("task_done", project_id="demo", task_id=None)
    assert await wakes(swarm, monkeypatch) == []


async def test_planning_news_wakes_after_the_two_minute_floor(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(minutes=3))
    await swarm.bus.emit("task_done", project_id="demo", task_id=None)
    assert len(await wakes(swarm, monkeypatch)) == 1


async def test_agent_message_coalesces_over_the_planning_floor(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(seconds=60))
    await swarm.bus.emit(
        "message", {"from": "demo.w1", "body": "done"}, project_id="demo", agent_id=CHIEF_ID
    )
    assert await wakes(swarm, monkeypatch) == []


async def test_agent_message_wakes_after_the_planning_floor(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(minutes=3))
    await swarm.bus.emit(
        "message", {"from": "demo.w1", "body": "done"}, project_id="demo", agent_id=CHIEF_ID
    )
    assert len(await wakes(swarm, monkeypatch)) == 1


async def test_human_message_wakes_the_chief_at_once(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(seconds=60))
    await swarm.bus.emit(
        "message", {"from": "user", "body": "change course"}, project_id="demo", agent_id=CHIEF_ID
    )
    assert len(await wakes(swarm, monkeypatch)) == 1


async def test_run_and_quota_events_never_wake_the_chief(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(seconds=60))
    await swarm.bus.emit("run_started", {}, project_id="demo", agent_id="demo.w1")
    await swarm.bus.emit("quota_paused", {"providers": ["acct"]}, project_id="demo")
    await swarm.bus.emit("quota_resumed", {"providers": ["acct"]}, project_id="demo")
    await swarm.bus.emit(
        "quota_probe", {"account": "acct", "ok": True, "detail": ""}, project_id="demo"
    )
    assert await wakes(swarm, monkeypatch) == []


async def test_chief_own_task_creation_is_not_news(swarm, monkeypatch):
    await start_chief_after(swarm, timedelta(seconds=60))
    await swarm.bus.emit(
        "task_created",
        {"title": "t", "role": None, "agent": None, "tier": None, "why": None, "by": CHIEF_ID},
        project_id="demo",
        task_id="t1",
    )
    assert await wakes(swarm, monkeypatch) == []


async def test_dashboard_message_wakes_the_chief_at_once(swarm, monkeypatch):
    # The dashboard route calls send_message with no sender (from=None): that is the human.
    await start_chief_after(swarm, timedelta(seconds=60))
    await swarm.dispatcher.send_message("demo", "chief", "change course", None)
    assert len(await wakes(swarm, monkeypatch)) == 1

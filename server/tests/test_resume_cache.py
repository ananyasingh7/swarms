# ABOUTME: Cold-resume refusal: a session resumes only while its prompt cache is warm or its
# ABOUTME: transcript is small; otherwise the worker or chief starts fresh with a briefing.
from datetime import UTC, datetime, timedelta

import pytest

from swarm.adapters.base import RunUsage
from swarm.policy import resume_choice, session_context_tokens
from swarm.spec import Policy, Target
from tests.conftest import drive
from tests.test_team import CHEAP, STRONG, team_yaml

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
LARGE = {
    "input_tokens": 2_000,
    "cache_read_tokens": 150_000,
    "cache_write_tokens": 30_000,
    "api_calls": 4,
}
SMALL = {"input_tokens": 3_000, "cache_read_tokens": 6_000, "cache_write_tokens": 0, "api_calls": 1}


def run(harness="claude", ended_ago=None, last_event_ago=None):
    return {
        "harness": harness,
        "ended_at": NOW - ended_ago if ended_ago is not None else None,
        "last_event_at": NOW - last_event_ago if last_event_ago is not None else None,
    }


def test_claude_cache_stays_warm_for_an_hour():
    policy = Policy()
    assert resume_choice(run(ended_ago=timedelta(minutes=50)), LARGE, policy, NOW).reason == "warm"
    cold = resume_choice(run(ended_ago=timedelta(minutes=61)), LARGE, policy, NOW)
    assert (cold.resume, cold.reason) == (False, "cold-large")


def test_other_harnesses_default_to_five_minutes_and_are_configurable():
    policy = Policy()
    assert resume_choice(run("codex", timedelta(minutes=4)), LARGE, policy, NOW).resume
    assert not resume_choice(run("codex", timedelta(minutes=6)), LARGE, policy, NOW).resume
    tuned = Policy(resume_cache_ttl_minutes={"codex": 30}, default_resume_cache_ttl_minutes=1)
    assert resume_choice(run("codex", timedelta(minutes=20)), LARGE, tuned, NOW).resume
    assert not resume_choice(run("pi", timedelta(minutes=2)), LARGE, tuned, NOW).resume


def test_a_small_cold_session_still_resumes():
    choice = resume_choice(run("codex", timedelta(hours=3)), SMALL, Policy(), NOW)
    assert (choice.resume, choice.reason) == (True, "small")
    assert not resume_choice(
        run("codex", timedelta(hours=3)), SMALL, Policy(small_session_tokens=5_000), NOW
    ).resume


def test_unknown_size_or_end_time_is_treated_as_cold_and_large():
    assert resume_choice(run("codex", timedelta(hours=1)), None, Policy(), NOW).reason == (
        "cold-unknown-size"
    )
    assert resume_choice(run(), LARGE, Policy(), NOW).reason == "no-end-time"
    # A run still without ended_at falls back to its last event.
    assert resume_choice(run(last_event_ago=timedelta(minutes=1)), LARGE, Policy(), NOW).resume


def test_context_is_the_mean_prompt_per_request():
    assert session_context_tokens(LARGE) == 182_000 // 4
    assert session_context_tokens({**SMALL, "api_calls": 0}) == 9_000
    assert session_context_tokens(None) is None
    zero = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, "api_calls": 0}
    assert session_context_tokens(zero) is None


LARGE_USAGE = RunUsage(
    source="fake",
    input_tokens=1_000,
    cache_read_tokens=90_000,
    cache_write_tokens=20_000,
    api_calls=2,
)
SMALL_USAGE = RunUsage(source="fake", input_tokens=4_000, api_calls=1)
COMMON = {
    "project_id": "demo",
    "agent_id": "demo.fake-work-1",
    "kind": "work",
    "harness": "fake",
    "model": "work",
    "provider": "acct-a",
    "account": "acct-a",
    "prompt": "p",
    "instructions": "i",
}
TARGET = Target(harness="fake", model="work", provider="acct-a")


async def finished_run(svc, task_id, ended_ago, usage):
    created = await svc.store.create_run(task_id=task_id, **COMMON)
    await svc.store.update_run(
        created["id"],
        status="succeeded",
        session_id="sess-a",
        ended_at=datetime.now(UTC) - ended_ago,
    )
    if usage is not None:
        await svc.store.record_run_usage(created["id"], usage)
    return created


async def skipped(svc):
    return await svc.store.list_events(project_id="demo", kinds=["resume_skipped"], limit=10)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("ended_ago", "usage", "expected"),
    [
        (timedelta(minutes=1), LARGE_USAGE, "sess-a"),  # warm, large: a fresh rejection
        (timedelta(hours=2), SMALL_USAGE, "sess-a"),  # cold, small
        (timedelta(hours=2), LARGE_USAGE, None),  # cold, large
        (timedelta(hours=2), None, None),  # cold, size never recorded
    ],
)
async def test_task_session_refuses_cold_large_resumes(swarm, ended_ago, usage, expected):
    await swarm.dispatcher.create_project(team_yaml(swarm.tmp / "repo", [CHEAP, STRONG]))
    task = await swarm.dispatcher.create_task("demo", "a", None, "", [], "user")
    previous = await finished_run(swarm, task["id"], ended_ago, usage)
    policy = Policy()
    assert await swarm.dispatcher._task_session(COMMON["agent_id"], task["id"], TARGET, policy) == (
        expected
    )
    events = await skipped(swarm)
    if expected:
        assert events == []
    else:
        assert [e["payload"]["after_run"] for e in events] == [previous["id"]]
        assert events[0]["task_id"] == task["id"]


@pytest.mark.postgres
async def test_chief_does_not_resume_a_cold_session(swarm):
    chief = "{harness: fake, model: chief-team, provider: chief, heartbeat_minutes: 0.001}"
    text = team_yaml(swarm.tmp / "repo", [CHEAP], chief=chief)
    text += "policy: {default_resume_cache_ttl_minutes: 0, small_session_tokens: 0}\n"
    await swarm.dispatcher.create_project(text)
    await swarm.dispatcher.set_status("demo", "running")

    async def chief_runs():
        runs = await swarm.store.list_runs(agent_id="demo.chief-1", limit=10)
        done = [r for r in runs if r["ended_at"]]
        return done if len(done) >= 3 else None

    await drive(swarm, chief_runs)
    runs = await chief_runs()
    assert not any(r["resumed_session"] for r in runs)
    events = [e for e in await skipped(swarm) if e["agent_id"] == "demo.chief-1"]
    assert len(events) >= 2


def test_the_last_model_call_is_the_context_size_when_recorded():
    last = {"input_tokens": 500, "cache_read_tokens": 90_000, "cache_write_tokens": 9_500}
    assert session_context_tokens(LARGE, last) == 100_000
    # No per-turn rows (or an empty one) falls back to the mean per request.
    assert session_context_tokens(LARGE, None) == 182_000 // 4
    empty = {"input_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0}
    assert session_context_tokens(LARGE, empty) == 182_000 // 4


def test_a_growing_session_is_capped_by_its_last_call_not_its_mean():
    last = {"input_tokens": 500, "cache_read_tokens": 90_000, "cache_write_tokens": 9_500}
    # The mean (45.5k) is under the cap, but the last call (100k) is over it.
    capped = resume_choice(run(ended_ago=timedelta(minutes=1)), LARGE, Policy(), NOW, 60_000, last)
    assert (capped.resume, capped.reason) == (False, "context-cap")
    # Without the last call the old mean-based gate lets the same warm session resume.
    assert resume_choice(run(ended_ago=timedelta(minutes=1)), LARGE, Policy(), NOW, 60_000).resume

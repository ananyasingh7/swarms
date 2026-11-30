# ABOUTME: Chief context growth: a resume is refused once the transcript passes the chief's token
# ABOUTME: cap, a fresh chief session is seeded with the latest checkpoint, and news lines are clipped.
from datetime import UTC, datetime, timedelta

from swarm import prompts
from swarm.dispatcher import Dispatcher
from swarm.policy import resume_choice
from swarm.spec import Policy, ProjectSpec

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
SPEC_YAML = """
project: demo
repo: /tmp/demo-repo
goal: build a thing
chief: {harness: claude, model: opus}
roles:
  - {name: builder, kind: worker, count: 2, harness: claude, model: sonnet}
"""
# 4 model calls, 45k prompt tokens each on average: a grown chief transcript.
GROWN = {
    "input_tokens": 2_000,
    "cache_read_tokens": 150_000,
    "cache_write_tokens": 30_000,
    "api_calls": 4,
}
SMALL = {"input_tokens": 3_000, "cache_read_tokens": 6_000, "cache_write_tokens": 0, "api_calls": 1}


def warm_run():
    return {"harness": "claude", "ended_at": NOW - timedelta(minutes=5), "last_event_at": None}


def test_chief_resume_is_refused_once_the_transcript_passes_the_cap():
    choice = resume_choice(warm_run(), GROWN, Policy(), NOW, max_tokens=30_000)
    assert (choice.resume, choice.reason) == (False, "context-cap")


def test_chief_resume_under_the_cap_keeps_the_normal_rules():
    warm = resume_choice(warm_run(), SMALL, Policy(), NOW, max_tokens=30_000)
    assert (warm.resume, warm.reason) == (True, "warm")
    # Without a cap (None, or 0 in the spec) a grown warm transcript still resumes.
    assert resume_choice(warm_run(), GROWN, Policy(), NOW).reason == "warm"
    assert resume_choice(warm_run(), GROWN, Policy(), NOW, max_tokens=0).reason == "warm"


def test_unknown_size_is_not_capped():
    choice = resume_choice(warm_run(), None, Policy(), NOW, max_tokens=30_000)
    assert choice.reason == "warm"


def test_chief_cap_defaults_to_fifteen_thousand_tokens():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    assert spec.chief.max_resume_context_tokens == 15_000


def test_fresh_chief_prompt_carries_the_seed_clipped():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    seed = {"id": 7, "summary_md": "progress " * 400}
    prompt = prompts.chief_prompt(spec, "demo.chief-1", "board", [], [], first=False, seed=seed)
    assert "## Latest checkpoint from the swarm (a fresh session)" in prompt
    assert "checkpoint 7" in prompt
    assert "truncated" in prompt
    assert len(prompt) < len(seed["summary_md"]) + 1_500


def test_resumed_chief_prompt_has_no_seed_block():
    spec = ProjectSpec.from_yaml(SPEC_YAML)
    prompt = prompts.chief_prompt(spec, "demo.chief-1", "board", [], [], first=False)
    assert "Latest checkpoint" not in prompt


def test_news_lines_are_clipped_to_the_news_limit():
    event = {
        "kind": "task_done",
        "task_id": "t_1",
        "agent_id": None,
        "payload": {"summary": "x" * 2_000},
    }
    line = Dispatcher._describe(event)
    assert line.startswith("task_done t_1: ")
    assert len(line) <= len("task_done t_1: ") + prompts.NEWS_CHARS

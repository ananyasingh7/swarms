# ABOUTME: Usage from recorded harness output reaches run_usage and the run's phase timestamps,
# ABOUTME: exercised through the real Runner with each recorded stream replayed as the run's stdout.
import asyncio
from pathlib import Path

import pytest

from swarm.adapters import HarnessAdapter
from swarm.adapters.base import RunUsage
from swarm.spec import Target

FIXTURES = Path(__file__).parent / "fixtures"


class Replay(HarnessAdapter):
    """The real adapter's parsing, fed by `cat` on a recorded stdout file instead of a CLI."""

    def __init__(self, real: HarnessAdapter, recording: Path) -> None:
        self.real = real
        self.recording = recording
        self.name = real.name
        self.supports_system_prompt = real.supports_system_prompt

    def provider_account(self, model, provider):
        return self.real.provider_account(model, provider)

    def build_command(self, spec):
        return ["cat", str(self.recording)]

    def parse_line(self, line, account):
        return self.real.parse_line(line, account)

    async def after_run(self, spec, account, session_id):
        return await self.real.after_run(spec, account, session_id)


async def _ignore_finish(run, outcome) -> None:
    """A replayed run has no task to advance; the dispatcher's bookkeeping does not apply."""


async def _wait_until_finished(store, run_id: str, timeout: float = 20.0) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        run = await store.get_run(run_id)
        if run["status"] != "running":
            return run
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("replayed run did not finish")
        await asyncio.sleep(0.05)


async def _replay_run(
    swarm, harness: str, recording: str, resume_session: str | None = None
) -> dict:
    """Runs the recorded stdout through the real Runner and returns the finished run row."""
    from tests.conftest import project_yaml

    if not await swarm.store.get_project("demo"):
        await swarm.dispatcher.create_project(
            project_yaml(
                swarm.tmp / "repo", "  - {name: b, harness: fake, model: work, provider: a}\n"
            )
        )
    agent = (await swarm.store.list_agents("demo"))[0]
    swarm.dispatcher.runner.adapters[harness] = Replay(
        swarm.dispatcher.runner.adapters[harness], FIXTURES / recording
    )
    swarm.dispatcher.runner.on_finish = _ignore_finish
    run = await swarm.dispatcher.runner.start(
        project_id="demo",
        agent=agent,
        task_id=None,
        kind="work",
        target=Target(harness=harness, model="replay-model"),
        prompt="replay",
        instructions="",
        cwd=swarm.tmp,
        resume_session=resume_session,
        timeout_minutes=1,
    )
    return await _wait_until_finished(swarm.store, run["id"])


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("harness", "recording", "expected"),
    [
        (
            "claude",
            "claude.jsonl",
            {
                "input_tokens": 2,
                "output_tokens": 4,
                "cache_read_tokens": 9328,
                "cache_write_tokens": 19834,
                "api_calls": 1,
                "api_ms": 2539,
                "cost_usd": 0.1606256,
                "cost_source": "reported",
                "usage_source": "claude.result",
            },
        ),
        (
            "codex",
            "codex.jsonl",
            {
                "input_tokens": 6888,
                "output_tokens": 5,
                "cache_read_tokens": 15232,
                "cache_write_tokens": 0,
                "api_calls": 0,
                "api_ms": None,
                "cost_usd": None,
                "cost_source": "unknown",
                "usage_source": "codex.turn",
            },
        ),
        (
            "agy",
            "agy.jsonl",
            {
                # Summed from the four finished steps; the result totals are running totals.
                "input_tokens": 21583,
                "output_tokens": 170,
                "cache_read_tokens": 39206,
                "cache_write_tokens": 0,
                "api_calls": 4,
                "usage_source": "agy.turns",
            },
        ),
        (
            "opencode",
            "opencode.jsonl",
            {
                "input_tokens": 16790,
                "output_tokens": 3,
                "cache_read_tokens": 0,
                "api_calls": 1,
                "usage_source": "opencode.step",
            },
        ),
        (
            "pi",
            "pi_tool.jsonl",
            {
                "input_tokens": 7678,
                "output_tokens": 20,
                "cache_read_tokens": 7360,
                "cache_write_tokens": 0,
                "api_calls": 2,
                "cost_usd": 0.00130152,
                "cost_source": "reported",
                "usage_source": "pi.message",
            },
        ),
        (
            "grok",
            "grok_messages.jsonl",
            {
                "input_tokens": 280,
                "output_tokens": 114,
                "cache_read_tokens": 46080,
                "api_ms": 2762,
                "cost_source": "reported",
                "usage_source": "grok.result",
            },
        ),
    ],
)
async def test_recorded_usage_reaches_run_usage(swarm, harness, recording, expected):
    finished = await _replay_run(swarm, harness, recording)
    assert finished["status"] == "succeeded", finished["exit_reason"]
    assert finished["dispatched_at"] is not None
    assert finished["first_output_at"] is not None

    row = dict(
        await swarm.store.pool.fetchrow("SELECT * FROM run_usage WHERE run_id=$1", finished["id"])
    )
    for column, value in expected.items():
        if column == "cost_usd" and value is not None:
            assert row[column] == pytest.approx(value, abs=1e-9), column
        else:
            assert row[column] == value, column


@pytest.mark.postgres
async def test_failed_usage_write_still_finalizes_run(swarm, monkeypatch):
    async def database_down(run_id, usage):
        raise RuntimeError("database went away")

    monkeypatch.setattr(swarm.store, "record_run_usage", database_down)
    finished = await _replay_run(swarm, "claude", "claude.jsonl")
    assert finished["status"] == "succeeded"
    assert finished["ended_at"] is not None
    assert finished["exit_code"] == 0
    assert (
        await swarm.store.pool.fetchval(
            "SELECT count(*) FROM run_usage WHERE run_id=$1", finished["id"]
        )
        == 0
    )


@pytest.mark.postgres
async def test_resumed_claude_run_costs_only_its_own_share(swarm):
    """claude_resumed.jsonl resumes the session in claude.jsonl. Its result total_cost_usd is
    the session's running total (0.3106256), so this run cost 0.3106256 - 0.1606256."""
    first = await _replay_run(swarm, "claude", "claude.jsonl")
    assert first["status"] == "succeeded", first["exit_reason"]
    session = first["session_id"]
    assert session

    resumed = await _replay_run(swarm, "claude", "claude_resumed.jsonl", resume_session=session)
    assert resumed["status"] == "succeeded", resumed["exit_reason"]
    assert resumed["cost_usd"] == pytest.approx(0.15, abs=1e-9)
    usage = await swarm.store.get_run_usage(resumed["id"])
    assert usage["cost_usd"] == pytest.approx(0.15, abs=1e-9)
    assert usage["cost_source"] == "reported"
    # The session's cost so far is its two runs' shares, not the resumed total counted twice.
    assert await swarm.store.session_cost(session, "none") == pytest.approx(0.3106256, abs=1e-9)


def _usage(**fields) -> RunUsage:
    return RunUsage(source=fields.pop("source", "test"), **fields)


@pytest.mark.parametrize(
    ("left", "right", "expected_source"),
    [
        (
            _usage(cost_usd=0.5, cost_source="reported"),
            _usage(cost_usd=0.2, cost_source="reported"),
            "reported",
        ),
        (
            _usage(cost_usd=0.5, cost_source="reported"),
            _usage(cost_usd=0.2, cost_source="estimated"),
            "mixed",
        ),
        (
            _usage(cost_usd=0.5, cost_source="mixed"),
            _usage(cost_usd=0.2, cost_source="reported"),
            "mixed",
        ),
        (_usage(cost_usd=0.5, cost_source="reported"), _usage(cost_source="unknown"), "reported"),
        (_usage(cost_source="unknown"), _usage(cost_source="unknown"), "unknown"),
    ],
)
def test_summed_cost_source_names_its_provenance(left, right, expected_source):
    assert (left + right).cost_source == expected_source


def test_summed_cost_adds_only_priced_parts():
    total = _usage(cost_usd=0.5, cost_source="reported") + _usage(cost_source="unknown")
    assert total.cost_usd == pytest.approx(0.5)
    assert total.cost_source == "reported"


@pytest.mark.postgres
async def test_each_model_call_is_a_turn_and_api_calls_counts_them(swarm):
    finished = await _replay_run(swarm, "claude", "claude_tool.jsonl")
    assert finished["status"] == "succeeded"

    usage = await swarm.store.pool.fetchrow(
        "SELECT api_calls FROM run_usage WHERE run_id=$1", finished["id"]
    )
    assert usage["api_calls"] == 2
    turns = await swarm.store.pool.fetch(
        "SELECT turn, input_tokens, cache_read_tokens, cache_write_tokens, output_tokens "
        "FROM run_turns WHERE run_id=$1 ORDER BY turn",
        finished["id"],
    )
    assert [dict(row) for row in turns] == [
        {
            "turn": 1,
            "input_tokens": 2,
            "cache_read_tokens": 9444,
            "cache_write_tokens": 19562,
            "output_tokens": 16,
        },
        {
            "turn": 2,
            "input_tokens": 2,
            "cache_read_tokens": 29006,
            "cache_write_tokens": 775,
            "output_tokens": 5,
        },
    ]

# ABOUTME: Usage from recorded harness output reaches run_usage and the run's phase timestamps,
# ABOUTME: exercised through the real Runner with each recorded stream replayed as the run's stdout.
import asyncio
from pathlib import Path

import pytest

from swarm.adapters import HarnessAdapter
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
    from tests.conftest import project_yaml

    await swarm.dispatcher.create_project(
        project_yaml(swarm.tmp / "repo", "  - {name: b, harness: fake, model: work, provider: a}\n")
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
        resume_session=None,
        timeout_minutes=1,
    )
    finished = await _wait_until_finished(swarm.store, run["id"])
    assert finished["status"] == "succeeded"
    assert finished["dispatched_at"] is not None
    assert finished["first_output_at"] is not None

    row = await swarm.store.pool.fetchrow("SELECT * FROM run_usage WHERE run_id=$1", run["id"])
    assert row is not None
    assert _matches(dict(row), expected)


def _matches(row: dict, expected: dict) -> bool:
    """Every expected column equals the stored value; the float cost is compared closely."""
    for key, value in expected.items():
        if key == "cost_usd" and value is not None:
            if row[key] is None or abs(row[key] - value) > 1e-9:
                return False
        elif row[key] != value:
            return False
    return True

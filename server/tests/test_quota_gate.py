# ABOUTME: Tests for the quota pause: 5-hour-window rules, pause/resume transitions, probes, and
# ABOUTME: that a paused swarm starts no new work.
from datetime import UTC, datetime, timedelta

import pytest

from swarm import quota_gate
from swarm.adapters.base import QuotaSample
from swarm.quota_gate import QuotaGate, at_limit, back_to_full
from tests.conftest import drive, project_yaml

NOW = datetime(2026, 11, 28, 12, tzinfo=UTC)


def window(account, name, used, resets_in_hours):
    return {
        "account": account,
        "window_name": name,
        "used_pct": used,
        "resets_at": NOW + timedelta(hours=resets_in_hours),
    }


def test_limit_and_full_use_only_the_five_hour_window():
    weekly_only = [
        window("anthropic", "seven_day", 99, 48),
        window("anthropic", "five_hour", 10, 2),
    ]
    assert not at_limit("anthropic", weekly_only, False, 90, NOW)
    assert back_to_full("anthropic", weekly_only, False, False, NOW) is False  # 10% used
    hot = [window("anthropic", "five_hour", 95, 1)]
    assert at_limit("anthropic", hot, False, 90, NOW)
    reset = [window("anthropic", "five_hour", 95, -0.1)]
    assert not at_limit("anthropic", reset, False, 90, NOW)
    assert back_to_full("anthropic", reset, False, False, NOW)
    fresh = [window("openai", "five_hour", 1, 5), window("openai", "seven_day", 99, 100)]
    assert back_to_full("openai", fresh, False, False, NOW)  # weekly ignored


def test_providers_without_windows_go_by_holds_and_probes():
    assert at_limit("antigravity-gemini", [], True, 90, NOW)
    assert not at_limit("antigravity-gemini", [], False, 90, NOW)
    assert not back_to_full("antigravity-gemini", [], False, False, NOW)
    assert back_to_full("antigravity-gemini", [], False, True, NOW)
    assert not back_to_full("antigravity-gemini", [], True, True, NOW)


@pytest.mark.postgres
async def test_pause_and_resume_when_all_three_reset(swarm):
    gate = QuotaGate(swarm.store, swarm.quota, swarm.bus, {}, swarm.tmp / "probes")
    soon = datetime.now(UTC) + timedelta(hours=1)
    for account in ("anthropic", "openai"):
        await swarm.store.record_quota(
            QuotaSample(account, "five_hour", 95.0, soon, "allowed", "t")
        )
    assert await gate.check() is False  # Antigravity still fine
    await swarm.store.set_hold("antigravity-gemini", soon, "usage limit")
    assert await gate.check() is True
    # Claude and Codex reset; Antigravity is still held.
    for account in ("anthropic", "openai"):
        await swarm.store.record_quota(QuotaSample(account, "five_hour", 0.0, soon, "allowed", "t"))
    assert await gate.check() is True
    await swarm.store.clear_hold("antigravity-gemini")
    gate.state.probe_ok_since_close.add("antigravity-gemini")
    assert await gate.check() is False
    kinds = [
        e["kind"] for e in await swarm.store.list_events(kinds=["quota_paused", "quota_resumed"])
    ]
    assert kinds == ["quota_paused", "quota_resumed"]


@pytest.mark.postgres
async def test_probe_runs_the_cheapest_call_and_clears_the_hold(swarm, monkeypatch):
    monkeypatch.setattr(quota_gate, "GATED", {"acct-p": ("fake", "work", "acct-p")})
    gate = QuotaGate(
        swarm.store, swarm.quota, swarm.bus, swarm.dispatcher.runner.adapters, swarm.tmp / "probes"
    )
    gate.state.closed, gate.state.since = True, datetime.now(UTC)
    await swarm.store.set_hold("acct-p", datetime.now(UTC) + timedelta(hours=1), "limit")
    assert gate.due_for_probe(datetime.now(UTC)) == ["acct-p"]
    assert await gate.probe("acct-p") is True
    assert not await swarm.store.active_holds()
    assert gate.due_for_probe(datetime.now(UTC)) == []  # polled again only after 2 minutes
    monkeypatch.setattr(quota_gate, "GATED", {"acct-p": ("fake", "ratelimit", "acct-p")})
    gate.state.last_probe.clear()
    assert await gate.probe("acct-p") is False


@pytest.mark.postgres
async def test_paused_swarm_starts_no_work(swarm):
    class ClosedGate:
        async def check(self):
            return True

    swarm.dispatcher.gate = ClosedGate()
    await swarm.dispatcher.create_project(
        project_yaml(
            swarm.tmp / "repo", "  - {name: builder, harness: fake, model: work, provider: a}\n"
        )
    )
    await swarm.dispatcher.set_status("demo", "running")
    for _ in range(5):
        await swarm.dispatcher.tick()
    assert await swarm.store.list_runs(project_id="demo") == []
    swarm.dispatcher.gate = None

    async def chief_ran():
        return await swarm.store.list_runs(project_id="demo")

    await drive(swarm, chief_ran)

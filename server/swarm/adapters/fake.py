# ABOUTME: Test harness adapter. Runs swarm.adapters.fake_agent with a scripted behaviour
# ABOUTME: (work, ratelimit, quota95, hang, fail, chief) chosen through the model field.
from __future__ import annotations

import sys

from swarm.adapters.base import AgentEvent, HarnessAdapter, QuotaSample, RunSpec, clip, try_json


class FakeAdapter(HarnessAdapter):
    name = "fake"
    supports_system_prompt = True

    def provider_account(self, model: str | None, provider: str | None) -> str:
        return provider or "fake"

    def build_command(self, spec: RunSpec) -> list[str]:
        return [
            sys.executable,
            "-m",
            "swarm.adapters.fake_agent",
            spec.model or "work",
            spec.prompt,
        ]

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        event = try_json(line)
        if event is None:
            return [AgentEvent("raw", {"line": clip(line)})] if line.strip() else []
        kind = event.pop("type", "raw")
        if kind in ("quota", "rate_limited"):
            quota = QuotaSample(
                account,
                event.get("window", "five_hour"),
                event.get("used_pct"),
                None,
                "blocked" if kind == "rate_limited" else "allowed",
                "fake",
            )
            return [AgentEvent(kind, event, quota)]
        return [AgentEvent(kind, event)]

# ABOUTME: Adapter registry: maps harness names from swarm.yaml to adapter instances.
from pathlib import Path

from swarm.adapters.agy import AgyAdapter
from swarm.adapters.base import AgentEvent, HarnessAdapter, QuotaSample, RunSpec
from swarm.adapters.claude import ClaudeAdapter
from swarm.adapters.codex import CodexAdapter
from swarm.adapters.fake import FakeAdapter
from swarm.adapters.grok import GrokAdapter
from swarm.adapters.hermes import HermesAdapter
from swarm.adapters.opencode import OpenCodeAdapter
from swarm.adapters.pi import PiAdapter

__all__ = ["AgentEvent", "HarnessAdapter", "QuotaSample", "RunSpec", "build_registry"]


def build_registry(codex_sessions_dir: Path) -> dict[str, HarnessAdapter]:
    adapters: list[HarnessAdapter] = [
        ClaudeAdapter(),
        CodexAdapter(codex_sessions_dir),
        OpenCodeAdapter(),
        PiAdapter(),
        HermesAdapter(),
        GrokAdapter(),
        AgyAdapter(),
        FakeAdapter(),
    ]
    return {adapter.name: adapter for adapter in adapters}

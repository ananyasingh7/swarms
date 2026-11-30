# ABOUTME: Hermes adapter: one-shot `hermes -z --yolo`. Stdout is plain text, so session id,
# ABOUTME: cost, and failure reason come from the --usage-file report written after the run.
from __future__ import annotations

import asyncio
import json

from swarm.adapters.base import (
    AgentEvent,
    HarnessAdapter,
    RunSpec,
    RunUsage,
    clip,
    count,
    error_event,
)

# Enough to build and test in a worktree. The default set adds ~33 tool schemas and a skill
# index (about 24k tokens of fixed prefix).
TOOLSETS = "terminal,file,todo"
RESEARCH_TOOLSETS = TOOLSETS + ",web"

_PROVIDER_ACCOUNTS = {"xai-oauth": "xai", "xai": "xai", "openrouter": "openrouter"}


def report_usage(report: dict) -> RunUsage:
    """Hermes' input_tokens includes cache reads and writes (total_tokens is input + output),
    so uncached input is what remains after taking them out."""
    cache_read = count(report.get("cache_read_tokens"))
    cache_write = count(report.get("cache_write_tokens"))
    estimated = report.get("estimated_cost_usd")
    known = report.get("cost_status") != "unknown" and isinstance(estimated, int | float)
    return RunUsage(
        source="hermes.file",
        input_tokens=max(0, count(report.get("input_tokens")) - cache_read - cache_write),
        output_tokens=count(report.get("output_tokens")),
        cache_read_tokens=cache_read,
        cache_write_tokens=cache_write,
        reasoning_tokens=count(report.get("reasoning_tokens")),
        api_calls=count(report.get("api_calls")),
        cost_usd=float(estimated) if known else None,
        cost_source="estimated" if known else "unknown",
    )


class HermesAdapter(HarnessAdapter):
    name = "hermes"

    def provider_account(self, model: str | None, provider: str | None) -> str:
        # Hermes' configured default on this Mac is Grok over xai-oauth.
        return _PROVIDER_ACCOUNTS.get(provider or "xai-oauth", provider or "xai")

    def _usage_path(self, spec: RunSpec):
        base = spec.artifacts_dir or spec.cwd
        return base / f"hermes-usage-{spec.run_id}.json"

    def build_command(self, spec: RunSpec) -> list[str]:
        argv = ["hermes", "-z", self.compose_prompt(spec), "--yolo", "--accept-hooks"]
        if spec.isolate:
            argv += ["-t", RESEARCH_TOOLSETS if spec.web_search else TOOLSETS]
        if spec.model:
            argv += ["-m", spec.model]
        if spec.provider:
            argv += ["--provider", spec.provider]
        if spec.resume_session:
            argv += ["--resume", spec.resume_session]
        argv += ["--usage-file", str(self._usage_path(spec))]
        return argv

    def env(self, spec: RunSpec, openrouter_key: str | None) -> dict[str, str]:
        return {"OPENROUTER_API_KEY": openrouter_key} if openrouter_key else {}

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        return [AgentEvent("text", {"text": clip(line)})] if line.strip() else []

    async def after_run(
        self, spec: RunSpec, account: str, session_id: str | None
    ) -> list[AgentEvent]:
        path = self._usage_path(spec)
        try:
            report = json.loads(await asyncio.to_thread(path.read_text))
        except (OSError, json.JSONDecodeError):
            return [AgentEvent("error", {"message": "hermes wrote no usage report"})]
        events = []
        if report.get("session_id"):
            events.append(AgentEvent("session", {"session_id": report["session_id"]}))
        events.append(
            AgentEvent(
                "usage",
                {
                    "cost_usd": report.get("estimated_cost_usd"),
                    "tokens": report.get("total_tokens"),
                },
                usage=report_usage(report),
            )
        )
        failed = bool(report.get("failed")) or not report.get("completed", True)
        if failed:
            events.append(error_event(str(report.get("turn_exit_reason") or "failed"), account))
        events.append(AgentEvent("result", {"success": not failed}))
        return events

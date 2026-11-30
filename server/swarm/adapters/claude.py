# ABOUTME: Claude Code adapter: `claude -p --output-format stream-json`, permissions bypassed.
# ABOUTME: Its rate_limit_event carries real per-window utilization, our best quota signal.
from __future__ import annotations

from swarm.adapters.base import (
    AgentEvent,
    HarnessAdapter,
    QuotaSample,
    RunSpec,
    RunUsage,
    clip,
    count,
    error_event,
    from_epoch,
    try_json,
)

ACCOUNT = "anthropic"

# Not --bare: it skips the same things but refuses subscription OAuth.
ISOLATION_FLAGS = [
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--exclude-dynamic-system-prompt-sections",
]
# Swarm is the supervisor; a nested subagent rereads the repo in a fresh context. The tool is
# `Agent` in 2.1.x; `Task` is its older name, still accepted as an alias.
NO_SUBAGENT_FLAGS = ["--disallowedTools", "Agent,Task"]
# Claude Code reads this env var to turn auto-compaction off (manual /compact still works).
AUTOCOMPACT_OFF_ENV = "DISABLE_AUTO_COMPACT"


def claude_usage(result: dict, source: str) -> RunUsage | None:
    """Usage from a stream-json `result`, which totals the whole run. Anthropic's input_tokens
    already excludes cache reads and writes, so it is uncached as-is."""
    usage = result.get("usage")
    if not isinstance(usage, dict):
        return None
    iterations = usage.get("iterations")
    cost = result.get("total_cost_usd")
    api_ms = result.get("duration_api_ms")
    return RunUsage(
        source=f"{source}.result",
        input_tokens=count(usage.get("input_tokens")),
        output_tokens=count(usage.get("output_tokens")),
        cache_read_tokens=count(usage.get("cache_read_input_tokens")),
        cache_write_tokens=count(usage.get("cache_creation_input_tokens")),
        reasoning_tokens=count((usage.get("output_tokens_details") or {}).get("thinking_tokens")),
        api_calls=len(iterations) if isinstance(iterations, list) else 0,
        api_ms=api_ms if isinstance(api_ms, int) else None,
        cost_usd=float(cost) if isinstance(cost, int | float) else None,
        cost_source="reported" if isinstance(cost, int | float) else "unknown",
    )


class ClaudeAdapter(HarnessAdapter):
    name = "claude"
    supports_system_prompt = True

    def provider_account(self, model: str | None, provider: str | None) -> str:
        return ACCOUNT

    def build_command(self, spec: RunSpec) -> list[str]:
        argv = [
            "claude",
            "-p",
            self.compose_prompt(spec),
            "--output-format",
            "stream-json",
            "--verbose",
            "--dangerously-skip-permissions",
        ]
        if spec.isolate:
            argv += ISOLATION_FLAGS
        if not spec.subagents:
            argv += NO_SUBAGENT_FLAGS
        if spec.model:
            argv += ["--model", spec.model]
        if spec.effort:
            argv += ["--effort", spec.effort]
        if spec.autocompact and spec.autocompact != "off":
            argv += ["--autocompact", spec.autocompact]
        if spec.resume_session:
            argv += ["--resume", spec.resume_session]
        if spec.instructions:
            argv += ["--append-system-prompt", spec.instructions]
        return argv

    def env(self, spec: RunSpec, openrouter_key: str | None) -> dict[str, str]:
        # --autocompact has no "off" value; the env var is Claude Code's switch.
        return {AUTOCOMPACT_OFF_ENV: "1"} if spec.autocompact == "off" else {}

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        event = try_json(line)
        if event is None:
            return [AgentEvent("raw", {"line": clip(line, 2000)})] if line.strip() else []
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            return [
                AgentEvent(
                    "session",
                    {"session_id": event.get("session_id"), "model": event.get("model")},
                )
            ]
        if kind == "assistant":
            return self._content(event.get("message", {}).get("content", []))
        if kind == "user":
            return [
                AgentEvent(
                    "tool_result",
                    {
                        "id": block.get("tool_use_id"),
                        "output": clip(block.get("content")),
                        "is_error": bool(block.get("is_error")),
                    },
                )
                for block in event.get("message", {}).get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"
            ]
        if kind == "rate_limit_event":
            return self._rate_limits(event.get("rate_limit_info", {}), account)
        if kind == "result":
            text = event.get("result") or ""
            if event.get("is_error"):
                failure = error_event(str(text or event.get("subtype") or "error"), account)
                return [failure, self._result(event, success=False)]
            return [self._result(event, success=True)]
        return []

    @classmethod
    def _result(cls, event: dict, success: bool) -> AgentEvent:
        return AgentEvent(
            "result",
            {
                "success": success,
                "text": clip(event.get("result") or ""),
                "cost_usd": event.get("total_cost_usd"),
                "session_id": event.get("session_id"),
            },
            usage=claude_usage(event, cls.name),
        )

    @staticmethod
    def _content(blocks: list) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                events.append(AgentEvent("text", {"text": clip(block["text"])}))
            elif block.get("type") == "thinking" and block.get("thinking"):
                events.append(AgentEvent("thinking", {"text": clip(block["thinking"])}))
            elif block.get("type") == "tool_use":
                events.append(
                    AgentEvent(
                        "tool_call",
                        {
                            "id": block.get("id"),
                            "name": block.get("name"),
                            "input": clip(block.get("input"), 2000),
                        },
                    )
                )
        return events

    @staticmethod
    def _rate_limits(info: dict, account: str) -> list[AgentEvent]:
        events: list[AgentEvent] = []
        windows = info.get("unifiedWindows") or {}
        for window, data in windows.items():
            utilization = data.get("utilization")
            status = data.get("status", "allowed")
            events.append(
                AgentEvent(
                    "quota",
                    quota=QuotaSample(
                        account,
                        window,
                        None if utilization is None else round(utilization * 100, 2),
                        from_epoch(data.get("resetsAt")),
                        "allowed" if status == "allowed" else "blocked",
                        "claude.rate_limit_event",
                    ),
                )
            )
        status = info.get("status", "allowed")
        if status not in ("allowed", "allowed_warning"):
            events.append(
                AgentEvent(
                    "rate_limited",
                    {"message": f"claude {info.get('rateLimitType', 'limit')} {status}"},
                    QuotaSample(
                        account,
                        info.get("rateLimitType") or "unknown",
                        100.0,
                        from_epoch(info.get("resetsAt")),
                        "blocked",
                        "claude.rate_limit_event",
                    ),
                )
            )
        return events

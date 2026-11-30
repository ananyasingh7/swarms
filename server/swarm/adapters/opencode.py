# ABOUTME: OpenCode adapter: `opencode run --format json --auto`. Models are provider/model
# ABOUTME: strings, so the quota account is the provider prefix (openrouter by default).
from __future__ import annotations

from swarm.adapters.base import (
    AgentEvent,
    HarnessAdapter,
    RunSpec,
    RunUsage,
    clip,
    count,
    error_event,
    try_json,
)


def account_for_model(model: str | None, default: str = "openrouter") -> str:
    if model and "/" in model:
        return model.split("/", 1)[0]
    return default


def step_usage(part: dict) -> RunUsage | None:
    """One model step's tokens and cost. Each step_finish is one model call."""
    tokens = part.get("tokens")
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    cost = part.get("cost")
    known = isinstance(cost, int | float)
    return RunUsage(
        source="opencode.step",
        input_tokens=count(tokens.get("input")),
        output_tokens=count(tokens.get("output")),
        cache_read_tokens=count(cache.get("read")),
        cache_write_tokens=count(cache.get("write")),
        reasoning_tokens=count(tokens.get("reasoning")),
        api_calls=1,
        cost_usd=float(cost) if known else None,
        cost_source="reported" if known else "unknown",
    )


class OpenCodeAdapter(HarnessAdapter):
    name = "opencode"

    def provider_account(self, model: str | None, provider: str | None) -> str:
        return provider or account_for_model(model)

    def build_command(self, spec: RunSpec) -> list[str]:
        argv = ["opencode", "run", "--format", "json", "--auto"]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.resume_session:
            argv += ["--session", spec.resume_session]
        argv.append(self.compose_prompt(spec))
        return argv

    def env(self, spec: RunSpec, openrouter_key: str | None) -> dict[str, str]:
        return {"OPENROUTER_API_KEY": openrouter_key} if openrouter_key else {}

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        event = try_json(line)
        if event is None:
            return [AgentEvent("raw", {"line": clip(line, 2000)})] if line.strip() else []
        kind = event.get("type")
        part = event.get("part") or {}
        if kind == "step_start":
            return [AgentEvent("session", {"session_id": event.get("sessionID")})]
        if kind == "text" and part.get("text"):
            return [AgentEvent("text", {"text": clip(part["text"])})]
        if kind == "reasoning" and part.get("text"):
            return [AgentEvent("thinking", {"text": clip(part["text"])})]
        if kind == "tool_use":
            state = part.get("state") or {}
            events = [
                AgentEvent(
                    "tool_call",
                    {
                        "id": part.get("callID") or part.get("id"),
                        "name": part.get("tool"),
                        "input": clip(state.get("input"), 2000),
                    },
                )
            ]
            if state.get("status") in ("completed", "error"):
                events.append(
                    AgentEvent(
                        "tool_result",
                        {
                            "id": part.get("callID") or part.get("id"),
                            "output": clip(state.get("output") or state.get("error") or ""),
                            "is_error": state.get("status") == "error",
                        },
                    )
                )
            return events
        if kind == "step_finish":
            step = step_usage(part)
            events = [
                AgentEvent(
                    "usage",
                    {"cost_usd": part.get("cost"), "tokens": part.get("tokens")},
                    usage=step,
                )
            ]
            if step is not None:
                events.append(AgentEvent("turn", turn=step.as_turn()))
            return events
        if kind == "error":
            error = event.get("error") or {}
            message = error.get("data", {}).get("message") if isinstance(error, dict) else None
            return [error_event(str(message or error or "error"), account)]
        return []

# ABOUTME: Pi adapter: `pi -p --mode json` with explicit --provider/--model so pi's own default
# ABOUTME: (a local MLX server) is only used when a role asks for it.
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

LOCAL_PROVIDERS = frozenset({"omlx", "ollama", "lmstudio", "mlx"})


def message_usage(usage: dict) -> RunUsage:
    """One assistant message's usage, in pi's camelCase. A message that carries tokens was one
    model call; an errored one (e.g. connection refused) carries none and was not."""
    cost = (usage.get("cost") or {}).get("total")
    known = isinstance(cost, int | float)
    tokens = {key: count(usage.get(key)) for key in ("input", "output", "cacheRead", "cacheWrite")}
    return RunUsage(
        source="pi.message",
        input_tokens=tokens["input"],
        output_tokens=tokens["output"],
        cache_read_tokens=tokens["cacheRead"],
        cache_write_tokens=tokens["cacheWrite"],
        api_calls=1 if any(tokens.values()) else 0,
        cost_usd=float(cost) if known else None,
        cost_source="reported" if known else "unknown",
    )


class PiAdapter(HarnessAdapter):
    name = "pi"
    supports_system_prompt = True

    def provider_account(self, model: str | None, provider: str | None) -> str:
        if provider in LOCAL_PROVIDERS:
            return "local"
        return provider or "openrouter"

    def build_command(self, spec: RunSpec) -> list[str]:
        argv = ["pi", "-p", "--mode", "json", "--approve"]
        if spec.isolate:
            argv += ["--no-mcp", "--no-extensions", "--no-skills"]
        provider = spec.provider or ("openrouter" if spec.model else None)
        if provider:
            argv += ["--provider", provider]
        if spec.model:
            argv += ["--model", spec.model]
        if spec.resume_session:
            argv += ["--session", spec.resume_session]
        if spec.instructions:
            argv += ["--append-system-prompt", spec.instructions]
        argv.append(self.compose_prompt(spec))
        return argv

    def env(self, spec: RunSpec, openrouter_key: str | None) -> dict[str, str]:
        return {"OPENROUTER_API_KEY": openrouter_key} if openrouter_key else {}

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        event = try_json(line)
        if event is None:
            return [AgentEvent("raw", {"line": clip(line, 2000)})] if line.strip() else []
        kind = event.get("type")
        if kind == "session":
            return [AgentEvent("session", {"session_id": event.get("id")})]
        if kind == "message_end":
            return self._message(event.get("message") or {}, account)
        if kind == "tool_execution_start":
            return [
                AgentEvent(
                    "tool_call",
                    {
                        "id": event.get("toolCallId"),
                        "name": event.get("toolName"),
                        "input": clip(event.get("args"), 2000),
                    },
                )
            ]
        if kind == "tool_execution_end":
            result = event.get("result") or {}
            texts = [
                block.get("text", "")
                for block in result.get("content", [])
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            return [
                AgentEvent(
                    "tool_result",
                    {
                        "id": event.get("toolCallId"),
                        "output": clip("".join(texts)),
                        "is_error": bool(event.get("isError")),
                    },
                )
            ]
        if kind == "auto_retry_end" and not event.get("success"):
            return [error_event(str(event.get("finalError") or "retries exhausted"), account)]
        if kind == "agent_end":
            assistant = [
                message
                for message in event.get("messages") or []
                if isinstance(message, dict) and message.get("role") == "assistant"
            ]
            failed = not assistant or assistant[-1].get("stopReason") == "error"
            return [AgentEvent("result", {"success": not failed})]
        return []

    @staticmethod
    def _message(message: dict, account: str) -> list[AgentEvent]:
        if message.get("role") != "assistant":
            return []
        events: list[AgentEvent] = []
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    events.append(AgentEvent("text", {"text": clip(block["text"])}))
                elif block.get("type") == "thinking" and block.get("thinking"):
                    events.append(AgentEvent("thinking", {"text": clip(block["thinking"])}))
        usage = message.get("usage")
        if isinstance(usage, dict):
            cost = (usage.get("cost") or {}).get("total")
            per_message = message_usage(usage)
            events.append(AgentEvent("usage", {"cost_usd": cost}, usage=per_message))
            if per_message.api_calls:
                events.append(AgentEvent("turn", turn=per_message.as_turn()))
        if message.get("stopReason") == "error":
            events.append(error_event(str(message.get("errorMessage") or "error"), account))
        return events

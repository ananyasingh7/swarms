# ABOUTME: Google Antigravity CLI adapter: `agy -p --output-format stream-json`, permissions
# ABOUTME: skipped. Text arrives as per-step deltas, so each step's text is assembled here.
from __future__ import annotations

from dataclasses import replace

from swarm.adapters.base import (
    AgentEvent,
    HarnessAdapter,
    RunSpec,
    TurnUsage,
    clip,
    count,
    error_event,
    try_json,
)

# Antigravity meters Gemini models and its Claude/GPT models as separate quota groups.
GEMINI_ACCOUNT = "antigravity-gemini"
OTHER_ACCOUNT = "antigravity-claude-gpt"


def account_for_model(model: str | None) -> str:
    return GEMINI_ACCOUNT if not model or model.startswith("gemini") else OTHER_ACCOUNT


def agy_usage(usage: dict | None) -> TurnUsage | None:
    """One step's usage. total_tokens is input_tokens + output_tokens, so input_tokens is
    already uncached and cache_read_tokens is counted on its own. A result's usage is the
    conversation's running total, so only steps are summed (a resumed run would double-count)."""
    if not isinstance(usage, dict):
        return None
    return TurnUsage(
        input_tokens=count(usage.get("input_tokens")),
        output_tokens=count(usage.get("output_tokens")),
        cache_read_tokens=count(usage.get("cache_read_tokens")),
        reasoning_tokens=count(usage.get("thinking_tokens")),
    )


class AgyAdapter(HarnessAdapter):
    name = "agy"

    def __init__(self) -> None:
        # (conversation, step) -> text gathered from deltas; runs have distinct conversations.
        self._partial: dict[tuple[str, int], dict[str, str]] = {}

    def provider_account(self, model: str | None, provider: str | None) -> str:
        return account_for_model(model)

    def build_command(self, spec: RunSpec) -> list[str]:
        argv = [
            "agy",
            "-p",
            self.compose_prompt(spec),
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
        ]
        if spec.isolate:
            argv.append("--disable-slash-commands")
        if spec.model:
            argv += ["--model", spec.model]
        if spec.resume_session:
            argv += ["--conversation", spec.resume_session]
        return argv

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        event = try_json(line)
        if event is None:
            text = line.strip()
            if text.lower().startswith("error"):
                # e.g. "error: invalid model selection" while the process still exits 0.
                return [error_event(text, account), AgentEvent("result", {"success": False})]
            return [AgentEvent("raw", {"line": clip(text, 2000)})] if text else []
        kind = event.get("event")
        if kind == "init":
            return [
                AgentEvent(
                    "session",
                    {
                        "session_id": event.get("conversation_id"),
                        "model": (event.get("init") or {}).get("model"),
                    },
                )
            ]
        if kind == "step_update":
            step = event.get("step_update") or {}
            turn = self._turn(step)
            return ([AgentEvent("turn", turn=turn)] if turn else []) + self._step(step)
        if kind == "result":
            result = event.get("result") or {}
            success = result.get("status") == "SUCCESS"
            events: list[AgentEvent] = []
            if not success:
                message = result.get("error") or result.get("response") or result.get("status")
                events.append(error_event(str(message or "agy run failed"), account))
            events.append(
                AgentEvent(
                    "result",
                    {
                        "success": success,
                        "text": clip(result.get("response") or ""),
                        "session_id": result.get("conversation_id"),
                    },
                )
            )
            return events
        if kind == "error":
            return [error_event(str(event.get("error") or event.get("message") or event), account)]
        return []

    @staticmethod
    def _turn(step: dict) -> TurnUsage | None:
        """One model call per finished step. Kept as turns, not usage, so the run total
        (the result's usage) is not counted twice."""
        turn = agy_usage(step.get("usage"))
        if turn is None or step.get("state") != "DONE":
            return None
        key = (step.get("conversation_id") or "", int(step.get("step_index") or 0))
        return replace(turn, message_id=f"{key[0]}:{key[1]}")

    def _step(self, step: dict) -> list[AgentEvent]:
        key = (step.get("conversation_id") or "", int(step.get("step_index") or 0))
        step_type = step.get("step_type")
        done = step.get("state") == "DONE"
        if step_type == "agent_response":
            parts = self._partial.setdefault(key, {"text": "", "thinking": ""})
            parts["text"] += step.get("text_delta") or ""
            parts["thinking"] += step.get("thinking_delta") or ""
            if not done:
                return []
            self._partial.pop(key, None)
            events = []
            if parts["thinking"].strip():
                events.append(AgentEvent("thinking", {"text": clip(parts["thinking"].strip())}))
            if parts["text"].strip():
                events.append(AgentEvent("text", {"text": clip(parts["text"].strip())}))
            return events
        if step_type == "tool":
            info = step.get("tool_info") or {}
            call_id = f"{key[0]}:{key[1]}"
            if not done:
                return [
                    AgentEvent(
                        "tool_call",
                        {
                            "id": call_id,
                            "name": info.get("name") or step.get("tool_name"),
                            "input": clip(info.get("parameters"), 2000),
                        },
                    )
                ]
            output = str(info.get("output") or "")
            failed = "exited with code" in output and "exited with code 0." not in output
            return [
                AgentEvent(
                    "tool_result",
                    {"id": call_id, "output": clip(output), "is_error": failed},
                )
            ]
        return []

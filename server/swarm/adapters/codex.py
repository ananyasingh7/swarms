# ABOUTME: Codex CLI adapter: `codex exec --json`, approvals and sandbox bypassed. Rate limits
# ABOUTME: are not on stdout, so after each run we read them from the session rollout file.
from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path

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

ACCOUNT = "openai"
CHARS_PER_TOKEN = 4  # Rough English average; converts a character budget to codex token limits.
_WINDOWS = {"primary": "five_hour", "secondary": "seven_day"}
_NOISE = ("is ignoring", "unrecognized configuration", "deprecated")
# --ignore-user-config drops plugins, MCP servers, hooks, and notify from config.toml, but
# also the user's model defaults. These few are carried over so runs behave the same.
KEPT_SETTINGS = ("model", "model_reasoning_effort", "model_auto_compact_token_limit")


def kept_settings(config_path: Path) -> dict[str, str | int | float]:
    """The user's model defaults from config.toml, as scalars safe to pass back with -c."""
    try:
        config = tomllib.loads(config_path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return {
        key: config[key]
        for key in KEPT_SETTINGS
        if isinstance(config.get(key), str | int | float) and not isinstance(config[key], bool)
    }


def config_override(key: str, value: str | int | float) -> list[str]:
    return ["-c", f"{key}={json.dumps(value)}"]


def turn_usage(usage: dict | None) -> RunUsage | None:
    """OpenAI-style usage: input_tokens includes cached input, so uncached input is what is left
    after the cache reads and writes are taken out."""
    if not isinstance(usage, dict):
        return None
    cached = count(usage.get("cached_input_tokens"))
    written = count(usage.get("cache_write_input_tokens"))
    return RunUsage(
        source="codex.turn",
        input_tokens=max(0, count(usage.get("input_tokens")) - cached - written),
        output_tokens=count(usage.get("output_tokens")),
        cache_read_tokens=cached,
        cache_write_tokens=written,
        reasoning_tokens=count(usage.get("reasoning_output_tokens")),
    )


def rate_limit_samples(rate_limits: dict, account: str) -> list[QuotaSample]:
    samples = []
    for key, window in _WINDOWS.items():
        data = rate_limits.get(key)
        if not isinstance(data, dict):
            continue
        used = data.get("used_percent", data.get("usedPercent"))
        used = None if used is None else float(used)
        samples.append(
            QuotaSample(
                account,
                window,
                used,
                from_epoch(data.get("resets_at", data.get("resetsAt"))),
                "blocked" if used is not None and used >= 100 else "allowed",
                "codex.rollout",
            )
        )
    return samples


def latest_rate_limits(rollout: Path) -> dict | None:
    """The last rate_limits object written to a codex session rollout file."""
    found = None
    try:
        with rollout.open() as handle:
            for line in handle:
                if '"rate_limits"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                limits = record.get("payload", {}).get("rate_limits") or record.get("rate_limits")
                if isinstance(limits, dict):
                    found = limits
    except OSError:
        return None
    return found


def find_rollout(sessions_dir: Path, session_id: str) -> Path | None:
    matches = sorted(sessions_dir.rglob(f"rollout-*{session_id}.jsonl"))
    return matches[-1] if matches else None


def newest_rollout(sessions_dir: Path) -> Path | None:
    files = list(sessions_dir.rglob("rollout-*.jsonl"))
    return max(files, key=lambda path: path.stat().st_mtime) if files else None


class CodexAdapter(HarnessAdapter):
    name = "codex"

    def __init__(self, sessions_dir: Path) -> None:
        self.sessions_dir = sessions_dir
        # CODEX_HOME holds both sessions/ and config.toml.
        self.kept = kept_settings(sessions_dir.parent / "config.toml")

    def provider_account(self, model: str | None, provider: str | None) -> str:
        return ACCOUNT

    def build_command(self, spec: RunSpec) -> list[str]:
        argv = ["codex", "exec"]
        if spec.resume_session:
            argv += ["resume", spec.resume_session]
        argv += ["--json", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check"]
        if spec.isolate:
            argv.append("--ignore-user-config")
            for key, value in self.kept.items():
                # An explicit role model or effort wins over the user's defaults.
                overridden = (key == "model" and spec.model) or (
                    key == "model_reasoning_effort" and spec.effort
                )
                if overridden:
                    continue
                argv += config_override(key, value)
            if spec.web_search:
                argv += config_override("web_search", "live")
            if spec.bash_output_max_chars:
                # Codex's knob is a token count; ~4 characters per token, so the same budget.
                tokens = max(1, spec.bash_output_max_chars // CHARS_PER_TOKEN)
                argv += config_override("tool_output_token_limit", tokens)
        if spec.effort:
            argv += config_override("model_reasoning_effort", spec.effort)
        if spec.model:
            argv += ["-m", spec.model]
        argv.append(self.compose_prompt(spec))
        return argv

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        event = try_json(line)
        if event is None:
            return [AgentEvent("raw", {"line": clip(line, 2000)})] if line.strip() else []
        kind = event.get("type")
        if kind == "thread.started":
            return [AgentEvent("session", {"session_id": event.get("thread_id")})]
        if kind in ("item.started", "item.completed"):
            return self._item(event.get("item", {}), kind == "item.completed", account)
        if kind == "turn.completed":
            return [
                AgentEvent(
                    "result",
                    {"success": True, "usage": event.get("usage")},
                    usage=turn_usage(event.get("usage")),
                )
            ]
        if kind == "turn.failed":
            message = str((event.get("error") or {}).get("message") or "turn failed")
            return [error_event(message, account), AgentEvent("result", {"success": False})]
        if kind == "error":
            return [error_event(str(event.get("message") or "error"), account)]
        return []

    @staticmethod
    def _item(item: dict, completed: bool, account: str) -> list[AgentEvent]:
        item_type = item.get("type")
        if item_type == "agent_message" and completed:
            return [AgentEvent("text", {"text": clip(item.get("text", ""))})]
        if item_type == "reasoning" and completed:
            return [AgentEvent("thinking", {"text": clip(item.get("text", ""))})]
        if item_type == "command_execution":
            if not completed:
                return [
                    AgentEvent(
                        "tool_call",
                        {"id": item.get("id"), "name": "shell", "input": item.get("command")},
                    )
                ]
            return [
                AgentEvent(
                    "tool_result",
                    {
                        "id": item.get("id"),
                        "output": clip(item.get("aggregated_output", "")),
                        "is_error": item.get("exit_code") not in (0, None),
                    },
                )
            ]
        if item_type in ("file_change", "mcp_tool_call", "web_search") and completed:
            return [
                AgentEvent(
                    "tool_call",
                    {"id": item.get("id"), "name": item_type, "input": clip(item, 2000)},
                )
            ]
        if item_type == "error" and completed:
            message = str(item.get("message", ""))
            if any(marker in message for marker in _NOISE):
                return [AgentEvent("raw", {"line": clip(message, 500)})]
            return [error_event(message, account)]
        return []

    async def after_run(
        self, spec: RunSpec, account: str, session_id: str | None
    ) -> list[AgentEvent]:
        def read() -> list[QuotaSample]:
            rollout = find_rollout(self.sessions_dir, session_id) if session_id else None
            limits = latest_rate_limits(rollout) if rollout else None
            return rate_limit_samples(limits, account) if limits else []

        samples = await asyncio.to_thread(read)
        return [AgentEvent("quota", quota=sample) for sample in samples]

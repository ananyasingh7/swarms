# ABOUTME: Claude Code adapter: `claude -p --output-format stream-json`, permissions bypassed.
# ABOUTME: Its rate_limit_event carries real per-window utilization, our best quota signal.
from __future__ import annotations

import json
from pathlib import Path

from swarm.adapters.base import (
    AgentEvent,
    HarnessAdapter,
    QuotaSample,
    RunSpec,
    RunUsage,
    TurnUsage,
    clip,
    count,
    error_event,
    from_epoch,
    try_json,
)

ACCOUNT = "anthropic"

# Not --bare: it skips the same things but refuses subscription OAuth.
# `project,local` drops the user's settings (hooks, plugins, skills) but keeps the worktree's own.
ISOLATION_FLAGS = [
    "--strict-mcp-config",
    "--disable-slash-commands",
    "--exclude-dynamic-system-prompt-sections",
    "--setting-sources",
    "project,local",
]
# Auto-memory injects MEMORY.md into every turn. Off for isolated runs except the chief
# (RunSpec.keep_memory), which relies on it for its operating notes.
AUTO_MEMORY_OFF_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"
CLAUDE_MD_NAMES = ("CLAUDE.md", "CLAUDE.local.md")
# Swarm is the supervisor; a nested subagent rereads the repo in a fresh context. The tool is
# `Agent` in 2.1.x; `Task` is its older name, still accepted as an alias.
NO_SUBAGENT_FLAGS = ["--disallowedTools", "Agent,Task"]
# Built-in tools no swarm agent uses. Claude re-sends every tool schema on each model call, so
# each one dropped shrinks the base context of every turn. Kept: Bash, Read, Edit, Write.
# Glob, Grep and TodoWrite are cut too: workers reach for `rg`/`grep` through Bash, and the
# task board is already the todo list. Isolated runs only; Policy.claude_disallowed_tools
# overrides this list.
ISOLATED_DISALLOWED_TOOLS = [
    "WebSearch",
    "WebFetch",
    "NotebookEdit",
    "ToolSearch",
    "ScheduleWakeup",
    "CronCreate",
    "CronDelete",
    "CronList",
    "ListAgents",
    "SendMessage",
    "ReportFindings",
    "Monitor",
    "TaskStop",
    "RemoteTrigger",
    "PushNotification",
    "EnterWorktree",
    "ExitWorktree",
    "DesignSync",
    "McpTaskCheck",
    "LSP",
    "Glob",
    "Grep",
    "TodoWrite",
]
# The built-ins a role may use on isolated runs; anything else in this set is denied for it.
CLAUDE_BUILTIN_TOOLS = ("Bash", "Read", "Edit", "Write")
# Roles narrower than a worker. Chief only coordinates through `swarmctl` (Bash). A verifier
# reads the diff and runs the checks; it never edits.
ROLE_TOOLS = {"chief": ("Bash",), "verify": ("Bash", "Read")}
# Researchers keep web search (RunSpec.web_search), so these come off the isolated list for them.
WEB_TOOLS = {"WebSearch", "WebFetch"}
# Claude Code reads this env var to turn auto-compaction off (manual /compact still works).
AUTOCOMPACT_OFF_ENV = "DISABLE_AUTO_COMPACT"
# Inline size of a Bash tool result, in characters. Confirmed against claude 2.1.332: with it set,
# a 20k-char output is cut to a preview plus a saved-file path; unset, the full output is sent.
BASH_OUTPUT_MAX_ENV = "BASH_MAX_OUTPUT_LENGTH"


def ancestor_claude_mds(cwd: Path) -> list[str]:
    """CLAUDE.md files outside the run's worktree: the user's global one and every ancestor's
    (worktrees live under ~/swarm-data, so ~/CLAUDE.md is an ancestor). The repo's own files
    sit inside cwd and are not listed, so they still load."""
    directories = [*cwd.parents, *cwd.resolve().parents]
    paths = {str(directory / name) for directory in directories for name in CLAUDE_MD_NAMES}
    paths.add(str(Path.home() / ".claude" / "CLAUDE.md"))
    return sorted(paths)


def role_disallowed(allowed: tuple[str, ...], base: list[str] | None = None) -> list[str]:
    """Denied list for a role that may only use `allowed` built-ins. Starts from `base` (None =
    ISOLATED_DISALLOWED_TOOLS) and adds every other CLAUDE_BUILTIN_TOOLS entry."""
    denied = list(ISOLATED_DISALLOWED_TOOLS if base is None else base)
    denied += [t for t in CLAUDE_BUILTIN_TOOLS if t not in allowed and t not in denied]
    return denied


def disallowed_tools(spec: RunSpec) -> list[str]:
    """Tools denied to this run: nested subagents unless allowed, and on isolated runs the
    built-ins in RunSpec.claude_disallowed (None = ISOLATED_DISALLOWED_TOOLS, [] = none)."""
    denied = [] if spec.subagents else ["Agent", "Task"]
    if spec.isolate:
        builtins = spec.claude_disallowed
        if builtins is None:
            builtins = ISOLATED_DISALLOWED_TOOLS
        if spec.web_search:
            builtins = [name for name in builtins if name not in WEB_TOOLS]
        denied += [name for name in builtins if name not in denied]
    return denied


def resumed_cost(reported_total: float, prior_session_cost: float) -> float:
    """On a resumed session, `total_cost_usd` is the session's running total, not this run's
    cost. This run cost the difference from what the session had already cost."""
    return max(0.0, reported_total - prior_session_cost)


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


def claude_turn(message: dict) -> TurnUsage | None:
    """One assistant message's usage. Claude streams a message as one line per content block,
    all under the same message id, so the runner keeps one turn per id."""
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    message_id = message.get("id")
    return TurnUsage(
        message_id=message_id if isinstance(message_id, str) else None,
        input_tokens=count(usage.get("input_tokens")),
        output_tokens=count(usage.get("output_tokens")),
        cache_read_tokens=count(usage.get("cache_read_input_tokens")),
        cache_write_tokens=count(usage.get("cache_creation_input_tokens")),
        reasoning_tokens=count((usage.get("output_tokens_details") or {}).get("thinking_tokens")),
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
            excludes = {"claudeMdExcludes": ancestor_claude_mds(spec.cwd)}
            argv += [*ISOLATION_FLAGS, "--settings", json.dumps(excludes)]
        denied = disallowed_tools(spec)
        if denied:
            argv += ["--disallowedTools", ",".join(denied)]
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
        env: dict[str, str] = {}
        if spec.autocompact == "off":
            env[AUTOCOMPACT_OFF_ENV] = "1"
        if spec.isolate:
            if not spec.keep_memory:
                env[AUTO_MEMORY_OFF_ENV] = "1"
            if spec.bash_output_max_chars:
                env[BASH_OUTPUT_MAX_ENV] = str(spec.bash_output_max_chars)
        return env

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
            message = event.get("message", {})
            events = self._content(message.get("content", []))
            turn = claude_turn(message)
            if turn is not None:
                events.append(AgentEvent("turn", turn=turn))
            return events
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

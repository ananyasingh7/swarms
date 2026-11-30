# ABOUTME: Grok Build CLI adapter: `grok -p --output-format streaming-messages-json`, which
# ABOUTME: speaks Claude Code's stream-json, so parsing is shared. Every tool is auto-approved.
from __future__ import annotations

import json

from swarm.adapters.base import AgentEvent, RunSpec, try_json
from swarm.adapters.claude import ClaudeAdapter

# Grok signs in with the grok.com account, the same xAI pool Hermes uses through xai-oauth.
ACCOUNT = "xai"


class GrokAdapter(ClaudeAdapter):
    name = "grok"
    supports_system_prompt = True

    def provider_account(self, model: str | None, provider: str | None) -> str:
        return ACCOUNT

    def build_command(self, spec: RunSpec) -> list[str]:
        argv = [
            "grok",
            "-p",
            self.compose_prompt(spec),
            "--output-format",
            "streaming-messages-json",
            "--permission-mode",
            "bypassPermissions",
            "--always-approve",
        ]
        if spec.isolate:
            argv.append("--no-memory")
            if not spec.web_search:
                argv.append("--disable-web-search")
        if not spec.subagents:
            argv.append("--no-subagents")
        if spec.model:
            argv += ["-m", spec.model]
        if spec.effort:
            argv += ["--reasoning-effort", spec.effort]
        if spec.max_turns:
            # A looping agent stops here instead of at the run timeout; the task resumes.
            argv += ["--max-turns", str(spec.max_turns)]
        if spec.resume_session:
            argv += ["--resume", spec.resume_session]
        if spec.instructions:
            argv += ["--rules", spec.instructions]
        return argv

    def env(self, spec: RunSpec, openrouter_key: str | None) -> dict[str, str]:
        return {}  # Claude Code's auto-compact switch means nothing to grok

    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        event = try_json(line)
        if isinstance(event, dict) and event.get("type") == "user":
            for block in event.get("message", {}).get("content", []):
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    block["content"], failed = readable_output(block.get("content"))
                    block["is_error"] = bool(block.get("is_error")) or failed
            line = json.dumps(event)
        return super().parse_line(line, account)


def readable_output(content) -> tuple[object, bool]:
    """Grok's tool results are JSON ({output: [bytes...], output_for_prompt, exit_code}).
    Returns the text a person would read, and whether the command failed."""
    if not isinstance(content, str):
        return content, False
    try:
        payload = json.loads(content)
    except ValueError:
        return content, False
    if not isinstance(payload, dict):
        return content, False
    text = payload.get("output_for_prompt")
    if not isinstance(text, str) and isinstance(payload.get("output"), list):
        raw = bytes(b for b in payload["output"] if isinstance(b, int) and 0 <= b < 256)
        text = raw.decode(errors="replace")
    if not isinstance(text, str):
        return content, False
    return text, bool(payload.get("exit_code")) or bool(payload.get("timed_out"))

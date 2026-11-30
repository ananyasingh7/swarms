# ABOUTME: The harness adapter contract: how to build a headless, full-permission command for
# ABOUTME: one CLI and how to turn its stdout lines into normalized AgentEvents.
from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Text that means "you are out of quota" across providers. Matched case-insensitively on
# error events only, never on ordinary assistant text, so an agent discussing rate
# limiting does not trip it.
RATE_LIMIT_PATTERN = re.compile(
    r"rate[ _-]?limit|usage limit|quota|too many requests|\b429\b|limit reached|"
    r"insufficient[_ ]credits|out of credits|try again (?:at|in|later)|"
    # Prepaid plans (e.g. Grok Build) answer 402 when the usage balance runs out.
    r"payment required|\b402\b|balance exhausted|usage balance|insufficient (?:balance|funds)",
    re.IGNORECASE,
)

# Stricter, for stderr, where CLIs also log harmless lines that merely mention "quota".
STDERR_LIMIT_PATTERN = re.compile(
    r"\b(?:402|429)\b|payment required|balance exhausted|usage limit|too many requests|"
    r"rate[ _-]?limit(?:ed| exceeded| reached)|out of credits|insufficient[_ ]credits",
    re.IGNORECASE,
)

BALANCE_PATTERN = re.compile(
    r"payment required|\b402\b|balance exhausted|usage balance|out of credits|"
    r"insufficient (?:credits|balance|funds)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class QuotaSample:
    account: str
    window: str  # "five_hour", "seven_day", "credits", ...
    used_pct: float | None
    resets_at: datetime | None
    status: str  # "allowed" | "warning" | "blocked"
    source: str


@dataclass(frozen=True)
class RunUsage:
    """Tokens and cost a harness reported for a run. input_tokens is uncached input: cache
    reads and writes are counted in their own fields, whatever the harness's convention."""

    source: str  # claude.result | codex.turn | opencode.step | pi.message | hermes.file ...
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    api_calls: int = 0  # 0 = the harness did not say how many model calls it made
    api_ms: int | None = None
    cost_usd: float | None = None
    cost_source: str = "unknown"  # reported | estimated | unknown

    def as_turn(self) -> TurnUsage:
        """This usage as one model call, for a stream whose line is one call."""
        return TurnUsage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cache_read_tokens=self.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens,
            reasoning_tokens=self.reasoning_tokens,
        )

    def __add__(self, other: RunUsage) -> RunUsage:
        cost = _sum_optional(self.cost_usd, other.cost_usd)
        return RunUsage(
            source="+".join(sorted({self.source, other.source})),
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
            cache_write_tokens=self.cache_write_tokens + other.cache_write_tokens,
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            api_calls=self.api_calls + other.api_calls,
            api_ms=_sum_optional(self.api_ms, other.api_ms),
            cost_usd=cost,
            cost_source=_merge_cost_source(self, other),
        )


def count(value: Any) -> int:
    """A token count as reported; anything missing or non-numeric counts as zero."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


@dataclass(frozen=True)
class TurnUsage:
    """One model call (an assistant message) as the stream reported it. message_id groups the
    stream lines of one message (Claude emits one line per content block); None = one line is
    one call. input_tokens is uncached, as in RunUsage."""

    message_id: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0

    def context_tokens(self) -> int:
        """Prompt tokens this call sent: uncached input plus both cache counts."""
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


def _sum_optional[Number: int | float](left: Number | None, right: Number | None) -> Number | None:
    if left is None and right is None:
        return None
    return (left or 0) + (right or 0)


def _merge_cost_source(left: RunUsage, right: RunUsage) -> str:
    """The provenance of a summed cost: only the sides that priced anything count, and any
    mix of reported and estimated figures (or an already-mixed side) is 'mixed'."""
    priced = {usage.cost_source for usage in (left, right) if usage.cost_usd is not None}
    if not priced:
        return "unknown"
    if len(priced) == 1 and "mixed" not in priced:
        return priced.pop()
    return "mixed"


@dataclass
class AgentEvent:
    kind: str  # session|text|thinking|tool_call|tool_result|quota|rate_limited|error|result|raw
    data: dict[str, Any] = field(default_factory=dict)
    quota: QuotaSample | None = None
    # Not part of payload(): the runner sums these per run into run_usage.
    usage: RunUsage | None = None
    # Not part of payload() and not published: one model call, kept per run in run_turns.
    # Events of kind "turn" carry only this.
    turn: TurnUsage | None = None

    def payload(self) -> dict[str, Any]:
        out = dict(self.data)
        if self.quota:
            q = self.quota
            out["quota"] = {
                "account": q.account,
                "window": q.window,
                "used_pct": q.used_pct,
                "resets_at": q.resets_at.isoformat() if q.resets_at else None,
                "status": q.status,
            }
        return out


@dataclass(frozen=True)
class RunSpec:
    run_id: str
    prompt: str
    instructions: str  # role/system instructions
    cwd: Path
    model: str | None = None
    provider: str | None = None
    resume_session: str | None = None
    artifacts_dir: Path | None = None  # per-run scratch dir for usage files
    # Keep the user's own skills, MCP servers, plugins, memory, and subagents out of the run.
    # They make up most of a CLI's fixed prompt prefix, which every cold start pays for.
    isolate: bool = True
    # Researchers keep web search when isolated; everyone else loses it.
    web_search: bool = False
    # Claude built-in tools denied on isolated runs; None = the adapter's default list.
    claude_disallowed: list[str] | None = None
    # Reasoning effort (low|medium|high|...); None leaves the CLI's own default.
    effort: str | None = None
    # Claude Code auto-compact window: "auto", a token count, or "off"; None leaves the CLI's.
    autocompact: str | None = None
    # Cap on agent turns in one run (grok --max-turns); None means no cap.
    max_turns: int | None = None
    # Nested subagents start a fresh context and reread the repo; the swarm already fans out.
    subagents: bool = False
    # Characters of one Bash tool result kept inline; longer output is cut. Every tool result is
    # re-read on each later turn, so this bounds that cost. None leaves the CLI's own default.
    bash_output_max_chars: int | None = None
    # Chief runs keep Claude's auto-memory (MEMORY.md holds its merge and rollout procedures).
    # Isolated runs otherwise turn it off; CLAUDE.md exclusion still applies either way.
    keep_memory: bool = False


def from_epoch(value: float | int | None) -> datetime | None:
    """Reset times arrive as Unix seconds or milliseconds depending on the harness."""
    if value is None:
        return None
    seconds = value / 1000 if value > 10_000_000_000 else value
    return datetime.fromtimestamp(seconds, UTC)


def try_json(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError:
        # Some CLIs splice events into each other mid-line; recover the first object.
        try:
            parsed, _ = json.JSONDecoder().raw_decode(line)
        except json.JSONDecodeError:
            return None
    return parsed if isinstance(parsed, dict) else None


def clip(text: Any, limit: int = 4000) -> str:
    text = text if isinstance(text, str) else json.dumps(text, default=str)
    return text if len(text) <= limit else text[:limit] + f"… [{len(text) - limit} more chars]"


_RESET_IN = re.compile(
    r"(?:resets?|try again|available again)\s+in\s+((?:\d+\s*(?:d|h|m|s)\w*[\s,]*)+)", re.IGNORECASE
)
_DURATION_PART = re.compile(r"(\d+)\s*(d|h|m|s)", re.IGNORECASE)
_UNIT_SECONDS = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def reset_from_text(message: str, now: datetime | None = None) -> datetime | None:
    """'Resets in 1h1m5s' (Antigravity) or 'try again in 30m' -> when the limit lifts, so the
    swarm parks the provider until then instead of retrying on a guess."""
    match = _RESET_IN.search(message)
    if not match:
        return None
    seconds = sum(
        int(amount) * _UNIT_SECONDS[unit.lower()]
        for amount, unit in _DURATION_PART.findall(match.group(1))
    )
    return (now or datetime.now(UTC)) + timedelta(seconds=seconds) if seconds else None


def error_event(message: str, account: str) -> AgentEvent:
    """Classify an error line; rate-limit errors become `rate_limited` events."""
    if RATE_LIMIT_PATTERN.search(message):
        # A spent prepaid balance does not reset on a timer, unlike a rate limit.
        window = "balance" if BALANCE_PATTERN.search(message) else "unknown"
        return AgentEvent(
            "rate_limited",
            {"message": clip(message, 1000)},
            QuotaSample(account, window, 100.0, reset_from_text(message), "blocked", "error_text"),
        )
    return AgentEvent("error", {"message": clip(message, 2000)})


class HarnessAdapter(ABC):
    name: str
    supports_resume: bool = True
    # True when the CLI takes instructions separately from the prompt.
    supports_system_prompt: bool = False

    @abstractmethod
    def provider_account(self, model: str | None, provider: str | None) -> str:
        """Which quota pool a run with this model draws from."""

    @abstractmethod
    def build_command(self, spec: RunSpec) -> list[str]:
        """argv for a headless, auto-approving run."""

    @abstractmethod
    def parse_line(self, line: str, account: str) -> list[AgentEvent]:
        """Normalize one stdout line."""

    def env(self, spec: RunSpec, openrouter_key: str | None) -> dict[str, str]:
        """Extra environment the harness needs (its own credentials only)."""
        return {}

    def compose_prompt(self, spec: RunSpec) -> str:
        if self.supports_system_prompt or spec.resume_session or not spec.instructions:
            return spec.prompt
        return f"{spec.instructions}\n\n---\n\n{spec.prompt}"

    async def after_run(
        self, spec: RunSpec, account: str, session_id: str | None
    ) -> list[AgentEvent]:
        """Collect anything written outside stdout (usage files, session logs)."""
        return []

# ABOUTME: The per-project configuration schema (swarm.yaml): chief, team or roles, fallback
# ABOUTME: chains, and policy. Validated with pydantic so bad config fails loudly at load time.
from __future__ import annotations

import re
from datetime import timedelta
from enum import StrEnum
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

HARNESSES = ("claude", "codex", "opencode", "pi", "hermes", "grok", "agy", "fake")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# Reasoning effort per tier: reasoning tokens are billed as output, the priciest tokens.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")
TIER_EFFORT = {"cheap": "low", "standard": "low", "strong": "medium", "frontier": "high"}
# Claude Code rejects an auto-compact window below this many tokens.
AUTOCOMPACT_MIN_TOKENS = 100_000
AUTOCOMPACT_WORDS = ("auto", "off", "default")


def _check_autocompact(value: str | int) -> str:
    if isinstance(value, bool):
        raise ValueError(f"autocompact {value!r} must be one of {AUTOCOMPACT_WORDS} or tokens")
    text = str(value).strip().lower().replace("_", "")
    if text in AUTOCOMPACT_WORDS:
        return text
    if text.isdigit() and int(text) >= AUTOCOMPACT_MIN_TOKENS:
        return str(int(text))
    raise ValueError(
        f"autocompact {value!r} must be one of {AUTOCOMPACT_WORDS} "
        f"or a token count >= {AUTOCOMPACT_MIN_TOKENS}"
    )


def effort_for(tier: str, kind: RoleKind, override: str | None = None) -> str:
    """The reasoning effort for a run. An explicit `effort:` in swarm.yaml wins. Otherwise the
    tier decides, and chiefs and verifiers never drop below medium: they judge other work."""
    if override:
        return override
    effort = TIER_EFFORT.get(tier, "medium")
    if kind in (RoleKind.CHIEF, RoleKind.VERIFIER) and effort == "low":
        return "medium"
    return effort


class RoleKind(StrEnum):
    CHIEF = "chief"
    WORKER = "worker"
    RESEARCHER = "researcher"
    VERIFIER = "verifier"
    CUSTOM = "custom"
    # A team member: builds, researches, or reviews, whatever the chief assigns it.
    MEMBER = "member"


class MergeMode(StrEnum):
    AUTO = "auto"
    HUMAN_GATE = "human_gate"


class Target(BaseModel):
    """One harness + model choice. `provider` is only meaningful for pi/hermes/opencode."""

    harness: str
    model: str | None = None
    provider: str | None = None

    @field_validator("harness")
    @classmethod
    def _known_harness(cls, value: str) -> str:
        if value not in HARNESSES:
            raise ValueError(f"unknown harness {value!r}; expected one of {HARNESSES}")
        return value

    @classmethod
    def parse(cls, value: str | dict | Target) -> Target:
        """Accept `harness`, `harness:model`, or `harness:provider/model` strings."""
        if isinstance(value, Target):
            return value
        if isinstance(value, dict):
            return cls.model_validate(value)
        harness, _, model = value.partition(":")
        return cls(harness=harness.strip(), model=model.strip() or None)

    def label(self) -> str:
        return f"{self.harness}:{self.model}" if self.model else self.harness


def _check_effort(value: str | None) -> str | None:
    if value is not None and value not in EFFORT_LEVELS:
        raise ValueError(f"effort {value!r} must be one of {EFFORT_LEVELS}")
    return value


def _parse_targets(values: list) -> list[Target]:
    return [Target.parse(value) for value in values]


class RoleSpec(Target):
    name: str
    kind: RoleKind = RoleKind.WORKER
    count: int = Field(default=1, ge=1, le=64)
    instructions: str = ""
    fallback: list[Target] = []
    # cheap | standard | strong | frontier; defaults to the catalog's ranking of the model.
    tier: str | None = None
    # Reasoning effort override; unset means the tier's effort (see effort_for).
    effort: str | None = None

    @field_validator("tier")
    @classmethod
    def _tier(cls, value: str | None) -> str | None:
        from swarm.catalog import TIERS

        if value is not None and value not in TIERS:
            raise ValueError(f"tier {value!r} must be one of {TIERS}")
        return value

    @field_validator("effort")
    @classmethod
    def _effort(cls, value: str | None) -> str | None:
        return _check_effort(value)

    @model_validator(mode="after")
    def _default_tier(self) -> RoleSpec:
        if self.tier is None:
            from swarm.catalog import default_tier

            self.tier = default_tier(self)
        return self

    @field_validator("name")
    @classmethod
    def _slug(cls, value: str) -> str:
        if not _SLUG.match(value):
            raise ValueError(f"role name {value!r} must be a lowercase slug")
        return value

    @field_validator("fallback", mode="before")
    @classmethod
    def _fallback(cls, value: list) -> list[Target]:
        return _parse_targets(value or [])


def member_name(target: Target) -> str:
    """A readable slug for a team member: claude-sonnet, opencode-glm-5-3-flash, codex."""
    tail = (target.model or "").split("/")[-1].lstrip("~")
    slug = re.sub(r"[^a-z0-9]+", "-", f"{target.harness}-{tail}".lower()).strip("-")
    return slug[:36].rstrip("-") or target.harness


def _team_to_roles(team: list) -> list[dict]:
    roles: list[dict] = []
    used: set[str] = set()
    for entry in team:
        data = dict(entry) if isinstance(entry, dict) else Target.parse(entry).model_dump()
        target = Target.parse(
            {k: data.get(k) for k in ("harness", "model", "provider") if data.get(k) is not None}
        )
        name = data.get("name") or member_name(target)
        base, suffix = name, 2
        while name in used:
            name, suffix = f"{base}-{suffix}", suffix + 1
        used.add(name)
        roles.append({**data, "name": name, "kind": RoleKind.MEMBER})
    return roles


class ChiefSpec(Target):
    instructions: str = ""
    fallback: list[Target] = []
    effort: str | None = None
    # How often the chief wakes with nothing new, to re-plan and check on stragglers.
    heartbeat_minutes: float = Field(default=20, gt=0)
    # Heartbeat while the board is idle (no open tasks, no news): nothing changes, so wake rarely.
    idle_heartbeat_minutes: float = Field(default=120, gt=0)
    # Turns before the chief starts a fresh session (its history is re-read every turn). A fresh
    # session is seeded with the board digest and the latest checkpoint, so 1 = always fresh.
    max_session_turns: int = Field(default=1, ge=1, le=100)
    # Prompt tokens per model call (from the chief's last model call) at which the next tick
    # starts a fresh session instead of resuming, so resumed transcripts stop growing. The fresh
    # session is seeded with the project's latest checkpoint. 0 disables the cap.
    max_resume_context_tokens: int = Field(default=15_000, ge=0)
    # Routine progress (merges, approvals) is batched: at most one chief turn per this many
    # minutes for it while work is still flowing. Messages and failures wake the chief at once.
    routine_wake_minutes: float = Field(default=15, ge=0)
    # Minimum gap between chief turns for news that only needs planning (a task finished on a
    # dry board). Bursts of such events coalesce into one turn. Urgent news ignores this.
    min_interval_seconds: float = Field(default=120, ge=0)

    @field_validator("fallback", mode="before")
    @classmethod
    def _fallback(cls, value: list) -> list[Target]:
        return _parse_targets(value or [])

    @field_validator("effort")
    @classmethod
    def _effort(cls, value: str | None) -> str | None:
        return _check_effort(value)


class Policy(BaseModel):
    quota_threshold_pct: float = Field(default=90, gt=0, le=100)
    # Blocked by a rate limit that resets sooner than this: wait instead of switching.
    wait_if_reset_within_minutes: float = Field(default=5, ge=0)
    stall_minutes: float = Field(default=15, gt=0)
    max_concurrent: int = Field(default=6, ge=1, le=64)
    max_attempts_per_task: int = Field(default=6, ge=1)
    max_turns_per_task: int = Field(default=12, ge=1)
    # A reviewer that ends this many turns without `swarmctl verdict` is replaced.
    max_review_turns: int = Field(default=2, ge=1)
    run_timeout_minutes: float = Field(default=60, gt=0)
    # Claude built-in tools denied on isolated runs (each costs schema tokens on every turn).
    # None = the adapter's default list; [] turns the cut off.
    claude_disallowed_tools: list[str] | None = None
    daily_budget_usd: dict[str, float] = {}
    merge: MergeMode = MergeMode.AUTO
    # In auto merge mode, merge a passing review even when the verifier shares the author's
    # provider (e.g. quota failover left one provider). The verdict event still records it.
    merge_same_provider: bool = False
    checks: list[str] = []
    # Shell commands run once in a brand-new task worktree, before its agent starts (dependency
    # install, venv link). Output is recorded as a `worktree_setup` event. A failure is logged
    # and the agent still starts; the commands after the failed one are skipped.
    worktree_setup: list[str] = []
    worktree_setup_timeout_minutes: float = Field(default=10, gt=0)
    # Exact test and lint commands the worker and verifier should run. Advertised to them in
    # their instructions as one `Checks:` line; merge gating still uses `checks` above.
    check_commands: list[str] = []
    # Run each CLI without the user's skills, MCP servers, plugins, and memory.
    # Turn off for a project whose agents need house skills or MCP tools.
    isolate_harness: bool = True
    # Claude Code auto-compact window (`--autocompact`): "auto" (the window Claude tunes per
    # model), a token count >= 100000 (it compacts as the context nears that, or the model's
    # max if smaller), "off", or "default" (leave the CLI and user settings alone). Workers
    # and reviews both compact at the explicit floor (100k, the smallest window the CLI
    # accepts), so a long read/grep/test loop stops re-reading its early turns. Reviews used
    # to get 1M, which meant they never compacted and paid for the full context every turn.
    autocompact: str = "100000"
    review_autocompact: str = "100000"
    # Grok's `--max-turns` per run: a looping agent stops long before run_timeout_minutes and
    # the task is requeued like any ended run. 0 means no cap.
    max_agent_turns: int = Field(default=60, ge=0, le=10_000)
    # Nested subagents (Claude's Agent tool, Grok's subagents) start a fresh context and reread
    # the repo. The swarm already fans out, so they are off unless a project opts back in.
    allow_subagents: bool = False
    # Characters of one Bash tool result kept inline (Claude's BASH_MAX_OUTPUT_LENGTH, Codex's
    # tool_output_token_limit). Every result is re-read on each later turn, so long output costs
    # size x remaining turns. 0 leaves the CLI's own default (about 30k characters on Claude).
    bash_output_max_chars: int = Field(default=8000, ge=0, le=128_000)
    # A resumed session re-sends its whole transcript. While the provider's prompt cache is
    # warm that is read at ~0.1x; once it expires it is rewritten at full price or more, which
    # costs more than a fresh start with a briefing once the transcript outgrows the CLI's
    # fixed prefix (~20k tokens on Claude). So resume only a warm or a small session.
    # TTL per harness, in minutes, measured from the session's last request (run end).
    # Claude's recorded runs write the 1-hour cache tier; others default to 5 minutes.
    resume_cache_ttl_minutes: dict[str, float] = {"claude": 60}
    default_resume_cache_ttl_minutes: float = Field(default=5, ge=0)
    # A session this small (mean prompt per request) resumes even when its cache is cold.
    small_session_tokens: int = Field(default=20_000, ge=0)

    def resume_cache_ttl(self, harness: str) -> timedelta:
        minutes = self.resume_cache_ttl_minutes.get(harness, self.default_resume_cache_ttl_minutes)
        return timedelta(minutes=minutes)

    @field_validator("autocompact", "review_autocompact", mode="before")
    @classmethod
    def _autocompact(cls, value: str | int) -> str:
        return _check_autocompact(value)

    @field_validator("worktree_setup", "check_commands")
    @classmethod
    def _commands(cls, value: list[str]) -> list[str]:
        if any(not command.strip() for command in value):
            raise ValueError("commands must be non-empty shell strings")
        return [command.strip() for command in value]

    def autocompact_for(self, review: bool) -> str | None:
        """The RunSpec value for a run: None leaves the CLI default."""
        value = self.review_autocompact if review else self.autocompact
        return None if value == "default" else value


class ProjectSpec(BaseModel):
    project: str
    repo: Path
    goal: str
    base_branch: str = "main"
    chief: ChiefSpec
    roles: list[RoleSpec] = []
    # Used when a role has no fallback list of its own, before automatic selection.
    default_fallback: list[Target] = []
    policy: Policy = Policy()

    @model_validator(mode="before")
    @classmethod
    def _expand_team(cls, data):
        """`team:` is the simple form: a pool of models the chief assigns work to."""
        if isinstance(data, dict) and data.get("team"):
            data = dict(data)
            data["roles"] = [*(data.get("roles") or []), *_team_to_roles(data.pop("team"))]
        return data

    @property
    def uses_team(self) -> bool:
        return any(role.kind == RoleKind.MEMBER for role in self.roles)

    @property
    def has_verifier(self) -> bool:
        return any(role.kind == RoleKind.VERIFIER for role in self.roles)

    @field_validator("project")
    @classmethod
    def _slug(cls, value: str) -> str:
        if not _SLUG.match(value):
            raise ValueError(f"project {value!r} must be a lowercase slug")
        return value

    @field_validator("repo", mode="before")
    @classmethod
    def _expand(cls, value: str | Path) -> Path:
        return Path(value).expanduser()

    @field_validator("chief", mode="before")
    @classmethod
    def _chief_shorthand(cls, value):
        return Target.parse(value).model_dump() if isinstance(value, str) else value

    @field_validator("default_fallback", mode="before")
    @classmethod
    def _fallback(cls, value: list) -> list[Target]:
        return _parse_targets(value or [])

    @model_validator(mode="after")
    def _unique_roles(self) -> ProjectSpec:
        names = [role.name for role in self.roles]
        if len(names) != len(set(names)):
            raise ValueError("role names must be unique")
        if "chief" in names:
            raise ValueError("'chief' is reserved for the chief role")
        return self

    def role(self, name: str) -> RoleSpec | None:
        return next((role for role in self.roles if role.name == name), None)

    @classmethod
    def from_yaml(cls, text: str) -> ProjectSpec:
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError("swarm.yaml must be a mapping")
        return cls.model_validate(data)

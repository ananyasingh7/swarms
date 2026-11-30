# ABOUTME: Failover policy: when a run's account is throttled or exhausted, decide whether to
# ABOUTME: keep going, wait for a near reset, or switch, and pick the replacement target.
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from swarm.quota import AccountHealth
from swarm.spec import Policy, Target

# Used when neither the role nor the project lists fallbacks. Cheap-but-capable picks per
# provider so an automatic switch never lands on an expensive model by surprise.
DEFAULT_CATALOG: tuple[Target, ...] = (
    Target(harness="claude", model="sonnet"),
    Target(harness="codex"),
    Target(harness="opencode", model="openrouter/z-ai/glm-5.3-flash"),
    Target(harness="pi", model="~z-ai/glm-flash-latest", provider="openrouter"),
    Target(harness="hermes"),
)


@dataclass(frozen=True)
class Decision:
    action: str  # continue | wait | switch
    reason: str
    until: datetime | None = None


def decide(health: AccountHealth, policy: Policy, now: datetime) -> Decision:
    if health.status == "healthy":
        return Decision("continue", health.reason)
    if health.status == "throttled":
        return Decision("switch", health.reason)
    window = timedelta(minutes=policy.wait_if_reset_within_minutes)
    if health.resets_at is not None and health.resets_at - now <= window:
        return Decision("wait", f"{health.reason}; resets soon", health.resets_at)
    return Decision("switch", health.reason)


def _key(target: Target) -> tuple:
    return (target.harness, target.model, target.provider)


def candidates(
    role_fallback: list[Target], project_fallback: list[Target], catalog=DEFAULT_CATALOG
) -> list[Target]:
    seen: set[tuple] = set()
    ordered: list[Target] = []
    for target in [*role_fallback, *project_fallback, *catalog]:
        if _key(target) not in seen:
            seen.add(_key(target))
            ordered.append(target)
    return ordered


def choose_replacement(
    current: Target,
    options: list[Target],
    account_of: Callable[[Target], str],
    health_of: Callable[[str], AccountHealth],
    avoid_accounts: frozenset[str] = frozenset(),
) -> Target | None:
    """First healthy option on a different account; else the least-used throttled one."""
    current_account = account_of(current)
    throttled: list[tuple[float, int, Target]] = []
    for index, option in enumerate(options):
        account = account_of(option)
        if account == current_account or account in avoid_accounts:
            continue
        health = health_of(account)
        if health.status == "healthy":
            return option
        if health.status == "throttled":
            throttled.append((health.used_pct or 0.0, index, option))
    if throttled:
        return min(throttled)[2]
    return None


@dataclass(frozen=True)
class ResumeChoice:
    resume: bool
    reason: str  # warm | small | cold-large | cold-unknown-size | no-end-time


def session_context_tokens(usage: dict | None) -> int | None:
    """The transcript size a resume re-sends, estimated from the session's last run: its
    prompt tokens (uncached + cache read + cache write) per model call. None = not recorded."""
    if not usage:
        return None
    prompt = usage["input_tokens"] + usage["cache_read_tokens"] + usage["cache_write_tokens"]
    if prompt <= 0:
        return None
    return prompt // max(usage["api_calls"], 1)


def resume_choice(
    last_run: dict,
    usage: dict | None,
    policy: Policy,
    now: datetime,
    max_tokens: int | None = None,
) -> ResumeChoice:
    """Resume a session only while its prompt cache is warm, or while its transcript is
    smaller than the fixed prefix a fresh start would pay anyway. A cold resume of a large
    transcript costs more than a fresh session with a checkpoint briefing. max_tokens (when
    set and a size is recorded) refuses any resume whose transcript has grown past it, warm or
    not, so a long-lived session cannot keep growing."""
    tokens = session_context_tokens(usage)
    if max_tokens and tokens is not None and tokens >= max_tokens:
        return ResumeChoice(False, "context-cap")
    last_request = last_run.get("ended_at") or last_run.get("last_event_at")
    if last_request is not None and now - last_request < policy.resume_cache_ttl(
        last_run["harness"]
    ):
        return ResumeChoice(True, "warm")
    if tokens is not None and tokens < policy.small_session_tokens:
        return ResumeChoice(True, "small")
    if last_request is None:
        return ResumeChoice(False, "no-end-time")
    return ResumeChoice(False, "cold-large" if tokens is not None else "cold-unknown-size")

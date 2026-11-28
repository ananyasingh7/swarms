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

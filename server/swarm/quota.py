# ABOUTME: Quota health per provider account (anthropic, openai, openrouter, xai, local).
# ABOUTME: Combines window samples from runs, polled endpoints, holds, and daily budgets.
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from swarm.adapters.base import QuotaSample
from swarm.adapters.codex import latest_rate_limits, newest_rollout, rate_limit_samples
from swarm.store.db import Store

logger = logging.getLogger(__name__)

# How long to bench an account after a rate-limit error that carried no reset time.
DEFAULT_HOLD = timedelta(minutes=30)
# A spent prepaid balance only comes back when someone tops it up.
BALANCE_HOLD = timedelta(hours=6)
# Below this OpenRouter balance, runs would start failing mid-task: treat it as exhausted.
# Blocked at $0: no new OpenRouter work, and runs in progress are stopped (dispatcher).
MIN_OPENROUTER_BALANCE_USD = 0.0


@dataclass(frozen=True)
class AccountHealth:
    account: str
    status: str  # healthy | throttled | exhausted
    used_pct: float | None  # the worst window
    resets_at: datetime | None  # when the worst window resets
    reason: str

    @property
    def usable(self) -> bool:
        return self.status != "exhausted"


def assess(
    account: str,
    windows: list[dict],
    hold: dict | None,
    threshold_pct: float,
    now: datetime,
    spent_today: float = 0.0,
    budget_usd: float | None = None,
) -> AccountHealth:
    """Decide how healthy one account is. Pure function so the policy is easy to test."""
    if hold and hold["until_at"] > now:
        return AccountHealth(account, "exhausted", 100.0, hold["until_at"], hold["reason"])
    if budget_usd is not None and spent_today >= budget_usd:
        tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        return AccountHealth(
            account, "exhausted", 100.0, tomorrow, f"daily budget ${budget_usd:.2f} spent"
        )
    live = [
        window for window in windows if window["resets_at"] is None or window["resets_at"] > now
    ]
    if not live:
        return AccountHealth(account, "healthy", None, None, "no recent samples")
    blocked = [window for window in live if window["status"] == "blocked"]
    if blocked:
        worst = max(blocked, key=lambda window: window["resets_at"] or now)
        return AccountHealth(
            account,
            "exhausted",
            100.0,
            worst["resets_at"],
            f"{worst['window_name']} blocked",
        )
    known = [window for window in live if window["used_pct"] is not None]
    if not known:
        return AccountHealth(account, "healthy", None, None, "no utilization reported")
    worst = max(known, key=lambda window: window["used_pct"])
    if worst["used_pct"] >= 100:
        return AccountHealth(
            account,
            "exhausted",
            worst["used_pct"],
            worst["resets_at"],
            f"{worst['window_name']} at {worst['used_pct']:.0f}%",
        )
    if worst["used_pct"] >= threshold_pct:
        return AccountHealth(
            account,
            "throttled",
            worst["used_pct"],
            worst["resets_at"],
            f"{worst['window_name']} at {worst['used_pct']:.0f}% (threshold {threshold_pct:.0f}%)",
        )
    return AccountHealth(
        account,
        "healthy",
        worst["used_pct"],
        worst["resets_at"],
        f"{worst['window_name']} at {worst['used_pct']:.0f}%",
    )


class QuotaMonitor:
    def __init__(
        self,
        store: Store,
        codex_sessions_dir: Path,
        openrouter_key: str | None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self.store = store
        self.codex_sessions_dir = codex_sessions_dir
        self.openrouter_key = openrouter_key
        self.http = http or httpx.AsyncClient(timeout=15)

    async def health(
        self,
        account: str,
        threshold_pct: float,
        budgets: dict[str, float] | None = None,
        now: datetime | None = None,
    ) -> AccountHealth:
        now = now or datetime.now(UTC)
        windows = [row for row in await self.store.quota_state() if row["account"] == account]
        holds = {row["account"]: row for row in await self.store.active_holds()}
        budget = (budgets or {}).get(account)
        spent = await self.store.cost_today(account) if budget is not None else 0.0
        return assess(account, windows, holds.get(account), threshold_pct, now, spent, budget)

    async def record(self, sample: QuotaSample) -> None:
        if sample.status == "blocked" and sample.resets_at is None:
            # Error text said "rate limited" but not until when: bench it for a while rather
            # than forever, then let the next run find out whether it recovered.
            if sample.window == "balance":
                until = datetime.now(UTC) + BALANCE_HOLD
                reason = "usage balance exhausted: release this hold after topping up"
            else:
                until = datetime.now(UTC) + DEFAULT_HOLD
                reason = f"rate limited ({sample.source})"
            await self.store.set_hold(sample.account, until, reason)
            sample = replace(sample, resets_at=until)
        await self.store.record_quota(sample)

    async def poll_once(self) -> list[QuotaSample]:
        samples: list[QuotaSample] = []
        samples += await self._poll_codex()
        samples += await self._poll_openrouter()
        for sample in samples:
            await self.store.record_quota(sample)
        return samples

    async def _poll_codex(self) -> list[QuotaSample]:
        def read() -> list[QuotaSample]:
            rollout = (
                newest_rollout(self.codex_sessions_dir)
                if self.codex_sessions_dir.exists()
                else None
            )
            limits = latest_rate_limits(rollout) if rollout else None
            return rate_limit_samples(limits, "openai") if limits else []

        try:
            return await asyncio.to_thread(read)
        except OSError:
            logger.exception("Reading codex rollouts failed")
            return []

    async def _poll_openrouter(self) -> list[QuotaSample]:
        if not self.openrouter_key:
            return []
        headers = {"Authorization": f"Bearer {self.openrouter_key}"}
        try:
            key = (await self.http.get("https://openrouter.ai/api/v1/key", headers=headers)).json()
            credits = (
                await self.http.get("https://openrouter.ai/api/v1/credits", headers=headers)
            ).json()
        except (httpx.HTTPError, ValueError):
            logger.warning("OpenRouter quota poll failed", exc_info=True)
            return []
        samples = []
        data = key.get("data") or {}
        if data.get("limit"):
            remaining = data.get("limit_remaining") or 0
            used = 100 * (1 - remaining / data["limit"])
            samples.append(self._openrouter_sample("key_limit", used))
        credit = credits.get("data") or {}
        total = credit.get("total_credits")
        if total is not None:
            # Lifetime spend vs lifetime purchases is not a rolling window, so it never
            # throttles; only an (almost) empty balance blocks the account.
            remaining = float(total) - float(credit.get("total_usage", 0))
            samples.append(
                QuotaSample(
                    "openrouter",
                    "credits",
                    None,
                    None,
                    "blocked" if remaining <= MIN_OPENROUTER_BALANCE_USD else "allowed",
                    f"openrouter ${remaining:.2f} left",
                )
            )
        return samples

    @staticmethod
    def _openrouter_sample(window: str, used: float) -> QuotaSample:
        used = round(min(max(used, 0.0), 100.0), 2)
        return QuotaSample(
            "openrouter", window, used, None, "blocked" if used >= 100 else "allowed", "openrouter"
        )

# ABOUTME: The quota pause: when Claude, Codex, and Antigravity are all at their 5-hour limits, no
# ABOUTME: new work starts; each is probed every 2 minutes and work resumes once all three reset.
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from swarm.adapters import HarnessAdapter, RunSpec
from swarm.events import EventBus
from swarm.quota import QuotaMonitor
from swarm.runner import scrubbed_environ
from swarm.store.db import Store

logger = logging.getLogger(__name__)

# The providers that make up the swarm's main capacity, and the cheapest call that asks each one
# "are you available?" (it also reports fresh quota for Claude and Codex).
GATED = {
    "anthropic": ("claude", "claude-haiku-5-5", None),
    "openai": ("codex", "gpt-6-luna", None),
    "antigravity-gemini": ("agy", "gemini-3.8-flash-low", None),
}
POLL_SECONDS = 120
# A probe itself uses a sliver of the window, so "back to 100%" means at most this much used.
FULL_USED_PCT = 1.0
SHORT_WINDOWS = ("five_hour",)
PROBE_PROMPT = "Reply with exactly: OK"


@dataclass
class GateState:
    closed: bool = False
    since: datetime | None = None
    available: dict[str, bool] = field(default_factory=dict)
    last_probe: dict[str, datetime] = field(default_factory=dict)
    probe_ok_since_close: set[str] = field(default_factory=set)


def _short_rows(account: str, windows: list[dict]) -> list[dict]:
    return [
        row
        for row in windows
        if row["account"] == account
        and row["window_name"] in SHORT_WINDOWS
        and row["used_pct"] is not None
    ]


def at_limit(
    account: str, windows: list[dict], held: bool, threshold: float, now: datetime
) -> bool:
    """At its 5-hour limit: the window is at the switch threshold (and not yet reset), or the
    provider is held after a limit error (Antigravity reports no windows, only errors).
    Weekly windows are deliberately ignored."""
    if held:
        return True
    return any(
        row["used_pct"] >= threshold and not (row["resets_at"] and row["resets_at"] <= now)
        for row in _short_rows(account, windows)
    )


def back_to_full(
    account: str, windows: list[dict], held: bool, probed_ok: bool, now: datetime
) -> bool:
    """Back to 100%: its 5-hour window has reset (a probe's own sliver of use is allowed).
    Providers that report no windows count as back once a probe succeeds."""
    if held:
        return False
    rows = _short_rows(account, windows)
    if not rows:
        return probed_ok
    return all(
        row["used_pct"] <= FULL_USED_PCT or (row["resets_at"] and row["resets_at"] <= now)
        for row in rows
    )


class QuotaGate:
    def __init__(
        self,
        store: Store,
        quota: QuotaMonitor,
        bus: EventBus,
        adapters: dict[str, HarnessAdapter],
        probe_dir: Path,
        threshold: float = 90.0,
    ) -> None:
        self.store = store
        self.quota = quota
        self.bus = bus
        self.adapters = adapters
        self.probe_dir = probe_dir
        self.threshold = threshold
        self.state = GateState()

    async def check(self, now: datetime | None = None) -> bool:
        """Re-evaluate; returns True while new work must not start."""
        now = now or datetime.now(UTC)
        windows = await self.store.quota_state()
        holds = {row["account"] for row in await self.store.active_holds()}
        if not self.state.closed:
            if all(at_limit(a, windows, a in holds, self.threshold, now) for a in GATED):
                self.state = GateState(closed=True, since=now)
                await self.bus.emit("quota_paused", {"providers": list(GATED)})
                logger.warning("Quota pause: Claude, Codex, and Antigravity are all at 5h limits")
            return self.state.closed
        self.state.available = {
            account: back_to_full(
                account,
                windows,
                account in holds,
                account in self.state.probe_ok_since_close,
                now,
            )
            for account in GATED
        }
        if all(self.state.available.values()):
            await self.bus.emit(
                "quota_resumed",
                {"paused_minutes": round((now - self.state.since).total_seconds() / 60)},
            )
            logger.warning("Quota pause over: all three providers are back")
            self.state = GateState()
        return self.state.closed

    def due_for_probe(self, now: datetime) -> list[str]:
        if not self.state.closed:
            return []
        return [
            account
            for account in GATED
            if not self.state.available.get(account)
            and (
                now - self.state.last_probe.get(account, datetime.min.replace(tzinfo=UTC))
            ).total_seconds()
            >= POLL_SECONDS
        ]

    async def probe(self, account: str) -> bool:
        """One tiny call on the provider's cheapest model. Its quota events are recorded like any
        run's; success clears a stale hold so the provider can be counted as back."""
        harness, model, provider = GATED[account]
        adapter = self.adapters.get(harness)
        self.state.last_probe[account] = datetime.now(UTC)
        if adapter is None:
            return False
        self.probe_dir.mkdir(parents=True, exist_ok=True)
        run_id = f"probe-{harness}-{int(datetime.now(UTC).timestamp())}"
        spec = RunSpec(
            run_id=run_id,
            prompt=PROBE_PROMPT,
            instructions="",
            cwd=self.probe_dir,
            model=model,
            provider=provider,
            artifacts_dir=self.probe_dir,
        )
        ok, blocked, session = False, False, None
        try:
            process = await asyncio.create_subprocess_exec(
                *adapter.build_command(spec),
                cwd=self.probe_dir,
                env=scrubbed_environ(dict(os.environ)),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await asyncio.wait_for(process.communicate(), 120)
        except (OSError, TimeoutError):
            with contextlib.suppress(Exception):
                process.kill()
            await self._probed(account, False, "probe did not finish")
            return False
        events = []
        for line in out.decode(errors="replace").splitlines():
            events += adapter.parse_line(line, account)
        with contextlib.suppress(Exception):
            events += await adapter.after_run(spec, account, session)
        for event in events:
            if event.quota is not None:
                await self.quota.record(event.quota)
            if event.kind == "rate_limited":
                blocked = True
            if event.kind == "session":
                session = event.data.get("session_id")
            if event.kind == "result" and event.data.get("success"):
                ok = True
        if b"402" in err or b"usage limit" in err.lower() or b"exhausted" in err.lower():
            blocked = True
        ok = ok and not blocked and process.returncode == 0
        if ok:
            await self.store.clear_hold(account)
            self.state.probe_ok_since_close.add(account)
        await self._probed(account, ok, "available" if ok else "still limited")
        return ok

    async def _probed(self, account: str, ok: bool, detail: str) -> None:
        await self.bus.emit("quota_probe", {"account": account, "ok": ok, "detail": detail})

    async def loop(self) -> None:
        """Every 2 minutes while paused, probe each provider that is not back yet."""
        while True:
            try:
                await self.check()
                for account in self.due_for_probe(datetime.now(UTC)):
                    await self.probe(account)
                await self.check()
            except Exception:
                logger.exception("Quota gate loop failed")
            await asyncio.sleep(30)

# ABOUTME: Spawns one harness process per run (own process group, scrubbed env, stdin closed),
# ABOUTME: streams its normalized events into the bus, and reports how the run ended.
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from swarm.adapters import AgentEvent, HarnessAdapter, RunSpec
from swarm.adapters.base import STDERR_LIMIT_PATTERN, RunUsage, TurnUsage, error_event
from swarm.adapters.claude import resumed_cost
from swarm.events import EventBus
from swarm.quota import QuotaMonitor
from swarm.spec import Target
from swarm.store.db import Store

logger = logging.getLogger(__name__)

_STREAM_LIMIT = 32 * 1024 * 1024  # stream-json lines can be very long
_MAX_STDERR_EVENTS = 200
_MAX_RAW_EVENTS = 500
# Environment that must never leak into agents: other providers' secrets, and markers that
# make a nested Claude Code think it is a child of this session.
_SECRET_MARKERS = ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
_DROP_EXACT = frozenset({"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"})


def scrubbed_environ(source: dict[str, str]) -> dict[str, str]:
    return {
        key: value
        for key, value in source.items()
        if key not in _DROP_EXACT
        and not key.startswith("SWARM_")
        and not any(marker in key.upper() for marker in _SECRET_MARKERS)
    }


@dataclass
class RunOutcome:
    run_id: str
    status: str  # succeeded | failed | rate_limited | stalled | killed | timeout
    exit_code: int | None
    reason: str
    session_id: str | None
    rate_limited: bool = False
    texts: list[str] = field(default_factory=list)


@dataclass
class _Live:
    process: asyncio.subprocess.Process
    kill_reason: str | None = None


class Runner:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        quota: QuotaMonitor,
        adapters: dict[str, HarnessAdapter],
        api_url: str,
        bin_dir: Path,
        runs_dir: Path,
        openrouter_key: str | None,
        on_finish: Callable[[dict, RunOutcome], Awaitable[None]],
    ) -> None:
        self.store = store
        self.bus = bus
        self.quota = quota
        self.adapters = adapters
        self.api_url = api_url
        self.bin_dir = bin_dir
        self.runs_dir = runs_dir
        self.openrouter_key = openrouter_key
        self.on_finish = on_finish
        self._live: dict[str, _Live] = {}
        self._tasks: set[asyncio.Task] = set()

    @property
    def live_run_ids(self) -> set[str]:
        return set(self._live)

    def account_of(self, target: Target) -> str:
        return self.adapters[target.harness].provider_account(target.model, target.provider)

    async def start(
        self,
        *,
        project_id: str,
        agent: dict,
        task_id: str | None,
        kind: str,
        target: Target,
        prompt: str,
        instructions: str,
        cwd: Path,
        resume_session: str | None,
        timeout_minutes: float,
        isolate: bool = True,
        web_search: bool = False,
        effort: str | None = None,
        autocompact: str | None = None,
        max_turns: int | None = None,
        session_turns: int | None = None,
        subagents: bool = False,
        bash_output_max_chars: int | None = None,
        keep_memory: bool = False,
        claude_disallowed: list[str] | None = None,
    ) -> dict:
        adapter = self.adapters[target.harness]
        account = self.account_of(target)
        run = await self.store.create_run(
            project_id=project_id,
            agent_id=agent["id"],
            task_id=task_id,
            kind=kind,
            harness=target.harness,
            model=target.model,
            provider=target.provider,
            account=account,
            prompt=prompt,
            instructions=instructions,
            resumed_session=resume_session,
            dispatched_at=datetime.now(UTC),
            autocompact_window=autocompact,
            max_session_turns=session_turns,
        )
        artifacts = self.runs_dir / run["id"]
        artifacts.mkdir(parents=True, exist_ok=True)
        spec = RunSpec(
            run_id=run["id"],
            prompt=prompt,
            instructions=instructions,
            cwd=cwd,
            model=target.model,
            provider=target.provider,
            resume_session=resume_session if adapter.supports_resume else None,
            artifacts_dir=artifacts,
            isolate=isolate,
            web_search=web_search,
            effort=effort,
            autocompact=autocompact,
            max_turns=max_turns,
            subagents=subagents,
            bash_output_max_chars=bash_output_max_chars,
            keep_memory=keep_memory,
            claude_disallowed=claude_disallowed,
        )
        argv = adapter.build_command(spec)
        token = await self.store.issue_token(run["id"], agent["id"], project_id, task_id, kind)
        env = scrubbed_environ(dict(os.environ))
        env.update(adapter.env(spec, self.openrouter_key))
        env.update(
            {
                "PATH": f"{self.bin_dir}:{env.get('PATH', '')}",
                "SWARM_URL": self.api_url,
                "SWARM_TOKEN": token,
                "SWARM_RUN_ID": run["id"],
                "SWARM_AGENT_ID": agent["id"],
                "SWARM_PROJECT": project_id,
                "SWARM_TASK_ID": task_id or "",
            }
        )
        await self.store.update_run(run["id"], argv=_redact_argv(argv, prompt, instructions))
        base = {
            "project_id": project_id,
            "run_id": run["id"],
            "agent_id": agent["id"],
            "task_id": task_id,
        }
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=str(cwd),
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=_STREAM_LIMIT,
            )
        except OSError as error:
            logger.error("Run %s failed to start %s: %s", run["id"], argv[0], error)
            await self.store.update_run(
                run["id"],
                status="failed",
                exit_reason=f"spawn failed: {error}",
                ended_at=datetime.now(UTC),
            )
            await self.store.revoke_run_tokens(run["id"])
            await self.bus.emit("run_failed", {"reason": str(error)}, **base)
            outcome = RunOutcome(run["id"], "failed", None, f"spawn failed: {error}", None)
            # Callers hold the dispatcher lock; finish asynchronously so it can be re-taken.
            finished = asyncio.create_task(
                self.on_finish(await self.store.get_run(run["id"]), outcome)
            )
            self._tasks.add(finished)
            finished.add_done_callback(self._tasks.discard)
            return run
        await self.store.update_run(run["id"], pid=process.pid)
        self._live[run["id"]] = _Live(process)
        await self.bus.emit(
            "run_started",
            {
                "harness": target.harness,
                "model": target.model,
                "account": account,
                "kind": kind,
                "resumed": bool(spec.resume_session),
            },
            **base,
        )
        logger.info(
            "Run %s started: %s %s pid=%s", run["id"], agent["id"], target.label(), process.pid
        )
        supervise = asyncio.create_task(
            self._supervise(run, process, adapter, spec, account, base, timeout_minutes)
        )
        self._tasks.add(supervise)
        supervise.add_done_callback(self._tasks.discard)
        return run

    async def kill(self, run_id: str, reason: str, grace_seconds: float = 10.0) -> bool:
        live = self._live.get(run_id)
        if not live:
            return False
        live.kill_reason = reason
        _signal_group(live.process, signal.SIGTERM)
        try:
            await asyncio.wait_for(live.process.wait(), grace_seconds)
        except TimeoutError:
            _signal_group(live.process, signal.SIGKILL)
        return True

    async def shutdown(self, budget_seconds: float = 12.0) -> None:
        """Stop every run in parallel and let their completion handlers save work, within a
        budget that fits inside launchd's ExitTimeOut."""
        await asyncio.gather(
            *(self.kill(run_id, "control plane shutting down", 4.0) for run_id in list(self._live)),
            return_exceptions=True,
        )
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=budget_seconds)

    async def _supervise(
        self,
        run: dict,
        process: asyncio.subprocess.Process,
        adapter: HarnessAdapter,
        spec: RunSpec,
        account: str,
        base: dict,
        timeout_minutes: float,
    ) -> None:
        state = {
            "session_id": None,
            "rate_limited": False,
            "texts": [],
            "success": None,
            "raw": 0,
            "stderr": 0,
            "usage": None,
            # One entry per model call, in stream order; a repeated message id merges into it.
            "turns": {},
            "first_output": False,
        }

        prior_cost: float | None = None
        if adapter.name == "claude" and spec.resume_session:
            prior_cost = await self.store.session_cost(spec.resume_session, run["id"])

        async def handle(event: AgentEvent) -> None:
            if event.kind == "turn" and event.turn is not None:
                _record_turn(state["turns"], event.turn)
                return
            if event.kind == "raw":
                state["raw"] += 1
                if state["raw"] > _MAX_RAW_EVENTS:
                    return
            if not state["first_output"] and event.kind != "session":
                state["first_output"] = True
                await self.store.update_run(run["id"], first_output_at=datetime.now(UTC))
            if (
                event.kind == "result"
                and prior_cost is not None
                and event.data.get("cost_usd") is not None
            ):
                # Claude reports the resumed session's running total; keep only this run's share.
                cost = resumed_cost(float(event.data["cost_usd"]), prior_cost)
                event.data["cost_usd"] = cost
                if event.usage is not None:
                    event.usage = replace(event.usage, cost_usd=cost)
            if event.usage is not None:
                state["usage"] = (
                    event.usage if state["usage"] is None else state["usage"] + event.usage
                )
            if event.kind == "session" and event.data.get("session_id"):
                state["session_id"] = event.data["session_id"]
                await self.store.update_run(run["id"], session_id=state["session_id"])
            if event.quota is not None:
                await self.quota.record(event.quota)
            if event.kind == "rate_limited":
                state["rate_limited"] = True
            if event.kind == "text":
                state["texts"] = (state["texts"] + [event.data.get("text", "")])[-5:]
            if event.kind == "result":
                state["success"] = event.data.get("success")
            cost = event.data.get("cost_usd") if event.kind in ("usage", "result") else None
            # Claude's result carries the run's total; usage events are per step.
            if event.kind == "result" and adapter.name == "claude" and cost is not None:
                await self.store.update_run(run["id"], cost_usd=float(cost))
                await self.store.touch_run(run["id"])
            else:
                await self.store.touch_run(run["id"], float(cost or 0))
            await self.bus.emit(event.kind, event.payload(), **base)

        async def read_stdout() -> None:
            assert process.stdout
            while True:
                try:
                    line = await process.stdout.readline()
                except ValueError:
                    await handle(AgentEvent("error", {"message": "oversized output line skipped"}))
                    continue
                if not line:
                    return
                for event in adapter.parse_line(line.decode(errors="replace"), account):
                    await handle(event)

        async def read_stderr() -> None:
            assert process.stderr
            async for raw in process.stderr:
                text = raw.decode(errors="replace").rstrip()
                if not text:
                    continue
                state["stderr"] += 1
                if state["stderr"] <= _MAX_STDERR_EVENTS:
                    await self.bus.emit("stderr", {"line": text[:2000]}, **base)
                # Some CLIs only report an exhausted quota or balance on stderr.
                if not state["rate_limited"] and STDERR_LIMIT_PATTERN.search(text):
                    await handle(error_event(text, account))

        status, reason, exit_code = "failed", "", None
        try:
            await asyncio.wait_for(
                asyncio.gather(read_stdout(), read_stderr(), process.wait()),
                timeout_minutes * 60,
            )
            exit_code = process.returncode
        except TimeoutError:
            self._live[run["id"]].kill_reason = f"timed out after {timeout_minutes:.0f} minutes"
            _signal_group(process, signal.SIGKILL)
            with contextlib.suppress(Exception):
                await process.wait()
            exit_code = process.returncode
        except Exception:
            logger.exception("Run %s supervision crashed", run["id"])
            _signal_group(process, signal.SIGKILL)
            reason = "supervisor error"
        live = self._live.pop(run["id"], None)
        try:
            for event in await adapter.after_run(spec, account, state["session_id"]):
                await handle(event)
        except Exception:
            logger.exception("Run %s after_run failed", run["id"])
        turns = list(state["turns"].values())
        usage = _run_usage_with_turns(state["usage"], turns, adapter.name)
        if usage is not None:
            try:
                await self.store.record_run_usage(run["id"], usage)
            except Exception:
                logger.exception("Run %s usage write failed", run["id"])
        if turns:
            try:
                await self.store.record_run_turns(run["id"], turns)
            except Exception:
                logger.exception("Run %s turn write failed", run["id"])

        kill_reason = live.kill_reason if live else None
        if kill_reason:
            status = (
                "timeout"
                if kill_reason.startswith("timed out")
                else ("stalled" if kill_reason.startswith("stalled") else "killed")
            )
            reason = kill_reason
        elif state["rate_limited"]:
            status, reason = "rate_limited", "provider rate limit"
        elif exit_code == 0 and state["success"] is not False:
            status, reason = "succeeded", "exited 0"
        else:
            status = "failed"
            reason = reason or f"exit code {exit_code}"
        await self.store.update_run(
            run["id"],
            status=status,
            exit_code=exit_code,
            exit_reason=reason,
            ended_at=datetime.now(UTC),
        )
        await self.store.revoke_run_tokens(run["id"])
        await self.bus.emit(
            "run_finished", {"status": status, "reason": reason, "exit_code": exit_code}, **base
        )
        logger.info("Run %s finished: %s (%s)", run["id"], status, reason)
        outcome = RunOutcome(
            run["id"],
            status,
            exit_code,
            reason,
            state["session_id"],
            state["rate_limited"],
            state["texts"],
        )
        try:
            await self.on_finish(await self.store.get_run(run["id"]), outcome)
        except Exception:
            logger.exception("Run %s completion handler failed", run["id"])


def _record_turn(turns: dict[str, TurnUsage], turn: TurnUsage) -> None:
    """Keeps one turn per model call. Claude streams a call as several lines with one message id,
    and each line's usage is no larger than the last, so the field-wise max is the final count."""
    key = turn.message_id or f"#{len(turns)}"  # no id: every line is its own call
    seen = turns.get(key)
    if seen is None:
        turns[key] = turn
        return
    turns[key] = TurnUsage(
        message_id=seen.message_id,
        input_tokens=max(seen.input_tokens, turn.input_tokens),
        output_tokens=max(seen.output_tokens, turn.output_tokens),
        cache_read_tokens=max(seen.cache_read_tokens, turn.cache_read_tokens),
        cache_write_tokens=max(seen.cache_write_tokens, turn.cache_write_tokens),
        reasoning_tokens=max(seen.reasoning_tokens, turn.reasoning_tokens),
    )


def _run_usage_with_turns(
    usage: RunUsage | None, turns: list[TurnUsage], harness: str
) -> RunUsage | None:
    """api_calls is the number of model calls the stream showed. The harness's own count is
    often 1 (Claude's result) or missing, so turns win. A run with turns but no result (killed)
    is summed from its turns, so its tokens are not lost."""
    if not turns:
        return usage
    if usage is None:
        total = RunUsage(source=f"{harness}.turns")
        for turn in turns:
            total = replace(
                total,
                input_tokens=total.input_tokens + turn.input_tokens,
                output_tokens=total.output_tokens + turn.output_tokens,
                cache_read_tokens=total.cache_read_tokens + turn.cache_read_tokens,
                cache_write_tokens=total.cache_write_tokens + turn.cache_write_tokens,
                reasoning_tokens=total.reasoning_tokens + turn.reasoning_tokens,
            )
        usage = total
    return replace(usage, api_calls=len(turns))


def _signal_group(process: asyncio.subprocess.Process, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, sig)


def _redact_argv(argv: list[str], prompt: str, instructions: str) -> list[str]:
    """Store argv without duplicating the (already stored) prompt and instructions."""
    out = []
    for value in argv:
        if value and (value == instructions or prompt in value and len(value) > 200):
            out.append("<prompt>" if prompt in value else "<instructions>")
        else:
            out.append(value)
    return out

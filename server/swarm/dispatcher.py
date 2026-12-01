# ABOUTME: The deterministic supervisor. Each tick it wakes the chief, starts tasks on the agents
# ABOUTME: the chief chose, resolves quota failover, kills stalls, and merges work. No LLM here.
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import shutil
import signal
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml

from swarm import gitops, procs, prompts
from swarm.adapters.claude import ROLE_TOOLS, role_disallowed
from swarm.alerts import Alerts
from swarm.board import CLOSED_NOTE_CHARS, digest, target_label
from swarm.catalog import FAILOVER_PAIRS, TIERS, catalog, default_tier, tier_rank
from swarm.events import EventBus
from swarm.policy import (
    DEFAULT_CATALOG,
    candidates,
    choose_replacement,
    decide,
    resume_choice,
    session_context_tokens,
)
from swarm.quota import AccountHealth, QuotaMonitor
from swarm.runner import Runner, RunOutcome
from swarm.spec import MergeMode, Policy, ProjectSpec, RoleKind, Target, effort_for
from swarm.store.db import Store

logger = logging.getLogger(__name__)

CHIEF_ROLE = "chief"
# Task statuses that no longer need the chief (a board of only these is idle).
_TERMINAL_TASK_STATUSES = {"done", "failed", "cancelled"}
# Events that should wake the chief before its heartbeat.
WAKE_KINDS = [
    "project_started",
    "task_created",
    "task_done",
    "task_failed",
    "verdict",
    "merged",
    "merge_failed",
    "handoff",
    "all_exhausted",
    "message",
    "needs_approval",
    "task_cancelled",
    "goal_changed",
]
# News the chief must act on now; everything else in WAKE_KINDS is batched (see
# _chief_should_act).
URGENT_KINDS = {
    "project_started",
    "task_failed",
    "merge_failed",
    "all_exhausted",
    "needs_approval",
    "goal_changed",
    "task_created",  # only the human's tasks reach the chief as news (see _is_news_for_chief)
}
# Agent-to-chief messages are coalesced on the planning floor; only the human's are urgent.
# The dashboard posts with no sender (from=None); agents always send their own id.
HUMAN_SENDERS = (None, "user")
# Events that never wake the chief, even if they were ever listed in WAKE_KINDS.
NOISE_KINDS = {"run_started", "quota_paused", "quota_resumed", "quota_probe"}
_QUICK_FAILURE = timedelta(seconds=45)
_FAILURE_HOLD = timedelta(minutes=15)
_CHIEF_RETRY_DELAY = timedelta(seconds=60)


class SwarmError(ValueError):
    """A request the swarm refuses (bad state, bad input). Shown to the caller."""


def shortname(agent_id: str) -> str:
    return agent_id.split(".", 1)[-1]


@functools.lru_cache(maxsize=64)
def _spec_from_yaml(spec_yaml: str) -> ProjectSpec:
    return ProjectSpec.from_yaml(spec_yaml)


def spec_of(project: dict) -> ProjectSpec:
    """The project's spec, from `spec_yaml` (the source of truth). The `spec` JSON column is a
    derived copy that can lag behind it (prod had a stale copy missing `policy.worktree_setup`
    and `check_commands`), so it is only a fallback for rows without YAML."""
    if project.get("spec_yaml"):
        return _spec_from_yaml(project["spec_yaml"])
    return ProjectSpec.model_validate(project["spec"])


def agent_target(agent: dict) -> Target:
    return Target(harness=agent["harness"], model=agent["model"], provider=agent["provider"])


def home_target(spec: ProjectSpec, agent: dict) -> Target:
    if agent["kind"] == RoleKind.CHIEF:
        return Target(
            harness=spec.chief.harness, model=spec.chief.model, provider=spec.chief.provider
        )
    role = spec.role(agent["role"])
    if role is None:
        return agent_target(agent)
    return Target(harness=role.harness, model=role.model, provider=role.provider)


class Dispatcher:
    def __init__(
        self,
        store: Store,
        bus: EventBus,
        quota: QuotaMonitor,
        runner: Runner,
        alerts: Alerts,
        worktrees_dir: Path,
        interval_seconds: float = 5.0,
    ) -> None:
        self.store = store
        self.bus = bus
        self.quota = quota
        self.runner = runner
        self.alerts = alerts
        self.worktrees_dir = worktrees_dir
        self.interval_seconds = interval_seconds
        self.lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._quick_failures: dict[str, int] = {}
        self._notices: dict[str, str] = {}  # dedupe repeated waiting/exhausted events
        # Set by main: pauses all new work while Claude, Codex, and Antigravity are out.
        self.gate = None
        runner.on_finish = self.on_run_finished

    # -- loop -------------------------------------------------------------------------

    def wake(self) -> None:
        self._wake.set()

    async def loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logger.exception("Dispatcher tick failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.interval_seconds)
            self._wake.clear()

    async def tick(self) -> None:
        async with self.lock:
            paused = bool(self.gate) and await self.gate.check()
            for project in await self.store.list_projects():
                if project["status"] == "running":
                    try:
                        await self._tick_project(project, paused)
                    except Exception:
                        logger.exception("Tick failed for project %s", project["id"])
                        await self.bus.emit(
                            "error",
                            {"message": "dispatcher tick failed; see server log"},
                            project_id=project["id"],
                        )

    async def recover(self) -> None:
        """After a restart: kill orphaned agent processes and requeue their tasks."""
        async with self.lock:
            for run in await self.store.active_runs():
                if run["id"] in self.runner.live_run_ids:
                    continue
                if run["pid"]:
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(run["pid"], signal.SIGTERM)
                await self.store.update_run(
                    run["id"],
                    status="killed",
                    exit_reason="orphaned by control plane restart",
                    ended_at=datetime.now(UTC),
                )
                await self.store.revoke_run_tokens(run["id"])
                await self.store.set_agent_status(run["agent_id"], "idle")
                if run["task_id"]:
                    task = await self.store.get_task(run["task_id"])
                    if task and task["status"] == "running":
                        await self._save_interrupted_work(
                            run, task, "killed", "control plane restart", []
                        )
                        # orphaned by a restart: not a real turn of work
                        await self.store.update_task(
                            task["id"], status="ready", turns=max(0, task["turns"] - 1)
                        )
                await self.bus.emit(
                    "run_finished",
                    {"status": "killed", "reason": "orphaned by restart"},
                    project_id=run["project_id"],
                    run_id=run["id"],
                    agent_id=run["agent_id"],
                    task_id=run["task_id"],
                )
            for project in await self.store.list_projects():
                for agent in await self.store.list_agents(project["id"]):
                    if agent["status"] == "running":
                        await self.store.set_agent_status(agent["id"], "idle")

    # -- projects ---------------------------------------------------------------------

    async def create_project(self, spec_yaml: str) -> dict:
        spec = self._parse(spec_yaml)
        if await self.store.get_project(spec.project):
            raise SwarmError(f"project {spec.project} already exists")
        await gitops.ensure_repo(spec.repo, spec.base_branch)
        project = await self.store.create_project(
            spec.project, spec.model_dump(mode="json"), spec_yaml
        )
        await self._sync_agents(spec)
        await self.bus.emit("project_created", {"repo": str(spec.repo)}, project_id=spec.project)
        return project

    async def update_spec(self, project_id: str, spec_yaml: str) -> dict:
        spec = self._parse(spec_yaml)
        if spec.project != project_id:
            raise SwarmError("the project name cannot change")
        async with self.lock:
            await self.store.update_project_spec(
                project_id, spec.model_dump(mode="json"), spec_yaml
            )
            await self._sync_agents(spec)
        await self.bus.emit("spec_updated", {}, project_id=project_id)
        self.wake()
        return await self.store.get_project(project_id)

    @staticmethod
    def _parse(spec_yaml: str) -> ProjectSpec:
        try:
            return ProjectSpec.from_yaml(spec_yaml)
        except (ValueError, yaml.YAMLError) as error:
            raise SwarmError(f"invalid swarm.yaml: {error}") from error

    async def _sync_agents(self, spec: ProjectSpec) -> None:
        chief = spec.chief
        await self.store.upsert_agent(
            spec.project, CHIEF_ROLE, RoleKind.CHIEF, 1, chief.harness, chief.model, chief.provider
        )
        for role in spec.roles:
            for ordinal in range(1, role.count + 1):
                await self.store.upsert_agent(
                    spec.project,
                    role.name,
                    role.kind,
                    ordinal,
                    role.harness,
                    role.model,
                    role.provider,
                )
            await self.store.stop_agents_beyond(spec.project, role.name, role.count)
        await self.store.stop_roles_not_in(
            spec.project, [CHIEF_ROLE, *[r.name for r in spec.roles]]
        )
        # Agents never moved off their role's target follow config edits.
        for agent in await self.store.list_agents(spec.project):
            home = home_target(spec, agent)
            if agent["swap_reason"] is None and agent_target(agent) != home:
                await self.store.set_agent_target(
                    agent["id"], home.harness, home.model, home.provider, None
                )

    async def set_status(self, project_id: str, status: str) -> None:
        project = await self.store.get_project(project_id)
        if not project:
            raise SwarmError(f"no project {project_id}")
        await self.store.set_project_status(project_id, status)
        if status == "stopped":
            for run in await self.store.active_runs(project_id):
                await self.runner.kill(run["id"], "project stopped")
            await self._reap(project_id, [self.worktrees_dir / project_id], "project stopped")
        kind = "project_started" if status == "running" else f"project_{status}"
        await self.bus.emit(kind, {}, project_id=project_id)
        self.wake()

    async def delete_project(self, project_id: str, remove_worktrees: bool = True) -> None:
        project = await self.store.get_project(project_id)
        if not project:
            raise SwarmError(f"no project {project_id}")
        for run in await self.store.active_runs(project_id):
            await self.runner.kill(run["id"], "project deleted")
        await self._reap(project_id, [self.worktrees_dir / project_id], "project deleted")
        spec = spec_of(project)
        if remove_worktrees:
            for task in await self.store.list_task_summaries(project_id):
                if task["worktree"]:
                    await gitops.remove_worktree(spec.repo, Path(task["worktree"]))
        run_ids = [
            run["id"] for run in await self.store.list_runs(project_id=project_id, limit=100_000)
        ]
        await self.store.delete_project(project_id)
        for run_id in run_ids:
            shutil.rmtree(self.runner.runs_dir / run_id, ignore_errors=True)
        # The project's folder also holds the chief's scratch directory.
        shutil.rmtree(self.worktrees_dir / project_id, ignore_errors=True)

    # -- the tick ---------------------------------------------------------------------

    async def _tick_project(self, project: dict, paused: bool = False) -> None:
        spec = spec_of(project)
        policy = spec.policy
        now = datetime.now(UTC)
        active = await self.store.active_runs(project["id"])
        for run in active:
            idle_for = now - run["last_event_at"]
            if idle_for > timedelta(minutes=policy.stall_minutes):
                await self._stalled(project["id"], run, idle_for)
        await self._stop_runs_out_of_credit(active)
        await self._merge_ready(project, spec)
        if paused:
            return  # quota pause: finish merges, start nothing new (see quota_gate)
        await self._maybe_wake_chief(project, spec, now)
        active = await self.store.active_runs(project["id"])
        busy_agents = {run["agent_id"] for run in active}
        work_runs = [run for run in active if run["kind"] != "chief"]
        capacity = policy.max_concurrent - len(work_runs)
        if capacity <= 0:
            return
        everyone = [
            agent
            for agent in await self.store.list_agents(project["id"])
            if agent["kind"] != RoleKind.CHIEF and agent["status"] != "stopped"
        ]
        agents = [
            agent
            for agent in everyone
            if agent["status"] == "idle" and agent["id"] not in busy_agents
        ]
        tasks = await self.store.list_task_summaries(project["id"])
        tasks_by_id = {task["id"]: task for task in tasks}
        for task in await self.store.ready_tasks(project["id"]):
            if capacity <= 0:
                break
            agent = self._pick_agent(spec, task, agents, everyone, tasks_by_id)
            if agent is None:
                continue
            started = await self._start_task_run(project, spec, agent, task)
            if started:
                agents.remove(agent)
                capacity -= 1

    async def _stalled(self, project_id: str, run: dict, idle_for: timedelta) -> None:
        """No output for a while is not proof of a hang: a benchmark or build can run quietly
        for an hour. Kill only when nothing the run started is using CPU, and then also stop
        what it left in its folder, so the next attempt does not stack a second copy."""
        task = await self.store.get_task(run["task_id"]) if run["task_id"] else None
        folder = Path(task["worktree"]) if task and task["worktree"] else None
        if await procs.run_is_busy(run["pid"], folder):
            await self.store.touch_run(run["id"])
            await self._notice(
                {"id": project_id},
                {"id": run["agent_id"]},
                "still_working",
                {"reason": "quiet but busy: its processes are using CPU", "run": run["id"]},
            )
            return
        minutes = idle_for.total_seconds() / 60
        await self.runner.kill(run["id"], f"stalled: no output or CPU use for {minutes:.0f} min")
        if folder:
            await self._reap(project_id, [folder], "run stalled")

    async def _reap(self, project_id: str, folders: list[Path], why: str) -> None:
        """Stop processes agents left running under these folders (detached servers,
        benchmarks); they escape the run's process group and would otherwise run forever."""
        live = [run["pid"] for run in await self.store.active_runs(project_id) if run["pid"]]
        pids = await procs.reap(folders, spare_runs=live)
        if pids:
            await self.bus.emit(
                "processes_stopped", {"count": len(pids), "reason": why}, project_id=project_id
            )

    async def _stop_runs_out_of_credit(self, active: list[dict]) -> None:
        """A prepaid balance at $0 (OpenRouter) stops new work and running work alike: every
        minute a run continues spends money that is not there."""
        if not active:
            return
        broke = {
            row["account"]
            for row in await self.store.quota_state()
            if row["window_name"] == "credits" and row["status"] == "blocked"
        }
        for run in active:
            if run["account"] in broke and run["id"] in self.runner.live_run_ids:
                await self.runner.kill(run["id"], f"out of credit: {run['account']} balance is $0")

    def tier_of(self, spec: ProjectSpec, agent: dict) -> str:
        # From the agent's own (home) model, not whatever stand-in it is on right now.
        role = spec.role(agent["role"])
        return role.tier if role and role.tier else default_tier(home_target(spec, agent))

    def effort_of(self, spec: ProjectSpec, agent: dict, kind: str) -> str:
        """Reasoning effort for one run: an override from swarm.yaml, else the tier's."""
        if kind == RoleKind.CHIEF:
            override = spec.chief.effort
        else:
            role = spec.role(agent["role"])
            override = role.effort if role else None
        return effort_for(self.tier_of(spec, agent), kind, override)

    @staticmethod
    def harness_limits(
        policy: Policy, review: bool, role_tools: tuple[str, ...] | None = None
    ) -> dict:
        """Per-run token guards from policy: Claude auto-compaction (workers compact, reviews
        effectively never do), Grok's turn cap, no nested subagents, and the Bash output cap.
        `role_tools` narrows Claude's built-ins for a chief or verifier (see ROLE_TOOLS)."""
        disallowed = policy.claude_disallowed_tools
        if role_tools is not None:
            disallowed = role_disallowed(role_tools, disallowed)
        return {
            "autocompact": policy.autocompact_for(review),
            "max_turns": policy.max_agent_turns or None,
            "subagents": policy.allow_subagents,
            "claude_disallowed": disallowed,
            "bash_output_max_chars": policy.bash_output_max_chars or None,
        }

    def _pick_agent(
        self,
        spec: ProjectSpec,
        task: dict,
        idle: list[dict],
        everyone: list[dict],
        tasks_by_id: dict,
    ) -> dict | None:
        """Who runs this task now. None means it waits (busy agent, or for the chief)."""
        live = {agent["id"] for agent in everyone}
        if task["assignee"] in live and not task["review_of"]:
            # The chief's (or the previous turn's) choice is binding while that agent exists.
            return next((agent for agent in idle if agent["id"] == task["assignee"]), None)
        if task["review_of"]:
            return self._pick_reviewer(
                spec, task, tasks_by_id.get(task["review_of"]), idle, everyone, tasks_by_id
            )
        if task["role"]:
            return next((agent for agent in idle if agent["role"] == task["role"]), None)
        if task["tier"]:
            return self._pick_by_tier(spec, task["tier"], idle, everyone)
        return None  # unassigned: the chief decides who takes it

    def _pick_by_tier(
        self, spec: ProjectSpec, tier: str, idle: list[dict], everyone: list[dict]
    ) -> dict | None:
        """An idle agent of the requested tier, or of the nearest tier the team has."""
        tiers = {self.tier_of(spec, agent) for agent in everyone}
        if not tiers:
            return None
        wanted = tier_rank(tier)
        nearest = min(tiers, key=lambda t: (abs(tier_rank(t) - wanted), -tier_rank(t)))
        return next((a for a in idle if self.tier_of(spec, a) == nearest), None)

    def _pick_reviewer(
        self,
        spec: ProjectSpec,
        review: dict,
        original: dict | None,
        idle: list[dict],
        everyone: list[dict],
        tasks_by_id: dict,
    ) -> dict | None:
        """Never the author, nor a reviewer that already gave up on this work. Prefer another
        provider (so the merge can be automatic), then an agent at least as strong as the
        author, then the cheapest such agent."""
        author = (original or {}).get("assignee")
        if review["assignee"] and review["assignee"] != author:
            return next((agent for agent in idle if agent["id"] == review["assignee"]), None)
        gave_up = {
            task["assignee"]
            for task in tasks_by_id.values()
            if task["review_of"] == review["review_of"] and task["status"] == "cancelled"
        }
        pool = [a for a in everyone if a["id"] != author and a["id"] not in gave_up]
        if review["role"]:
            pool = [agent for agent in pool if agent["role"] == review["role"]]
        if not pool:
            return None
        author_account = (original or {}).get("author_account")
        author_agent = next((agent for agent in everyone if agent["id"] == author), None)
        floor = tier_rank(self.tier_of(spec, author_agent)) if author_agent else 0

        def account(agent: dict) -> str:
            return self.runner.account_of(agent_target(agent))

        independent = [agent for agent in pool if account(agent) != author_account]
        # Waiting for an independent reviewer beats an instant same-provider review, which
        # could only end at the human gate.
        pool = independent or pool
        idle_ids = {agent["id"] for agent in idle}

        def rank(agent: dict) -> tuple:
            strength = tier_rank(self.tier_of(spec, agent))
            return (strength < floor, strength if strength >= floor else -strength)

        ready = sorted((agent for agent in pool if agent["id"] in idle_ids), key=rank)
        return ready[0] if ready else None

    # -- quota-aware target selection -------------------------------------------------

    async def _healths(self, spec: ProjectSpec, accounts: set[str]) -> dict[str, AccountHealth]:
        policy = spec.policy
        return {
            account: await self.quota.health(
                account, policy.quota_threshold_pct, policy.daily_budget_usd
            )
            for account in accounts
        }

    def _options(self, spec: ProjectSpec, agent: dict) -> list[Target]:
        """Where this agent may go when its provider runs out, best first: its configured
        fallbacks, then the stand-ins for its tier (Opus 5.5 <-> GPT-6.2-Sol for frontier),
        then same-or-stronger models, and only then weaker ones. A frontier chief must not
        drop to a cheap teammate while a frontier model still has capacity."""
        if agent["kind"] == RoleKind.CHIEF:
            own = spec.chief.fallback
        else:
            role = spec.role(agent["role"])
            own = role.fallback if role else []
        tier = self.tier_of(spec, agent)
        options = candidates(
            [*own, *FAILOVER_PAIRS.get(tier, ()), *self._ranked_pool(spec, tier)],
            spec.default_fallback,
            DEFAULT_CATALOG,
        )
        if agent_target(agent).harness == "fake":
            # The scripted test harness must never spill onto paid providers, even when a
            # smoke run fails: only its own fallbacks are kept.
            return [target for target in options if target.harness == "fake"]
        return options

    def _ranked_pool(self, spec: ProjectSpec, tier: str) -> list[Target]:
        """Team models and the installed catalog, ordered: same tier, then stronger, then
        weaker (nearest first); team members win ties."""
        rank = tier_rank(tier)
        installed = set(self.runner.adapters)
        pool: list[tuple[tuple, Target]] = []
        team = [r for r in spec.roles if r.kind == RoleKind.MEMBER] if spec.uses_team else []
        for index, role in enumerate(team):
            target = Target(harness=role.harness, model=role.model, provider=role.provider)
            pool.append(((*self._tier_key(role.tier, rank), 0, index), target))
        for index, entry in enumerate(catalog()):
            if entry.listed and entry.target.harness in installed:
                pool.append(((*self._tier_key(entry.tier, rank), 1, index), entry.target))
        return [target for _, target in sorted(pool, key=lambda item: item[0])]

    @staticmethod
    def _tier_key(tier: str | None, rank: int) -> tuple[int, int]:
        other = tier_rank(tier)
        if other == rank:
            return (0, 0)
        if other > rank:
            return (1, other - rank)
        return (2, rank - other)

    async def resolve_target(
        self, project: dict, spec: ProjectSpec, agent: dict, between_tasks: bool
    ) -> Target | None:
        """The target this agent should run on now, switching on quota. None means wait."""
        now = datetime.now(UTC)
        current = agent_target(agent)
        options = self._options(spec, agent)
        home = home_target(spec, agent)
        accounts = {self.runner.account_of(t) for t in [current, home, *options]}
        health = await self._healths(spec, accounts)
        current_health = health[self.runner.account_of(current)]

        # Moved off home by an automatic failover and home has recovered: go back.
        if (
            between_tasks
            and current != home
            and (agent["swap_reason"] or "").startswith("auto:")
            and health[self.runner.account_of(home)].status == "healthy"
        ):
            await self._swap(
                project,
                agent,
                home,
                "returned to home target after quota reset",
                automatic=False,
                from_target=current,
            )
            return home

        # On a weaker automatic stand-in while home is still out: move up to the best model of
        # the agent's own tier that has capacity (e.g. Haiku -> Opus or GPT-6.2-Sol).
        if (
            between_tasks
            and current != home
            and (agent["swap_reason"] or "").startswith("auto:")
            and current_health.status == "healthy"
            and tier_rank(default_tier(current)) < tier_rank(self.tier_of(spec, agent))
        ):
            # Unlike a failover, the same provider is fine here (Haiku -> Opus on Claude).
            floor = tier_rank(default_tier(current))
            for better in options:
                state = health.get(self.runner.account_of(better))
                if (state is None or state.status == "healthy") and tier_rank(
                    default_tier(better)
                ) > floor:
                    await self._swap(
                        project,
                        agent,
                        better,
                        "auto: back up to its tier while its own model is out",
                        automatic=True,
                        from_target=current,
                    )
                    return better

        decision = decide(current_health, spec.policy, now)
        notice_key = f"{agent['id']}"
        if decision.action == "continue":
            self._notices.pop(notice_key, None)
            return current
        if decision.action == "wait":
            await self._notice(
                project,
                agent,
                "waiting",
                {
                    "reason": decision.reason,
                    "until": decision.until.isoformat() if decision.until else None,
                },
            )
            return None
        replacement = choose_replacement(
            current,
            options,
            self.runner.account_of,
            lambda account: health.get(
                account, AccountHealth(account, "healthy", None, None, "unknown")
            ),
        )
        if replacement is None:
            if current_health.status == "throttled":
                return current  # nothing better; keep going on what is left
            await self._notice(project, agent, "all_exhausted", {"reason": current_health.reason})
            await self.alerts.send(
                f"exhausted:{project['id']}",
                f"[{project['id']}] every provider is exhausted; {agent['id']} is waiting "
                f"({current_health.reason})",
            )
            return None
        await self._swap(
            project,
            agent,
            replacement,
            f"auto: {decision.reason}",
            automatic=True,
            from_target=current,
        )
        return replacement

    async def _notice(self, project: dict, agent: dict, kind: str, payload: dict) -> None:
        key = agent["id"]
        signature = f"{kind}:{payload.get('reason')}"
        if self._notices.get(key) == signature:
            return
        self._notices[key] = signature
        await self.bus.emit(kind, payload, project_id=project["id"], agent_id=agent["id"])

    async def _swap(
        self,
        project: dict,
        agent: dict,
        target: Target,
        reason: str,
        automatic: bool,
        from_target: Target,
    ) -> None:
        await self.store.set_agent_target(
            agent["id"], target.harness, target.model, target.provider, reason
        )
        agent.update(
            harness=target.harness, model=target.model, provider=target.provider, swap_reason=reason
        )
        await self.bus.emit(
            "handoff",
            {
                "from": from_target.label(),
                "to": target.label(),
                "reason": reason,
                "automatic": automatic,
            },
            project_id=project["id"],
            agent_id=agent["id"],
        )
        await self.alerts.send(
            f"swap:{agent['id']}:{target.label()}",
            f"[{project['id']}] {agent['id']}: {from_target.label()} → {target.label()} ({reason})",
        )

    async def swap_agent(self, agent_id: str, target: Target, reason: str, by: str) -> dict:
        """Explicit swap requested by the chief or the user. Takes effect on the next run."""
        agent = await self.store.get_agent(agent_id)
        if not agent:
            raise SwarmError(f"no agent {agent_id}")
        if target.harness not in self.runner.adapters:
            raise SwarmError(f"unknown harness {target.harness}")
        project = await self.store.get_project(agent["project_id"])
        await self._swap(
            project,
            agent,
            target,
            f"{by}: {reason}",
            automatic=False,
            from_target=agent_target(agent),
        )
        self.wake()
        return await self.store.get_agent(agent_id)

    async def add_agent(self, project_id: str, role_name: str) -> dict:
        project = await self.store.get_project(project_id)
        spec = spec_of(project)
        role = spec.role(role_name)
        if role is None:
            raise SwarmError(f"no role {role_name}")
        ordinal = await self.store.max_ordinal(project_id, role_name) + 1
        agent = await self.store.upsert_agent(
            project_id, role.name, role.kind, ordinal, role.harness, role.model, role.provider
        )
        await self.bus.emit(
            "agent_added", {"role": role_name}, project_id=project_id, agent_id=agent["id"]
        )
        self.wake()
        return agent

    # -- starting runs ----------------------------------------------------------------

    def _worktree_for(self, project_id: str, task: dict) -> tuple[Path, str]:
        return self.worktrees_dir / project_id / task["id"], f"swarm/{task['id']}"

    async def _start_task_run(
        self, project: dict, spec: ProjectSpec, agent: dict, task: dict
    ) -> bool:
        policy = spec.policy
        if task["review_of"] and task["turns"] >= policy.max_review_turns:
            await self._reroute_review(project, task, agent)
            return False
        if task["turns"] >= policy.max_turns_per_task:
            await self._fail_task(project, task, f"gave up after {task['turns']} turns")
            return False
        # Worked on before (attempts count every start; refunded turns do not).
        worked_before = task["turns"] > 0 or task["attempts"] > 0
        continuing_task = task["assignee"] == agent["id"] and worked_before
        target = await self.resolve_target(project, spec, agent, between_tasks=not continuing_task)
        if target is None:
            return False
        original = await self.store.get_task(task["review_of"]) if task["review_of"] else None
        source = original or task
        path, branch = (
            (Path(source["worktree"]), source["branch"])
            if original and original["worktree"]
            else self._worktree_for(project["id"], task)
        )
        fresh = not (path / ".git").exists()
        try:
            await gitops.ensure_worktree(spec.repo, path, branch, spec.base_branch)
        except gitops.GitError as error:
            await self._fail_task(project, task, f"worktree setup failed: {error}")
            return False
        if fresh and policy.worktree_setup:
            await self._run_worktree_setup(project["id"], task["id"], path, policy)

        resume = None
        if continuing_task:
            resume = await self._task_session(agent["id"], task["id"], target, policy)
        messages = await self.store.pending_messages(agent["id"])
        role_kind = self._effective_kind(agent, task, original)
        instructions = prompts.role_instructions(spec, agent["role"], role_kind)
        if original and resume:
            prompt = prompts.verdict_nudge(original)
        elif original:
            progress = await gitops.progress_summary(path, spec.base_branch)
            diff = await gitops.diff_excerpt(path, spec.base_branch)
            prompt = prompts.review_prompt(
                original,
                spec.base_branch,
                branch,
                progress,
                diff,
                agent_id=agent["id"],
                goal=spec.goal,
            )
            if messages:
                prompt += "\n\n" + "\n".join(
                    f"Message: {prompts.message_body(m)}" for m in messages
                )
        else:
            handoff = None
            if resume is None and worked_before:
                handoff = await self._handoff_briefing(task, path, spec.base_branch)
            dependencies = [
                dep for dep in [await self.store.get_task(d) for d in task["depends_on"]] if dep
            ]
            prompt = prompts.task_prompt(
                task,
                str(path),
                branch,
                spec.base_branch,
                messages,
                handoff,
                continuing=resume is not None,
                dependencies=dependencies,
                agent_id=agent["id"],
                goal=spec.goal,
            )
        await self.store.mark_delivered([m["id"] for m in messages])
        await self.store.update_task(
            task["id"],
            status="running",
            assignee=agent["id"],
            branch=branch,
            worktree=str(path),
            turns=task["turns"] + 1,
            attempts=task["attempts"] + (0 if continuing_task else 1),
        )
        await self.store.set_agent_status(agent["id"], "running")
        await self.runner.start(
            project_id=project["id"],
            agent=agent,
            task_id=task["id"],
            kind="verify" if original else "work",
            target=target,
            prompt=prompt,
            instructions=instructions,
            cwd=path,
            resume_session=resume,
            timeout_minutes=policy.run_timeout_minutes,
            isolate=policy.isolate_harness,
            web_search=role_kind == RoleKind.RESEARCHER,
            effort=self.effort_of(spec, agent, role_kind),
            **self.harness_limits(
                policy,
                review=bool(original),
                role_tools=ROLE_TOOLS["verify"] if original else None,
            ),
        )
        return True

    async def _run_worktree_setup(
        self, project_id: str, task_id: str, path: Path, policy: Policy
    ) -> None:
        """Project setup in a new worktree. Never fatal: the agent starts either way, and the
        output says what is missing if it does not work."""
        steps = await gitops.run_setup(
            path, policy.worktree_setup, policy.worktree_setup_timeout_minutes * 60
        )
        ok = all(step.ok for step in steps)
        skipped = policy.worktree_setup[len(steps) :]
        payload = {
            "ok": ok,
            "steps": [
                {"command": step.command, "ok": step.ok, "output": step.output} for step in steps
            ],
            "skipped": skipped,
        }
        if not ok:
            logger.warning("worktree setup failed for %s in %s", task_id, path)
        await self.bus.emit("worktree_setup", payload, project_id=project_id, task_id=task_id)

    async def _task_session(
        self, agent_id: str, task_id: str, target: Target, policy: Policy | None = None
    ) -> str | None:
        """The session this agent last used for THIS task. Agents switch tasks (build one,
        review another), so the agent's latest session may belong to different work and a
        worktree that no longer exists. A cold, large session is not resumed (see
        _cheap_resume); the caller then starts fresh with the handoff briefing."""
        for run in await self.store.list_runs(agent_id=agent_id, task_id=task_id, limit=10):
            same_target = (run["harness"], run["model"], run["provider"]) == (
                target.harness,
                target.model,
                target.provider,
            )
            if run["session_id"] and run["status"] != "failed":
                if not same_target:
                    return None
                return await self._cheap_resume(run, policy or Policy())
        return None

    async def _measured_resume(self, run: dict, max_tokens: int) -> str | None:
        """run's session, unless the run's measured prompt size (input + cache read + cache
        write) exceeds max_tokens. Then None, recorded as a resume_skipped event. A cap of 0
        disables the check."""
        if not max_tokens:
            return run["session_id"]
        usage = await self.store.get_run_usage(run["id"])
        size = (
            (usage["input_tokens"] + usage["cache_read_tokens"] + usage["cache_write_tokens"])
            if usage
            else 0
        )
        if size <= max_tokens:
            return run["session_id"]
        await self.bus.emit(
            "resume_skipped",
            {
                "session_id": run["session_id"],
                "reason": "measured-context-cap",
                "context_tokens": size,
                "after_run": run["id"],
            },
            project_id=run["project_id"],
            agent_id=run["agent_id"],
            task_id=run["task_id"],
        )
        return None

    async def _cheap_resume(
        self, run: dict, policy: Policy, max_tokens: int | None = None
    ) -> str | None:
        """run's session if resuming it is cheaper than a fresh start: its prompt cache is
        still warm, or its transcript is small, and (when max_tokens is set) it has not grown
        past that size. Otherwise None, recorded as an event."""
        usage = await self.store.get_run_usage(run["id"])
        last_turn = await self.store.get_last_run_turn(run["id"])
        choice = resume_choice(run, usage, policy, datetime.now(UTC), max_tokens, last_turn)
        if choice.resume:
            return run["session_id"]
        await self.bus.emit(
            "resume_skipped",
            {
                "session_id": run["session_id"],
                "reason": choice.reason,
                "context_tokens": session_context_tokens(usage, last_turn),
                "after_run": run["id"],
            },
            project_id=run["project_id"],
            agent_id=run["agent_id"],
            task_id=run["task_id"],
        )
        return None

    @staticmethod
    def _effective_kind(agent: dict, task: dict, original: dict | None) -> str:
        """Team members take on whatever the task needs; fixed roles keep their kind."""
        if original:
            return RoleKind.VERIFIER
        if agent["kind"] == RoleKind.MEMBER:
            return RoleKind.RESEARCHER if task.get("mode") == "research" else RoleKind.WORKER
        return agent["kind"]

    async def _handoff_briefing(self, task: dict, path: Path, base: str) -> str:
        previous = await self.store.list_runs(task_id=task["id"], limit=5)
        checkpoint = await self.store.latest_checkpoint(task["id"])
        texts: list[str] = []
        if previous:
            events = await self.store.list_events(
                run_id=previous[0]["id"], kinds=["text"], limit=5, newest=True
            )
            texts = [event["payload"].get("text", "") for event in events]
        # A synthesized checkpoint already embeds the branch's git progress
        # (_save_interrupted_work), so only add it when that checkpoint is missing or agent-written.
        synthesized = checkpoint is not None and checkpoint["source"] == "synthesized"
        progress = None if synthesized else await gitops.progress_summary(path, base)
        reason = previous[0]["exit_reason"] if previous else None
        return prompts.handoff_briefing(previous, checkpoint, texts, progress, reason)

    async def _maybe_wake_chief(self, project: dict, spec: ProjectSpec, now: datetime) -> None:
        agents = await self.store.list_agents(project["id"])
        chief = next((a for a in agents if a["kind"] == RoleKind.CHIEF), None)
        if chief is None or chief["status"] != "idle":
            return
        last_runs = await self.store.list_runs(agent_id=chief["id"], limit=1)
        last = last_runs[0] if last_runs else None
        tasks = await self.store.list_task_summaries(project["id"])
        news: list[dict] = []
        if last:
            if last["ended_at"] is None:
                return
            if last["status"] != "succeeded" and now - last["ended_at"] < _CHIEF_RETRY_DELAY:
                return
            started = await self.store.list_events(
                run_id=last["id"], kinds=["run_started"], limit=1
            )
            cursor = started[0]["id"] if started else 0
            news = await self.store.list_events(
                project_id=project["id"], after_id=cursor, kinds=WAKE_KINDS, limit=100
            )
            news = [n for n in news if self._is_news_for_chief(n, chief["id"])]
            if not news:
                heartbeat = timedelta(minutes=self._heartbeat_minutes(spec, tasks))
                if now - last["ended_at"] < heartbeat:
                    return
            if not self._chief_is_urgent(news, tasks):
                # Planning news coalesces over a short floor; routine news waits the batch.
                if self._chief_should_act(news, tasks):
                    wait = timedelta(seconds=spec.chief.min_interval_seconds)
                else:
                    # Routine news never waits longer than the heartbeat that would apply anyway.
                    routine = min(
                        spec.chief.routine_wake_minutes,
                        self._heartbeat_minutes(spec, tasks),
                    )
                    wait = timedelta(minutes=routine)
                if now - last["ended_at"] < wait:
                    return
        target = await self.resolve_target(project, spec, chief, between_tasks=True)
        if target is None:
            return
        resume = chief["session_id"] if chief["session_target"] == target.label() else None
        if resume:
            recent = await self.store.list_runs(agent_id=chief["id"], limit=10)
            owner = next((run for run in recent if run["session_id"] == resume), None)
            if owner is not None:
                resume = await self._cheap_resume(
                    owner, spec.policy, max_tokens=spec.chief.max_resume_context_tokens
                )
                # A resumed session re-reads its whole history every tick. Reset on the measured
                # size of the last tick (its input + cache read + cache write), not on tick count.
                if resume:
                    resume = await self._measured_resume(
                        owner, spec.chief.max_resume_context_tokens
                    )
        # The board digest and the checkpoint seed carry the state into a fresh session.
        # A fresh session has no history, so it is seeded with the project's latest checkpoint.
        seed = None if resume else await self.store.latest_project_checkpoint(project["id"])
        status_text = await self.status_digest(project["id"])
        messages = await self.store.pending_messages(chief["id"])
        prompt = prompts.chief_prompt(
            spec,
            chief["id"],
            status_text,
            [self._describe(n) for n in news],
            messages,
            first=not tasks,
            stand_in=await self._stand_in_review(project["id"], chief["id"]),
            seed=seed,
        )
        await self.store.mark_delivered([m["id"] for m in messages])
        home = self.worktrees_dir / project["id"] / "_chief"
        home.mkdir(parents=True, exist_ok=True)
        await self.store.set_agent_status(chief["id"], "running")
        await self.runner.start(
            project_id=project["id"],
            agent=chief,
            task_id=None,
            kind="chief",
            target=target,
            prompt=prompt,
            instructions=prompts.role_instructions(spec, CHIEF_ROLE, RoleKind.CHIEF),
            cwd=home,
            resume_session=resume,
            timeout_minutes=min(spec.policy.run_timeout_minutes, 30),
            isolate=spec.policy.isolate_harness,
            effort=self.effort_of(spec, chief, RoleKind.CHIEF),
            keep_memory=True,
            session_turns=spec.chief.max_session_turns,
            **self.harness_limits(spec.policy, review=False, role_tools=ROLE_TOOLS["chief"]),
        )

    @staticmethod
    def _heartbeat_minutes(spec: ProjectSpec, tasks: list[dict]) -> float:
        """A board with no open tasks cannot change without news, so an empty heartbeat
        wakes the chief rarely. Each idle wake is a full model call that finds nothing to do."""
        open_tasks = any(task["status"] not in _TERMINAL_TASK_STATUSES for task in tasks)
        if open_tasks:
            return spec.chief.heartbeat_minutes
        return spec.chief.idle_heartbeat_minutes

    @staticmethod
    def _chief_is_urgent(news: list[dict], tasks: list[dict]) -> bool:
        """News that must reach the chief now, bypassing every debounce. Only called with
        news present, so a ready task left unassigned cannot wake the chief on its own."""
        if any(event["kind"] in URGENT_KINDS for event in news):
            return True
        if any(e["kind"] == "message" and e["payload"].get("from") in HUMAN_SENDERS for e in news):
            return True
        if any(e["kind"] == "verdict" and not e["payload"].get("approve") for e in news):
            return True
        return any(task["status"] == "ready" and not task.get("assignee") for task in tasks)

    @staticmethod
    def _chief_should_act(news: list[dict], tasks: list[dict]) -> bool:
        """Every chief turn costs a full model call, so routine progress (merges, approvals,
        handoffs) waits to be batched while work is still flowing. A finished or cancelled
        task needs a re-plan, so it wakes the chief on a short floor, and a dry board wakes
        it for that too. Merges and approvals on a dry board are routine: the chief reviews
        them on the routine batch instead of paying one model call per merge."""
        if Dispatcher._chief_is_urgent(news, tasks):
            return True
        flowing = any(task["status"] in ("ready", "running", "review", "merging") for task in tasks)
        # Agent messages coalesce on the planning floor: a burst of them costs one chief turn.
        messaged = any(event["kind"] == "message" for event in news)
        planning = any(event["kind"] in ("task_done", "task_cancelled") for event in news)
        return messaged or (planning and not flowing)

    async def _stand_in_review(self, project_id: str, chief_id: str) -> str | None:
        """When the chief is back on its own model after an automatic swap, summarize what the
        stand-in model decided meanwhile, once, so the chief can check it."""
        handoffs = await self.store.list_events(
            project_id=project_id, agent_id=chief_id, kinds=["handoff"], limit=20, newest=True
        )
        if not handoffs or not handoffs[-1]["payload"].get("reason", "").startswith(
            "returned to home"
        ):
            return None
        back = handoffs[-1]
        last_runs = await self.store.list_runs(agent_id=chief_id, limit=1)
        if last_runs and last_runs[0]["started_at"] > back["ts"]:
            return None  # already reviewed on an earlier turn
        away = next((e for e in reversed(handoffs[:-1]) if e["payload"].get("automatic")), None)
        if away is None:
            return None
        events = await self.store.list_events(
            project_id=project_id,
            after_id=away["id"],
            kinds=["task_created", "task_assigned", "task_cancelled", "handoff", "message"],
            limit=200,
        )
        decided = []
        for event in events:
            if event["id"] >= back["id"]:
                break
            payload = event["payload"]
            by_chief = (
                payload.get("by") == chief_id
                or (event["kind"] == "message" and payload.get("from") == chief_id)
                or (event["kind"] == "handoff" and payload.get("reason", "").startswith("chief:"))
            )
            if by_chief:
                decided.append(self._describe(event))
        if not decided:
            return None
        return prompts.stand_in_review(
            away["payload"].get("to", "another model"), away["ts"], back["ts"], decided
        )

    @staticmethod
    def _is_news_for_chief(event: dict, chief_id: str) -> bool:
        """Things the chief did itself are not news to it; messages count only if to it."""
        if event["kind"] in NOISE_KINDS:
            return False
        if event["kind"] == "message":
            return event["agent_id"] == chief_id and event["payload"].get("from") != chief_id
        return event["payload"].get("by") != chief_id and event["agent_id"] != chief_id

    @staticmethod
    def _describe(event: dict) -> str:
        payload = event["payload"]
        detail = payload.get("summary") or payload.get("reason") or payload.get("notes") or ""
        if event["kind"] == "handoff":
            detail = f"{payload.get('from')} → {payload.get('to')} ({payload.get('reason')})"
        if event["kind"] == "message":
            detail = payload.get("body", "")
        if event["kind"] == "goal_changed":
            detail = f"the human changed the project goal to: {payload.get('goal')}"
        if event["kind"] in ("task_created", "task_assigned"):
            who = payload.get("agent") or (payload.get("tier") and f"any {payload['tier']}")
            title = payload.get("title", "")
            detail = f"{title} -> {who or payload.get('role') or 'unassigned'}".strip()
            if payload.get("why"):
                detail += f" ({payload['why']})"
        if event["kind"] == "task_cancelled":
            detail = "cancelled"
        subject = event["task_id"] or event["agent_id"] or ""
        return f"{event['kind']} {subject}: {str(detail)[: prompts.NEWS_CHARS]}".strip()

    async def status_digest(self, project_id: str) -> str:
        project = await self.store.get_project(project_id)
        spec = spec_of(project)
        agents = await self.store.list_agents(project_id)
        accounts = {self.runner.account_of(agent_target(a)) for a in agents}
        health = await self._healths(spec, accounts)
        return digest(
            agents,
            await self.store.list_task_summaries(project_id, note_chars=CLOSED_NOTE_CHARS),
            health,
            lambda agent: self.runner.account_of(agent_target(agent)),
            await self.store.active_runs(project_id),
            tier_of=lambda agent: self.tier_of(spec, agent),
        )

    # -- run completion ---------------------------------------------------------------

    async def on_run_finished(self, run: dict, outcome: RunOutcome) -> None:
        async with self.lock:
            await self._finish(run, outcome)
        self.wake()

    async def _finish(self, run: dict, outcome: RunOutcome) -> None:
        await self.store.set_agent_status(run["agent_id"], "idle")
        if outcome.session_id:
            await self.store.set_agent_session(
                run["agent_id"],
                outcome.session_id,
                Target(
                    harness=run["harness"], model=run["model"], provider=run["provider"]
                ).label(),
            )
        elif outcome.status != "succeeded":
            await self.store.set_agent_session(run["agent_id"], None, None)
        await self._track_quick_failures(run, outcome)
        if not run["task_id"]:
            return
        task = await self.store.get_task(run["task_id"])
        if task is None:
            return
        project = await self.store.get_project(run["project_id"])
        if project is None:
            return
        if task["status"] != "running":
            await self._commit_wip(run, task, outcome.status)
            return  # the agent already reported done / fail / verdict
        if outcome.status == "succeeded":
            await self._commit_wip(run, task, outcome.status)
        else:
            await self._save_interrupted_work(
                run, task, outcome.status, outcome.reason, outcome.texts
            )
        # A run cut short by a quota limit or a restart did no real turn of work; don't let
        # those use up the task's turn limit (a long outage would otherwise fail tasks).
        not_a_turn = outcome.status == "rate_limited" or outcome.reason.startswith(
            ("control plane shutting down", "out of credit")
        )
        turns = max(0, task["turns"] - 1) if not_a_turn else task["turns"]
        await self.store.update_task(task["id"], status="ready", turns=turns)
        await self.bus.emit(
            "task_requeued",
            {"reason": f"run {outcome.status}: {outcome.reason}"},
            project_id=run["project_id"],
            task_id=task["id"],
            agent_id=run["agent_id"],
        )

    async def _notify_author(self, task: dict, body: str, from_agent: str | None) -> None:
        """Rework notes travel as a message so they reach the agent whether it resumes its
        session or a different agent picks the task up."""
        if task["assignee"]:
            await self.store.add_message(task["project_id"], task["assignee"], body, from_agent)

    async def _commit_wip(self, run: dict, task: dict, status: str) -> None:
        if not task["worktree"] or task["review_of"]:
            return
        label = f"{run['harness']}:{run['model'] or 'default'}"
        with contextlib.suppress(gitops.GitError):
            await gitops.commit_all(
                Path(task["worktree"]),
                f"wip(swarm): checkpoint after {run['id']} ({label}, {status})",
            )

    async def _save_interrupted_work(
        self, run: dict, task: dict, status: str, reason: str, texts: list[str]
    ) -> None:
        """Commit what the run left behind and write a checkpoint for whoever continues."""
        await self._commit_wip(run, task, status)
        if not texts:
            events = await self.store.list_events(
                run_id=run["id"], kinds=["text"], limit=5, newest=True
            )
            texts = [event["payload"].get("text", "") for event in events]
        project = await self.store.get_project(run["project_id"])
        worktree = Path(task["worktree"]) if task["worktree"] else None
        progress = (
            await gitops.progress_summary(worktree, spec_of(project).base_branch)
            if worktree
            else ""
        )
        label = f"{run['harness']}:{run['model'] or 'default'}"
        await self.store.add_checkpoint(
            task["id"],
            run["id"],
            "synthesized",
            prompts.synthesized_checkpoint(status, reason, label, progress, texts),
            await gitops.head(worktree) if worktree else None,
        )

    async def _track_quick_failures(self, run: dict, outcome: RunOutcome) -> None:
        """A harness that fails instantly over and over is broken; bench its account."""
        account = run["account"]
        quick = (
            outcome.status == "failed"
            and run["ended_at"] is not None
            and run["ended_at"] - run["started_at"] < _QUICK_FAILURE
        )
        if not quick:
            self._quick_failures.pop(account, None)
            return
        self._quick_failures[account] = self._quick_failures.get(account, 0) + 1
        if self._quick_failures[account] >= 2:
            self._quick_failures.pop(account, None)
            await self.store.set_hold(
                account,
                datetime.now(UTC) + _FAILURE_HOLD,
                f"{run['harness']} failed twice in a row within {_QUICK_FAILURE.seconds}s",
            )
            await self.bus.emit(
                "account_held",
                {"account": account, "reason": outcome.reason},
                project_id=run["project_id"],
                run_id=run["id"],
            )

    async def _reroute_review(self, project: dict, review: dict, reviewer: dict) -> None:
        """A reviewer that keeps ending turns without `swarmctl verdict` is replaced by
        another one; after two such reviewers a human decides."""
        original = await self.store.get_task(review["review_of"])
        reason = f"{reviewer['id']} gave no verdict in {review['turns']} turns"
        await self.store.update_task(review["id"], status="cancelled", summary=reason)
        await self.bus.emit(
            "task_cancelled",
            {"reason": reason},
            project_id=project["id"],
            task_id=review["id"],
            agent_id=reviewer["id"],
        )
        if original is None or original["status"] != "review":
            return
        siblings = [
            task
            for task in await self.store.list_task_summaries(project["id"])
            if task["review_of"] == original["id"] and task["status"] == "cancelled"
        ]
        if len(siblings) >= 2:
            await self._review_needs_human(project, original, reason)
            return
        replacement = await self.store.create_task(
            project["id"],
            review["title"],
            review["role"],
            description=review["description"],
            created_by="swarm",
            review_of=original["id"],
            why=f"previous reviewer {shortname(reviewer['id'])} gave no verdict",
        )
        await self.bus.emit(
            "task_review",
            {"summary": f"re-review: {reason}", "review_task": replacement["id"]},
            project_id=project["id"],
            task_id=original["id"],
        )

    async def _review_needs_human(self, project: dict, original: dict, reason: str) -> None:
        await self.store.update_task(
            original["id"], status="approved", review_notes=f"review did not finish: {reason}"
        )
        await self.bus.emit(
            "needs_approval",
            {"reason": f"no reviewer finished: {reason}"},
            project_id=project["id"],
            task_id=original["id"],
        )
        await self.alerts.send(
            f"approve:{original['id']}",
            f"[{project['id']}] {original['title']}: no reviewer finished; needs your call",
        )

    async def _fail_task(self, project: dict, task: dict, reason: str) -> None:
        if task["review_of"]:
            # The work under review must not sit in "review" forever.
            original = await self.store.get_task(task["review_of"])
            if original and original["status"] == "review":
                await self._review_needs_human(project, original, reason)
        await self.store.update_task(task["id"], status="failed", summary=reason)
        await self.bus.emit(
            "task_failed", {"reason": reason}, project_id=project["id"], task_id=task["id"]
        )
        await self.alerts.send(
            f"failed:{task['id']}", f"[{project['id']}] task {task['id']} failed: {reason}"
        )

    # -- agent-reported transitions (called from the API) -----------------------------

    async def task_done(self, ctx: dict, summary: str) -> dict:
        async with self.lock:
            task = await self._own_task(ctx)
            if task["review_of"]:
                raise SwarmError("verifiers finish with `swarmctl verdict`, not `done`")
            project = await self.store.get_project(ctx["project_id"])
            spec = spec_of(project)
            run = await self.store.get_run(ctx["run_id"])
            worktree = Path(task["worktree"])
            await gitops.commit_all(worktree, f"feat(swarm): {task['title']}")
            ahead = await gitops.commits_ahead(worktree, spec.base_branch)
            base = {"project_id": project["id"], "task_id": task["id"], "agent_id": ctx["agent_id"]}
            fields = {"summary": summary, "author_account": run["account"]}
            # Anything that produced commits (research notes included) is reviewed and merged;
            # only work with no changes is done on the agent's word alone.
            if ahead == 0:
                task = await self.store.update_task(task["id"], status="done", **fields)
                await self.bus.emit("task_done", {"summary": summary, "merged": False}, **base)
                return task
            verifier = next((r for r in spec.roles if r.kind == RoleKind.VERIFIER), None)
            others = [
                agent
                for agent in await self.store.list_agents(project["id"])
                if agent["kind"] == RoleKind.MEMBER
                and agent["status"] != "stopped"
                and agent["id"] != ctx["agent_id"]
            ]
            if verifier is None and not others:
                task = await self.store.update_task(task["id"], status="approved", **fields)
                await self.bus.emit(
                    "needs_approval",
                    {"summary": summary, "reason": "no verifier role; a human must approve"},
                    **base,
                )
                await self.alerts.send(
                    f"approve:{task['id']}",
                    f"[{project['id']}] {task['title']} needs your approval",
                )
                return task
            task = await self.store.update_task(task["id"], status="review", **fields)
            review = await self.store.create_task(
                project["id"],
                f"Review: {task['title']}",
                verifier.name if verifier else None,  # None: the dispatcher picks a member
                description=f"Verify task {task['id']}.",
                created_by="swarm",
                review_of=task["id"],
            )
            await self.bus.emit(
                "task_review", {"summary": summary, "review_task": review["id"]}, **base
            )
        self.wake()
        return task

    async def task_fail(self, ctx: dict, reason: str) -> dict:
        async with self.lock:
            task = await self._own_task(ctx)
            project = await self.store.get_project(ctx["project_id"])
            await self._fail_task(project, task, reason)
            if task["review_of"]:
                await self.store.update_task(
                    task["review_of"],
                    status="approved",
                    review_notes=f"verifier could not review: {reason}",
                )
        self.wake()
        return await self.store.get_task(task["id"])

    async def verdict(self, ctx: dict, approve: bool, notes: str) -> dict:
        async with self.lock:
            review = await self._own_task(ctx)
            if not review["review_of"]:
                raise SwarmError("this task is not a review")
            original = await self.store.get_task(review["review_of"])
            project = await self.store.get_project(ctx["project_id"])
            run = await self.store.get_run(ctx["run_id"])
            await self.store.update_task(review["id"], status="done", summary=notes)
            base = {
                "project_id": project["id"],
                "task_id": original["id"],
                "agent_id": ctx["agent_id"],
            }
            await self.bus.emit(
                "verdict",
                {"approve": approve, "notes": notes, "verifier_account": run["account"]},
                **base,
            )
            if not approve:
                await self.store.update_task(original["id"], status="ready", review_notes=notes)
                await self._notify_author(
                    original, f"A reviewer rejected your work:\n{notes}", ctx["agent_id"]
                )
                return original
            independent = run["account"] != original["author_account"]
            auto = project["merge_mode"] == MergeMode.AUTO
            same_provider_ok = spec_of(project).policy.merge_same_provider
            if auto and (independent or same_provider_ok):
                status = "merging"
                if not independent:
                    await self.bus.emit(
                        "verdict",
                        {
                            "note": "merged under merge_same_provider: verifier shared "
                            "the author's provider",
                            "verifier_account": run["account"],
                            "author_account": original["author_account"],
                        },
                        **base,
                    )
            else:
                status = "approved"
                why = (
                    "verifier used the same provider as the author"
                    if not independent
                    else "merge mode is human_gate"
                )
                await self.bus.emit("needs_approval", {"reason": why}, **base)
                await self.alerts.send(
                    f"approve:{original['id']}",
                    f"[{project['id']}] {original['title']} approved by "
                    f"verifier; needs your merge ({why})",
                )
            original = await self.store.update_task(
                original["id"], status=status, review_notes=notes
            )
        self.wake()
        return original

    async def checkpoint(self, ctx: dict, summary: str) -> dict:
        task = await self._own_task(ctx, require_running=False)
        sha = await gitops.head(Path(task["worktree"])) if task["worktree"] else None
        row = await self.store.add_checkpoint(task["id"], ctx["run_id"], "agent", summary, sha)
        await self.bus.emit(
            "checkpoint",
            {"summary": summary[:2000]},
            project_id=ctx["project_id"],
            task_id=task["id"],
            agent_id=ctx["agent_id"],
            run_id=ctx["run_id"],
        )
        return row

    async def _own_task(self, ctx: dict, require_running: bool = True) -> dict:
        if not ctx.get("task_id"):
            raise SwarmError("this run has no task")
        task = await self.store.get_task(ctx["task_id"])
        if task is None:
            raise SwarmError("task not found")
        if require_running and task["status"] != "running":
            raise SwarmError(f"task {task['id']} is {task['status']}, not running")
        return task

    async def human_approve(self, task_id: str) -> dict:
        async with self.lock:
            task = await self.store.get_task(task_id)
            if not task or task["status"] not in ("approved", "review"):
                raise SwarmError("only reviewed or approved tasks can be merged")
            task = await self.store.update_task(task_id, status="merging")
        self.wake()
        return task

    async def revert(self, task_id: str) -> dict:
        async with self.lock:
            task = await self.store.get_task(task_id)
            if not task or not task["merge_sha"]:
                raise SwarmError("task has no merge to revert")
            project = await self.store.get_project(task["project_id"])
            spec = spec_of(project)
            scratch = self.worktrees_dir / project["id"] / f"_revert-{task_id}"
            result = await gitops.revert_merge(
                spec.repo, scratch, spec.base_branch, task["merge_sha"]
            )
            if not result.ok:
                raise SwarmError(result.notes)
            await self.bus.emit(
                "reverted", {"sha": result.sha}, project_id=project["id"], task_id=task_id
            )
            return await self.store.update_task(
                task_id, status="cancelled", review_notes=f"reverted in {result.sha}"
            )

    # -- merges -----------------------------------------------------------------------

    async def _merge_ready(self, project: dict, spec: ProjectSpec) -> None:
        for task in await self.store.list_task_summaries(project["id"]):
            if task["status"] != "merging" or not task["worktree"]:
                continue
            base = {"project_id": project["id"], "task_id": task["id"]}
            result = await gitops.merge_branch(
                spec.repo,
                Path(task["worktree"]),
                task["branch"],
                spec.base_branch,
                f"{task['title']} [{task['id']}]",
                f"swarm/merge/{task['id']}",
                spec.policy.checks,
            )
            if result.ok:
                await self.store.update_task(task["id"], status="done", merge_sha=result.sha)
                await self._reap(project["id"], [Path(task["worktree"])], "task merged")
                await gitops.remove_worktree(spec.repo, Path(task["worktree"]))
                await self.bus.emit("merged", {"sha": result.sha, "notes": result.notes}, **base)
                await self.alerts.send(
                    f"merged:{task['id']}", f"[{project['id']}] merged {task['title']}"
                )
            elif result.deferred:
                if self._notices.get(task["id"]) != result.notes:
                    self._notices[task["id"]] = result.notes
                    await self.bus.emit("merge_deferred", {"reason": result.notes}, **base)
            else:
                await self.store.update_task(
                    task["id"], status="ready", review_notes=f"Merge failed:\n{result.notes}"
                )
                await self._notify_author(
                    task,
                    f"Merging your branch failed; fix this and run done again:\n{result.notes}",
                    None,
                )
                await self.bus.emit("merge_failed", {"reason": result.notes}, **base)

    # -- chief / user actions ---------------------------------------------------------

    async def _routing(
        self, project_id: str, role: str | None, agent_id: str | None, tier: str | None
    ) -> tuple[str | None, str | None, str | None]:
        """Validate who a task goes to: a specific agent, a tier, a role, or nobody yet."""
        project = await self.store.get_project(project_id)
        if not project:
            raise SwarmError(f"no project {project_id}")
        spec = spec_of(project)
        if agent_id:
            if "." not in agent_id:
                agent_id = f"{project_id}.{agent_id}"
            agent = await self.store.get_agent(agent_id)
            if not agent or agent["project_id"] != project_id or agent["kind"] == RoleKind.CHIEF:
                raise SwarmError(f"no team agent {agent_id}")
            if agent["status"] == "stopped":
                raise SwarmError(f"agent {agent_id} has been removed from the team")
            return agent["role"], agent_id, None
        if tier:
            if tier not in TIERS:
                raise SwarmError(f"tier must be one of {list(TIERS)}")
            return None, None, tier
        if role:
            if spec.role(role) is None:
                raise SwarmError(f"no role {role}; roles: {[r.name for r in spec.roles]}")
            return role, None, None
        if not spec.uses_team:
            raise SwarmError("give a role, an agent, or a tier")
        return None, None, None

    async def create_task(
        self,
        project_id: str,
        title: str,
        role: str | None,
        description: str,
        depends_on: list[str],
        created_by: str,
        agent: str | None = None,
        tier: str | None = None,
        mode: str = "work",
        why: str | None = None,
    ) -> dict:
        if mode not in ("work", "research"):
            raise SwarmError("mode must be work or research")
        role, assignee, tier = await self._routing(project_id, role, agent, tier)
        known = {task["id"] for task in await self.store.list_task_summaries(project_id)}
        missing = [dep for dep in depends_on if dep not in known]
        if missing:
            raise SwarmError(f"unknown dependencies {missing}")
        task = await self.store.create_task(
            project_id,
            title,
            role,
            description,
            depends_on,
            created_by,
            assignee=assignee,
            tier=tier,
            mode=mode,
            why=why or None,
        )
        await self.bus.emit(
            "task_created",
            {
                "title": title,
                "role": role,
                "agent": assignee,
                "tier": tier,
                "why": why,
                "by": created_by,
            },
            project_id=project_id,
            task_id=task["id"],
        )
        self.wake()
        return task

    async def assign_task(
        self,
        task_id: str,
        agent: str | None,
        tier: str | None,
        why: str | None,
        by: str,
    ) -> dict:
        """Route a task that has not started (or is waiting) to another agent or tier."""
        async with self.lock:
            task = await self.store.get_task(task_id)
            if not task:
                raise SwarmError(f"no task {task_id}")
            if task["status"] != "ready":
                raise SwarmError(f"task {task_id} is {task['status']}; only ready tasks move")
            if not agent and not tier:
                raise SwarmError("give an agent or a tier")
            role, assignee, tier = await self._routing(task["project_id"], None, agent, tier)
            if task["review_of"]:
                role = None
                original = await self.store.get_task(task["review_of"])
                if assignee and original and assignee == original["assignee"]:
                    raise SwarmError("an agent cannot review its own work")
            task = await self.store.update_task(
                task_id, role=role, assignee=assignee, tier=tier, why=why or task["why"]
            )
            await self.bus.emit(
                "task_assigned",
                {"agent": assignee, "tier": tier, "why": why, "by": by},
                project_id=task["project_id"],
                task_id=task_id,
            )
        self.wake()
        return task

    async def update_goal(self, project_id: str, goal: str) -> dict:
        """Change the project's scope mid-flight; the chief is woken to re-plan."""
        goal = goal.strip()
        if not goal:
            raise SwarmError("the goal cannot be empty")
        project = await self.store.get_project(project_id)
        if not project:
            raise SwarmError(f"no project {project_id}")
        data = yaml.safe_load(project["spec_yaml"]) or {}
        data["goal"] = goal
        text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)
        spec = self._parse(text)
        async with self.lock:
            await self.store.update_project_spec(project_id, spec.model_dump(mode="json"), text)
            if project["status"] == "done":
                await self.store.set_project_status(project_id, "running")
        await self.bus.emit(
            "goal_changed", {"goal": goal, "previous": spec_of(project).goal}, project_id=project_id
        )
        self.wake()
        return await self.store.get_project(project_id)

    async def cancel_task(self, task_id: str, by: str = "user") -> dict:
        task = await self.store.get_task(task_id)
        if not task:
            raise SwarmError(f"no task {task_id}")
        for run in await self.store.active_runs(task["project_id"]):
            if run["task_id"] == task_id:
                await self.runner.kill(run["id"], "task cancelled")
        if task["worktree"]:
            await self._reap(task["project_id"], [Path(task["worktree"])], "task cancelled")
        task = await self.store.update_task(task_id, status="cancelled")
        await self.bus.emit(
            "task_cancelled", {"by": by}, project_id=task["project_id"], task_id=task_id
        )
        return task

    async def retry_task(self, task_id: str) -> dict:
        task = await self.store.get_task(task_id)
        if not task or task["status"] not in ("failed", "cancelled", "approved"):
            raise SwarmError("only failed, cancelled, or approved tasks can be retried")
        task = await self.store.update_task(task_id, status="ready", turns=0)
        self.wake()
        return task

    async def send_message(
        self, project_id: str, to_agent: str, body: str, from_agent: str | None
    ) -> dict:
        if to_agent == "chief":
            to_agent = f"{project_id}.chief-1"
        if to_agent == "user":
            # Kept as a chat message so it shows in the dashboard, and sent as an alert.
            message = await self.store.add_message(project_id, "user", body, from_agent)
            await self.alerts.send(f"msg:{body[:40]}", f"[{project_id}] {from_agent}: {body}")
            await self.bus.emit(
                "human_request", {"body": body}, project_id=project_id, agent_id=from_agent
            )
            return message
        if not await self.store.get_agent(to_agent):
            raise SwarmError(f"no agent {to_agent}")
        message = await self.store.add_message(project_id, to_agent, body, from_agent)
        await self.bus.emit(
            "message", {"from": from_agent, "body": body}, project_id=project_id, agent_id=to_agent
        )
        self.wake()
        return message

    async def project_done(self, project_id: str, summary: str) -> None:
        await self.store.set_project_status(project_id, "done")
        await self.bus.emit("project_done", {"summary": summary}, project_id=project_id)
        await self.alerts.send(f"done:{project_id}", f"[{project_id}] goal met: {summary[:300]}")


__all__ = ["Dispatcher", "SwarmError", "target_label"]

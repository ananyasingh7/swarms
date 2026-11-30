# ABOUTME: Seeds a staging control plane with four small smoke projects over its HTTP API,
# ABOUTME: waits for their tasks to settle, then prints tasks, runs, tokens, cost, and wall time.
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import asyncpg
import yaml

TERMINAL = frozenset({"done", "failed", "cancelled"})
GIT_IDENTITY = ("-c", "user.name=swarm-staging", "-c", "user.email=staging@localhost")
FAKE_TARGET = {"harness": "fake", "model": "work", "provider": "staging"}
FAKE_VERIFIER = {"harness": "fake", "model": "verify", "provider": "staging-review"}
FAKE_CHIEF = {"harness": "fake", "model": "idle", "provider": "staging-chief"}
# The cheapest OpenRouter route the catalog lists (`cheap` tier). Used only with --live.
LIVE_TARGET = {"harness": "pi", "model": "~z-ai/glm-flash-latest", "provider": "openrouter"}
LIVE_TURN_CAP = 2


class SeedError(RuntimeError):
    pass


@dataclass(frozen=True)
class SmokeProject:
    name: str
    goal: str
    tasks: tuple[str, ...]


SMOKE_PROJECTS = (
    SmokeProject(
        "wc-lite",
        "A tiny wc clone: count the lines, words and bytes of a file in one Python file.",
        (
            "Write wc_lite.py that counts lines, words and bytes",
            "Add test_wc_lite.py covering an empty file and a two-line file",
        ),
    ),
    SmokeProject(
        "wisp-maze",
        "A seeded text maze generator that prints a 9x9 grid of walls and floor.",
        (
            "Write maze.py that builds a 9x9 text maze from an integer seed",
            "Add test_maze.py checking that the same seed gives the same maze",
        ),
    ),
    SmokeProject(
        "sleigh-watch",
        "A CSV reader that prints the top speed in a sleigh GPS log.",
        ("Write sleigh_watch.py that prints the max speed from a CSV file",),
    ),
    SmokeProject(
        "unit-swap",
        "A metric and imperial converter for km, mi, kg and lb.",
        (
            "Write units.py with km<->mi and kg<->lb conversions",
            "Add test_units.py with round-trip checks",
        ),
    ),
)


def project_yaml(project: SmokeProject, repo: Path, live: bool) -> str:
    """The spec for one smoke project. Live projects are cheap-tier only with a hard turn cap."""
    if live:
        target = {**LIVE_TARGET, "tier": "cheap"}
        spec: dict[str, Any] = {
            "chief": {**LIVE_TARGET, "heartbeat_minutes": 60},
            "roles": [
                {"name": "builder", "kind": "worker", **target},
                {"name": "verify", "kind": "verifier", **target},
            ],
            "policy": {
                "max_turns_per_task": LIVE_TURN_CAP,
                "max_review_turns": 1,
                "max_attempts_per_task": 1,
                "run_timeout_minutes": 10,
                "max_concurrent": 2,
                "daily_budget_usd": {"openrouter": 0.5},
                "checks": [],
            },
        }
    else:
        # Without a verifier role every finished task waits for a human to approve it.
        spec = {
            "chief": {**FAKE_CHIEF, "heartbeat_minutes": 60},
            "roles": [
                {"name": "builder", "kind": "worker", **FAKE_TARGET},
                {"name": "verify", "kind": "verifier", **FAKE_VERIFIER},
            ],
        }
    spec = {"project": project.name, "repo": str(repo), "goal": project.goal, **spec}
    return yaml.safe_dump(spec, sort_keys=False)


def init_repo(repo: Path, project: SmokeProject) -> None:
    """A git repo on `main` with one commit, which is what the dispatcher branches from."""
    repo.mkdir(parents=True)
    git = ["git", *GIT_IDENTITY, "-C", str(repo)]
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    (repo / "README.md").write_text(f"# {project.name}\n\n{project.goal}\n")
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "chore: scaffold smoke project"], check=True)


def ensure_fresh_repos(repos: Path, projects: tuple[SmokeProject, ...]) -> None:
    """Refuse before anything is created when a repo folder is already there. A second seed in
    the same stage folder would otherwise crash in init_repo after earlier projects were made."""
    existing = [project.name for project in projects if (repos / project.name).exists()]
    if existing:
        raise SeedError(
            f"already seeded: {', '.join(existing)} exist under {repos}; "
            "re-seeding needs a fresh staging run (scripts/staging.sh down, then up)"
        )


def settled(tasks: list[dict]) -> bool:
    return bool(tasks) and all(task["status"] in TERMINAL for task in tasks)


def _numbers(payload: dict, keys: tuple[str, ...]) -> int | None:
    found = [payload[key] for key in keys if isinstance(payload.get(key), int | float)]
    return int(sum(found)) if found else None


def tokens_in(payload: dict) -> int | None:
    """Tokens one usage or result event reports. Harnesses differ: codex sends `usage`, opencode
    and hermes send `tokens`, Claude and the fake agent send none."""
    usage = payload.get("usage")
    if isinstance(usage, dict):
        total = _numbers(usage, ("input_tokens", "output_tokens"))
        if total is not None:
            return total
    tokens = payload.get("tokens")
    if isinstance(tokens, dict):
        if isinstance(tokens.get("total"), int | float):
            return int(tokens["total"])
        return _numbers(tokens, ("input", "output", "reasoning"))
    if isinstance(tokens, int | float) and not isinstance(tokens, bool):
        return int(tokens)
    return None


def run_tokens(events: list[tuple[str, dict]]) -> int | None:
    """One run's tokens. Per-step `usage` events win over the final `result` so nothing is counted
    twice; a run with neither reports no tokens."""
    for kind in ("usage", "result"):
        values = [tokens_in(payload) for event_kind, payload in events if event_kind == kind]
        counted = [value for value in values if value is not None]
        if counted:
            return sum(counted)
    return None


def wall_seconds(created_at: str, tasks: list[dict]) -> float | None:
    """Project creation to its last task finishing; None while any task is still open."""
    if not settled(tasks):
        return None
    started = datetime.fromisoformat(created_at)
    finished = max(datetime.fromisoformat(task["updated_at"]) for task in tasks)
    return (finished - started).total_seconds()


@dataclass(frozen=True)
class Usage:
    tokens: int | None
    cost_usd: float
    runs: int


@dataclass
class ProjectReport:
    name: str
    done: int
    failed: int
    runs: int
    tokens: int | None
    cost_usd: float
    wall_s: float | None


def format_report(rows: list[ProjectReport]) -> str:
    header = (
        f"{'PROJECT':<14}{'DONE':>5}{'FAILED':>8}{'RUNS':>6}{'TOKENS':>10}{'COST':>9}{'WALL':>9}"
    )
    lines = [header]
    for row in rows:
        tokens = "n/a" if row.tokens is None else f"{row.tokens:,}"
        wall = "open" if row.wall_s is None else f"{row.wall_s:.0f}s"
        lines.append(
            f"{row.name:<14}{row.done:>5}{row.failed:>8}{row.runs:>6}{tokens:>10}"
            f"{'$' + format(row.cost_usd, '.4f'):>9}{wall:>9}"
        )
    lines.append(
        "done counts seeded tasks; failed counts every failed task, reviews included. tokens: "
        "uncached input+output (run_usage, else usage events); n/a = nothing reported them."
    )
    return "\n".join(lines)


def api(base: str, method: str, path: str, body: dict | None = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310 - base is the loopback staging URL
        f"{base}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - loopback only
            return json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")[:300]
        raise SeedError(f"{method} {path} failed with {error.code}: {detail}") from error


def wait_for_tasks(base: str, names: list[str], timeout: float) -> dict[str, dict]:
    deadline = time.monotonic() + timeout
    views: dict[str, dict] = {}
    while True:
        for name in names:
            views[name] = api(base, "GET", f"/api/projects/{name}")
        if all(settled(view["tasks"]) for view in views.values()) or time.monotonic() > deadline:
            return views
        time.sleep(2)


async def _usage_from_run_usage(conn: asyncpg.Connection, project_id: str) -> Usage:
    """Uncached input plus output tokens. Cache reads are left out: they repeat the same context
    on every turn, so counting them would make a long run look like many fresh tokens."""
    row = await conn.fetchrow(
        "SELECT count(r.id) AS runs, coalesce(sum(r.cost_usd),0) AS cost, "
        "count(u.run_id) FILTER (WHERE u.input_tokens + u.output_tokens > 0) AS reported, "
        "coalesce(sum(u.input_tokens + u.output_tokens),0) AS tokens "
        "FROM runs r LEFT JOIN run_usage u ON u.run_id = r.id WHERE r.project_id=$1",
        project_id,
    )
    return Usage(
        tokens=int(row["tokens"]) if row["reported"] else None,
        cost_usd=float(row["cost"]),
        runs=int(row["runs"]),
    )


async def usage_by_project(dsn: str, project_ids: list[str]) -> dict[str, Usage]:
    """Tokens, cost, and run count per project from the staging database. Tokens are None when no
    run in the project reported any, and that stays visible in the report as n/a. Reads the
    run_usage table when the build has it; older builds fall back to the usage events."""
    conn = await asyncpg.connect(dsn)
    try:
        has_run_usage = await conn.fetchval("SELECT to_regclass('run_usage') IS NOT NULL")
        out: dict[str, Usage] = {}
        for project_id in project_ids:
            if has_run_usage:
                out[project_id] = await _usage_from_run_usage(conn, project_id)
                continue
            events = await conn.fetch(
                "SELECT run_id, kind, payload FROM events WHERE project_id=$1 "
                "AND kind IN ('usage','result') AND run_id IS NOT NULL",
                project_id,
            )
            per_run: dict[str, list[tuple[str, dict]]] = {}
            for event in events:
                payload = event["payload"]
                payload = json.loads(payload) if isinstance(payload, str) else payload
                per_run.setdefault(event["run_id"], []).append((event["kind"], payload or {}))
            tokens = [value for value in map(run_tokens, per_run.values()) if value is not None]
            totals = await conn.fetchrow(
                "SELECT count(*) AS runs, coalesce(sum(cost_usd),0) AS cost "
                "FROM runs WHERE project_id=$1",
                project_id,
            )
            out[project_id] = Usage(
                tokens=sum(tokens) if tokens else None,
                cost_usd=float(totals["cost"]),
                runs=int(totals["runs"]),
            )
        return out
    finally:
        await conn.close()


def build_report(views: dict[str, dict], usage: dict[str, Usage]) -> list[ProjectReport]:
    rows = []
    for name, view in views.items():
        tasks = view["tasks"]
        totals = usage.get(name, Usage(tokens=None, cost_usd=0.0, runs=0))
        rows.append(
            ProjectReport(
                name=name,
                # DONE counts the seeded work; the verifier's review tasks only have to settle.
                done=sum(
                    task["status"] == "done" and task.get("review_of") is None for task in tasks
                ),
                failed=sum(task["status"] == "failed" for task in tasks),
                runs=totals.runs,
                tokens=totals.tokens,
                cost_usd=totals.cost_usd,
                wall_s=wall_seconds(view["created_at"], tasks),
            )
        )
    return rows


async def seed(args: argparse.Namespace) -> int:
    if "/swarm_staging_" not in args.dsn:
        raise SeedError("refusing to seed a database that is not a staging database")
    if args.live and not shutil.which("pi"):
        raise SeedError("--live runs the pi harness, which is not on PATH")
    stage = Path(args.stage_dir)
    repos = stage / "repos"
    repos.mkdir(parents=True, exist_ok=True)
    ensure_fresh_repos(repos, SMOKE_PROJECTS)

    names = []
    for project in SMOKE_PROJECTS:
        repo = repos / project.name
        init_repo(repo, project)
        created = api(
            args.url,
            "POST",
            "/api/projects",
            {"yaml": project_yaml(project, repo, args.live)},
        )
        names.append(created["id"])
        for title in project.tasks:
            api(
                args.url,
                "POST",
                f"/api/projects/{created['id']}/tasks",
                {"title": title, "role": "builder", "description": title},
            )
        # New projects start paused; starting them only after their tasks exist keeps the
        # chief from planning against an empty board.
        api(args.url, "POST", f"/api/projects/{created['id']}/start")
        print(f"seeded {project.name}: {len(project.tasks)} task(s), started", flush=True)

    print(f"waiting up to {args.timeout:.0f}s for tasks to settle...", flush=True)
    views = wait_for_tasks(args.url, names, args.timeout)
    usage = await usage_by_project(args.dsn, names)
    rows = build_report(views, usage)
    print(format_report(rows))
    unsettled = [row.name for row in rows if row.wall_s is None]
    failed = [row.name for row in rows if row.failed]
    if unsettled or failed:
        print(f"not clean: unsettled={unsettled} failed={failed}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True)
    parser.add_argument("--stage-dir", required=True)
    parser.add_argument("--dsn", required=True)
    parser.add_argument("--timeout", type=float, default=600.0)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    try:
        return asyncio.run(seed(args))
    except (SeedError, subprocess.CalledProcessError) as error:
        print(f"seed failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

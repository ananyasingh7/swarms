# ABOUTME: No-harm gate: runs canned tasks through the real dispatcher (fake agents by default,
# ABOUTME: real harnesses with --live), records per-run usage, and gates on a saved baseline.
"""Usage (from the repo root):

  python scripts/regression_bench.py                    # fake agents, gate against the baseline
  python scripts/regression_bench.py --write-baseline   # re-record scripts/regression_baseline.json
  python scripts/regression_bench.py --json --out run.json
  python scripts/regression_bench.py --live --builder HARNESS:MODEL:PROVIDER \
      --verifier HARNESS:MODEL:PROVIDER --baseline scripts/regression_live_baseline.json

Exit codes: 0 gate passed; 1 regression (success rate dropped, or tokens rose over 10%);
2 setup error. The database must be throwaway (name ends in _bench or _test): each run drops its
public schema first. Fake-mode tokens are estimates from prompt and output characters, so the gate
catches prompt and handoff growth, not model quality; use --live for that.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import asyncpg
import uvicorn

from bench_paths import SERVER_DIR
from swarm import prompts
from swarm.adapters import build_registry
from swarm.adapters.base import HarnessAdapter
from swarm.adapters.fake import FakeAdapter
from swarm.alerts import Alerts
from swarm.api import Services, build_app
from swarm.dispatcher import Dispatcher
from swarm.events import EventBus
from swarm.quota import QuotaMonitor
from swarm.runner import Runner
from swarm.spec import ProjectSpec, RoleKind
from swarm.store.db import Store

SCRIPTS_DIR = Path(__file__).resolve().parent
BASELINE_PATH = SCRIPTS_DIR / "regression_baseline.json"
DEFAULT_DSN = "postgresql://localhost/swarm_bench"
TOLERANCE_PCT = 10.0
TERMINAL_TASK_STATUSES = frozenset({"done", "failed", "cancelled"})
SCHEMA_VERSION = 1


@dataclass(frozen=True)
class Case:
    """One canned task. Fake-mode behaviour is chosen by the model names (see fake_agent.py)."""

    name: str
    title: str
    description: str
    expect: str  # approved | rejected
    builder_model: str = "work"
    verifier_model: str = "verify"
    policy: str = "{}"
    fallback: bool = False  # builder is rate-limited and fails over to a second account


SUITE: tuple[Case, ...] = (
    Case(
        name="tiny_bugfix",
        title="Fix add() returning the difference",
        description=(
            "calc.py: add(a, b) returns a - b. Change it to return a + b, keep the signature, "
            "and add a regression test in test_calc.py covering negative numbers."
        ),
        expect="approved",
    ),
    Case(
        name="doc_edit",
        title="Document the retry policy",
        description=(
            "docs/guide.md has no section on retries. Add a 'Retries' section after 'Usage' "
            "that states the default of 3 attempts, the backoff, and where to override it. "
            "Do not edit other sections."
        ),
        expect="approved",
    ),
    Case(
        name="review_known_diff",
        title="Change greet() to say hello",
        description=(
            "greet.py: change greet() to return 'hello, NAME' instead of 'hi, NAME'. Nothing "
            "else changes. The reviewer checks that the diff does exactly this and no more."
        ),
        expect="rejected",
        verifier_model="reject",
        policy="{max_turns_per_task: 1}",
    ),
    Case(
        name="handoff_after_ratelimit",
        title="Add --version to the CLI",
        description=(
            "cli.py: add a --version flag that prints the version in pyproject.toml and exits 0."
        ),
        expect="approved",
        builder_model="ratelimit",
        fallback=True,
    ),
)

REPO_FILES = {
    "README.md": "# calc\n\nSmall helpers used by the swarm bench.\n",
    "calc.py": "def add(a, b):\n    return a - b\n",
    "greet.py": "def greet(name):\n    return f'hi, {name}'\n",
    "cli.py": "def main():\n    return 0\n",
    "pyproject.toml": "[project]\nname = 'calc'\nversion = '0.1.0'\n",
    "docs/guide.md": "# Guide\n\n## Usage\n\nCall add() or greet().\n",
}


@dataclass
class Plane:
    """A control plane with the same wiring as the test fixture: Postgres, dispatcher, live API."""

    store: Store
    dispatcher: Dispatcher
    tmp: Path
    port: int = 0  # the live API's port on 127.0.0.1, for scripts that measure real HTTP


class FakeStandIn(FakeAdapter):
    """A real harness's name and account rules, but the fake agent's command."""

    def __init__(self, name: str, real: HarnessAdapter) -> None:
        self.name = name
        self.real = real
        self.supports_system_prompt = real.supports_system_prompt

    def provider_account(self, model: str | None, provider: str | None) -> str:
        return self.real.provider_account(model, provider)


@contextlib.asynccontextmanager
async def open_plane(dsn: str, tmp: Path, harnesses: frozenset[str] | None = None):
    """Fake mode (harnesses={"fake"}) keeps every real harness in the registry so the dispatcher can
    plan around them, but each one runs the fake agent instead. No real CLI is ever spawned."""
    reset = await asyncpg.connect(dsn)
    await reset.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    await reset.close()
    store = await Store.connect(dsn)
    port = _free_port()
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "swarmctl"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m swarm.ctl "$@"\n')
    shim.chmod(0o755)
    previous_path = os.environ.get("PYTHONPATH")
    os.environ["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SERVER_DIR), previous_path]))
    bus = EventBus(store)
    quota = QuotaMonitor(store, tmp / "codex", None)
    adapters = build_registry(tmp / "codex")
    if harnesses is not None:
        adapters = {
            name: adapter if name in harnesses else FakeStandIn(name, adapter)
            for name, adapter in adapters.items()
        }
    runner = Runner(
        store,
        bus,
        quota,
        adapters,
        f"http://127.0.0.1:{port}",
        bin_dir,
        tmp / "runs",
        None,
        on_finish=None,
    )
    alerts = Alerts("")
    dispatcher = Dispatcher(store, bus, quota, runner, alerts, tmp / "worktrees", 0.1)
    app = build_app(Services(store, bus, quota, dispatcher), None)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    for _ in range(250):  # up to five seconds
        if server.started:
            break
        await asyncio.sleep(0.02)
    else:
        raise RuntimeError("the control plane API did not start")
    try:
        yield Plane(store, dispatcher, tmp, port)
    finally:
        await runner.shutdown()
        server.should_exit = True
        await serving
        await quota.http.aclose()
        await store.close()
        if previous_path is None:
            os.environ.pop("PYTHONPATH", None)
        else:
            os.environ["PYTHONPATH"] = previous_path


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    for name, text in REPO_FILES.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    git = ["git", "-C", str(path)]
    for args in (
        ["init", "-q", "-b", "main"],
        ["config", "user.name", "swarm-bench"],
        ["config", "user.email", "bench@example.invalid"],
        ["config", "commit.gpgsign", "false"],
        ["add", "-A"],
        ["commit", "-q", "-m", "chore: bench fixture"],
    ):
        subprocess.run([*git, *args], check=True, capture_output=True)
    return path


def parse_target(text: str) -> tuple[str, str, str]:
    """`harness:model:provider` for --live."""
    parts = text.split(":")
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"expected harness:model:provider, got {text!r}")
    return parts[0], parts[1], parts[2]


@dataclass(frozen=True)
class Targets:
    builder: tuple[str, str, str]
    verifier: tuple[str, str, str]
    chief: tuple[str, str, str]
    live: bool


FAKE_HARNESSES = frozenset({"fake"})
FAKE_TARGETS = Targets(
    builder=("fake", "work", "acct-a"),
    verifier=("fake", "verify", "acct-v"),
    chief=("fake", "idle", "chief"),
    live=False,
)


def project_id_of(case: Case) -> str:
    return "bench-" + case.name.replace("_", "-")


def project_yaml(case: Case, repo: Path, targets: Targets) -> str:
    harness, model, provider = targets.builder
    if not targets.live:
        model = case.builder_model
    fallback = ""
    if case.fallback:
        fallback = ", fallback: [{harness: fake, model: work, provider: acct-b}]"
    vharness, vmodel, vprovider = targets.verifier
    if not targets.live:
        vmodel = case.verifier_model
    chief_h, chief_m, chief_p = targets.chief
    return (
        f"project: {project_id_of(case)}\nrepo: {repo}\ngoal: {case.title}\n"
        f"chief: {{harness: {chief_h}, model: {chief_m}, provider: {chief_p}}}\n"
        "roles:\n"
        f"  - {{name: builder, kind: worker, harness: {harness}, model: {model}, "
        f"provider: {provider}{fallback}}}\n"
        f"  - {{name: verify, kind: verifier, harness: {vharness}, model: {vmodel}, "
        f"provider: {vprovider}}}\n"
        f"policy: {case.policy}\n"
    )


async def _drive(plane: Plane, project_id: str, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        await plane.dispatcher.tick()
        tasks = await plane.store.list_task_summaries(project_id)
        runs = await plane.store.list_runs(project_id=project_id, limit=500)
        settled = all(t["status"] in TERMINAL_TASK_STATUSES for t in tasks) and not any(
            r["status"] == "running" for r in runs
        )
        if tasks and settled:
            return
        if time.monotonic() > deadline:
            raise TimeoutError(f"{project_id} did not settle within {timeout:.0f}s")
        await asyncio.sleep(0.1)


_RUNS_SQL = """
SELECT r.id, r.kind, r.harness, r.model, r.account, r.status, r.started_at, r.ended_at,
       octet_length(r.prompt) AS prompt_bytes, octet_length(r.instructions) AS instruction_bytes,
       u.run_id IS NOT NULL AS has_usage,
       COALESCE(u.input_tokens, 0) AS input_tokens,
       COALESCE(u.cache_read_tokens, 0) AS cache_read_tokens,
       COALESCE(u.cache_write_tokens, 0) AS cache_write_tokens,
       COALESCE(u.output_tokens, 0) AS output_tokens
FROM runs r LEFT JOIN run_usage u ON u.run_id = r.id
WHERE r.project_id = $1
ORDER BY r.started_at, r.id
"""


def _tokens(rows: list[dict[str, Any]]) -> dict[str, int]:
    tokens = {"input": 0, "cached": 0, "cache_write": 0, "output": 0}
    for row in rows:
        tokens["input"] += row["input_tokens"]
        tokens["cached"] += row["cache_read_tokens"]
        tokens["cache_write"] += row["cache_write_tokens"]
        tokens["output"] += row["output_tokens"]
    tokens["total"] = sum(tokens.values())
    return tokens


async def _collect(plane: Plane, case: Case) -> dict[str, Any]:
    project_id = project_id_of(case)
    tasks = await plane.store.list_task_summaries(project_id)
    builder = next(t for t in tasks if t["role"] == "builder" and t["review_of"] is None)
    verdicts = await plane.store.list_events(project_id=project_id, kinds=["verdict"], limit=200)
    last_verdict = verdicts[-1]["payload"]["approve"] if verdicts else None
    if last_verdict is True and builder["status"] == "done":
        outcome = "approved"
    elif last_verdict is False:
        outcome = "rejected"
    else:
        outcome = f"unresolved:{builder['status']}"

    rows = [dict(r) for r in await plane.store.pool.fetch(_RUNS_SQL, project_id)]
    runs = []
    for row in rows:
        run_verdicts = await plane.store.list_events(run_id=row["id"], kinds=["verdict"])
        verdict = None
        if run_verdicts:
            verdict = "approve" if run_verdicts[-1]["payload"]["approve"] else "reject"
        wall = (row["ended_at"] - row["started_at"]).total_seconds() if row["ended_at"] else None
        runs.append(
            {
                "kind": row["kind"],
                "harness": row["harness"],
                "model": row["model"],
                "account": row["account"],
                "status": row["status"],
                "has_usage": row["has_usage"],
                "tokens": {
                    "input": row["input_tokens"],
                    "cached": row["cache_read_tokens"],
                    "cache_write": row["cache_write_tokens"],
                    "output": row["output_tokens"],
                    "total": row["input_tokens"]
                    + row["cache_read_tokens"]
                    + row["cache_write_tokens"]
                    + row["output_tokens"],
                },
                "wall_seconds": round(wall, 3) if wall is not None else None,
                "prompt_bytes": row["prompt_bytes"],
                "instruction_bytes": row["instruction_bytes"],
                "verdict": verdict,
            }
        )
    starts = [row["started_at"] for row in rows]
    ends = [row["ended_at"] for row in rows if row["ended_at"]]
    wall = (max(ends) - min(starts)).total_seconds() if starts and ends else 0.0
    return {
        "expected": case.expect,
        "outcome": outcome,
        "passed": outcome == case.expect,
        "turns": builder["turns"],
        "wall_seconds": round(wall, 3),
        "tokens": _tokens(rows),
        "runs": runs,
    }


async def run_case(plane: Plane, case: Case, targets: Targets, timeout: float) -> dict[str, Any]:
    repo = make_repo(plane.tmp / "cases" / case.name / "repo")
    await plane.dispatcher.create_project(project_yaml(case, repo, targets))
    await plane.dispatcher.set_status(project_id_of(case), "running")
    await plane.dispatcher.create_task(
        project_id_of(case),
        case.title,
        "builder",
        case.description,
        [],
        created_by="bench",
    )
    await _drive(plane, project_id_of(case), timeout)
    return await _collect(plane, case)


def prompt_samples() -> dict[str, str]:
    """Prompts built from fixed inputs. Their bytes are the regression surface for prompt edits."""
    spec = ProjectSpec.from_yaml(
        "project: bench\nrepo: /bench/repo\ngoal: fixed goal\n"
        "chief: {harness: fake, model: chief, provider: chief}\n"
        "roles:\n  - {name: builder, kind: worker, harness: fake, model: work, provider: a}\n"
        "  - {name: verify, kind: verifier, harness: fake, model: verify, provider: b}\n"
    )
    task = {
        "id": "t_0000beef",
        "title": "Fix add() returning the difference",
        "description": "Change add() to return a + b.",
        "review_notes": None,
    }
    original = {**task, "summary": "wrote calc.py", "review_notes": None}
    git_progress = "2 commits ahead of main; 1 file changed"
    handoff = prompts.handoff_briefing(
        previous=[{"agent_id": "bench.builder-1", "harness": "fake", "model": "ratelimit"}],
        checkpoint=None,
        recent_texts=["working on calc.py"],
        git_progress=git_progress,
        reason="rate_limited",
    )
    original_patch = prompts._protected_paths
    prompts._protected_paths = lambda: "~/swarm, ~/swarm-data"
    try:
        return {
            "instructions.builder": prompts.role_instructions(spec, "builder", RoleKind.WORKER),
            "instructions.verifier": prompts.role_instructions(spec, "verify", RoleKind.VERIFIER),
            "instructions.chief": prompts.role_instructions(spec, "chief", RoleKind.CHIEF),
            "task.fresh": prompts.task_prompt(
                task,
                "/bench/worktrees/t_0000beef",
                "swarm/t_0000beef",
                "main",
                [],
                None,
                False,
                [],
                agent_id="bench.builder-1",
                goal=spec.goal,
            ),
            "task.handoff": prompts.task_prompt(
                task,
                "/bench/worktrees/t_0000beef",
                "swarm/t_0000beef",
                "main",
                [],
                handoff,
                False,
                [],
                agent_id="bench.builder-1",
                goal=spec.goal,
            ),
            "task.continue": prompts.task_prompt(
                task,
                "",
                "",
                "main",
                [],
                None,
                True,
                None,
                agent_id="bench.builder-1",
                goal=spec.goal,
            ),
            "review": prompts.review_prompt(
                original,
                "main",
                "swarm/t_0000beef",
                git_progress,
                "diff --git a/calc.py b/calc.py\n-return a - b\n+return a + b",
                agent_id="bench.verify-1",
                goal="bench goal",
            ),
            "verdict_nudge": prompts.verdict_nudge(original),
        }
    finally:
        prompts._protected_paths = original_patch


def prompt_digests() -> dict[str, dict[str, Any]]:
    return {
        name: {
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "bytes": len(text.encode()),
        }
        for name, text in prompt_samples().items()
    }


async def run_suite(plane: Plane, targets: Targets = FAKE_TARGETS, timeout: float = 120.0):
    cases = {}
    for case in SUITE:
        cases[case.name] = await run_case(plane, case, targets, timeout)
    total = {"input": 0, "cached": 0, "cache_write": 0, "output": 0, "total": 0}
    for result in cases.values():
        for key in total:
            total[key] += result["tokens"][key]
    passed = sum(1 for result in cases.values() if result["passed"])
    by_kind: dict[str, int] = {}
    for result in cases.values():
        for run in result["runs"]:
            by_kind[run["kind"]] = by_kind.get(run["kind"], 0) + run["tokens"]["total"]
    return {
        "schema": SCHEMA_VERSION,
        "mode": "live" if targets.live else "fake",
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "summary": {
            "cases": len(cases),
            "passed": passed,
            "success_rate": round(passed / len(cases), 4),
            "tokens": total,
            "tokens_by_kind": by_kind,
            "turns": sum(result["turns"] for result in cases.values()),
            "wall_seconds": round(sum(result["wall_seconds"] for result in cases.values()), 3),
        },
        "cases": cases,
        "prompts": prompt_digests(),
    }


def baseline_view(report: dict[str, Any]) -> dict[str, Any]:
    """What gets committed: the gate's numbers and prompt digests, without per-run noise."""
    return {
        "schema": report["schema"],
        "mode": report["mode"],
        "summary": {
            key: report["summary"][key]
            for key in ("cases", "passed", "success_rate", "tokens", "turns")
        },
        "cases": {
            name: {
                "expected": case["expected"],
                "outcome": case["outcome"],
                "turns": case["turns"],
                "tokens": case["tokens"],
            }
            for name, case in report["cases"].items()
        },
        "prompts": report["prompts"],
    }


def _rose(current: int, baseline: int) -> bool:
    return current > baseline * (1 + TOLERANCE_PCT / 100)


def compare(report: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """Regressions only: a dropped success rate, or tokens up more than the tolerance."""
    failures: list[str] = []
    if report["mode"] != baseline["mode"]:
        return [f"mode mismatch: run is {report['mode']}, baseline is {baseline['mode']}"]
    now, then = report["summary"], baseline["summary"]
    if now["success_rate"] < then["success_rate"]:
        failures.append(
            f"success rate dropped: {then['success_rate']:.2%} -> {now['success_rate']:.2%}"
        )
    if _rose(now["tokens"]["total"], then["tokens"]["total"]):
        failures.append(
            f"total tokens rose more than {TOLERANCE_PCT:.0f}%: "
            f"{then['tokens']['total']} -> {now['tokens']['total']}"
        )
    for name, base_case in baseline["cases"].items():
        case = report["cases"].get(name)
        if case is None:
            failures.append(f"case missing from run: {name}")
            continue
        if not case["passed"]:
            failures.append(f"{name}: expected {case['expected']}, got {case['outcome']}")
        if _rose(case["tokens"]["total"], base_case["tokens"]["total"]):
            failures.append(
                f"{name}: tokens rose more than {TOLERANCE_PCT:.0f}%: "
                f"{base_case['tokens']['total']} -> {case['tokens']['total']}"
            )
    return failures


def changed_prompts(report: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    return sorted(
        name
        for name, digest in report["prompts"].items()
        if baseline.get("prompts", {}).get(name, {}).get("sha256") != digest["sha256"]
    )


def render(report: dict[str, Any]) -> str:
    lines = [
        "| case | expected | outcome | turns | input | cached | output | total | wall s |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for name, case in report["cases"].items():
        t = case["tokens"]
        mark = "" if case["passed"] else " FAIL"
        lines.append(
            f"| {name} | {case['expected']} | {case['outcome']}{mark} | {case['turns']} | "
            f"{t['input']} | {t['cached']} | {t['output']} | {t['total']} | "
            f"{case['wall_seconds']} |"
        )
    s = report["summary"]
    lines.append(
        f"\n{s['passed']}/{s['cases']} passed (success {s['success_rate']:.0%}); "
        f"tokens {s['tokens']['total']} (input {s['tokens']['input']}, cached "
        f"{s['tokens']['cached']}, output {s['tokens']['output']}); by kind "
        f"{s['tokens_by_kind']}; turns {s['turns']}"
    )
    return "\n".join(lines)


def _check_dsn(dsn: str) -> str | None:
    name = urlparse(dsn).path.lstrip("/")
    if not name.endswith(("_bench", "_test")):
        return f"refusing to drop the schema of {name!r}: use a database named *_bench or *_test"
    return None


async def _main(args: argparse.Namespace) -> int:
    if args.live:
        if not (args.builder and args.verifier):
            print(
                "--live needs --builder and --verifier (harness:model:provider)",
                file=sys.stderr,
            )
            return 2
        targets = Targets(
            builder=parse_target(args.builder),
            verifier=parse_target(args.verifier),
            chief=parse_target(args.chief) if args.chief else parse_target(args.builder),
            live=True,
        )
    else:
        targets = FAKE_TARGETS
    if args.live and not args.baseline:
        print(
            "--live needs an explicit --baseline PATH: a live run is never compared against "
            "or written over the fake baseline",
            file=sys.stderr,
        )
        return 2
    baseline_path = args.baseline or BASELINE_PATH
    if not args.write_baseline and baseline_path and not Path(baseline_path).exists():
        print(
            f"baseline not found: {baseline_path} (record one with --write-baseline)",
            file=sys.stderr,
        )
        return 2
    timeout = args.timeout or (1800.0 if args.live else 120.0)

    tmp = Path(tempfile.mkdtemp(prefix="swarm-bench-"))
    harnesses = None if args.live else FAKE_HARNESSES
    try:
        async with open_plane(args.dsn, tmp, harnesses) as plane:
            report = await run_suite(plane, targets, timeout)
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)

    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2, default=str) + "\n")
    if args.write_baseline:
        Path(baseline_path).write_text(
            json.dumps(baseline_view(report), indent=2, sort_keys=True) + "\n"
        )
        print(f"wrote baseline {baseline_path}")
        print(render(report))
        return 0
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render(report))

    baseline = json.loads(Path(baseline_path).read_text())
    failures = compare(report, baseline)
    moved = changed_prompts(report, baseline)
    if moved:
        print(
            f"note: prompt bytes changed vs baseline: {', '.join(moved)}",
            file=sys.stderr,
        )
    for failure in failures:
        print(f"REGRESSION: {failure}", file=sys.stderr)
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dsn", default=os.environ.get("SWARM_BENCH_DSN", DEFAULT_DSN))
    parser.add_argument("--baseline", type=Path, help="baseline JSON to gate against")
    parser.add_argument("--write-baseline", action="store_true", help="record the run as baseline")
    parser.add_argument("--out", help="write the full JSON report here")
    parser.add_argument("--json", action="store_true", help="print the full JSON report")
    parser.add_argument("--keep", action="store_true", help="keep the throwaway project folder")
    parser.add_argument("--timeout", type=float, help="seconds allowed per case")
    parser.add_argument("--live", action="store_true", help="use real harnesses (costs tokens)")
    parser.add_argument("--builder", help="live builder target harness:model:provider")
    parser.add_argument("--verifier", help="live verifier target harness:model:provider")
    parser.add_argument("--chief", help="live chief target (default: the builder's)")
    args = parser.parse_args(argv)
    if problem := _check_dsn(args.dsn):
        print(problem, file=sys.stderr)
        return 2
    try:
        return asyncio.run(_main(args))
    except (OSError, asyncpg.PostgresError, ValueError) as error:
        print(f"bench setup failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
